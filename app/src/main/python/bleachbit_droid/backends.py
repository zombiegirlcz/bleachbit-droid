"""PrivilegeBackend implementations.

Rule of the project (AGENTS.md §10): every filesystem mutation goes through a
backend. No cleaner and no engine may call ``os.remove``/``shutil.rmtree``
directly.

Three kinds of operations exist:
  * path operations  — measure/delete a file or tree
  * package operations — clear one app's cache while it keeps running
    (`pm clear --cache-only`, or as the app's own uid on the root tier)
  * database operations — VACUUM as the uid that owns the database
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import stat
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Iterable

from .models import Capability


class BackendError(RuntimeError):
    pass


class BackendSkip(BackendError):
    """Nothing went wrong, this entry just must not be touched.

    Kept apart from ``BackendError`` because a running app or a database with
    its own collation is not a failure, and a report full of "selhalo" for
    things we deliberately left alone teaches the user to ignore real ones.
    """


#: First bytes of every SQLite file; the header fields used below are part of
#: the documented, frozen file format (sqlite.org/fileformat2.html §1.3).
SQLITE_MAGIC = b"SQLite format 3\x00"
SQLITE_HEADER = 40

#: Below this VACUUM rewrites a whole database to give back next to nothing.
MIN_VACUUM_FREE = 64 * 1024

#: One app's private corner of shared storage. Since Android 11 nobody else may
#: open files there, and the owner reaches them past FUSE, where a lock that our
#: sqlite3 took through FUSE would not even be visible to it.
_APP_EXTERNAL = re.compile(r"/Android/(?:data|obb)/")


def free_bytes(header: bytes) -> int | None:
    """Bytes on a database's free list, or ``None`` when it is not a database.

    Read from the file header, so nothing has to open the database: opening one
    in WAL mode creates ``-wal``/``-shm`` files next to it, and a scan must not
    leave files in other apps' data.
    """
    if len(header) < SQLITE_HEADER or not header.startswith(SQLITE_MAGIC):
        return None
    page = int.from_bytes(header[16:18], "big")
    if page == 1:  # the format's spelling of 64 KiB, which does not fit
        page = 65536
    return page * int.from_bytes(header[36:40], "big")


@dataclass(frozen=True)
class Database:
    """A SQLite file and what ``VACUUM`` would return from it."""

    path: str
    free: int
    #: Czech reason why it must stay as it is; empty when it may be rewritten.
    blocked: str = ""


@dataclass
class Stats:
    files: int = 0
    bytes: int = 0
    #: False when the backend could not measure what it removed. The ADB tier
    #: cannot read /data/data/<pkg>/cache (uid 2000 gets EACCES, verified on
    #: device), so reporting 0 B there would be a lie the UI then printed as
    #: "Uvolněno 0 B" after successfully clearing hundreds of megabytes.
    size_known: bool = True


class PrivilegeBackend(ABC):
    """Common interface for all three privilege levels."""

    name: str = "abstract"
    capabilities: frozenset[Capability] = frozenset()
    #: package operations need a shell; path-only backends leave this False
    supports_packages: bool = False

    #: The package the app itself runs as. Package cleaners leave it alone (its
    #: cache belongs to ``app_cache``) and its databases are opened by the app
    #: itself, not through ``su``.
    own_package: str = ""

    #: Whether ``pm clear --cache-only`` actually returns on this device.
    #: Only the ADB tier depends on it (the root tier deletes as the app's own
    #: uid, §6/3), so everything else may simply claim it works.
    supports_package_clear: bool = True
    #: database operations need the bundled glibc sqlite3; overridden as a
    #: property by _SqliteMixin
    supports_sqlite: bool = False
    #: Which capabilities' databases this backend may actually rebuild.
    #:
    #: A database may only be rewritten by the uid that owns it: as root the
    #: journal would be root-owned and lock the app out of its own data
    #: (AGENTS.md §6/2). The app itself can only be its own uid, so other apps'
    #: databases are out of reach here; ``RootBackend`` adds them when it was
    #: given a toolchain it can lend to the owner. Shared storage is removed
    #: again by the shell tiers without the all-files grant: their shell could
    #: list those databases, but sqlite3 would run as this app and fail on each.
    vacuum_capabilities: frozenset[Capability] = frozenset(
        {Capability.APP_DATA, Capability.SHARED_STORAGE}
    )

    # --- introspection -------------------------------------------------
    def can(self, cap: Capability) -> bool:
        return cap in self.capabilities

    def can_vacuum(self, requires: Iterable[Capability]) -> bool:
        """True when a ``kind=sqlite`` cleaner needing ``requires`` can run."""
        if not self.supports_sqlite:
            return False
        return all(cap in self.vacuum_capabilities for cap in requires)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "capabilities": sorted(c.value for c in self.capabilities),
            "supports_packages": self.supports_packages,
            "supports_package_clear": self.supports_package_clear,
            "supports_sqlite": self.supports_sqlite,
        }

    # --- filesystem ----------------------------------------------------
    @abstractmethod
    def measure(self, path: str) -> Stats:
        """Return size stats for ``path`` (file, symlink or tree)."""

    @abstractmethod
    def delete(self, path: str) -> Stats:
        """Delete ``path`` and return what was actually removed.

        Must raise ``BackendError`` when the operation is not permitted or
        fails. Must never follow symlinks out of ``path``.
        """

    @abstractmethod
    def exists(self, path: str) -> bool:
        ...

    # --- path enumeration ----------------------------------------------
    #
    # The engine must never call `glob`/`os.walk` itself: on the ADB and root
    # tiers this process cannot see the paths it is asked to clean, so a local
    # enumeration would silently report 0 B. Each backend answers these in the
    # namespace it can actually reach.

    def expand(self, pattern: str) -> list[str]:
        """Return paths matching ``pattern`` as this backend sees them."""
        return sorted(glob.glob(pattern, recursive=True))

    def leaves(self, path: str) -> list[str]:
        """Deletable entries under ``path``; never ``path`` itself."""
        return _iter_leaves(path)

    def is_dir(self, path: str) -> bool:
        return os.path.isdir(path) and not os.path.islink(path)

    def is_file(self, path: str) -> bool:
        return os.path.isfile(path)

    def size(self, path: str) -> int:
        return os.path.getsize(path)

    def list_sized(self, pattern: str) -> list[tuple[str, int]]:
        """Files matching ``pattern`` with their sizes, in one pass.

        This is what ``engine.scan`` uses. The obvious alternative — expand the
        pattern, walk every match, then ``stat`` each leaf — costs one round
        trip per file, which on a shell backend (Shizuku/`su`) means a process
        per file and a scan that takes minutes.
        """
        out: list[tuple[str, int]] = []
        seen: set[str] = set()
        for match in self.expand(pattern):
            for leaf in self.leaves(match):
                if leaf in seen:
                    continue
                # Files only. `_iter_leaves()` also returns *empty directories*
                # (so a clean can tidy up after itself), and the shell backend
                # filters to `-type f -o -type l` on its own. Without this check
                # the two backends disagreed: a local scan offered empty
                # directories as deletable entries, so a recursive cleaner such
                # as staging_tmp would remove the directory tree that holds the
                # tools living in /data/local/tmp.
                if self.is_dir(leaf) and not self.is_file(leaf):
                    continue
                seen.add(leaf)
                try:
                    out.append((leaf, self.size(leaf)))
                except (BackendError, OSError):
                    continue
        return out

    # --- bulk deletion -------------------------------------------------
    def delete_many(self, entries: list[tuple[str, int]]) -> dict[str, str]:
        """Delete several already-measured entries at once.

        ``entries`` is ``(path, size)`` as ``engine.scan`` measured it. The
        return value maps every path to ``""`` when it was removed or to a
        failure reason when it was not, so the caller can still log one line
        per file.

        Why this exists: the per-file ``delete()`` path costs four shell
        commands on a shell backend (``du``, ``test -f``, ``test -d``, ``rm``),
        so clearing /data/dalvik-cache meant thousands of round trips even
        though the scan had already measured every file in two commands.
        Backends that can delete in bulk override this; the default keeps the
        old behaviour for the local tier, where a syscall is free.
        """
        results: dict[str, str] = {}
        for path, _size in entries:
            try:
                self.delete(path)
                results[path] = ""
            except (BackendError, OSError) as exc:
                results[path] = str(exc)
        return results

    # --- packages ------------------------------------------------------
    def clear_app_cache(self, package: str) -> Stats:
        """Clear one app's cache; the app itself keeps running.

        Every app has to cope with its cache vanishing, Android deletes it
        whenever space runs low. Clearing used to ``am force-stop`` the package
        first, which is what really hurts: no alarms and no messages until it is
        opened again, accessibility services off, another keyboard.
        """
        raise BackendError(f"backend {self.name!r} cannot clear app caches")

    def installed_packages(self) -> list[str]:
        """Package names visible to this backend."""
        raise BackendError(f"backend {self.name!r} cannot list packages")

    # --- databases -----------------------------------------------------
    def list_databases(self, pattern: str) -> list[Database]:
        """SQLite files matching ``pattern`` that VACUUM would make smaller.

        The name proves nothing in either direction (``Thumbs.db`` is not a
        database, ``message_store`` is), so the file header decides.
        """
        large = [
            path for path, size in self.list_sized(pattern)
            if size >= MIN_VACUUM_FREE and not _APP_EXTERNAL.search(path)
        ]
        found = []
        for path, header in self._headers(large).items():
            free = free_bytes(header)
            if free is not None and free >= MIN_VACUUM_FREE:
                found.append(Database(path, free))
        return found

    def _headers(self, paths: list[str]) -> dict[str, bytes]:
        """First ``SQLITE_HEADER`` bytes of every readable file."""
        out: dict[str, bytes] = {}
        for path in paths:
            try:
                with open(path, "rb") as handle:
                    out[path] = handle.read(SQLITE_HEADER)
            except OSError:
                continue
        return out

    def free_space(self, path: str) -> int:
        """Bytes available on the filesystem holding ``path``."""
        stats = os.statvfs(path)
        return stats.f_bavail * stats.f_frsize

    def vacuum_db(self, path: str) -> Stats:
        """Rebuild a SQLite database so freed pages actually leave the file.

        ``DELETE`` alone only moves pages onto the free list; the file keeps its
        size and the data stays on disk. ``VACUUM`` rewrites it. Android ships no
        tool that can do this, which is why the app bundles sqlite3.
        """
        raise BackendError(f"backend {self.name!r} cannot vacuum databases")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _tree_stats(path: str) -> Stats:
    """Walk ``path`` without following symlinks and sum regular file sizes."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return Stats(files=1, bytes=st.st_size)

    stats = Stats()
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISDIR(est.st_mode):
                        stack.append(entry.path)
                    else:
                        stats.files += 1
                        stats.bytes += est.st_size
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError as exc:
            raise BackendError(f"permission denied: {current}") from exc
    return stats


def _iter_leaves(path: str) -> list[str]:
    """Return deletable leaves under ``path`` (never the root dir itself)."""
    if os.path.islink(path) or not os.path.isdir(path):
        return [path]
    leaves: list[str] = []
    for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            leaves.append(os.path.join(root, name))
        for name in dirs:
            child = os.path.join(root, name)
            if os.path.islink(child):
                leaves.append(child)
                continue
            try:
                if not os.listdir(child):
                    leaves.append(child)
            except OSError:
                continue
    return leaves


def _segment_to_regex(segment: str) -> str:
    """Translate one path segment of a glob into a regex that cannot cross ``/``."""
    out: list[str] = []
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = segment.find("]", index + 1)
            if end < 0:
                out.append(re.escape(char))
            else:
                body = segment[index + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                index = end + 1
                continue
        else:
            out.append(re.escape(char))
        index += 1
    return "".join(out)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a glob with *Python* semantics: ``**`` crosses ``/``, ``*`` does not."""
    segments = pattern.split("/")
    parts: list[str] = []
    for index, segment in enumerate(segments):
        if index and segments[index - 1] != "**":
            parts.append("/")
        if segment == "**":
            # ``**`` spans any number of segments, including none; when it is
            # not the last one it consumes its own trailing separator.
            parts.append(".*" if index == len(segments) - 1 else "(?:[^/]+/)*")
        else:
            parts.append(_segment_to_regex(segment))
    return re.compile("".join(parts) + r"\Z")


def _bounded_prefix(pattern: str) -> tuple[str, str, int] | None:
    """Split ``<fixed>/**`` into a depth-bounded ``find`` for ``<fixed>``.

    Why: ``find`` applies ``-path`` *after* walking, so
    ``/data/data/*/code_cache/**`` made it descend through the complete data of
    all 407 installed apps to find 407 directories two levels down. The scan
    never finished — it was still running after 110 s. The same shape bounded
    to that depth answered immediately.

    Returns ``(base, prefix_glob, depth)`` where every directory the prefix can
    match sits at exactly ``depth`` levels below ``base``, or ``None`` when the
    pattern has no fixed prefix to bound (``/sdcard/**/*.db``) and the walk is
    genuinely unbounded.

    The exact depth bounds also stop find's ``*`` from crossing ``/`` in the
    prefix: a path at exactly ``depth`` levels has exactly ``depth`` segments,
    so each ``*`` matched one of them.
    """
    if not pattern.endswith("/**"):
        return None
    prefix = pattern[: -len("/**")]
    if "**" in prefix:
        return None
    base, _ = _find_base_and_glob(prefix)
    relative = prefix[len(base):].strip("/")
    if not relative:
        return None
    return base, prefix, len(relative.split("/"))


def _pattern_matcher(pattern: str):
    """Predicate telling whether a path belongs to ``pattern``.

    Why this exists: ``find -path`` is the only glob the device offers and its
    ``*`` crosses ``/``, so ``/sdcard/Android/data/*/cache/**`` also matched
    ``/sdcard/Android/data/<pkg>/files/cache/...`` — 162 extra files and 25 MB
    on the test device. Worse, the non-root tier globs with Python, where ``*``
    stops at ``/``, so one pattern meant two different things depending on the
    tier. The shell ``-path`` glob is always a *superset* of the correct match
    (crossing only widens it), so it stays as a cheap device-side prefilter and
    the exact decision is made here.
    """
    direct = _glob_to_regex(pattern)
    # A directory that matches the pattern contributes everything below it.
    nested = _glob_to_regex(pattern.rstrip("/") + "/**")

    def matches(path: str) -> bool:
        return bool(direct.match(path) or nested.match(path))

    return matches


def _find_base_and_glob(pattern: str) -> tuple[str, str]:
    """Split a glob pattern into a `find` start dir and a `-path` glob.

    ``find``'s ``*`` already crosses ``/``, so ``**`` is folded to ``*``; that
    keeps recursive patterns working on Android's toybox ``find``, which has no
    ``globstar``. The result is deliberately a superset — ``_pattern_matcher``
    narrows it back down to Python glob semantics.
    """
    first_wild = min(
        (i for i in (pattern.find("*"), pattern.find("?"), pattern.find("[")) if i >= 0),
        default=-1,
    )
    if first_wild < 0:
        return os.path.dirname(pattern) or "/", pattern
    cut = pattern.rfind("/", 0, first_wild)
    base = pattern[:cut] if cut > 0 else "/"
    return base, pattern.replace("**", "*")


def _local_delete(path: str) -> Stats:
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
        stats = _tree_stats(path)
        shutil.rmtree(path)
        return stats
    stats = Stats(files=1, bytes=st.st_size)
    os.unlink(path)
    return stats


def shell_quote(value: str) -> str:
    """POSIX single-quote escaping."""
    return "'" + value.replace("'", "'\\''") + "'"


def _validate_package(package: str) -> str:
    """Package names are used inside shell commands — validate strictly."""
    if not package or not all(c.isalnum() or c in "._" for c in package):
        raise BackendError(f"invalid package name: {package!r}")
    if not package[0].isalpha():
        raise BackendError(f"invalid package name: {package!r}")
    return package


class _ShellMixin:
    """Package operations shared by the shell-based backends.

    Also implements path enumeration through the shell: a backend that reaches
    other apps' data cannot see those paths from this process, so `glob` and
    `os.walk` here would return nothing.
    """

    supports_packages = True

    #: A package name that cannot be installed, so probing with it never
    #: clears anybody's cache. Must pass ``_validate_package``.
    PROBE_PACKAGE = "bb.probe.absent"

    #: Seconds a single ``pm clear`` may take before we call it hung.
    CLEAR_TIMEOUT_SEC = 8

    def _bounded(self, seconds: int) -> str:
        """``timeout`` prefix for one command, empty when the device has none."""
        if getattr(self, "_has_timeout", None) is None:
            code, _, _ = self._run_raw("command -v timeout")
            self._has_timeout = code == 0
        return f"timeout -s KILL {seconds} " if self._has_timeout else ""

    def _probe_package_clear(self) -> bool:
        """Does ``pm clear --cache-only`` come back at all?

        On the test device (HyperOS, SDK 33) it does not: as uid 2000 the call
        blocks forever — even for a package that does not exist — while the
        same command as root answers instantly. Each attempt left another
        stuck process behind. Shizuku runs as that same uid 2000, so the app's
        ADB tier is affected identically, and the two package cleaners are the
        only thing that tier has for other apps' caches.

        Probed with a package that cannot exist: on a healthy device that
        returns immediately, here it hangs, and either way no cache is touched.
        """
        prefix = self._bounded(self.CLEAR_TIMEOUT_SEC)
        if not prefix:
            # No ``timeout`` to bound the probe with, so a probe could itself
            # hang forever. Keep the advertised behaviour instead of guessing.
            return True
        code, _, _ = self._run_raw(
            f"{prefix}cmd package clear --cache-only {self.PROBE_PACKAGE}"
        )
        # 124 = toybox timeout gave up, 137 = the SIGKILL it then sent. A
        # negative code is the runner itself giving up (both `ShellSession`
        # and the CLI report a timeout as -1), which means the same thing:
        # the clear never came back.
        return code >= 0 and code not in (124, 137)

    def _shell(self, command: str) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    def _shell_ok(self, command: str) -> str:
        return self._shell(command)

    def _run_raw(self, command: str) -> tuple[int, str, str]:  # pragma: no cover
        """Run a command whose non-zero exit is expected (probes)."""
        raise NotImplementedError

    # -- path enumeration -----------------------------------------------
    def expand(self, pattern: str) -> list[str]:
        """Return paths matching ``pattern`` as the shell sees them.

        Android's toybox ``find`` has no ``globstar``, so ``**`` is folded to
        ``*`` (find's ``*`` already crosses ``/``). A non-zero exit is not an
        error: a pattern whose base directory is missing simply matches
        nothing.
        """
        base, glob_pattern = _find_base_and_glob(pattern)
        code, out, _ = self._run_raw(
            f"test -d {shell_quote(base)} && "
            f"find {shell_quote(base)} -path {shell_quote(glob_pattern)}"
        )
        if code != 0:
            return []
        keep = _glob_to_regex(pattern)
        return sorted(
            line for line in out.splitlines() if line.strip() and keep.match(line)
        )

    def leaves(self, path: str) -> list[str]:
        """Deletable entries under ``path`` as the shell sees them."""
        if self.is_file(path) and not self.is_dir(path):
            return [path]
        code, out, _ = self._run_raw(
            f"find {shell_quote(path)} -mindepth 1 \\( -type f -o -type l \\)"
        )
        if code != 0:
            return []
        return [line for line in out.splitlines() if line.strip()]

    def is_dir(self, path: str) -> bool:
        code, _, _ = self._run_raw(f"test -d {shell_quote(path)}")
        return code == 0

    def is_file(self, path: str) -> bool:
        code, _, _ = self._run_raw(f"test -f {shell_quote(path)}")
        return code == 0

    def size(self, path: str) -> int:
        code, out, _ = self._run_raw(f"stat -c %s -- {shell_quote(path)}")
        if code != 0:
            raise BackendError(f"cannot stat {path}")
        try:
            return int(out.strip().splitlines()[0])
        except (IndexError, ValueError) as exc:
            raise BackendError(f"cannot parse stat output: {out!r}") from exc

    def _sized_lines(self, pattern: str) -> tuple[int, str]:
        """Run the ``find`` + ``stat`` that feeds :meth:`list_sized`.

        One command for an unbounded pattern, two for a ``<fixed>/**`` one:
        the first resolves the fixed part with exact depth bounds so ``find``
        does not walk the whole subtree, the second enumerates from the
        directories it found. Two round trips regardless of how many
        directories match, because they all go into one ``find``.
        """
        bounded = _bounded_prefix(pattern)
        if bounded is not None:
            base, prefix, depth = bounded
            code, out, _ = self._run_raw(
                f"test -d {shell_quote(base)} && "
                f"find {shell_quote(base)} -mindepth {depth} -maxdepth {depth} "
                f"-path {shell_quote(prefix)}"
            )
            if code != 0:
                return code, ""
            keep_dir = _glob_to_regex(prefix)
            roots = [
                line for line in out.splitlines() if line.strip() and keep_dir.match(line)
            ]
            if not roots:
                return 0, ""
            args = " ".join(shell_quote(r) for r in roots)
            return self._run_raw(
                f"find {args} \\( -type f -o -type l \\) "
                f"-exec stat -c '%s\t%n' {{}} +"
            )[:2]

        base, glob_pattern = _find_base_and_glob(pattern)
        nested = glob_pattern.rstrip("/") + "/*"
        code, out, _ = self._run_raw(
            f"test -d {shell_quote(base)} && "
            f"find {shell_quote(base)} "
            f"\\( -path {shell_quote(glob_pattern)} -o -path {shell_quote(nested)} \\) "
            f"\\( -type f -o -type l \\) "
            f"-exec stat -c '%s\t%n' {{}} +"
        )
        return code, out

    def list_sized(self, pattern: str) -> list[tuple[str, int]]:
        """``find`` + ``stat`` for the whole pattern, in one or two commands.

        ``-path`` matches both files that match the glob and everything under a
        directory that matches it (find's ``*`` crosses ``/``), so a single
        command covers the whole cleaner target. ``-exec ... +`` batches the
        stats instead of spawning one process per file.

        Because find's ``*`` crosses ``/``, what comes back is a superset;
        ``_pattern_matcher`` then applies Python glob semantics so every tier
        reads one pattern the same way.
        """
        code, out = self._sized_lines(pattern)
        if code != 0:
            return []
        keep = _pattern_matcher(pattern)
        result: list[tuple[str, int]] = []
        seen: set[str] = set()
        for line in out.splitlines():
            if "\t" not in line:
                continue
            size_text, path = line.split("\t", 1)
            try:
                size = int(size_text)
            except ValueError:
                continue
            if path in seen or not keep(path):
                continue
            seen.add(path)
            result.append((path, size))
        return result

    #: Paths per `rm` command. Long enough to amortise the round trip, short
    #: enough to stay well under the kernel's argument limit even with the
    #: long paths under /data/data.
    DELETE_BATCH = 200

    def delete_many(self, entries: list[tuple[str, int]]) -> dict[str, str]:
        """Remove many files with one ``rm`` per batch.

        The scan already measured every file, so there is nothing left to ask
        the device: the only thing needed is the removal itself. A batch that
        reports failure is retried file by file, because `rm` tells us only
        that *something* in the batch could not be removed, and the log has to
        name the file that actually failed.
        """
        results: dict[str, str] = {}
        batch: list[str] = []

        def flush() -> None:
            if not batch:
                return
            args = " ".join(shell_quote(p) for p in batch)
            code, out, err = self._run_raw(f"rm -f -- {args}")
            if code == 0:
                for path in batch:
                    results[path] = ""
            else:
                # Pinpoint the failures; `rm` exits non-zero for the whole
                # batch even when a single file was undeletable.
                for path in batch:
                    one, out1, err1 = self._run_raw(f"rm -f -- {shell_quote(path)}")
                    results[path] = "" if one == 0 else (
                        err1.strip() or out1.strip() or f"rm exit {one}"
                    )
            batch.clear()

        for path, _size in entries:
            batch.append(path)
            if len(batch) >= self.DELETE_BATCH:
                flush()
        flush()
        return results

    def _headers(self, paths: list[str]) -> dict[str, bytes]:
        """Read all headers in one command per batch, one ``od`` per file.

        ``od`` and not ``xxd``: toybox 0.8.6 ignores ``xxd -c`` together with
        ``-p``, and ``od`` prints the same thing on the device and in the tests.
        """
        out: dict[str, bytes] = {}
        for start in range(0, len(paths), self.DELETE_BATCH):
            batch = paths[start:start + self.DELETE_BATCH]
            args = " ".join(shell_quote(p) for p in batch)
            _, text, _ = self._run_raw(
                f"for f in {args}; do echo =; "
                f'od -A n -t x1 -N {SQLITE_HEADER} "$f" 2>/dev/null; done'
            )
            # One "=" per file, in the order we asked for them.
            for path, dump in zip(batch, text.split("=")[1:]):
                try:
                    out[path] = bytes.fromhex(dump)
                except ValueError:
                    continue
        return out

    def free_space(self, path: str) -> int:
        code, out, _ = self._run_raw(f"stat -f -c '%a %S' -- {shell_quote(path)}")
        try:
            blocks, size = out.split()
            # Multiplied here on purpose: Android's sh counts in 32 bits.
            return int(blocks) * int(size) if code == 0 else 0
        except ValueError:
            return 0

    def count_leaves(self, path: str) -> Stats:
        """Count the files under ``path`` as the shell sees them.

        ``measure()`` returns bytes only (one ``du`` call). The delete paths
        also report *how many* files went away, so they need a count too.
        """
        return Stats(files=len(self.leaves(path)), bytes=0)

    def clear_app_cache(self, package: str) -> Stats:
        pkg = _validate_package(package)
        if self.own_package and pkg == self.own_package:
            raise BackendError(f"{pkg} is this app, its cache belongs to app_cache")
        before = 0
        # uid 2000 cannot even traverse /data/data/<pkg> (verified on device:
        # `su 2000 -c du -sk /data/data/com.android.vending/cache` -> EACCES),
        # so the size stays *unknown* rather than silently becoming zero.
        known = False
        try:
            out = self._shell(f"du -sk -- /data/data/{pkg}/cache 2>/dev/null")
            if out.strip():
                before = int(out.split()[0]) * 1024
                known = True
        except (BackendError, ValueError, IndexError):
            before = 0

        # Bounded on purpose: on the test device (HyperOS, uid 2000) this call
        # never returns at all, so an unbounded clear would hang the tier for
        # the runner's full timeout *per package* — 411 installed packages at
        # 120 s each is 13 hours of doing nothing. A hang now surfaces as a
        # failure for that one package.
        self._shell(f"{self._bounded(self.CLEAR_TIMEOUT_SEC)}pm clear --cache-only {pkg}")
        return Stats(files=0, bytes=before, size_known=known)

    def installed_packages(self) -> list[str]:
        out = self._shell("pm list packages")
        packages = []
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                packages.append(line[len("package:"):])
        return sorted(packages)


#: Lists the tables whose rows VACUUM would renumber, as one query to run next.
#:
#: Without an INTEGER PRIMARY KEY *and* without any index, VACUUM hands out new
#: rowids from 1 (measured with the bundled sqlite3: 501-1000 became 1-500). An
#: app that stored such a number elsewhere would silently read the wrong row.
#: Rows already numbered 1..n come out unchanged, so those tables are fine.
_ROWID_PROBE = (
    "SELECT coalesce(group_concat(printf("
    "'SELECT 1 FROM (SELECT count(*) n, min(rowid) lo, max(rowid) hi FROM \"%w\") "
    "WHERE n > 0 AND (lo <> 1 OR hi <> n)', name), ' UNION ALL '), 'SELECT 1 WHERE 0') "
    "FROM pragma_table_list t "
    "WHERE schema = 'main' AND type IN ('table', 'shadow') AND wr = 0 "
    "AND name NOT LIKE 'sqlite%' "
    "AND NOT EXISTS (SELECT 1 FROM pragma_index_list(t.name)) "
    "AND NOT EXISTS (SELECT 1 FROM pragma_table_info(t.name) WHERE pk > 0)"
)

#: sqlite3 messages meaning "only the app that owns this database can open it".
_APP_ONLY = ("no such collation sequence", "no such module", "no such function", "unknown tokenizer")


class _SqliteMixin:
    """Database operations backed by a callback injected from Kotlin.

    The callback is ``(path, statement) -> (code, stdout, stderr)`` and runs one
    statement with the bundled glibc ``sqlite3``. Every decision stays here, in
    code that can be tested without Android.
    """

    @property
    def supports_sqlite(self) -> bool:
        """True only when a runner was actually injected.

        A backend class that merely inherits the mixin cannot vacuum anything;
        reporting True there would offer the cleaner in the UI and fail at
        apply time.
        """
        try:
            return self._vacuum_runner() is not None
        except BackendError:
            return False

    def _vacuum_runner(self):
        raise NotImplementedError

    def _run_sql(self, path: str, statement: str) -> tuple[int, str, str]:
        return self._vacuum_runner()(path, statement)

    def _sql(self, path: str, statement: str) -> str:
        code, out, err = self._run_sql(path, statement)
        if code == 0:
            return out.strip()
        reason = err.strip() or out.strip()
        if any(text in reason for text in _APP_ONLY):
            raise BackendSkip(f"databázi umí otevřít jen její aplikace ({reason})")
        if "locked" in reason:
            raise BackendSkip("databázi právě někdo používá")
        raise BackendError(f"sqlite3 exit {code}: {reason}")

    def _footprint(self, path: str) -> int:
        """Size of a database including a write-ahead log left next to it."""
        total = 0
        for name in (path, path + "-wal"):
            try:
                total += self.size(name)
            except (BackendError, OSError):
                continue
        return total

    def vacuum_db(self, path: str) -> Stats:
        """Rebuild a database, unless that could hurt the app that owns it.

        Sizes are asked from ``self.size()``, not ``os.path.getsize``: on the
        ADB and root tiers this process cannot see the file at all, so a local
        stat would silently report 0.
        """
        before = self._footprint(path)
        # VACUUM writes a complete copy and then a journal of the original
        # (sqlite.org/lang_vacuum.html: up to twice the size of the file).
        if self.free_space(path) < 2 * before:
            raise BackendSkip("na přestavbu databáze není dost volného místa")
        verdict = self._sql(path, "PRAGMA quick_check(1);")
        if verdict != "ok":
            raise BackendError(f"databáze je poškozená: {verdict}")
        if self._sql(path, self._sql(path, _ROWID_PROBE)):
            raise BackendSkip("VACUUM by přečísloval řádky, na které se aplikace může odkazovat")
        self._sql(path, "VACUUM;")
        return Stats(files=1, bytes=max(before - self._footprint(path), 0))


# ---------------------------------------------------------------------------
# non-root: only our own app data + shared storage the process can reach
# ---------------------------------------------------------------------------

class NonRootBackend(_SqliteMixin, PrivilegeBackend):
    """Our own app data, plus shared storage when the app may actually reach it.

    ``shared_storage`` is not a constant here, and that was a real bug: the
    class used to advertise ``SHARED_STORAGE`` unconditionally while the
    whitelist only ever held the app's own three directories. Enumeration does
    not go through ``_guard()``, so a scan happily found /sdcard/DCIM/.thumbnails
    and every single delete then failed with "outside allowed roots" — the
    default tier could not clean the two cleaners worth hundreds of megabytes.

    The capability now follows the roots the backend was actually given, so the
    UI shows "chybí: sdílené úložiště" (with its existing button to grant
    all-files access) instead of promising a clean that cannot happen.
    """

    name = "nonroot"
    capabilities = frozenset({Capability.APP_DATA})

    def __init__(
        self,
        allowed_roots: Iterable[str],
        vacuum_runner=None,
        shared_storage: bool = False,
    ) -> None:
        # Empty is allowed: introspection works, every guarded access is denied.
        self._roots = [os.path.realpath(r) for r in allowed_roots if r]
        self._vacuum = vacuum_runner
        self.capabilities = frozenset(
            {Capability.APP_DATA}
            | ({Capability.SHARED_STORAGE} if shared_storage else set())
        )

    def _vacuum_runner(self):
        if self._vacuum is None:
            raise BackendError("no sqlite3 runner registered")
        return self._vacuum

    def _guard(self, path: str) -> str:
        real = os.path.realpath(path)
        for root in self._roots:
            try:
                if os.path.commonpath([real, root]) == root:
                    return real
            except ValueError:
                continue
        raise BackendError(f"outside allowed roots: {path}")

    def measure(self, path: str) -> Stats:
        return _tree_stats(self._guard(path))

    def delete(self, path: str) -> Stats:
        return _local_delete(self._guard(path))

    def exists(self, path: str) -> bool:
        try:
            return os.path.lexists(self._guard(path))
        except BackendError:
            return False

    def vacuum_db(self, path: str) -> Stats:
        """Rebuild a database, but only inside the allowed roots.

        ``_SqliteMixin.vacuum_db`` hands the path straight to the injected
        runner, so without this override the whitelist (AGENTS.md §6/4) held
        for ``delete()`` and not for ``kind=sqlite``: any database the process
        could open was rewritable regardless of the configured roots.
        """
        return _SqliteMixin.vacuum_db(self, self._guard(path))


# ---------------------------------------------------------------------------
# Shizuku / ADB: can reach other apps' data via `sh -c` run as shell (uid 2000)
# ---------------------------------------------------------------------------

class AdbBackend(_SqliteMixin, _ShellMixin, PrivilegeBackend):
    """Executes through a ``ShizukuRunner`` supplied by the Kotlin side.

    The runner interface is a single method ``run(command: str) -> (exit_code,
    stdout, stderr)``. Keeping it duck-typed means the Python core stays
    testable without Android.
    """

    name = "adb"
    capabilities = frozenset(
        {Capability.APP_DATA, Capability.SHARED_STORAGE, Capability.OTHER_APP_DATA}
    )

    def __init__(
        self,
        runner,
        app_files_dir: str = "",
        vacuum_runner=None,
        own_package: str = "",
        all_files: bool = True,
    ) -> None:
        self.own_package = own_package
        if not all_files:
            self.vacuum_capabilities -= {Capability.SHARED_STORAGE}
        self._runner = runner
        self._app_files_dir = os.path.realpath(app_files_dir) if app_files_dir else ""
        self._vacuum = vacuum_runner
        self._package_clear: bool | None = None

    @property
    def supports_package_clear(self) -> bool:
        """Probed once per backend instance; see ``_probe_package_clear``."""
        if self._package_clear is None:
            self._package_clear = self._probe_package_clear()
        return self._package_clear

    def _vacuum_runner(self):
        if self._vacuum is None:
            raise BackendError("no sqlite3 runner registered")
        return self._vacuum

    def _guarded(self, path: str) -> str:
        if not os.path.isabs(path) or ".." in path.split(os.sep):
            raise BackendError(f"unsafe path: {path}")
        return path

    def _run_raw(self, command: str) -> tuple[int, str, str]:
        return self._runner.run(command)

    def _shell(self, command: str) -> str:
        code, out, err = self._runner.run(command)
        if code != 0:
            raise BackendError(f"sh exit {code}: {err.strip() or out.strip()}")
        return out

    def expand(self, pattern: str) -> list[str]:
        """Guard the whole pattern first, then let the shell glob it.

        The pattern itself may contain wildcards, so only the base directory is
        checked for ``..``; the guard is a smell test, not a sandbox.
        """
        self._guarded(pattern)
        return _ShellMixin.expand(self, pattern)

    def measure(self, path: str) -> Stats:
        out = self._shell(f"du -sb -- {shell_quote(self._guarded(path))}")
        try:
            size = int(out.split()[0])
        except (IndexError, ValueError) as exc:
            raise BackendError(f"cannot parse du output: {out!r}") from exc
        return Stats(files=0, bytes=size)

    def delete(self, path: str) -> Stats:
        target = self._guarded(path)
        before = self.measure(target).bytes
        counted = self.count_leaves(target).files
        self._shell(f"rm -rf -- {shell_quote(target)}")
        return Stats(files=counted, bytes=before)

    def exists(self, path: str) -> bool:
        code, _, _ = self._runner.run(f"test -e {shell_quote(self._guarded(path))}")
        return code == 0


# ---------------------------------------------------------------------------
# root: everything, optionally through `su`
# ---------------------------------------------------------------------------

class RootBackend(_SqliteMixin, _ShellMixin, PrivilegeBackend):
    """Everything, through direct syscalls when already root, or through a
    ``su`` runner supplied by the Kotlin side.

    In Chaquopy ``os.geteuid()`` is never 0, so on a rooted device the Kotlin
    side passes a runner that is *already* root — one persistent ``su`` shell
    that every command is written into. Commands therefore go out unwrapped.

    The SQLite mixin is inherited here as well: without it the root tier
    advertised every database cleaner as "missing: sqlite3", even though the
    bundled sqlite3 runs just as well as it does on the non-root tier.

    ``guest`` is ``(loader, rootfs)``: absolute device paths of the bundled
    ``libelf_loader.so`` and of the extracted glibc rootfs. With it this tier
    can also vacuum other apps' databases, see ``_run_sql``.
    """

    name = "root"
    capabilities = frozenset(Capability)

    #: Seconds for one SQL statement. Must stay under the runner's own limit
    #: (120 s), otherwise a slow VACUUM costs the whole root shell.
    SQL_TIMEOUT_SEC = 100

    #: Printed instead of running sqlite3 when the owner has a live process.
    RUNNING = "bb-owner-is-running"

    def __init__(
        self,
        runner=None,
        vacuum_runner=None,
        own_package: str = "",
        guest: tuple[str, str] | None = None,
        android_data: str = "/data/data",
        all_files: bool = True,
    ) -> None:
        self.own_package = own_package
        self._runner = runner
        self._vacuum = vacuum_runner
        self._guest = guest
        if not all_files:
            self.vacuum_capabilities -= {Capability.SHARED_STORAGE}
        if guest is not None:
            self.vacuum_capabilities |= {Capability.OTHER_APP_DATA}
        self._private = re.compile(
            rf"(?:{re.escape(android_data)}|/data/user(?:_de)?/\d+)/([^/]+)/"
        )
        if runner is None and os.geteuid() != 0:
            raise BackendError("root backend requires euid 0 or a su runner")

    def _vacuum_runner(self):
        if self._vacuum is None:
            raise BackendError("no sqlite3 runner registered")
        return self._vacuum

    # -- databases of other apps ----------------------------------------
    def _is_foreign(self, path: str) -> bool:
        """Whether ``path`` lies in the private storage of another app."""
        match = self._private.match(path)
        return match is not None and match.group(1) != self.own_package

    def _owners(self, paths: list[str]) -> dict[str, int]:
        """Owner uid of every path that still exists."""
        if not paths:
            return {}
        args = " ".join(shell_quote(p) for p in paths)
        # A vanished file makes stat exit non-zero but the rest is still valid.
        _, out, _ = self._run_raw(f"stat -c '%u\t%n' -- {args} 2>/dev/null")
        rows = (line.split("\t", 1) for line in out.splitlines() if "\t" in line)
        return {name: int(uid) for uid, name in rows if uid.isdigit()}

    @staticmethod
    def _owner_objection(uid: int | None) -> str:
        """Why a database of this owner is off limits, or ``""``.

        Only real app uids (10000-19999 within each Android user) qualify.
        1001 is telephony, i.e. the user's messages; 1000 is the system; and a
        root-owned file inside app data is a mistake to be reported, not
        something to rewrite under yet another uid.
        """
        if uid is None:
            return "vlastníka databáze se nepodařilo zjistit"
        if 10000 <= uid % 100000 <= 19999:
            return ""
        return f"databáze patří systému, ne aplikaci (uid {uid})"

    def list_databases(self, pattern: str) -> list[Database]:
        found = super().list_databases(pattern)
        foreign = {db.path for db in found if self._is_foreign(db.path)}
        if not foreign:
            return found
        owners = self._owners(sorted(foreign))
        _, out, _ = self._run_raw("ps -A -n -o UID")
        running = {int(line) for line in out.split() if line.isdigit()}

        def blocked(path: str) -> str:
            if path not in foreign:
                return ""
            uid = owners.get(path)
            return self._owner_objection(uid) or (
                "aplikace právě běží" if uid in running else ""
            )

        return [Database(db.path, db.free, blocked(db.path)) for db in found]

    def _run_sql(self, path: str, statement: str) -> tuple[int, str, str]:
        """Run SQL as the uid that owns ``path``.

        Our own files go through the app itself. For another app the bundled
        sqlite3 has to become that app, and that uid cannot reach it by path:
        the toolchain lives in our data directory, mode 0700. So root opens the
        directory and hands it over as stdin; from there on it is reached as
        ``/proc/self/fd/0``, and nothing becomes readable to anybody else.
        (``su`` passes stdin on, and no other descriptor.)

        ``runcon`` gives the process the app's SELinux categories. ``su <uid>``
        alone leaves them out, and then so do the files it creates: measured,
        ``app_data_file:s0`` instead of ``app_data_file:s0:c60,c257,...``. The
        app may not write to such a file, so a journal left behind by a flat
        battery would lock it out of its own database.

        The app is never force-stopped for this - that would silence its alarms
        and messages until the user opens it. A running one is simply skipped;
        the check is repeated here because it may have started since the scan,
        and it has to come before ``su`` gives that uid a process of ours.
        """
        if self._guest is None or not self._is_foreign(path):
            return super()._run_sql(path, statement)

        uid = self._owners([path]).get(path)
        objection = self._owner_objection(uid)
        if objection:
            raise BackendSkip(objection)

        loader, rootfs = self._guest
        lent = "/proc/self/fd/0"
        # SQLite's own candidates for the temporary copy (/tmp, the inherited
        # TMPDIR of *our* app) are all closed to this uid; the directory of the
        # database is the one place it can certainly write to.
        inner = (
            f"ELF_ROOTFS={lent} SQLITE_TMPDIR={shell_quote(os.path.dirname(path))} "
            f'runcon "$(id -Z | cut -d: -f1-3):$(stat -c %C {shell_quote(path)} | cut -d: -f4-)" '
            f"{self._bounded(self.SQL_TIMEOUT_SEC)}{shell_quote(loader)} --ownall "
            f"{lent}/usr/bin/sqlite3 -batch -bail {shell_quote(path)} {shell_quote(statement)}"
        )
        code, out, err = self._run_raw(
            f"if pgrep -u {uid} >/dev/null; then echo {self.RUNNING}; else "
            f"su {uid} -c {shell_quote(inner)} < {shell_quote(rootfs)}; fi"
        )
        if out.strip() == self.RUNNING:
            raise BackendSkip("aplikace právě běží")
        return code, out, err

    # -- path ops -------------------------------------------------------
    def measure(self, path: str) -> Stats:
        if self._runner is None:
            return _tree_stats(path)
        out = self._shell(f"du -sb -- {shell_quote(path)}")
        try:
            return Stats(files=0, bytes=int(out.split()[0]))
        except (IndexError, ValueError) as exc:
            raise BackendError(f"cannot parse du output: {out!r}") from exc

    def delete(self, path: str) -> Stats:
        if self._runner is None:
            return _local_delete(path)
        before = self.measure(path).bytes
        counted = self.count_leaves(path).files
        self._shell(f"rm -rf -- {shell_quote(path)}")
        return Stats(files=counted, bytes=before)

    def exists(self, path: str) -> bool:
        if self._runner is None:
            return os.path.lexists(path)
        code, _, _ = self._run_raw(f"test -e {shell_quote(path)}")
        return code == 0

    def delete_many(self, entries: list[tuple[str, int]]) -> dict[str, str]:
        """Batch through the shell, or fall back to syscalls when already root."""
        if self._runner is None:
            return PrivilegeBackend.delete_many(self, entries)
        return _ShellMixin.delete_many(self, entries)

    # -- package ops ----------------------------------------------------
    def package_uid(self, package: str) -> int | None:
        """Owner uid of ``/data/data/<package>``, or None when it is gone.

        Read from the directory itself rather than parsed out of
        ``dumpsys package``: one stat, no fragile text parsing, and it also
        tells us the directory still exists.
        """
        code, out, _ = self._run_raw(
            f"stat -c %u -- {shell_quote('/data/data/' + _validate_package(package))}"
        )
        if code != 0:
            return None
        try:
            return int(out.strip().splitlines()[0])
        except (IndexError, ValueError):
            return None

    def clear_app_cache(self, package: str) -> Stats:
        """Clear one app's cache **as that app's own uid**.

        Why not just ``rm -rf`` as root: a file created by root inside an app's
        data directory stays owned by root, the app can no longer write it, and
        the next launch misbehaves (this is the failure mode that caused a
        bootloop elsewhere in this project). Deleting as the owning uid means
        every remaining file keeps a consistent owner, and nothing is chowned.

        ``pm clear --cache-only`` is deliberately not used on this tier: it
        also wipes package-manager bookkeeping, and we can do the narrower,
        safer thing here.
        """
        pkg = _validate_package(package)
        if self.own_package and pkg == self.own_package:
            raise BackendError(f"{pkg} is this app, its cache belongs to app_cache")
        uid = self.package_uid(pkg)
        if uid is None:
            # A package with no data directory simply has no cache to clear —
            # that is not a failure. `other_app_cache` walks every installed
            # package (411 on the test device), most of them system stubs, so
            # raising here flooded the report with failures that read like
            # something had gone wrong.
            return Stats(files=0, bytes=0)

        cache = f"/data/data/{pkg}/cache"
        before = 0
        try:
            out = self._shell(f"du -sk -- {shell_quote(cache)} 2>/dev/null || true")
            before = int(out.split()[0]) * 1024 if out.strip() else 0
        except (BackendError, ValueError, IndexError):
            before = 0

        # -mindepth 1 keeps the cache directory itself; -delete removes files
        # and empty directories bottom-up. Running through `su <uid>` is the
        # whole point: the filesystem sees the app's own uid, not root's.
        #
        # The `[ -d ]` test is part of the same command on purpose. Most apps
        # never create a `cache` directory at all, and `find` on a missing one
        # prints "No such file or directory" and exits non-zero — which the
        # engine recorded as a failed cleaner entry. A real clean therefore
        # reported hundreds of apps as broken halfway through. Nothing to
        # clear is success, and testing inside the command keeps it at one
        # round trip per package instead of two.
        #
        # `if`, not `exit 0`: a bare `exit` would end the shell that runs it.
        script = f"if [ -d {cache} ]; then find {cache} -mindepth 1 -delete 2>&1; fi"
        code, out, err = self._runner.run(f"su {uid} -c {shell_quote(script)}")
        if code != 0:
            raise BackendError(
                f"cannot clear cache of {pkg} as uid {uid}: {err.strip() or out.strip()}"
            )
        return Stats(files=0, bytes=before)

    # The runner is the thing that is root, not the command.
    #
    # This used to wrap every single command in `su -c '...'`, but the Kotlin
    # runner keeps one persistent `su` shell alive (ShellSession) precisely so
    # that a scan does not spawn a process per command — and the wrapper put
    # that process back, one `su` exec for every `test -e`. Whoever supplies
    # the runner is responsible for it being root; `detect()` verifies it with
    # `id`, and the one place that deliberately drops privileges
    # (`clear_app_cache`) still spells out `su <uid> -c` itself.
    def _run_raw(self, command: str) -> tuple[int, str, str]:
        if self._runner is None:
            raise BackendError("root backend without su runner cannot run shell commands")
        return self._runner.run(command)

    def _shell(self, command: str) -> str:
        if self._runner is None:
            raise BackendError("root backend without su runner cannot run shell commands")
        code, out, err = self._runner.run(command)
        if code != 0:
            raise BackendError(f"su exit {code}: {err.strip() or out.strip()}")
        return out


__all__ = [
    "AdbBackend",
    "BackendError",
    "BackendSkip",
    "Database",
    "NonRootBackend",
    "PrivilegeBackend",
    "RootBackend",
    "Stats",
    "shell_quote",
]
