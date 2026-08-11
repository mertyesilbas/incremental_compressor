# Publishing to extensions.blender.org

Everything the listing needs, ready to paste. Written from the platform's own pages
(field layout taken from live listings such as LoopTools, Texel Density Checker and
Ucupaint) and the [Terms of Service](https://extensions.blender.org/terms-of-service/).

---

## 1. What comes from the manifest vs. the website

A listing page is assembled from two places. Getting this straight avoids re-uploading:

| Shown on the page | Comes from |
| --- | --- |
| Name, tagline | `blender_manifest.toml` |
| Permissions block | `[permissions]` in the manifest |
| Version, size, compatibility, license | manifest |
| Website, Report Issues links | manifest (`website`, `support`) |
| Tag chips | manifest `tags` |
| **Long description** | typed into the web form — *not* the manifest |
| **What's New** (per version) | typed into the web form at upload |
| Thumbnail and preview images | uploaded on the website |

So the description below is **not** something to put in the toml.

---

## 2. Manifest — two fields still missing

Current values are fine except that the listing will show no **Website** and no
**Report Issues** link. ToS 3.3 expects an extension to be "documented and actively
maintained", and reviewers look for somewhere to file bugs. Create a public repo
(GitHub or projects.blender.org) and add:

```toml
website = "https://github.com/<user>/incremental-compressor"
support = "https://github.com/<user>/incremental-compressor/issues"
```

**Also decide about the email.** `maintainer` is public on the listing. Right now it is:

```toml
maintainer = "Mert Yeşilbaş <mert.yesilbas.888@gmail.com>"
```

A plain `maintainer = "Mert Yeşilbaş"` is accepted and keeps the address off a public
page. Your call — the address is only needed if you want people mailing you directly.

Everything else is already correct: `license = ["SPDX:GPL-3.0-or-later"]` (ToS 1 requires
GPL v3 or later), `tags = ["Pipeline", "System"]` (both are on the official add-on tag
list), `blender_version_min = "4.2.0"`, and the `files` permission with its reason.

---

## 3. Tagline

Max 64 characters, no punctuation at the end. Current one is 60 and reads well:

```
Archive and compress old save versions to reclaim disk space
```

---

## 4. Long description

Paste as-is into the description field. It leads with what the add-on does, then states
the deletion behaviour plainly — that is what ToS 3.1 ("No surprises") is about, and it is
the single thing most likely to get a listing sent back.

---

Incremental Compressor keeps version-heavy Blender projects from filling your drive. When
you use **File → Save Incremental**, the version you just left behind is compressed into
its own ZIP archive next to your file, and the original `.blend` is removed.

Nothing happens on a plain Ctrl+S. Only a save that creates a higher-numbered sibling
counts, so the add-on stays out of your way while you work.

**This add-on deletes files.** Once a previous version is safely inside its archive and
verified, the loose `.blend` is deleted. That is the whole point — but you should know it
before installing. Deletion can be switched off in the preferences, there is a Dry Run
button that shows exactly what a pass would touch, and the file you have open is never
archived.

## What it archives

After a qualifying save:

```
Project.blend        →  Project.blend.zip
Project1.blend       →  Project1.blend.zip
Project1.blend1      →  goes into Project1.blend.zip, with its version
Project2.blend       ←  the file you have open, untouched
```

One archive per version, named after it, so you can see what is in a zip without opening
it. Blender's own rolling backups (`.blend1`, `.blend2`) travel with the version they
belong to.

Never touched: the file you have open, any version *newer* than it, unrelated `.blend`
files in the same folder, and anything that is not a `.blend`.

## Browsing and restoring

The 3D viewport sidebar (`N` key) gains an **Incremental Compressor** tab listing every
archived version with its date and size. Listing reads only the zip directory, so it is
instant even on a large project.

Pick a version and **Restore Selected Version** extracts *only that one*, next to your
current file, on a background thread. An existing file is never overwritten — a name
already in use becomes `Project1_restored.blend`.

## How much space it saves

Blender writes `.blend` files as a compressed stream, and re-compressing that gains almost
nothing. Incremental Compressor decompresses each version as it streams into the archive,
so the compressor sees the real data. Measured on a 34 MB project file:

| What the archiver is given | Result |
| --- | --- |
| The `.blend` exactly as Blender wrote it | 29.8 MB |
| The same data, unwrapped first | **15.1 MB** |

Your working files are not touched and nothing is decompressed to disk — it streams
straight from the decompressor into the archive.

## Built to be interrupted

Archiving a large version takes minutes, so the add-on assumes it will be interrupted.

- The live archive is never written to directly. Each run works on a scratch file and
  replaces the archive in one atomic step, only after verifying it.
- Quit Blender, pull the drive or lose power at any point: the archive on disk is still
  the last known-good one and no original has been deleted. The pass simply repeats on
  your next incremental save.
- Nothing is deleted until the new archive has been re-opened and every entry checked
  against its checksum.
- A damaged archive is never appended to; it is left alone for recovery and a fresh part
  is started.
- Two Blender instances cannot rewrite one archive at the same time.
- A burst of quick saves is queued, not dropped.

## Also included

- **Progress and Cancel** while a pass runs
- **Check Archive** — reads every stored version back and reports any that no longer
  decompress
- **Retention** (off by default) — thin out old versions, with a Preview that lists
  exactly what would go before anything is removed
- **Delete From Archive** — remove a single version for good
- Compression method and level, how many recent versions to keep loose, and an optional
  subfolder for archives

## Location

- 3D Viewport → Sidebar (`N`) → **Incremental Compressor**
- Preferences → Add-ons → **System: Incremental Compressor**

## Compatibility

Blender 4.2 LTS and newer on the Extensions platform. Tested against 4.2 LTS and 5.1.
The same package also installs on Blender 3.6 and 2.93 as a legacy add-on, where there is
no *Save Incremental* menu entry — there, bumping the number by hand in Save As triggers it.

---

## 5. What's New (for the 1.0.0 upload)

The changelog box is per-version. For a first release, keep it short:

```
1.0.0 — first release

Archives previous versions into one ZIP per version after an incremental save, and
removes the loose originals once each archive is verified. Sidebar tab for browsing and
restoring a single version. Optional retention rules, archive integrity check, progress
and cancel.
```

---

## 6. Thumbnail and preview images

Uploaded on the website, not in the package. ToS 2.2 forbids the Blender logo or icon in
any of them.

Worth capturing:

1. **The sidebar tab** with several versions listed — this is the clearest single image of
   what the add-on gives you, and makes a good thumbnail.
2. **A folder before and after** — a pile of `.blend`/`.blend1` files next to the tidy
   result. Shows the value in one glance.
3. **The preferences panel**, so the deletion and retention settings are visible before
   anyone installs.
4. Optionally **the console output** of a run, showing sizes and what was removed.

Use a real project folder, and avoid anything in frame you would not want public.

---

## 7. Pre-submission checklist

Checked against the ToS:

- [x] **(1)** GPL-3.0-or-later, `LICENSE` bundled
- [x] **(2.1–2.3)** No "Blender" in the name, no Blender branding, no implied endorsement
- [x] **(3.1)** Deletion stated in the first paragraphs, declared in `[permissions] files`,
      visible in the UI, and there is a dry run
- [x] **(3.5)** Plain readable Python, no byte code
- [x] **(3.6)** No redundant files in the package
- [x] **(3.7)** All heavy work on a background thread; the save path only lists a directory
- [x] **(4)** No internet access at all, so no `network` permission and
      `bpy.app.online_access` does not apply
- [x] **(5.1–5.2)** Standard library only; `zstandard` is one Blender itself ships and is
      optional — the add-on degrades gracefully without it
- [x] **(6)** No ads, donation prompts or external links in the UI
- [ ] **Website and Report Issues URLs** — needs a public repo
- [ ] **Preview images** — need capturing
- [ ] Decide whether the public `maintainer` field keeps the email address

Before uploading, run `blender --command extension validate incremental_compressor` and
build the zip with `blender --command extension build`, so the uploaded file is exactly
what the platform expects.
