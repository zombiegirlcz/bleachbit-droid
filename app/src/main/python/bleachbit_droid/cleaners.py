"""Cleaner registry.

Every cleaner must declare ``name``, ``description``, ``requires`` and ``risk``
(AGENTS.md §8). Path cleaners additionally declare ``paths``; package cleaners
declare ``kind=Kind.PACKAGE`` and are wiped through Android
(``pm clear --cache-only``) instead of by touching files.

Paths use ``<placeholder>`` tokens expanded by the engine with values supplied
from Kotlin:

    <app_files>     -> Context.getFilesDir()
    <app_cache>     -> Context.getCacheDir()
    <external>      -> Context.getExternalFilesDir(null)
    <sdcard>        -> /sdcard
    <android_data>  -> /data/data
    <android_media> -> /data/media/0

The sizes quoted in descriptions come from a real measurement on the test
device (Android 13, MIUI) and are there so the risk/reward of a cleaner is
visible in the UI without running a scan first.
"""

from __future__ import annotations

from .models import Capability, CleanerSpec, Kind, Risk, Target

APP_FILES = "<app_files>"
APP_CACHE = "<app_cache>"
EXTERNAL = "<external>"
SDCARD = "<sdcard>"
ANDROID_DATA = "<android_data>"
ANDROID_MEDIA = "<android_media>"


CLEANERS: tuple[CleanerSpec, ...] = (
    # -- non-root tier ---------------------------------------------------
    CleanerSpec(
        name="app_cache",
        description="Mezipaměť této aplikace",
        requires=(Capability.APP_DATA,),
        risk=Risk.LOW,
        paths=(
            Target(f"{APP_CACHE}/**", Capability.APP_DATA),
            Target(f"{APP_FILES}/cache/**", Capability.APP_DATA),
        ),
    ),
    CleanerSpec(
        name="thumbnails",
        description="Náhledy obrázků a videí",
        requires=(Capability.SHARED_STORAGE,),
        risk=Risk.LOW,
        paths=(
            Target(f"{ANDROID_MEDIA}/DCIM/.thumbnails/**", Capability.SHARED_STORAGE),
            Target(f"{SDCARD}/DCIM/.thumbnails/**", Capability.SHARED_STORAGE),
        ),
    ),
    CleanerSpec(
        name="external_app_cache",
        description="Cache aplikací ve sdíleném úložišti",
        requires=(Capability.SHARED_STORAGE,),
        risk=Risk.LOW,
        paths=(
            # Only the ``cache`` subdirectory. ``/sdcard/Android/data`` as a
            # whole is 9.7 GB here, but that is game/asset data in ``files/``
            # (Pokemon Unite alone is 7.8 GB), not disposable cache.
            Target(f"{ANDROID_MEDIA}/Android/data/*/cache/**", Capability.SHARED_STORAGE),
            Target(f"{SDCARD}/Android/data/*/cache/**", Capability.SHARED_STORAGE),
        ),
    ),
    CleanerSpec(
        name="shared_databases",
        description="Databáze ve sdíleném úložišti (VACUUM)",
        requires=(Capability.SHARED_STORAGE,),
        risk=Risk.LOW,
        kind=Kind.SQLITE,
        paths=(
            Target(f"{SDCARD}/**/*.db", Capability.SHARED_STORAGE),
        ),
    ),

    # -- ADB (Shizuku) tier ----------------------------------------------
    # Android itself knows what is cache; let it clear the cache instead of
    # rm -rf on /data/data/<pkg>/cache (safe against open files).
    CleanerSpec(
        name="other_app_cache",
        description="Mezipaměť ostatních aplikací (~2 GB)",
        requires=(Capability.OTHER_APP_DATA,),
        risk=Risk.MEDIUM,
        kind=Kind.PACKAGE,
    ),
    CleanerSpec(
        name="unused_app_cache",
        description="Mezipaměť aplikací nepoužitých 30+ dní",
        requires=(Capability.OTHER_APP_DATA,),
        risk=Risk.LOW,
        kind=Kind.PACKAGE,
        unused_days=30,
    ),
    CleanerSpec(
        name="own_databases",
        description="Databáze této aplikace (VACUUM)",
        requires=(Capability.APP_DATA,),
        risk=Risk.LOW,
        kind=Kind.SQLITE,
        paths=(
            Target(f"{APP_FILES}/*.db", Capability.APP_DATA),
            Target(f"{APP_FILES}/databases/*.db", Capability.APP_DATA),
        ),
    ),
    # HIGH only to stay unticked by default. Every database is checked first and
    # rewritten as its owner, but it is somebody else's data and the gain is
    # small: Android's own SQLite defaults to auto_vacuum, so on the test phone
    # 1626 databases (873 MB) held 19 MB of free pages, most of it in one app.
    #
    # `/**` and not `/*.db`: many apps leave the extension out, the header check
    # sorts out the rest, and a `<fixed>/**` pattern is the one the shell tiers
    # can enumerate without walking all of /data/data.
    CleanerSpec(
        name="other_databases",
        description="Databáze zavřených aplikací (VACUUM)",
        requires=(Capability.OTHER_APP_DATA,),
        risk=Risk.HIGH,
        kind=Kind.SQLITE,
        paths=(
            Target(f"{ANDROID_DATA}/*/databases/**", Capability.OTHER_APP_DATA),
        ),
    ),

    # -- root tier -------------------------------------------------------
    CleanerSpec(
        name="logcat_dumps",
        description="Zachycené systémové logy a ANR (~20 MB)",
        requires=(Capability.SYSTEM,),
        risk=Risk.MEDIUM,
        paths=(
            Target("/data/anr/**", Capability.SYSTEM),
            Target("/data/tombstones/**", Capability.SYSTEM),
            Target("/data/system/dropbox/**", Capability.SYSTEM),
        ),
    ),
    # Measured: 400-850 MB on this device, compiled code of system apps only; the
    # boot image lives elsewhere (/data/misc/apexdata/com.android.art) and must
    # never be touched. Nothing is lost, but the apps run interpreted until
    # Android compiles them again, which it does at night on the charger, not at
    # the next launch.
    CleanerSpec(
        name="dalvik_cache",
        description="ART/Dalvik cache aplikací (~400 MB), do nočního překladu startují pomaleji",
        requires=(Capability.SYSTEM,),
        risk=Risk.MEDIUM,
        paths=(
            Target("/data/dalvik-cache/arm64/**", Capability.SYSTEM),
            Target("/data/dalvik-cache/arm/**", Capability.SYSTEM),
        ),
    ),
    # Per-app ``code_cache`` is tiny here (~70 kB total) but non-zero, and it
    # is the directory Android itself considers disposable.
    CleanerSpec(
        name="app_code_cache",
        description="Kódová cache jednotlivých aplikací",
        requires=(Capability.SYSTEM,),
        risk=Risk.LOW,
        paths=(
            Target(f"{ANDROID_DATA}/*/code_cache/**", Capability.SYSTEM),
        ),
    ),
    CleanerSpec(
        name="package_cache",
        description="Cache instalátoru balíčků (~15 MB)",
        requires=(Capability.SYSTEM,),
        risk=Risk.LOW,
        paths=(
            Target("/data/system/package_cache/**", Capability.SYSTEM),
        ),
    ),
    # HIGH only to stay unticked by default: nothing breaks, it is just a bad
    # trade. ART compiles the apps that `dalvik_cache` has cleared from these
    # profiles, so without them they stay interpreted until the profiles have
    # been collected all over again.
    CleanerSpec(
        name="profile_snapshots",
        description="Profily ART (~5 MB), aplikace se pak déle spouštějí pomaleji",
        requires=(Capability.SYSTEM,),
        risk=Risk.HIGH,
        paths=(
            Target("/data/misc/profiles/cur/**", Capability.SYSTEM),
            Target("/data/misc/profiles/ref/**", Capability.SYSTEM),
        ),
    ),
    # `/data/resource-cache` deliberately NOT included. It reads like a cache
    # and it is not: alongside regenerable `@idmap` files it holds *fabricated*
    # runtime resource overlays, and on the test device two of them were live —
    # `cmd overlay list` reported `[x] com.android.systemui:accent` and
    # `[x] com.android.systemui:neutral`, backed by
    # `/data/resource-cache/com.android.systemui-{accent,neutral}-*.frro`.
    # OverlayManager references those by path, so deleting one takes SystemUI's
    # colour theme with it. The whole directory was 41 kB (2 kB of it the live
    # overlays), which buys nothing against that risk.
    #
    # `/cache` is NOT included either, and for the same reason. It is where
    # recovery and Magisk leave things for the next boot: on the test device
    # `/cache/magisk/sepolicy.rule` holds the SELinux rules of all modules. All of
    # `/cache` together was 47 kB there.
    #
    # /data/local/tmp is a shared scratch directory: other tooling puts files
    # there on purpose, so it stays HIGH risk and off by default in the UI (only
    # cleaners the user selects are run). Loose files only, never the contents
    # of a subdirectory: those hold tools (shz/, lib/) and, on the test device,
    # 3 GB of backups that a recursive pattern would have emptied while the
    # description promised that "directories stay".
    CleanerSpec(
        name="staging_tmp",
        description="Volné soubory ve /data/local/tmp, podadresáře zůstanou i s obsahem",
        requires=(Capability.SYSTEM,),
        risk=Risk.HIGH,
        paths=(
            Target("/data/local/tmp/*", Capability.SYSTEM, recursive=False),
        ),
    ),
    # NOTE: an earlier ``apk_leftovers`` cleaner globbed
    # ``<android_data>/*/lib/**`` and claimed to remove leftovers of
    # uninstalled apps. That pattern actually matches the native libraries of
    # *installed* apps, so running it would break every app shipping native
    # code. Leftovers need a real package-list comparison, not a glob, so the
    # cleaner is gone until that exists.
)


def all_cleaners() -> tuple[CleanerSpec, ...]:
    return CLEANERS


def by_name(name: str) -> CleanerSpec:
    for spec in CLEANERS:
        if spec.name == name:
            return spec
    raise KeyError(name)


__all__ = [
    "ANDROID_DATA",
    "ANDROID_MEDIA",
    "APP_CACHE",
    "APP_FILES",
    "CLEANERS",
    "EXTERNAL",
    "SDCARD",
    "all_cleaners",
    "by_name",
]