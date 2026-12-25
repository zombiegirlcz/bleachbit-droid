# mazani.md — co se dá na Androidu bezpečně mazat, jak, a co nikdy

Výsledek průchodu celého jednoho telefonu (Android 13 / MIUI 14, f2fs + FBE,
non-A/B, Magisk, 424 balíčků) dne 2026-12-25. Slouží jako podklad pro čističe:
než přibude nový, má tu mít řádek. Velikosti jsou orientační, z toho telefonu.

Tři otázky, na které musí mít každá položka odpověď:

1. **Vznikne to samo znovu?** Když ne, není to cache, ať se to jmenuje jakkoli.
2. **Čte to někdo při příštím startu?** (`/cache`, `apexdata`, overlaye…)
3. **Pod čím uid se to smí mazat a zapisovat?** V datech aplikace vždy pod jejím.

## Lze mazat

| co | velikost | jak | co to stojí |
|---|---|---|---|
| `/data/data/<pkg>/cache` | 2 GB | `su <uid> -c 'find … -mindepth 1 -delete'`, na ADB `pm clear --cache-only` | první otevření aplikace je pomalejší; **aplikaci nezastavovat** |
| `/data/media/0/Android/data/<pkg>/cache` | desítky MB | mazat soubory | totéž |
| `/data/user_de/0/<pkg>/code_cache` | 38 MB | mazat soubory | shadery se přeloží znovu (čistič zatím hledá jen v `/data/data`, kde nic není) |
| `/data/dalvik-cache/{arm,arm64}` | 0,4–0,85 GB | mazat soubory | systémové aplikace běží pomaleji, dokud je Android znovu nepřeloží: jednou denně, jen na nabíječce a v nečinnosti |
| `/data/data/<pkg>/no_backup/.webview_*_<pid>` | 1,6 GB v jedné aplikaci | smazat celé složky pod uid aplikace, když neběží | nic: aplikace si při každém startu založí novou složku podle pid a starou už nenajde. Uvnitř je jen `BrowserMetrics-spare.pma`, 4 MB nul (čistič zatím nemáme) |
| `/data/local/traces/*.perfetto-trace` | i přes 1 GB | „Trasování systému“ → vymazat uložené trasy, nebo smazat soubory | nic, je to nahrávka pro ladění (čistič zatím nemáme) |
| `/data/tombstones`, `/data/anr`, `/data/system/dropbox` | 20 MB | mazat soubory | přijde se o záznamy pádů |
| `/data/miuilog` | 20 MB | mazat soubory | totéž, záznamy MIUI |
| `/data/system/package_cache` | 15 MB | mazat soubory | jeden pomalejší start telefonu |
| volné stránky v databázích | jednotky MB | `VACUUM` pod uid vlastníka, viz níže | nic; hlavní přínos je, že zmizí obsah smazaných řádků |

## Jen vědomě (uživatel si to musí vybrat)

- **`/data/misc/profiles`** (5 MB): nic se nerozbije, ale překlad po smazání
  `dalvik-cache` se řídí právě podle nich (`pm.dexopt.bg-dexopt=speed-profile`).
- **`/data/local/tmp`**: není to tmpfs a nic ho nemaže. Volné soubory bývají
  zbytky po ladění, **podadresáře patří nástrojům a mohou být plné záloh**.
- **koš galerie** (`DCIM/.globalTrash`), **stažené soubory, nahrávky obrazovky**.
- **offline obsah aplikací** (hudba, mapy, hlasy): leží ve `files/`, znovu se
  stáhne jen ručně.
- **linuxové distribuce v prootu**: mazat jen jejich vlastními nástroji
  (`npm cache clean --force`, `pip cache purge`, `apt clean`…). Adresář `.l2s`
  drží skutečná data hardlinků, není to odpad.

## Nikdy

| co | proč |
|---|---|
| `/data/misc/apexdata/com.android.art` | boot image ART; jmenuje se to `dalvik-cache`, ale je to něco jiného než `/data/dalvik-cache` |
| `/data/apex`, `/data/app`, `/data/app-staging`, `/data/rollback` | nainstalovaný systém a aplikace; rollback vyprší sám |
| `/cache` | místo vzkazů pro příští start: pravidla SELinuxu modulů Magisku, recovery |
| `/data/resource-cache` | vedle `@idmap` drží živé overlaye barev systému |
| `/data/adb`, `/data/magisk_backup_*` | root a záloha původního boot image, bez které se nedá čistě odinstalovat |
| `/metadata`, `/mnt/vendor/persist`, `/data/vendor/modem_config` | šifrování, kalibrace senzorů a rádia; kalibraci nelze stáhnout |
| `/data/misc/{keystore,vold}`, `/data/system/locksettings.db` | bez nich se telefon neodemkne |
| `<pkg>/files`, `app_*`, `databases`, `shared_prefs`, `no_backup` | data aplikace (jediná výjimka jsou složky WebView podle pid výše); `app_webview` a `app_chrome` obsahují přihlášení, i když uvnitř leží i cache |
| `/data/vendor/diag`, `charge_logger` | přepisuje se při každém startu, resp. rotuje; mazání nic nezíská |

## VACUUM: kdy se databáze nechá být

Databáze se přepisuje jen pod uid vlastníka a jen když projde vším níže.
Přeskočení není chyba a hlásí se s důvodem.

| důvod | proč |
|---|---|
| vlastník právě běží | zastavit aplikaci by znamenalo ztrátu budíků a zpráv do příštího otevření |
| vlastník není aplikace (uid mimo 10000–19999) | telefonie a systém; root v datech aplikace je chyba k nahlášení |
| volných stránek pod 64 kB | přepsat celý soubor kvůli ničemu je jen riziko |
| tabulka bez klíče i indexu s mezerami v `rowid` | `VACUUM` řádky přečísluje a odkazy na ně by mířily jinam |
| kolace nebo modul, který má jen aplikace (`LOCALIZED`…) | naše `sqlite3` ji neotevře |
| málo místa (pod dvojnásobek databáze) | `VACUUM` píše kopii a žurnál |
| `quick_check` nevrátí `ok` | poškozenou databázi nepřepisovat; tohle jediné se hlásí jako chyba |
| leží v `Android/data` nebo `Android/obb` | patří jedné aplikaci a zámky přes FUSE by neviděla |

Naměřeno: 1 626 databází, 873 MB, volných stránek jen 19 MB (Android má
`auto_vacuum` zapnutý ve výchozím stavu) a většina z toho v jedné běžící
aplikaci. `VACUUM` tedy není způsob, jak uvolnit místo.
