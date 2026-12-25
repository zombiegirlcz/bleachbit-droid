# postup.md — aktuální stav projektu

Autoritativní zdroj stavu. Aktualizuj po každé změně.

## Co projekt je

BleachBit pro Android se třemi úrovněmi oprávnění: **non-root**, **ADB (Shizuku)**, **root**.
Teze: čím vyšší oprávnění, tím hlubší čistka (capability gating).

## Stack (rozhodnuto)

- Kotlin + Jetpack Compose (UI) — `app/src/main/java/cz/zombie/bleachbitdroid/`
- **Vestavěný glibc toolchain** (elf_loader) — non-root tier umí `shred`, `sqlite3`, `find`
- Python core přes **Chaquopy 17.1.0**, Python 3.13 — `app/src/main/python/bleachbit_droid/`
- Gradle 8.14.3, AGP 8.13.2, Kotlin 2.2.21, JDK 21, **compileSdk 36**, minSdk 26
- Shizuku API 13.1.5 (`dev.rikka.shizuku:api`, `:provider`)
- Build běží na GitHub Actions (`.github/workflows/build.yml`) — na zařízení na něj
  není paměť; změněný Kotlin jde aspoň zkompilovat `kotlinc` proti `android.jar`
- Co se smí mazat, jak a co nikdy: **`mazani.md`**

## Struktura Python core

| modul | obsah |
|---|---|
| `models.py` | `Capability`, `Risk`, `Kind{PATH,PACKAGE,SQLITE}`, `Target`, `CleanerSpec`, `Entry`, `LogRecord`, `ScanReport`, `CleanReport` |
| `capabilities.py` | pořadí capability, české labely, `missing()` |
| `backends.py` | `PrivilegeBackend` (ABC), `NonRootBackend`, `AdbBackend`, `RootBackend`, `_ShellMixin`, `_SqliteMixin`, `Stats`, `_find_base_and_glob`, `shell_quote`, `_validate_package` |
| `cleaners.py` | registry cleanerů (path / package / sqlite) |
| `engine.py` | expanze `<placeholder>`, `scan()`, `apply()`, `describe()`, `on_event` progress |
| `api.py` | JSON-in/JSON-out pro Kotlin + `_streaming` (callback jako samostatný argument) |
| `cli.py` | **CLI nástroj** — `detect`, `cleaners`, `scan`, `clean`; `--mode`, `--runner`, `--json`, `--log` |

### CLI — hlavní vývojová cesta

```bash
cd app/src/main/python
python3 -m bleachbit_droid.cli cleaners --mode nonroot
python3 -m bleachbit_droid.cli scan   --mode adb --runner nh-adb --cleaners app_cache
python3 -m bleachbit_droid.cli clean  --mode root --runner su --dry-run
```

Runnery: `local` (`sh -c`), `nh-adb` (`nh adb shell`), `su` (`su 0 -c`),
**`ashell`** (`ashell -c 'su -c …'` — root tier přímo z prootu; `su` v prootu
nefunguje, magisk daemon tam není vidět). `--no-shared-storage` simuluje
non-root tier bez all-files oprávnění.
Pro VACUUM: `--loader` + `--rootfs` (vestavěný toolchain), `--sqlite3` (systémový),
`--no-sqlite` (negativní test).

### Capability model

`app_data` < `shared_storage` < `other_app_data` < `system`

| backend | capabilities | `supports_packages` | VACUUM (`vacuum_capabilities`) |
|---|---|---|---|
| `nonroot` | app_data (+ shared_storage **jen s all-files**) | ne | app_data, shared_storage |
| `adb` | + other_app_data | ano | app_data (+ shared_storage jen s all-files) |
| `root` | vše | ano | totéž + other_app_data pod uid vlastníka |

Cleaner se spustí jen když `requires ⊆ backend.capabilities`
(a u `kind=package` navíc `supports_packages`, u `kind=sqlite`
`backend.can_vacuum(requires)`).

`shared_storage` na non-root tieru se odvozuje z `all_files` v payloadu
(`Environment.isExternalStorageManager()`), protože bez toho oprávnění proces
`/sdcard` vyjmenuje, ale nic v něm nesmaže.

### Tři druhy cleanerů

- **`kind=path`** — glob vzory; enumerace a mazání přes backend
  (`expand`, `leaves`, `list_sized`, `is_dir`, `size`, `delete`, `measure`).
- **`kind=package`** — `pm clear --cache-only <pkg>`, aplikace běží dál.
  `unused_days=N` → seznam balíčků dodá `UsageStatsProvider`; bez seznamu skip.
  **Root tier tuto cestu nepoužívá** (viz níže).
- **`kind=sqlite`** — `VACUUM` přes vestavěný glibc `sqlite3`. `list_databases()`
  přečte 40 B hlavičky každého souboru nad 64 kB (jeden příkaz na 200 souborů)
  a nabídne jen skutečné databáze, které mají co uvolnit; velikost položky je
  počet volných stránek, ne velikost souboru.

### Enumerace cest patří backendu, ne enginu

`engine` **nesmí** volat `glob.glob`/`os.walk` — na ADB a root tieru tenhle proces
cesty nevidí a scan by vždy hlásil 0 B. Backend odpovídá ve svém namespace:

- `PrivilegeBackend.expand/leaves/is_dir/is_file/size` — lokální syscally
- `_ShellMixin` — přes `find` / `stat` / `test` ve shellu
- `list_sized(pattern)` — **jeden** `find … -exec stat -c '%s<TAB>%n' {} +`
  pro celý target (naměřeno 2000 souborů: 1,3 s vs ~68 s per-file)

### Vestavěný glibc toolchain (elf_loader)

| co | kde | proč tam |
|---|---|---|
| `libelf_loader.so` | `jniLibs/arm64-v8a/` | bionic; Android ho extrahuje do `nativeLibraryDir` a dovolí `execve` |
| `usr/bin/{shred,sqlite3,find}` | `assets/rootfs/` | 6,7 MB; loader je jen `mmap`uje |
| 12 glibc knihoven | `assets/rootfs/usr/lib/aarch64-linux-gnu/` | musí zůstat původní sonames (`libc.so.6`) |

`GuestTool` spouští nástroje s `ELF_ROOTFS`; `GuestSelfTest` při startu ověří
všechny tři → logcat. `VacuumRunner.run(path, statement)` provede jeden SQL příkaz
pod uid naší appky; co se smí a co ne rozhoduje Python (`_SqliteMixin`).

Loader **1.0.2** (z CI projektu `elf_loader`, sha256 `1c0ec64d…`), dřív 0.9.3.
`RootfsInstaller.VERSION = 2`: adresáře rootfs jsou 0755, aby je šlo půjčit
cizímu uid (`RootBackend._run_sql`, podrobně AGENTS.md §3).

**Ověřeno na zařízení (APK, app uid 10316, 2026-10-26):**
- `GuestSelfTest: shred rc=0 / sqlite rc=0 / find rc=0 / result=OK`
- **VACUUM: 3 088 384 → 1 032 192 B**, freelist 502 → 0, `integrity_check = ok`,
  ownership zůstal `10316:10316`
- `detect -> {"available": ["nonroot", "root", "adb"]}`

### Persistentní shell (výkon)

`ShellSession` (Kotlin) drží **jeden** `su`/Shizuku proces na tier a posílá mu
příkazy na stdin, oddělené markerem:

```
{ <command>
} 2>&1; echo "__BB_END_<n>:$?"
```

Dřív se na každý příkaz spouštěl nový `su` → Magisk prompt na každý `test -e`
a zahlcená obrazovka povolenin. Protokol ověřen proti reálnému `sh`
(exit kódy 0/1/2, stdout+stderr sloučené, taby zachované).

`ShizukuRunner` používá `CountDownLatch` + blokující `waitFor()`:
`Process.waitFor(timeout, unit)` polluje `exitValue()`, a
`ShizukuRemoteProcess.exitValue()` hází `IllegalArgumentException:
process hasn't exited` — tím dřív selhával každý Shizuku příkaz.

### Progress

`engine.scan()` i `engine.apply()` berou `on_event: Callable[[dict], None]`.
Události: `scan_start`, `cleaner_start`, `found`, `cleaner_done`, `scan_done`;
u apply `start`, `scanned`, `would_delete`, `deleted`, `skip`, `failed`, `done`.

`api.scan_streaming` / `apply_clean_streaming` berou callback jako **druhý
argument** (ne v JSON payloadu) a `_as_callback()` hledá **nejdřív `onEvent`**,
protože Chaquopy proxy je sice `callable()`, ale zavolání `onEvent` nezasáhne.

UI: `ProgressSink` (Kotlin) → `MainViewModel.pushProgress()` → `ProgressPanel`
v `CleanerScreen` (monospace, auto-scroll na konec, max 200 řádků).

### Cleanery (stav po rozšíření z reálného měření)

| name | kind | requires | risk | naměřeno |
|---|---|---|---|---|
| `app_cache` | path | app_data | low | — |
| `thumbnails` | path | shared_storage | low | — |
| `external_app_cache` | path | shared_storage | low | ~270 MB |
| `shared_databases` | sqlite | shared_storage | low | 0 (bez `Android/data`, `Android/obb`) |
| `other_app_cache` | package | other_app_data | medium | **~2 GB** |
| `unused_app_cache` | package (30 dní) | other_app_data | low | — |
| `own_databases` | sqlite | app_data | low | — |
| `other_databases` | sqlite | other_app_data | **high** | 2,7 MB (jen root, jen zavřené aplikace) |
| `logcat_dumps` | path | system | medium | ~20 MB |
| `dalvik_cache` | path (`/data/dalvik-cache/{arm64,arm}`) | system | medium | **400–850 MB** |
| `app_code_cache` | path (`*/code_cache`) | system | low | 0 — viz TODO 9 |
| `package_cache` | path | system | low | 15 MB |
| `profile_snapshots` | path | system | **high** | ~5 MB |
| `staging_tmp` | path (`/data/local/tmp/*`, bez podadresářů) | system | **high** | ~15 MB |

`high` = ve výchozím výběru není zaškrtnuté.

**Zrušeno `system_cache_dir`** — `/cache` není cache, ale místo vzkazů pro příští
start (`/cache/magisk/sepolicy.rule`, recovery). Celé `/cache` mělo 47 kB.

**Zrušeno `apk_leftovers`** — globoval `<android_data>/*/lib/**`, což jsou
nativní knihovny *nainstalovaných* aplikací. Spuštění by rozbilo každou appku
s nativním kódem. Skutečné zbytky potřebují porovnání se seznamem balíčků.

### Root tier maže cache pod UID aplikace

`RootBackend.clear_app_cache()`:
1. přečte uid z `stat -c %u /data/data/<pkg>`
2. změří `du -sk .../cache`
3. `su <uid> -c 'find <cache> -mindepth 1 -delete'`

Nikdy `chown`, nikdy `am force-stop`, nikdy `pm clear` na tomto tieru (to smaže i bookkeeping
package manageru). Soubor vytvořený rootem v app datech = rozbitá appka.

## UI

- `MainActivity` — Compose, Shizuku permission při startu, `onResume` → `refreshPermissions()`
- `CleanerScreen` — chips s úrovněmi, tlačítka all-files/usage access, seznam
  cleanerů, **progress panel**, Prohledat / Zkusmo / Vyčistit
- `MainViewModel` — `UiState` (phase, mode, cleaners, selected, scan, clean,
  permissions, **progress**, **progressTitle**), `pushProgress()`
- `CleanerRepository` — parsuje JSON, předává `onProgress`
- `PythonBridge` — Chaquopy; `call(name, payload, extra)` pro callback
- `ProgressSink` — `onEvent(json)` → `ProgressEvent.render()` (česky)
- `ShellSession` — persistentní shell, marker protokol
- `ShizukuRunner` / `RootRunner` — oba nad `ShellSession`
- `RootfsInstaller`, `GuestTool`, `GuestSelfTest`, `VacuumRunner`
- `UsageStatsProvider` — `AppOpsManager` + `queryUsageStats`

**Pořadí v `init`:** `registerVacuumRunner()` **před** prvním `reload()` —
`supports_sqlite` je odvozený z injectnutého runneru, jinak UI hlásí
„chybí: sqlite3“.

## Testy

```bash
cd app && python3 -m pytest src/test/python -q
```

Soubory: `test_core.py`, `test_enumeration.py`, `test_progress.py`,
`test_staging_tmp.py`, `test_sqlite.py` (skutečné databáze, ne samá `x`).

**Aktuální stav: 188 passed, 1 skipped** (Python) + JVM testy `ShellSessionTest`
(`gradle :app:testDebugUnitTest`, běží v CI — lokálně gradle nejde).

Pokrývají mimo jiné:
- metadata cleanerů, capability gating, guardy backendů, package-name validace
- scan/apply na fixture stromu, dry-run vs apply, JSON log lines
- `_find_base_and_glob`, shellovou enumeraci (`FakeShell`), **TAB ve `stat` formátu**
- bulk `list_sized` = 1 příkaz na target
- `_as_callback` s proxy, která **je** `callable()` a přesto má `onEvent`
- callback jako druhý argument, rostoucí `total_bytes`
- root `clear_app_cache` běží pod uid appky a nikdy nechownuje
- `RootBackend` dědí `_SqliteMixin` a `api.py` mu předává vacuum runner

## Ověřování na zařízení (postup)

- ADB bridge: `nh adb start` (nebo `adb connect <host>:<port>`), pak `nh adb shell id`
- Nasazení: `cp app-debug.apk /sdcard/Download/` → `nh adb install /sdcard/Download/x.apk`
  (`nh adb push` nefunguje — server pod uid 2000 cesty z prootu nevidí)
- Start + tap + dump **v jednom on-device řetězu**, jinak terminál v prootu
  ukradne foreground a dump je prázdný
- UI: `nh dev acc --json | python3 /root/acc.py`
- Logcat: `nh adb logcat -d --pid=$(pidof cz.zombie.bleachbitdroid)`
- `uiautomator dump` dává Compose textům nulové bounds → používat klikatelné parenty
- `dd` v `nh adb shell` tiše selhává → `head -c N /dev/zero > soubor`

## Opravy z analýzy funkčnosti (2026-10-27)

Všechno níže má regresní test; co šlo, je ověřené na zařízení přes
`--runner ashell`.

| co bylo rozbité | oprava | doklad |
|---|---|---|
| non-root tier nesmazal **nic** ve sdíleném úložišti (scan našel, apply spadl „outside allowed roots“ na každém souboru) | `shared_storage` se odvozuje z `all_files`; s oprávněním jsou `/sdcard` a `/data/media/0` ve whitelistu | `test_nonroot_*_shared_storage`; CLI: 2 soubory smazány, 0 failed |
| apply = 4 shell příkazy na soubor | `delete_many()`, dávky po 200 | 20 souborů **82 → 3** příkazy; na zařízení 41 souborů = **1** `rm` |
| `ShellSession.close()` nevratné → první timeout zabil tier do restartu | latch `closed` zrušen | `ShellSessionTest` (JVM) |
| `other_databases` se nabízel, ale VACUUM cizí db nemůže uspět | `vacuum_capabilities`, cleaner vypnut s důvodem (na rootu vyřešeno 2026-12-25) | `test_foreign_databases_are_offered_only_where_they_can_be_done` |
| nulové soubory se ohlásily a nikdy nesmazaly | `size == 0` guard pryč | `test_zero_length_files_are_scanned_and_deleted` |
| „Nalezeno N (0 B)“ a „Uvolněno 0 B“ | `ProgressSink` čte `bytes`/`freed_bytes`/`unknown` | `test_done_event_carries_what_was_freed` |
| `cleaner_done` hlásil kumulativní součet jako podíl cleaneru | `bytes` = podíl cleaneru | `test_cleaner_done_reports_only_its_own_share` |
| apply nehlásil průběh během scanu (nejdelší fáze) | `on_event` se předává do `scan()` | `test_apply_reports_the_scan_it_runs` |
| ADB tier hlásil `0 B` po úspěšném `pm clear` | `Stats.size_known`, `CleanReport.unknown`, „+ N položek neznámé velikosti“ | `test_package_clear_without_a_measurable_size_is_reported_as_unknown` |
| `unused_app_cache` prakticky nikdy nic nevrátil (dotaz jen do okna N dní) | všechny retained intervaly od 0, chybějící záznam = nepoužito, jen spustitelné appky | — (vyžaduje zařízení s usage access) |
| `RootBackend` obaloval každý příkaz `su -c` uvnitř root shellu | runner je root, příkazy jdou nezabalené | `test_root_backend_sends_plain_commands_to_its_runner`; na zařízení ověřeno |
| VACUUM obcházel whitelist non-root tieru | `NonRootBackend.vacuum_db` guarduje | `test_the_whitelist_holds_for_databases_too` |
| `missing` se uživateli zobrazoval jako `other_app_data, shell` | `missing_labels` v češtině | CLI: „chybí: Data jiných aplikací, přístup k shellu“ |
| „Vyčistit“ mazalo bez potvrzení | `AlertDialog` s počtem čističů, nálezem a HIGH-risk varováním | — |
| `detectModes()`+`reload()` běžely 2× při startu a pozdní reload přepsal výběr | jednou; `reload(resetSelection)` | — |
| manifest žádal FGS / notifikace / wake lock / boot, které nic nepoužívá | oprávnění pryč, vrátí se se službou | manifest |
| `.gitignore` měl slepenou řádku `ktlintapkmanifest.xml`, `apkmanifest.xml` byl commitnutý | řádka opravena, soubor odtrackován | `git check-ignore` |

### Ověřeno na zařízení (root tier, `--runner ashell`, 2026-10-27)

- `detect` → `uid=0(root) … context=u:r:magisk:s0`
- scan `dalvik_cache,package_cache,profile_snapshots,logcat_dumps` →
  **901,1 MB v 2031 položkách** za 5,3 s (`du -sb /data/dalvik-cache`
  = 871 419 576 B, souhlasí)
- dry-run `package_cache,profile_snapshots` → 17,6 MB
- reálné mazání na vlastním stromu `/data/local/tmp/bb-selftest`: 41 souborů
  (včetně nulového) **jedním** `rm`, 0 selhání, adresář i vlastník zůstali
- VACUUM přes engine: 3,3 MB → 8,2 kB, `integrity_check = ok`, freelist 0
- toybox 0.8.6: `du -b`, `stat -c %u`, `stat -c '%s<TAB>%n'` s `-exec +`,
  `find -path`, `find -mindepth 1 -delete` — vše funguje
- `/system/bin/sqlite3` na zařízení **není** (ani v xbin, ani v apexu)

## Zprovoznění sqlite a audit mazání (2026-12-25)

**VACUUM v aplikaci nikdy nefungoval a ukončil celé čištění.** `_vacuum_callable()`
volal Chaquopy proxy napřímo (`callable()` je u ní vždy pravda) → `TypeError`,
který `apply()` nechytal. Obě ostrá root čištění v záznamech aplikace končí přesně
před první databází, bez události `done`. Všechny čističe zařazené za
`own_databases` tedy na zařízení **poprvé poběží až teď** — proto šly s opravou
i změny, které je dělají bezpečnými.

| co bylo rozbité | oprava | doklad |
|---|---|---|
| VACUUM → `TypeError`, konec čištění | volá se `.run(path, statement)`; vadná položka = jeden `failed` | `test_vacuum_reaches_the_kotlin_runner_…`, `test_one_exploding_entry_…` |
| cizí databáze nešly vůbec | `sqlite3` pod uid vlastníka, rootfs půjčený přes stdin | na zařízení 417 792 → 212 992 B, `integrity_check = ok`, vlastník, práva i SELinux štítek beze změny |
| žurnál po přerušeném VACUUM by aplikaci zamkl | `runcon` s úrovní databáze | `kill -9` uprostřed 62MB databáze: žurnál se správným štítkem, po otevření `ok` a původní stav |
| scan sliboval celou velikost databází (873 MB místo 19 MB) | volné stránky z hlavičky | `test_scan_promises_only_the_free_pages` |
| VACUUM mohl přečíslovat `rowid`, na které se aplikace odkazuje | `_ROWID_PROBE`, přeskočit | `test_a_database_whose_rows_would_be_renumbered_…` |
| čištění cache násilně zastavilo všech 408 aplikací | žádný `am force-stop` | `test_clearing_a_cache_never_stops_the_app` |
| `system_cache_dir` by smazal pravidla Magisku | čistič zrušen, `/cache` v `FORBIDDEN_ROOTS` | `test_cleaner_never_targets_live_state` |
| `staging_tmp` by vyprázdnil podadresáře se zálohami (3 GB), popis sliboval „adresáře zůstanou“ | jen volné soubory; engine začal číst `Target.recursive` | `test_a_flat_target_leaves_subdirectories_alone` |
| root tier hlásil u sdíleného úložiště dvojnásobek, protože stejný soubor viděl přes `/sdcard` i přes `/data/media/0` | `scan()` pozná obě cesty jako jeden soubor | `test_storage_visible_under_two_names_is_counted_once`; na zařízení 1 240 → 620 položek |
| `profile_snapshots` ve výchozím výběru spolu s `dalvik_cache` | `high`, pravdivý popis | `test_compilation_profiles_are_opt_in` |

**Třídy z Kotlinu spuštěné na zařízení bez APK** (`app_process`, umask 077 jako
v aplikaci, loader 1.0.2): `RootfsInstaller` přešel z verze 1 na 2 i při volání ze
dvou vláken, starý obsah zmizel a adresáře jsou 0755; `GuestSelfTest` = true;
`VacuumRunner` vrací správný JSON, chyba SQL má `code 1`, `VACUUM` 417 792 → 8 192 B.

**Zatím neověřeno:** samotné APK s těmito změnami (na telefonu je starší verze).

## Známé limity / TODO

1. APK se staví jen v CI; artefakt `bleachbit-droid-debug`.
2. `local.properties` a `apkmanifest.xml` jsou v `.gitignore` (řádka opravena,
   `apkmanifest.xml` odtrackován).
3. **Foreground service pro apply stále neexistuje** — a manifest ho už ani
   nepředstírá (oprávnění odstraněna). Dlouhá čistka na pozadí může být zabita
   (MIUI hibernace to reálně dělá). Služba + notifikace = další krok.
4. Usage stats vyžadují ruční povolení; bez něj se `unused_app_cache` přeskočí.
   Nová logika (všechny intervaly) není ověřená na zařízení s povoleným
   usage access.
5. All-files-access vyžaduje ruční povolení — bez něj non-root tier nabízí
   jen `app_cache` a `own_databases`, a říká proč.
6. Shizuku manager na testovacím zařízení není nainstalovaný; běží jen
   `shizuku_server` (compat server). ADB tier funguje, `pm clear` ověřen zvlášť.
7. `staging_tmp` je HIGH risk, ve výchozím výběru není a potvrzovací dialog ho
   vypíše zvlášť.
8. Chybí: notifikace o průběhu, golden reference z fáze 0, skutečné zbytky
   po odinstalovaných appkách (chce porovnání se seznamem balíčků),
   ikona aplikace (`bb.png` není v `res/`).
9. Audit našel místa, která žádný čistič neumí: `no_backup/.webview_*_<pid>`
   (1,6 GB nul v jedné aplikaci), `/data/local/traces` (přes 1 GB), `code_cache`
   v `/data/user_de/0` (38 MB, čistič hledá jen v `/data/data`) a `/data/miuilog`
   (20 MB). Rozšířit až po dohodě, podrobnosti v `mazani.md`.
10. ADB tier nevidí vlastní data aplikace (`filesDir` je 0700), takže `app_cache`
    a `own_databases` tam sice nabízí, ale nic nenajde.

## Historie

- `ca487c8` init (jen AGENTS.md)
- `fa25977` Android skeleton: Chaquopy core, backendy, Compose UI, Shizuku, CI
- `a54ba12` postup.md
- `92f44fe` CI: pryč ze setup-android action
- `0402e8e` compileSdk 36, core-ktx 1.17.0
- `ee53ca1` oprava Kotlin chyb (JSONObject→String, reflexe Shizuku, signatury)
- `aee08c1` manifest: storage, FGS, notifikace, usage stats
- `4cfbab4` vestavěný glibc toolchain (loader + shred/sqlite3/find)
- `8d6e462` postup.md: toolchain
- `b08a66b` sqlite cleanery (VACUUM)
- `ea955ee` fix: Chaquopy proxy není callable (vacuum runner)
- `f8de82f` CLI + enumerace cest přes backendy; `nh adb shell` už sám wrappuje shell
- `31881fa` fix: Shizuku `waitFor` (exitValue hází), VACUUM runner registrován včas
- `76caafb` fix: root tier dostal `_SqliteMixin` + vacuum runner
- `42e6826` perf: persistentní shell, bulk scan, live progress
- `0ab5072` fix: skutečný TAB ve `stat` formátu
- `57fa77a` fix: callback jako samostatný Chaquopy argument
- `100b93d` feat: reálné cíle čištění, root maže cache pod uid appky
- `a66b2d6` fix: `onEvent` má přednost před `__call__` (progress konečně funguje)
- `a8e7030` fix: scan nikdy nenabídne adresář jako mazatelnou položku
- `3f65da6` fix: každý tier dělá to, co nabízí (non-root sdílené úložiště,
  dávkové mazání, vratná `ShellSession`, gating VACUUMu, prázdné soubory,
  progress čísla, `ashell` runner, první JVM test)