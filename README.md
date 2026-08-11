# Incremental Compressor

Blender add-on that automatically archives and compresses previous save versions,
then deletes the now-redundant originals. Keeps increment-heavy project folders small
without any manual housekeeping.

- **Author:** Mert Yeşilbaş
- **License:** GPL-3.0-or-later (required by the Blender Extensions Terms of Service)
- **Type:** Extension add-on (`blender_manifest.toml`) — also installable as a legacy add-on
- **Tags:** Pipeline, System

## Compatibility: extension vs legacy

The [Extensions platform](https://extensions.blender.org) requires
`blender_version_min` to be **at least 4.2.0**, so an extension can never declare 2.93
support. To cover both, this package ships **both** metadata forms from one source file:

| Blender | Installed as | Metadata used |
| --- | --- | --- |
| 4.2 and newer | Extension (`Get Extensions > Install from Disk`) | `blender_manifest.toml` |
| 2.93 – 4.1 | Legacy add-on (`Add-ons > Install...`) | `bl_info` |

The suite is run against **Blender 3.6.23 LTS, 4.2.23 LTS and 5.1.2** — the legacy install
path on 3.6, the extension path on the others. Two version differences worth knowing:
Blender's own `Compress` default flipped between 4.2 (off) and 5.1 (on), and `Save
Incremental` only exists from 4.2, so on 3.6 the trigger is a hand-numbered Save As. The
add-on handles both and leaves the `Compress` setting alone either way.

Blender ignores `bl_info` when the package is loaded as an extension, so the two never
conflict. Note that the [conversion guide](https://docs.blender.org/manual/en/dev/advanced/extensions/addons.html)
tells you to *remove* `bl_info` — if you submit to extensions.blender.org and prefer strict
adherence, delete the `bl_info` dict from `__init__.py`; you lose only 2.93–4.1 support.

## Installation

Grab the packaged `.zip` from the [Releases](../../releases) page — it is not kept in the
tree, so it can never drift out of sync with the source.

- **Blender 4.2+** — `Edit > Preferences > Get Extensions > ▾ > Install from Disk...`, pick
  the zip.
- **Blender 2.93–4.1** — `Edit > Preferences > Add-ons > Install...`, pick the same zip, then
  enable **System: Incremental Compressor**.

To build it yourself, the repo layout is already a valid extension source directory:

```
blender --command extension validate incremental_compressor
blender --command extension build --source-dir incremental_compressor --output-dir .
```

## When it runs

By default the add-on triggers **only on an incremental save** — never on a plain Ctrl+S.
A save qualifies when it writes a higher-numbered sibling in the same folder:

| Action | Example | Triggers? |
| --- | --- | --- |
| `File > Save Incremental` | `Project.blend` → `Project1.blend` | **yes** |
| Save As / Save Copy with a bumped number | `shot_v004.blend` → `shot_v005.blend` | **yes** |
| Plain save (Ctrl+S) | `Project1.blend` → `Project1.blend` | no |
| Save As to an unrelated name | `Project2.blend` → `final_render.blend` | no |

This works because `save_pre` reports the destination path while `bpy.data.filepath` still
holds the old one, so both are visible at the same moment. On Blender 2.93–4.1, which has
no Save Incremental, the manual Save-As number bump still triggers it.

Set **Trigger** to *Every Save* in the preferences for the old behaviour.

## What it archives

Once a qualifying save happens, the add-on scans the folder of the file just written:

| Kind | Example | Rule |
| --- | --- | --- |
| Older increments | `Project.blend`, `Project1.blend` | keeps the newest *N* (**default 0** — archive them all), archives the rest |
| Blender rolling backups | `Project2.blend1`, `.blend2` | keeps the newest *N* (default 1), archives the rest |
| Backups of archived increments | `Project1.blend1` | follows its increment into the archive |

Note the unnumbered first file of a chain (`Project.blend`) counts as version 0, since that
is how Blender's Save Incremental starts a sequence.

**Each version gets its own archive, named after it.** A version's rolling backups travel
with it, under their real names, so you can tell what a zip holds without opening it:

```
Project.blend    ─┐
Project.blend1   ─┴→  Project.blend.zip

Project1.blend   ─┐
Project1.blend1  ─┴→  Project1.blend.zip

Project2.blend        ← the file you have open, untouched
```

One archive per version rather than one shared archive per project, because a shared one
has to be copied in full before every update — for a large project that is hundreds of
megabytes written on each save. Per-version archives also mean pruning is a file deletion,
damage to one version cannot reach the others, and two Blender instances never contend for
the same file.

**Never touched:** the currently open file, the newest *N* versions, any version *newer*
than the open file (so opening an old version can't delete newer work), unrelated `.blend`
files in the same folder, and non-`.blend` files.

An archive is appended to only when that same version has more to add later — for example
when the open file's older backups are archived first and the version itself follows.

## Safety

**The live archive is never written to directly.** Appending to a zip in place overwrites
its central directory before the new data lands, so an interrupted append leaves the whole
archive unreadable even though every earlier entry is still physically on disk. That is not
theoretical — `SIGKILL` during a plain in-place append reproduces it every time:

```
BadZipFile: File is not a zip file
```

Instead each run works on a sibling `<archive>.zip.part`, verifies it, and then swaps it in
with a single atomic `os.replace`. Kill Blender, pull the drive, lose power at any point and
the archive on disk is still the last known-good one, the sources are still there, and the
stray `.part` is discarded on the next run. This is covered by a test that hard-kills a job
mid-write and asserts the archive is byte-identical afterwards.

A free-space check runs before anything is written.

Deletion only happens after the new archive is re-opened and every new entry is verified —
size checked, and (with **Full CRC Check** on) fully decompressed so `zipfile` validates its
checksum. If anything fails, the originals stay on disk and the error is printed. Per-file
failures are isolated: one unreadable file does not abort the batch.

### Quitting Blender mid-job

Archiving a large version takes minutes, so quitting during one is likely rather than
exotic. All four shutdown paths were tested — File > Quit, process exit, `SIGTERM` and
`SIGKILL` — with a job deliberately in flight. Every one of them ends the same way:

| | |
| --- | --- |
| The archive | byte-identical to before, `testzip()` clean |
| The originals | still on disk, nothing deleted |
| Cost | the interrupted pass is simply redone on your next incremental save |

The only trace left is the `.part` scratch file, which for a large project is hundreds of
megabytes. The add-on discards it the next time it sees the project — on startup and
whenever you open the file — and prints how much it reclaimed. Scratch files belonging to a
job that is running right now are excluded, so a live pass is never sabotaged.

On a clean quit the console says so explicitly rather than leaving you guessing:

```
[Incremental Compressor] 1 job(s) were still running and are being abandoned.
[Incremental Compressor] Nothing is lost: the archive is only swapped in after a run
verifies, and no original is deleted before that. The pass repeats on your next
incremental save.
```

### A damaged archive is never appended to

`zipfile` in append mode will bolt a fresh archive onto a file that is not a valid zip,
pushing the older entries out of sight — and the add-on would then delete the originals it
had just "archived". So before each run the archive's central directory is read (instant,
even at gigabytes). If it does not parse, the damaged file is **left exactly as it is** and
new versions go to a fresh part, with a console note pointing at **Check Archive**.

That cheap guard catches truncation, which is what half-finished writes leave behind. It
cannot catch damage inside an entry, because that needs a full decompression pass — far too
slow for every save. **Check Archive** in the sidebar does exactly that on demand and names
the entries that no longer read back.

### Two Blender instances

One archive is guarded by an exclusive lock file, not just an in-process flag. Without it,
two instances archiving the same project would each copy the archive, append their own batch
and swap it in — the loser's entries would vanish *after* its sources had been deleted.

A lock whose owning process is gone is taken over immediately (the PID is checked), and a
holder touches the file while it works, so a lock nobody has touched for 60 seconds is
treated as dead. Killing Blender mid-job therefore does not block the next pass — which is
exactly the regression the crash test caught when the lock was first added.

If the lock cannot be taken, the pass is skipped with a console note and retried on your next
incremental save. Nothing is deleted.

### Bursts of saves

One job runs at a time per archive. A save arriving while a job is running is **queued**,
not dropped: when the job finishes, a follow-up pass re-scans and picks up everything that
accumulated. A test fires ten incremental saves back to back and asserts all ten previous
versions end up archived. If starting a job ever fails, the busy flag is released, so a
single error cannot silently disable archiving for the rest of the session.

## Non-blocking

The scan runs on the main thread (it only lists a directory), then all zip I/O happens on
a daemon worker thread. Results come back through a queue drained by a `bpy.app.timers`
callback, so console output and UI redraws stay on the main thread. Saving never waits on
compression. One job per archive at a time; a second save while a job is running is skipped.

## Compression choice

Measured on a **real** 65.1 MB `.blend` (a 34 MB project file with Blender's compression
unwrapped, as the add-on now archives it):

| Method | Size | Ratio | Time |
| --- | --- | --- | --- |
| Deflate-9 | 28.2 MB | 43.3% | 13s |
| **LZMA (default)** | **15.1 MB** | **23.2%** | **30s** |

LZMA is worth its cost here: nearly half the size for a bit over twice the time, and that
time is spent on a background thread. An earlier version of this file quoted a 1.6
percentage-point gap from a *synthetic* benchmark — real `.blend` data behaves nothing like
it, which is why these numbers come from actual project files.

### Unwrapping Blender's compression — the single biggest lever

`Preferences > Save & Load > Compress` **defaults to ON** in Blender 5.1, so every `.blend`
is a zstd stream. Handing that stream to the archiver throws away most of the available
compression: zstd's window is small, and LZMA cannot see through it. Measured on a real
34 MB project file:

| What the archiver is given | Archived with LZMA |
| --- | --- |
| The `.blend` exactly as Blender wrote it (zstd) | 29.8 MB |
| **The same data, decompressed first** | **15.1 MB** |

**Unwrap Blender's Compression** (on by default) therefore decompresses each version as it
streams into the archive. Blender's own `blend_render_info` module reads `.blend` files the
same way and ships the `zstandard` package to do it, so nothing extra is needed. Entries
come out as uncompressed `.blend` files, which Blender opens normally — verified by
extracting one in a test and reopening it.

Your working files are not touched, and nothing is decompressed to disk: the file streams
straight from the decompressor into the zip entry.

If a Blender build has no `zstandard`, the option reports itself unavailable and files are
archived verbatim. For that case there is a fallback, **Also Keep Blender's Compress Option
Off**, which reaches the same archive size by making Blender write uncompressed files in the
first place — at the cost of working files about twice as large. It is off by default
because unwrapping achieves the same result without that cost. When you do turn it on,
writing a file uncompressed is not enough on its own: Blender keeps the compression flag it
read when the file was *loaded*, so a later Ctrl+S compresses again. **Re-save This File
Uncompressed** writes the file raw and re-opens it so the flag is refreshed.

### Why the choice is measured, not guessed

File size matters as much as the magic bytes. From a real archive, all LZMA, all zstd input:

| Entry | Original | Packed | Result |
| --- | --- | --- | --- |
| a 100 KB `.blend` | 100,835 | 101,302 | LZMA made it **bigger** |
| a 35.7 MB `.blend` | 35,713,966 | 31,279,778 | LZMA still won **12.4%** |

A magic-byte check alone would have stored both and thrown away 4.4 MB on the large one.
So every file whose magic says "already compressed" gets a second opinion: a 1 MB slice is
trial-compressed with the chosen codec, and the file is stored only if that sample gains
less than 3%. Files that are not already compressed skip the probe and go straight to
compression, since raw `.blend` data always benefits.

LZMA is worth selecting when your `.blend` files are large; Deflate is the fast default.

## Progress, cancelling and pruning

While a pass runs, the sidebar shows which file it is on, a percentage and a **Cancel**
button. Cancelling stops at the next chunk boundary, discards the scratch file and leaves
every original in place — the pass simply repeats on your next incremental save. This
matters because a large version takes minutes to compress.

The archive otherwise grows forever: nothing is ever removed from it. **Retention** (off by
default, because it deletes things) thins out old versions:

- everything saved within **Keep Everything For** days is untouched
- beyond that, **Then Keep Per Day** versions of each day survive
- the newest version is never dropped, whatever the rules say

Pruning never runs on its own. **Preview** lists exactly what would go and how much it would
reclaim; **Prune Now** rewrites the archive through the same `.part` + atomic swap used
everywhere else, verifies it, and only then replaces the original. Rewriting means
re-compressing, so it takes a while — it is a housekeeping action, not something that
happens on every save.

## Restoring a version

The 3D viewport sidebar (`N`) gains an **Incremental Compressor** tab listing every version
in the archive, newest first, with the date it was saved and both its real and packed size.

Only the zip's central directory is read to build that list, so it stays instant even for a
multi-gigabyte archive — nothing is decompressed just to show you what is in there.

Pick a version, press **Restore Selected Version**, and *only that entry* is extracted, next
to the current file, on a background thread. **Delete From Archive** removes a single version
for good (with a confirmation), rewriting the archive through the same safe swap. Nothing else is unpacked. An existing file is
never overwritten: a name already in use becomes `Shot1_restored.blend`, then
`Shot1_restored_2.blend`. When it finishes, an **Open Restored File** button appears.

The list refreshes itself after each archiving run and whenever you open a different file;
the refresh icon next to the filename forces a re-read.

## Preferences

`Edit > Preferences > Add-ons > System: Incremental Compressor`

- **Archive Automatically** / **Trigger** (Incremental Saves Only · Every Save) /
  **Delay After Save** (default 2s, lets Blender finish writing)
- **Archive .blend1/.blend2 Backups** + **Keep Newest Backups**
- **Archive Numbered Increments** + **Keep Newest Increments**
- **Method** (LZMA / Deflate / BZip2 / Store) and **Level**
- **Delete Originals After Archiving**, **Verify Before Deleting**, **Full CRC Check**
- **Store Archive in Subfolder** + subfolder name
- **Unwrap Blender's Compression** (on by default) and the **Also Keep Blender's Compress
  Option Off** fallback (off by default; restored when the add-on is disabled)
- **Verbose Console Output**

Three buttons operate on the current file: **Scan (Dry Run)** lists what would be archived
without touching anything, **Archive Previous Versions Now** runs the pass immediately, and
the folder icon opens the archive location.

## Console output

```
[Incremental Compressor] Incremental save detected: Project.blend -> Project1.blend
[Incremental Compressor] Archiving 2 version(s) into 1 archive(s)
[Incremental Compressor]   Project.blend.zip
[Incremental Compressor]     + Project.blend (112.0 KB)
[Incremental Compressor]     + Project.blend1 (112.0 KB)
[Incremental Compressor] Archived 2 file(s) -> /proj/Project.blend.zip
[Incremental Compressor]   Project.blend                              112.0 KB ->    82.3 KB
[Incremental Compressor]   Project.blend1                             112.0 KB ->    82.3 KB
[Incremental Compressor] Removed 2 uncompressed original(s).
[Incremental Compressor] Total 224.1 KB -> 164.5 KB (73.4% of original, 59.6 KB saved) in 1.16s
```

Open it with `Window > Toggle System Console` (Windows) or by launching Blender from a terminal.

## Tests

```
tests/run_all.sh [path-to-blender]
```

Run it once per Blender you support; it prints a PASS/FAIL line per suite and skips the
suites that need a system the build does not have.

- `test_logic.py` — trigger detection, retention, naming and the archive writer, against a
  stubbed `bpy` so it runs without Blender
- `test_crash_safety.py` — `SIGKILL`s a job mid-write and asserts the archive is byte-identical
- `test_blender.py` — end to end in real Blender: trigger rules, a burst of saves, unwrapped
  entries, sidebar listing and single-version restore, clean disable
- `test_lock_prune.py` — the cross-process lock, stale-lock recovery, retention rules and pruning
- `test_io_failures.py` — the drive vanishing mid-job, a read-only destination, a full disk, a
  source disappearing mid-batch, and a damaged archive
- `test_legacy_blender.py` — the pre-4.2 install path: `bl_info`, `scripts/addons`, no
  `Save Incremental`
- `test_two_saves.py` — the two timelines for two consecutive incremental saves
- `quit_suite.sh` — File > Quit, process exit, `SIGTERM` and `SIGKILL` during a job, then the
  next session's cleanup

## Extensions platform compliance

Checked against the [Terms of Service](https://extensions.blender.org/terms-of-service/):

| Rule | Status |
| --- | --- |
| (1) GPL v3 or later | `SPDX:GPL-3.0-or-later` in the manifest, SPDX header in source, `LICENSE` bundled |
| (2.1–2.3) No "Blender" in the name, no Blender branding | Name is "Incremental Compressor"; no logos or endorsement claims |
| (3.1) No surprises | Deletion of originals is stated up front, shown in the UI, listed in `[permissions] files`, and there is a dry-run button. The one Blender preference it changes (Save & Load > Compress) has its own visible toggle, is explained in the panel, and is restored on disable |
| (3.5) No obfuscated code | Single readable `__init__.py`, no byte code |
| (3.7) No performance/stability impact | All zip I/O on a daemon thread; the save path only lists a directory |
| (4) Internet | Never connects — no `network` permission requested, so `bpy.app.online_access` does not apply |
| (5.1–5.2) Self-contained | Standard library only (`zipfile`, `threading`), no wheels, no external tools |
| (6) No advertising | No links, donation prompts, or commercial upsell in the UI |

The `files` permission is declared because the add-on deletes previous versions, which is
exactly the kind of thing rule 3.1 exists for.

## Türkçe özet

Eklenti **yalnızca artımlı kayıtta** (`File > Save Incremental`, ya da Save As/Save Copy ile
numarayı elle artırdığınızda) devreye girer; düz Ctrl+S hiçbir şey yapmaz. Tetiklendiğinde
aynı klasördeki eski sürümleri — `Proje.blend`, `Proje1.blend` ve bunların `.blend1`
yedekleri — tek bir ZIP arşivine toplar ve sıkıştırılmamış orijinalleri siler.

Açık olan dosya, açık dosyadan **daha yeni** sürümler ve ilgisiz `.blend` dosyaları asla
silinmez. Silme işlemi yalnızca arşiv yeniden açılıp her girdi doğrulandıktan sonra yapılır;
doğrulama başarısız olursa orijinaller yerinde kalır. Sıkıştırma arka plan iş parçacığında
çalıştığı için arayüz kilitlenmez.

**En büyük kazanç, Blender'ın sıkıştırmasını açmakta:** `Save & Load > Compress` açıkken
(5.1 varsayılanı) her `.blend` bir zstd akışıdır. Bu akışı olduğu gibi arşivlemek mevcut
sıkıştırmanın çoğunu çöpe atar, çünkü LZMA zstd'nin içini göremez. Gerçek bir 34 MB'lık
proje dosyasında ölçüldü:

| Arşivciye verilen | LZMA ile arşivde |
|---|---|
| `.blend` Blender'ın yazdığı hali (zstd) | 29,8 MB |
| **Aynı veri, önce açılmış hali** | **15,1 MB** |

Bu yüzden **Unwrap Blender's Compression** varsayılan olarak açık: her sürüm arşive akarken
zstd'den çözülür. Blender'ın kendi `blend_render_info` modülü de `.blend` dosyalarını aynı
şekilde okur ve bunun için `zstandard` paketini getirir, yani ek bir şey gerekmez. Arşivden
çıkan dosyalar sıkıştırmasız `.blend`'dir ve Blender bunları normal açar — test edilerek
doğrulandı.

Çalışma dosyalarınıza dokunulmaz ve diske hiçbir şey açılmaz; dosya doğrudan
dekompresörden zip girdisine akar.

`zstandard` bulunmayan bir Blender sürümünde seçenek kendini kullanılamaz olarak bildirir.
O durum için **Also Keep Blender's Compress Option Off** yedeği vardır: aynı arşiv boyutuna
Blender'a baştan sıkıştırmasız yazdırarak ulaşır, ama çalışma dosyaları iki katı büyür.
Varsayılan olarak kapalıdır.

**Güvenlik:** Arşive asla doğrudan yazılmaz. ZIP'e yerinde ekleme yapmak, yeni veri
yazılmadan önce arşivin dizinini bozar; işlem yarıda kesilirse (Blender kapanır, harici
disk çıkarılır) arşiv normal araçlarla açılamaz hale gelir. Bunun yerine her tur bir
`.part` dosyası üzerinde çalışır, doğrulanır ve tek bir atomik adımda yerine geçer.

**Peş peşe kayıt:** Bir arşiv için aynı anda tek iş çalışır. İş sürerken gelen kayıtlar
düşürülmez, kuyruğa alınır; iş bitince takip turu birikenleri toplar.

**Sürüm geri yükleme:** 3D görünümün yan panelinde (`N` tuşu) **Incremental Compressor**
sekmesi arşivdeki tüm sürümleri tarih ve boyutlarıyla listeler. Liste için yalnızca zip'in
dizini okunur, hiçbir şey açılmaz. Seçtiğiniz sürüme **Restore Selected Version** dediğinizde
**sadece o girdi** arka planda çıkarılır; mevcut bir dosyanın üzerine asla yazılmaz
(`Shot1_restored.blend` gibi yeni bir ad alır).

## Extracting a version back

The archive is a plain ZIP — open it with any file manager, or from Blender's Python console:

```python
import zipfile
with zipfile.ZipFile("/proj/Project1.blend.zip") as zf:
    print(zf.namelist())          # ['Project1.blend', 'Project1.blend1']
    zf.extract("Project1.blend", "/proj/restored")
```
