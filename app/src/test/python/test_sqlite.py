"""Tests for the database cleaners (``kind=sqlite``).

These run against *real* SQLite files. The earlier tests handed the engine
five hundred ``x`` characters and a lambda that always said "ok", which is how
a VACUUM that never once worked in the app stayed green for two months.

Run from the ``app`` directory:

    python3 -m pytest src/test/python -q
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

HERE = Path(__file__).resolve()
PY_ROOT = HERE.parents[2] / "main" / "python"
sys.path.insert(0, str(PY_ROOT))

from bleachbit_droid import api, cli, engine  # noqa: E402
from bleachbit_droid.backends import (  # noqa: E402
    AdbBackend,
    BackendError,
    BackendSkip,
    NonRootBackend,
    RootBackend,
)
from bleachbit_droid.cleaners import by_name  # noqa: E402
from bleachbit_droid.models import Risk  # noqa: E402

APP_UID = 10123
OWN_PACKAGE = "cz.zombie.bleachbitdroid"


# ---------------------------------------------------------------------------
# helpers: real databases, and sqlite3 behind the interface Kotlin offers
# ---------------------------------------------------------------------------

def make_db(path: Path, schema: str = "id INTEGER PRIMARY KEY, b BLOB", keep: str = "rowid <= 4") -> Path:
    """A database holding about 400 kB of free pages."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA auto_vacuum=NONE")
    con.execute(f"CREATE TABLE t({schema})")
    con.executemany("INSERT INTO t(b) VALUES(?)", [(bytes(1000),)] * 400)
    con.execute(f"DELETE FROM t WHERE NOT ({keep})")
    con.commit()
    con.close()
    return path


def free_bytes(path: Path) -> int:
    con = sqlite3.connect(path)
    pages, size = (con.execute(f"PRAGMA {p}").fetchone()[0] for p in ("freelist_count", "page_size"))
    con.close()
    return pages * size


#: What the bundled ``sqlite3`` does for one statement, on Python's own SQLite.
RUN_SQL = '''
import sqlite3
from urllib.parse import quote

def run_sql(path, statement):
    try:
        con = sqlite3.connect(f"file:{quote(path)}?mode=rw", uri=True, isolation_level=None)
        try:
            rows = con.execute(statement).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return 1, "", f"Error: {exc}"
    text = "".join("|".join("" if c is None else str(c) for c in row) + "\\n" for row in rows)
    return 0, text, ""
'''
_ns: dict = {}
exec(RUN_SQL, _ns)  # noqa: S102 - the same source is also written into the stub loader
run_sql = _ns["run_sql"]


@pytest.fixture()
def roots(tmp_path: Path) -> dict[str, str]:
    return {
        "app_files": str(tmp_path / "own"),
        "app_cache": str(tmp_path / "own" / "cache"),
        "external": str(tmp_path / "own"),
        "sdcard": str(tmp_path / "sdcard"),
        "android_data": str(tmp_path / "data"),
        "android_media": str(tmp_path / "sdcard"),
    }


def nonroot(tmp_path: Path, runner=run_sql) -> NonRootBackend:
    return NonRootBackend([str(tmp_path)], vacuum_runner=runner)


# ---------------------------------------------------------------------------
# the bridge to Kotlin
# ---------------------------------------------------------------------------

class ChaquopyProxy:
    """Behaves like Chaquopy 17.1.0's proxy of a plain Kotlin class.

    ``JavaObject`` defines ``__call__`` for *every* object, so ``callable()``
    is true for all of them, but the call only works for a class implementing
    exactly one functional interface (``class.pxi``, ``get_sam``).
    """

    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []

    def __call__(self, *_args):
        raise TypeError(
            "VacuumRunner is not callable because it implements no functional interfaces"
        )

    def run(self, path: str, statement: str) -> str:
        self.seen.append((path, statement))
        code, out, err = run_sql(path, statement)
        return json.dumps({"code": code, "stdout": out, "stderr": err})


def test_vacuum_reaches_the_kotlin_runner_through_its_run_method(tmp_path: Path, roots):
    """Regression: the app never vacuumed anything and aborted the clean instead.

    Both real root cleans recorded on the device (2026-10-28) end at the exact
    entry where ``own_databases`` starts, with no ``done``, because
    ``callable(proxy)`` was taken as permission to call the proxy.
    """
    db = make_db(tmp_path / "own" / "app.db")
    size = db.stat().st_size
    proxy = ChaquopyProxy()
    assert callable(proxy), "the trap: this says nothing about a Java object"

    api.set_vacuum_runner(proxy)
    try:
        out = json.loads(api.apply_clean(json.dumps(
            {"mode": "nonroot", "cleaners": ["own_databases"], "dry_run": False, **roots}
        )))
    finally:
        api._VACUUM_RUNNER = None

    assert "error" not in out, out
    assert out["failed"] == 0, out
    assert (str(db), "VACUUM;") in proxy.seen
    assert db.stat().st_size < size
    assert out["freed_bytes"] == size - db.stat().st_size


def test_one_exploding_entry_does_not_take_the_rest_of_the_clean_with_it(tmp_path: Path, roots):
    """An exception nobody foresaw is one failed line, not a lost clean."""
    make_db(tmp_path / "own" / "app.db")
    leftover = tmp_path / "own" / "cache" / "junk.bin"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"j" * 10)

    def explode(_path, _statement):
        raise TypeError("nobody expected this")

    report = engine.apply(
        nonroot(tmp_path, explode), roots, ["own_databases", "app_cache"], dry_run=False
    )
    assert report.failed == 1
    assert any("nobody expected this" in r.reason for r in report.log)
    assert not leftover.exists(), "the cleaner after the failing one must still run"


# ---------------------------------------------------------------------------
# scan: what VACUUM returns, not how big the file is
# ---------------------------------------------------------------------------

def test_scan_promises_only_the_free_pages(tmp_path: Path, roots):
    """The scan used to report the whole file as if VACUUM deleted it.

    On the test phone that is 873 MB of databases holding 19 MB of free pages.
    """
    db = make_db(tmp_path / "own" / "app.db", keep="rowid <= 200")
    expected = free_bytes(db)
    assert 0 < expected < db.stat().st_size

    report = engine.scan(nonroot(tmp_path), roots, ["own_databases"])
    assert [(e.path, e.size) for e in report.entries] == [(str(db), expected)]


def test_scan_leaves_out_what_vacuum_cannot_shrink(tmp_path: Path, roots):
    """Rewriting somebody's database for nothing is all risk and no gain."""
    own = tmp_path / "own"
    make_db(own / "compact.db", keep="1")
    (own / "notes.db").write_bytes(b"not a database" * 10_000)
    (own / "folder.db").mkdir()

    report = engine.scan(nonroot(tmp_path), roots, ["own_databases"])
    assert report.entries == []


def test_another_apps_external_database_is_not_shared(tmp_path: Path, phone: Phone, roots):
    """`Android/data/<pkg>` lies in shared storage and belongs to one app.

    Since Android 11 nobody else may open it, and the app itself reaches it past
    FUSE, where a lock we took would not even be visible to it. On the test
    phone all four `*.db` files in shared storage were of this kind.
    """
    sdcard = Path(roots["sdcard"])
    notes = make_db(sdcard / "Documents" / "notes.db")
    make_db(sdcard / "Android" / "data" / "com.game" / "files" / "save.db")
    make_db(sdcard / "Android" / "obb" / "com.game" / "assets.db")

    local = NonRootBackend([str(tmp_path)], vacuum_runner=run_sql, shared_storage=True)
    for backend in (local, rooted(phone, roots)):
        report = engine.scan(backend, roots, ["shared_databases"])
        assert [e.path for e in report.entries] == [str(notes)], backend.name


def test_scan_reports_the_result_of_a_database_cleaner(tmp_path: Path, roots):
    """``cleaner_done`` was never sent for databases, so the UI showed nothing."""
    db = make_db(tmp_path / "own" / "app.db")
    events: list[dict] = []
    engine.scan(nonroot(tmp_path), roots, ["own_databases"], on_event=events.append)

    done = [e for e in events if e["type"] == "cleaner_done"]
    assert [(e["cleaner"], e["bytes"], e["entries"]) for e in done] == [
        ("own_databases", free_bytes(db), 1)
    ]


def test_databases_that_cannot_be_listed_do_not_end_the_scan(tmp_path: Path, roots, monkeypatch):
    leftover = tmp_path / "own" / "cache" / "junk.bin"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"j" * 10)
    backend = nonroot(tmp_path)

    def fail(_pattern):
        raise BackendError("shell is gone")

    monkeypatch.setattr(backend, "list_databases", fail)
    report = engine.scan(backend, roots, ["own_databases", "app_cache"])
    assert [e.path for e in report.entries] == [str(leftover)]
    assert ("failed", "shell is gone") in [(r.result.value, r.reason) for r in report.log]


# ---------------------------------------------------------------------------
# apply: databases that must not be rewritten
# ---------------------------------------------------------------------------

def test_a_dry_run_promises_the_free_pages_and_touches_nothing(tmp_path: Path, roots):
    db = make_db(tmp_path / "own" / "app.db")
    before, called = db.read_bytes(), []
    backend = nonroot(tmp_path, lambda *args: called.append(args) or run_sql(*args))

    report = engine.apply(backend, roots, ["own_databases"], dry_run=True)
    assert report.freed_bytes == free_bytes(db)
    assert called == [] and db.read_bytes() == before


def test_a_database_that_grew_frees_nothing_rather_than_less(tmp_path: Path, roots):
    db = make_db(tmp_path / "own" / "app.db")

    def growing(path, statement):
        if statement == "VACUUM;":
            with open(path, "ab") as handle:
                handle.write(bytes(4096))
            return 0, "", ""
        return run_sql(path, statement)

    report = engine.apply(nonroot(tmp_path, growing), roots, ["own_databases"], dry_run=False)
    assert (report.deleted, report.freed_bytes) == (1, 0)


def test_the_whitelist_holds_for_databases_too(tmp_path: Path):
    """Regression: `kind=sqlite` bypassed the root whitelist (AGENTS.md §6/4)."""
    inside = make_db(tmp_path / "allowed" / "ok.db")
    outside = make_db(tmp_path / "elsewhere" / "no.db")
    before = outside.read_bytes()
    backend = NonRootBackend([str(inside.parent)], vacuum_runner=run_sql)

    assert backend.vacuum_db(str(inside)).bytes > 0
    with pytest.raises(BackendError, match="outside allowed roots"):
        backend.vacuum_db(str(outside))
    assert outside.read_bytes() == before


def _clean_one(tmp_path: Path, roots, db: Path, runner=run_sql):
    """Clean ``db`` and return the report plus whether the file changed."""
    before = db.read_bytes()
    report = engine.apply(nonroot(tmp_path, runner), roots, ["own_databases"], dry_run=False)
    return report, db.read_bytes() != before


def test_a_database_whose_rows_would_be_renumbered_is_left_alone(tmp_path: Path, roots):
    """VACUUM renumbers implicit rowids of a table without a key or an index.

    Measured with the bundled sqlite3: rows 501-1000 came back as 1-500. An app
    that remembers those numbers would silently point at the wrong rows.
    """
    db = make_db(tmp_path / "own" / "app.db", schema="b BLOB", keep="rowid > 390")
    report, changed = _clean_one(tmp_path, roots, db)

    assert not changed
    assert (report.deleted, report.failed) == (0, 0), "a protected database is not a failure"
    assert any("přečísloval" in r.reason for r in report.log)


def test_rows_already_numbered_from_one_are_no_obstacle(tmp_path: Path, roots):
    db = make_db(tmp_path / "own" / "app.db", schema="b BLOB", keep="rowid <= 4")
    report, changed = _clean_one(tmp_path, roots, db)
    assert changed and report.deleted == 1


def test_a_collation_only_the_app_knows_is_left_alone(tmp_path: Path, roots):
    """Contacts and messages sort with Android's ``LOCALIZED``."""
    db = make_db(tmp_path / "own" / "app.db")
    con = sqlite3.connect(db)
    con.create_collation("LOCALIZED", lambda a, b: (a > b) - (a < b))
    con.execute("CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT COLLATE LOCALIZED)")
    con.execute("CREATE INDEX by_name ON people(name)")
    con.commit()
    con.close()

    report, changed = _clean_one(tmp_path, roots, db)
    assert not changed
    assert (report.deleted, report.failed) == (0, 0)
    assert any("LOCALIZED" in r.reason for r in report.log)


@pytest.mark.parametrize(
    ("offset", "garbage"),
    [
        (4096, b"\xff" * 64),  # the root page of `t`: every statement fails
        (36, (40).to_bytes(4, "big")),  # 40 free pages instead of 50: VACUUM would not mind
    ],
    ids=["unreadable", "only quick_check notices"],
)
def test_a_damaged_database_is_reported_and_left_alone(tmp_path: Path, roots, offset: int, garbage: bytes):
    db = make_db(tmp_path / "own" / "app.db", keep="rowid <= 200")
    raw = bytearray(db.read_bytes())
    raw[offset:offset + len(garbage)] = garbage
    db.write_bytes(raw)

    report, changed = _clean_one(tmp_path, roots, db)
    assert not changed
    assert (report.deleted, report.failed) == (0, 1)


def test_vacuum_needs_room_for_a_copy(tmp_path: Path, roots, monkeypatch):
    """A cleaner gets used when the disk is full; VACUUM must not finish it off."""
    db = make_db(tmp_path / "own" / "app.db")
    monkeypatch.setattr(NonRootBackend, "free_space", lambda self, path: db.stat().st_size)
    report, changed = _clean_one(tmp_path, roots, db)
    assert not changed
    assert (report.deleted, report.failed) == (0, 0)
    assert any("místa" in r.reason for r in report.log)


# ---------------------------------------------------------------------------
# root tier: other apps' databases, always as the app that owns them
# ---------------------------------------------------------------------------

class Phone:
    """A shell with the few device commands that need faking.

    Everything else (``find``, ``od``, ``stat -c %s``, redirection, quoting) is
    the real thing. ``su`` records who it became and then really runs the
    command with the same stdin, because the toolchain arrives through it.
    """

    #: How Android labels an app's files: the categories belong to that app only.
    LABEL = "u:object_r:app_data_file:s0:c123,c256,c512,c768"

    def __init__(self, base: Path) -> None:
        self.dir = base / "phone"
        self.bin = self.dir / "bin"
        self.bin.mkdir(parents=True)
        self.commands: list[str] = []
        self.running: set[int] = set()
        self.owners: dict[str, int] = {}
        self._env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}"}

        real_stat = shutil.which("stat")
        self._tool("su", f'echo "$1" >> {self.dir}/su.log\nexec sh -c "$3"')
        self._tool("pgrep", f'grep -qx "$2" {self.dir}/running')
        self._tool("ps", f'echo "  UID"; cat {self.dir}/running')
        self._tool(
            "stat",
            f'case "$2" in %u*) while read -r uid name; do for f; do '
            f'[ "$f" = "$name" ] && printf "%s\\t%s\\n" "$uid" "$name"; done; '
            f"done < {self.dir}/owners; exit 0;; "
            f"%C) echo {self.LABEL}; exit 0;; esac\nexec {real_stat} \"$@\"",
        )
        self._tool("id", "echo u:r:magisk:s0")
        self._tool("runcon", f'echo "$1" >> {self.dir}/contexts\nshift\nexec "$@"')

        # The toolchain sits in a directory only we may enter, like filesDir.
        self.rootfs = self.dir / "rootfs"
        tool = self.rootfs / "usr" / "bin" / "sqlite3"
        tool.parent.mkdir(parents=True)
        tool.write_text("guest binary")
        # Two stages, because Python refuses to start with a directory on stdin
        # and that is exactly what the real loader is given.
        sqlite = self.dir / "sqlite.py"
        sqlite.write_text(
            f"import sys\n{RUN_SQL}\n"
            "code, out, err = run_sql(sys.argv[-2], sys.argv[-1])\n"
            "sys.stdout.write(out); sys.stderr.write(err); sys.exit(code)\n"
        )
        self.loader = self.dir / "loader"
        self.loader.write_text(
            "#!/bin/sh\n"
            '[ "$1 $2" = "--ownall /proc/self/fd/0/usr/bin/sqlite3" ] || exit 90\n'
            '[ "$ELF_ROOTFS" = /proc/self/fd/0 ] || exit 91\n'
            '[ "$(cat "$2")" = "guest binary" ] || exit 92\n'
            '[ -w "$SQLITE_TMPDIR" ] || exit 93\n'
            f'exec {sys.executable} {sqlite} "$@" < /dev/null\n'
        )
        self.loader.chmod(0o755)

    def _tool(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def run(self, command: str) -> tuple[int, str, str]:
        self.commands.append(command)
        (self.dir / "running").write_text("".join(f"{u}\n" for u in sorted(self.running | {0})))
        (self.dir / "owners").write_text("".join(f"{u} {p}\n" for p, u in self.owners.items()))
        done = subprocess.run(
            ["sh", "-c", command], env=self._env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=False,
        )
        return done.returncode, done.stdout, done.stderr

    def _logged(self, name: str) -> list[str]:
        log = self.dir / name
        return log.read_text().split() if log.exists() else []

    @property
    def became(self) -> list[int]:
        return [int(uid) for uid in self._logged("su.log")]

    @property
    def contexts(self) -> list[str]:
        return self._logged("contexts")


@pytest.fixture()
def phone(tmp_path: Path) -> Phone:
    return Phone(tmp_path)


def rooted(phone: Phone, roots, vacuum=run_sql, guest: bool = True) -> RootBackend:
    return RootBackend(
        phone,
        vacuum_runner=vacuum,
        own_package=OWN_PACKAGE,
        guest=(str(phone.loader), str(phone.rootfs)) if guest else None,
        android_data=roots["android_data"],
    )


def foreign_db(phone: Phone, roots, package: str = "com.example.app", uid: int = APP_UID, name: str = "main.db") -> Path:
    db = make_db(Path(roots["android_data"]) / package / "databases" / name)
    phone.owners[str(db)] = uid
    return db


def test_a_foreign_database_is_vacuumed_as_its_owner(phone: Phone, roots):
    """The whole point: sqlite3 runs under the uid that owns the file.

    The toolchain is handed over as an open directory on stdin, because the
    owner cannot walk into our 0700 data directory by path.
    """
    db = foreign_db(phone, roots)
    size, free = db.stat().st_size, free_bytes(db)

    report = engine.apply(rooted(phone, roots), roots, ["other_databases"], dry_run=False)

    assert (report.deleted, report.failed) == (1, 0), [r.reason for r in report.log]
    assert free_bytes(db) == 0
    assert report.freed_bytes == size - db.stat().st_size >= free
    assert set(phone.became) == {APP_UID}, "never as root, never as somebody else"
    assert not any("chown" in c or "chmod" in c for c in phone.commands)


def test_an_interrupted_vacuum_does_not_lock_the_app_out(phone: Phone, roots):
    """The journal has to carry the app's own SELinux categories.

    Measured on the device: a file made by ``su <uid>`` alone is labelled
    ``app_data_file:s0``, without them, and the app may not write to it. Usually
    the journal is gone a moment later, but a flat battery during VACUUM would
    leave it there and the app could not roll its own database back.
    """
    foreign_db(phone, roots)
    engine.apply(rooted(phone, roots), roots, ["other_databases"], dry_run=False)
    assert set(phone.contexts) == {"u:r:magisk:s0:c123,c256,c512,c768"}
    assert len(phone.contexts) == len(phone.became)


def test_databases_without_an_extension_are_found_too(phone: Phone, roots):
    db = foreign_db(phone, roots, name="message_store")
    report = engine.scan(rooted(phone, roots), roots, ["other_databases"])
    assert [e.path for e in report.entries] == [str(db)]


def test_a_running_app_keeps_its_database(phone: Phone, roots):
    """No force-stop for this: it silences alarms and messages until reopened."""
    db = foreign_db(phone, roots)
    phone.running.add(APP_UID)

    report = engine.scan(rooted(phone, roots), roots, ["other_databases"])
    assert report.entries == []
    skipped = [r for r in report.log if r.action.value == "skip"]
    assert [(r.path, "běží" in r.reason) for r in skipped] == [(str(db), True)]
    assert not any("force-stop" in c for c in phone.commands)


def test_an_app_started_after_the_scan_keeps_its_database(phone: Phone, roots):
    db = foreign_db(phone, roots)
    backend = rooted(phone, roots)
    before = db.read_bytes()
    phone.running.add(APP_UID)

    with pytest.raises(BackendSkip, match="běží"):
        backend.vacuum_db(str(db))
    assert db.read_bytes() == before
    assert phone.became == []


@pytest.mark.parametrize("uid", [0, 1000, 1001, 2000])
def test_a_database_no_app_owns_is_never_touched(phone: Phone, roots, uid: int):
    """uid 1001 is telephony (messages), 1000 the system, 0 a mistake to report."""
    db = foreign_db(phone, roots, uid=uid)
    backend = rooted(phone, roots)

    assert engine.scan(backend, roots, ["other_databases"]).entries == []
    with pytest.raises(BackendSkip):
        backend.vacuum_db(str(db))
    assert phone.became == []


def test_a_database_with_an_unknown_owner_is_not_offered(phone: Phone, roots):
    db = foreign_db(phone, roots)
    phone.owners.clear()
    report = engine.scan(rooted(phone, roots), roots, ["other_databases"])
    assert report.entries == []
    assert [r.reason for r in report.log if r.path == str(db)] == [
        "vlastníka databáze se nepodařilo zjistit"
    ]


def test_our_own_databases_still_use_the_apps_own_sqlite(phone: Phone, roots):
    """We are running by definition, so the "app is running" rule is not for us."""
    phone.running.add(APP_UID)
    db = foreign_db(phone, roots, package=OWN_PACKAGE)
    assert rooted(phone, roots).vacuum_db(str(db)).bytes > 0
    assert phone.became == []


# ---------------------------------------------------------------------------
# offering the cleaner
# ---------------------------------------------------------------------------

def _described(backend, name: str = "other_databases") -> dict:
    return {c["name"]: c for c in engine.describe(backend)}[name]


def test_foreign_databases_are_offered_only_where_they_can_be_done(phone: Phone, roots):
    assert _described(rooted(phone, roots))["enabled"]
    for backend in (
        rooted(phone, roots, guest=False),
        AdbBackend(phone, "/app", vacuum_runner=run_sql),
    ):
        described = _described(backend)
        assert not described["enabled"], backend.name
        assert described["missing"] == ["sqlite3_as_owner"], backend.name
        assert "other_databases" not in [s.name for s in engine.select_cleaners(backend)]
        # ...while our own databases stay available.
        assert _described(backend, "own_databases")["enabled"], backend.name


@pytest.mark.parametrize("mode", ["adb", "root"])
def test_shared_databases_need_the_all_files_grant_on_every_tier(phone: Phone, roots, mode: str):
    """sqlite3 runs as this app there, whatever the shell may reach.

    Without the grant the scan would find them through the shell and every
    single VACUUM would then fail to open its file.
    """
    runner = lambda command: dict(zip(("code", "stdout", "stderr"), phone.run(command)))  # noqa: E731
    api.set_root_runner(runner)
    api.set_adb_runner(runner)
    api.set_vacuum_runner(ChaquopyProxy())
    try:
        def shared(granted: bool) -> dict:
            payload = {"mode": mode, "all_files": granted, **roots}
            out = json.loads(api.list_cleaners(json.dumps(payload)))
            assert "error" not in out, out
            return {c["name"]: c for c in out["cleaners"]}["shared_databases"]

        assert shared(True)["enabled"]
        assert not shared(False)["enabled"]
        assert shared(False)["missing"] == ["shared_storage"]
    finally:
        api._ROOT_RUNNER = api._ADB_RUNNER = None
        api._VACUUM_RUNNER = None


def test_rewriting_foreign_databases_is_opt_in():
    """HIGH keeps it unticked by default; the gain is small, the data is not ours."""
    assert by_name("other_databases").risk is Risk.HIGH


def test_the_app_tells_python_where_the_toolchain_is(phone: Phone, roots):
    payload = {"mode": "root", "own_package": OWN_PACKAGE, **roots}
    api.set_root_runner(lambda command: dict(zip(("code", "stdout", "stderr"), phone.run(command))))
    api.set_vacuum_runner(ChaquopyProxy())
    try:
        def enabled(extra: dict) -> bool:
            out = json.loads(api.list_cleaners(json.dumps({**payload, **extra})))
            assert "error" not in out, out
            return {c["name"]: c["enabled"] for c in out["cleaners"]}["other_databases"]

        assert not enabled({})
        assert enabled({"guest_loader": str(phone.loader), "guest_rootfs": str(phone.rootfs)})
    finally:
        api._ROOT_RUNNER = None
        api._VACUUM_RUNNER = None


def test_the_cli_can_use_a_toolchain_on_the_device(capsys):
    code = cli.main([
        "cleaners", "--json", "--mode", "root", "--runner", "local",
        "--loader", "/on/device/loader", "--rootfs", "/on/device/rootfs",
    ])
    assert code == 0
    listed = {c["name"]: c for c in json.loads(capsys.readouterr().out)["cleaners"]}
    assert listed["other_databases"]["enabled"]
