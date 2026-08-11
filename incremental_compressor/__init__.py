# SPDX-FileCopyrightText: 2026 Mert Yeşilbaş
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Incremental Compressor
======================

Blender add-on that automatically archives and compresses previous save
versions (``.blend1`` / ``.blend2`` ... backups and numbered incremental
saves such as ``project_v003.blend``) into a single high-compression ZIP
archive, then removes the now-redundant originals.

All heavy lifting runs on a background thread, so the Blender UI never
blocks. Results are reported back to the main thread through a queue that
is drained by ``bpy.app.timers``.
"""

bl_info = {
    "name": "Incremental Compressor",
    "author": "Mert Yeşilbaş",
    "version": (1, 0, 0),
    "blender": (2, 93, 0),
    "location": "Edit > Preferences > Add-ons > System > Incremental Compressor",
    "description": (
        "Eski kayıt sürümlerini otomatik sıkıştırarak disk alanı tasarrufu sağlar. "
        "(Automatically compresses previous save versions to save disk space.)"
    ),
    "warning": "",
    "doc_url": "",
    "tracker_url": "",
    "support": "COMMUNITY",
    "category": "System",
}

import os
import re
import queue
import shutil
import threading
import time
import zipfile

import bpy
from bpy.app.handlers import persistent
from bpy.props import (
    BoolProperty, CollectionProperty, EnumProperty, IntProperty, StringProperty,
)
from bpy.types import AddonPreferences, Operator, Panel, PropertyGroup, UIList


# --------------------------------------------------------------------------- #
# Constants / module state
# --------------------------------------------------------------------------- #

# Works for a single-file add-on, a package add-on and a 4.2+ extension.
ADDON_ID = __package__ or __name__

LOG_PREFIX = "[Incremental Compressor]"

# "scene.blend3"  ->  stem="scene.blend", idx=3
BACKUP_RE = re.compile(r"^(?P<stem>.+\.blend)(?P<idx>\d+)$", re.IGNORECASE)

# "project_v005" -> base="project_v", num="005"
TRAILING_NUM_RE = re.compile(r"^(?P<base>.*?)(?P<num>\d+)$")

# One worker per project at a time; keys come from _project_key().
_ACTIVE_PROJECTS = set()
_ACTIVE_LOCK = threading.Lock()

# Background workers push report dicts here; the timer drains them.
_RESULTS = queue.Queue()

_THREADS = []
_SHUTDOWN = threading.Event()

# Set by the Cancel button; workers check it between and inside entries.
_CANCEL = threading.Event()

# Live progress of the running job, read by the sidebar each redraw.
_PROGRESS = {"stage": "", "done": 0, "total": 0, "fraction": 0.0}
_PROGRESS_LOCK = threading.Lock()


def _progress_set(**values):
    with _PROGRESS_LOCK:
        _PROGRESS.update(values)


def _progress_get():
    with _PROGRESS_LOCK:
        return dict(_PROGRESS)


def _progress_reset():
    _progress_set(stage="", done=0, total=0, fraction=0.0, bytes_total=0, bytes_done=0)


def _progress_advance(byte_count):
    """Count bytes read from the sources, which is what the bar tracks."""
    with _PROGRESS_LOCK:
        _PROGRESS["bytes_done"] = _PROGRESS.get("bytes_done", 0) + byte_count
        total = _PROGRESS.get("bytes_total") or 0
        if total:
            _PROGRESS["fraction"] = min(1.0, _PROGRESS["bytes_done"] / float(total))

# Last finished job, shown in the add-on preferences.
_LAST_REPORT = {"text": "", "detail": []}

# Filled by save_pre so save_post can tell an incremental save from a plain one.
_PENDING_SAVE = {"previous": "", "target": ""}

# Archives that got a save request while busy: archive key -> latest .blend path.
_PENDING_RESCAN = {}

# Blender's Compress preference as we found it, so disabling can be undone.
_ORIGINAL_COMPRESSION = {"value": None}

# Sidebar state: what the version list was built from, and the last restore.
_VERSION_CACHE = {"signature": ""}
_RESTORE_STATE = {"busy": False, "last": "", "path": ""}

_TIMER_INTERVAL = 0.5


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _fmt_size(num_bytes):
    """Human readable byte count."""
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0 or unit == "TB":
            return "%.1f %s" % (value, unit) if unit != "B" else "%d B" % int(value)
        value /= 1024.0
    return "%.1f TB" % value


def _prefs():
    """Return the add-on preferences, or None if unavailable."""
    try:
        return bpy.context.preferences.addons[ADDON_ID].preferences
    except (KeyError, AttributeError):
        return None


def _log(message, force=False):
    prefs = _prefs()
    if force or prefs is None or prefs.verbose:
        print("%s %s" % (LOG_PREFIX, message))


def _safe_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


# Container magics for data that is already compressed. Blender 3.0+ writes
# zstd-compressed .blend files (and 5.x does so even when the "Compress" file
# preference is off), so re-compressing them only burns CPU for ~0% gain.
_COMPRESSED_MAGIC = (
    b"\x28\xb5\x2f\xfd",  # zstd
    b"\x1f\x8b",          # gzip (Blender 2.9x "Compress")
    b"\xfd7zXZ",          # xz
    b"BZh",               # bzip2
    b"PK\x03\x04",        # zip
)


def _is_already_compressed(path):
    """Cheap magic-byte probe. Errs toward False so we still try to compress."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(8)
    except OSError:
        return False
    return any(head.startswith(magic) for magic in _COMPRESSED_MAGIC)


# Below this size, re-compressing an already-compressed .blend is measurably
# pointless. Feeding LZMA the leading N bytes of a real 34 MB zstd .blend gave
# -0.01% at 0.1 MB, +0.00% at 2 MB and +0.13% at 8 MB -- but +2.1% at 16 MB and
# +12.5% for the whole file. The redundancy LZMA exploits spans megabytes, so it
# only appears in large files, and no sample of a file can predict it: a 1 MB
# probe of that same file reported 4.0% against a true 12.5%. Hence a plain size
# threshold rather than trial compression.
_SKIP_COMPRESSION_BELOW = 8 * 1024 * 1024


def _open_decompressed(path):
    """
    Stream of ``path``'s uncompressed bytes, or None to archive it verbatim.

    Blender stores .blend files as a zstd (3.0+) or gzip (2.9x) stream. Handing
    the archiver that stream wastes the biggest win available: on a real 34 MB
    project file, LZMA of the zstd form is 29.8 MB while LZMA of the same data
    decompressed is 15.1 MB. Blender's own blend_render_info module reads files
    exactly this way, and ships the zstandard package to do it.
    """
    try:
        with open(path, "rb") as probe:
            head = probe.read(4)
    except OSError:
        return None

    if head[:2] == b"\x1f\x8b":
        import gzip
        return gzip.open(path, "rb")

    if head == b"\x28\xb5\x2f\xfd":
        try:
            import zstandard
        except ImportError:
            return None            # older Blender: archive the file as it is
        return zstandard.open(path, "rb")

    return None                    # already uncompressed


def _transcoding_available():
    """True when this Blender can unwrap zstd-compressed .blend files."""
    try:
        import zstandard  # noqa: F401
        return True
    except ImportError:
        return False


def _entry_compression(path, base_type, base_level, smart):
    """
    Per-file compression choice.

    Small files that Blender already compressed are stored as-is; everything
    else is handed to the chosen codec. Guessing wrong the other way is cheap
    (8 such entries in a real 1 GB archive cost 3,680 bytes in total), while
    wrongly storing a large file gives up ~12% of it.
    """
    if not smart or base_type == zipfile.ZIP_STORED:
        return base_type, base_level
    if not _is_already_compressed(path):
        return base_type, base_level
    if _safe_size(path) < _SKIP_COMPRESSION_BELOW:
        return zipfile.ZIP_STORED, None
    return base_type, base_level


class _ArchiveLock:
    """
    Cross-process guard so two Blender instances cannot rewrite one archive.

    The in-process ``_ACTIVE_PROJECTS`` set only covers a single Blender. Two
    instances archiving the same project would each copy the archive, append
    their own batch and swap it in; the loser's entries would vanish even though
    its sources had already been deleted. An exclusive lock file prevents that.
    """

    # A live holder touches the file while it works, so a lock nobody has
    # touched for this long belongs to a process that is gone.
    STALE_AFTER = 60.0
    HEARTBEAT_EVERY = 5.0

    def __init__(self, archive_path):
        self.path = archive_path + ".lock"
        self.handle = None
        self._last_beat = 0.0

    def _owner_pid(self):
        try:
            with open(self.path, "rb") as handle:
                return int(handle.read().split()[0])
        except (OSError, ValueError, IndexError):
            return None

    @staticmethod
    def _owner_alive(pid):
        """True / False / None when the platform will not say."""
        if pid is None:
            return None
        if pid == os.getpid():
            return True
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except (OSError, AttributeError):
            return None

    def _is_stale(self):
        # Killing Blender mid-job leaves a lock behind. Recover from it at once
        # when the owning process is provably gone, rather than blocking the
        # next pass until a timeout expires.
        if self._owner_alive(self._owner_pid()) is False:
            return True
        try:
            return (time.time() - os.path.getmtime(self.path)) > self.STALE_AFTER
        except OSError:
            return False

    def heartbeat(self):
        """Tell other processes this lock is still held by someone working."""
        now = time.time()
        if self.handle is None or (now - self._last_beat) < self.HEARTBEAT_EVERY:
            return
        self._last_beat = now
        try:
            os.utime(self.path, None)
        except OSError:
            pass

    def acquire(self, timeout=10.0):
        deadline = time.time() + max(0.0, timeout)
        while True:
            try:
                self.handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.handle, ("%d %f\n" % (os.getpid(), time.time())).encode())
                return True
            except FileExistsError:
                if self._is_stale():
                    _log("Ignoring a lock file left behind hours ago.", force=True)
                    try:
                        os.remove(self.path)
                    except OSError:
                        pass
                    continue
                if time.time() >= deadline or _SHUTDOWN.is_set():
                    return False
                time.sleep(0.25)
            except OSError:
                return True     # read-only location: fall back to no locking

    def release(self):
        if self.handle is None:
            return
        try:
            os.close(self.handle)
        except OSError:
            pass
        try:
            os.remove(self.path)
        except OSError:
            pass
        self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def _replace_with_retry(source, target, attempts=5):
    """os.replace, tolerating a reader briefly holding the target on Windows."""
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.4)


def _archive_is_usable(archive_path):
    """
    Can this archive be appended to safely?

    Reads only the central directory, so it costs nothing even on a multi-
    gigabyte archive. It catches the damage that actually happens — a truncated
    or half-written archive — which matters because ``zipfile`` in append mode
    will happily bolt a fresh archive onto a broken file and leave the older
    entries unreachable. A full integrity check is far too slow to run on every
    save; that is what the Check Archive button is for.
    """
    if not os.path.isfile(archive_path):
        return True
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.namelist()
        return True
    except (OSError, zipfile.BadZipFile):
        return False


def _verify_archive_worker(archives):
    """Full CRC pass over the archives, reporting entries that no longer read."""
    report = {"kind": "verify", "checked": 0, "bad": [], "error": None,
              "started": time.time(), "duration": 0.0}
    try:
        for archive in archives:
            try:
                with zipfile.ZipFile(archive, "r") as zf:
                    infos = zf.infolist()
                    for number, info in enumerate(infos, 1):
                        if _SHUTDOWN.is_set() or _CANCEL.is_set():
                            raise RuntimeError("cancelled")
                        _progress_set(stage="Checking %s" % info.filename.split("_", 1)[-1][:32],
                                      done=number, total=len(infos),
                                      fraction=number / float(len(infos) or 1))
                        try:
                            with zf.open(info, "r") as handle:
                                while handle.read(4 * 1024 * 1024):
                                    pass
                        except Exception as exc:  # noqa: BLE001
                            report["bad"].append((info.filename, str(exc)))
                        report["checked"] += 1
            except (OSError, zipfile.BadZipFile) as exc:
                report["bad"].append((os.path.basename(archive), "unreadable: %s" % exc))
    except Exception as exc:  # noqa: BLE001
        report["error"] = "%s: %s" % (type(exc).__name__, exc)
    report["duration"] = time.time() - report["started"]
    _progress_reset()
    _RESULTS.put(report)


def _rotated_archive_path(archive_path):
    """Next free ``name_002.zip`` style sibling once an archive grows too large."""
    stem, ext = os.path.splitext(archive_path)
    index = 2
    while True:
        candidate = "%s_%03d%s" % (stem, index, ext)
        if not os.path.exists(candidate):
            return candidate
        index += 1


ARCHIVE_RE = re.compile(r"^(?P<stem>.+\.blend)(?:_(?P<part>\d+))?\.zip$", re.IGNORECASE)


def _archive_parts(blend_path, prefs):
    """
    Every per-version archive belonging to this project, sorted by name.

    A project is the set of versions sharing a numeric base, so opening
    ``Project5.blend`` finds ``Project.blend.zip`` through ``Project4.blend.zip``
    but ignores an unrelated ``Character.blend.zip`` sitting in the same folder.
    """
    directory = _archive_dir(blend_path, prefs)
    base, _num = _split_increment(os.path.splitext(os.path.basename(blend_path))[0])
    base_key = os.path.normcase(base)

    found = []
    try:
        entries = sorted(os.listdir(directory))
    except OSError:
        return found

    for name in entries:
        match = ARCHIVE_RE.match(name)
        if not match:
            continue
        version_stem = os.path.splitext(match.group("stem"))[0]
        other_base, _other_num = _split_increment(version_stem)
        if os.path.normcase(other_base) != base_key:
            continue
        full = os.path.join(directory, name)
        if os.path.isfile(full):
            found.append(full)
    return found


def _archive_signature(blend_path, prefs):
    """Cheap fingerprint so the version list can tell when it went stale."""
    parts = []
    for path in _archive_parts(blend_path, prefs):
        try:
            stat = os.stat(path)
            parts.append("%s:%d:%d" % (path, stat.st_size, int(stat.st_mtime)))
        except OSError:
            continue
    return "|".join(parts)


def _read_versions(blend_path, prefs):
    """
    List archived versions without decompressing anything.

    Only the zip central directory is read, so this stays instant even for a
    multi-gigabyte archive.
    """
    versions = []
    for archive in _archive_parts(blend_path, prefs):
        try:
            with zipfile.ZipFile(archive, "r") as zf:
                infos = zf.infolist()
        except (OSError, zipfile.BadZipFile) as exc:
            _log("Could not read %s: %s" % (os.path.basename(archive), exc))
            continue

        for info in infos:
            versions.append({
                "arcname": info.filename,
                "archive": archive,
                "label": info.filename,
                "when": "%04d-%02d-%02d %02d:%02d" % info.date_time[:5],
                "raw_size": info.file_size,
                "packed_size": info.compress_size,
            })

    # Newest first: the timestamp prefix sorts lexicographically by time.
    versions.sort(key=lambda v: (v["when"], v["label"]), reverse=True)
    return versions


def _restore_target(directory, filename):
    """A free path in ``directory``; never overwrites an existing file."""
    candidate = os.path.join(directory, filename)
    if not os.path.exists(candidate):
        return candidate
    stem, ext = os.path.splitext(filename)
    index = 1
    while True:
        candidate = os.path.join(directory, "%s_restored%s%s" % (
            stem, "" if index == 1 else "_%d" % index, ext))
        if not os.path.exists(candidate):
            return candidate
        index += 1


def _restore_worker(archive, arcname, target):
    """Extract exactly one entry. Runs off the main thread."""
    report = {"kind": "restore", "target": target, "label": os.path.basename(target),
              "error": None, "size": 0, "started": time.time(), "duration": 0.0}
    part = target + ".part"
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            info = zf.getinfo(arcname)
            _require_free_space(os.path.dirname(target) or ".", info.file_size)
            # Reading through ZipFile.open validates the CRC as it goes.
            with zf.open(arcname, "r") as src, open(part, "wb") as dst:
                shutil.copyfileobj(src, dst, 4 * 1024 * 1024)
        written = os.path.getsize(part)
        if written != info.file_size:
            raise zipfile.BadZipFile("short read: %d of %d bytes" % (written, info.file_size))
        os.replace(part, target)
        report["size"] = written
    except Exception as exc:  # noqa: BLE001
        report["error"] = "%s: %s" % (type(exc).__name__, exc)
        try:
            if os.path.isfile(part):
                os.remove(part)
        except OSError:
            pass
    report["duration"] = time.time() - report["started"]
    _RESULTS.put(report)


def _versions_to_prune(versions, prefs):
    """
    Apply the retention rules and return the versions that should go.

    Everything saved within ``prune_keep_days`` is kept untouched. Beyond that,
    only the newest ``prune_keep_per_day`` versions of each day survive. The
    single newest version overall is always kept, whatever the rules say.
    """
    if not getattr(prefs, "prune_enabled", False) or not versions:
        return []

    keep_days = max(0, int(prefs.prune_keep_days))
    per_day = max(1, int(prefs.prune_keep_per_day))
    cutoff = time.time() - keep_days * 86400

    ordered = sorted(versions, key=lambda v: v["when"], reverse=True)
    doomed = []
    seen_per_day = {}
    for index, version in enumerate(ordered):
        if index == 0:
            continue                       # never drop the most recent version
        day = version["when"][:10]
        try:
            stamp = time.mktime(time.strptime(version["when"], "%Y-%m-%d %H:%M"))
        except ValueError:
            continue                       # unparseable date: leave it alone
        if stamp >= cutoff:
            continue                       # inside the keep-everything window
        seen_per_day[day] = seen_per_day.get(day, 0) + 1
        if seen_per_day[day] > per_day:
            doomed.append(version)
    return doomed


def _prune_worker(drop_by_archive, compression):
    """Rewrite each archive without the dropped entries. Crash-safe as ever."""
    report = {"kind": "prune", "removed": 0, "freed": 0, "error": None,
              "started": time.time(), "duration": 0.0}
    compress_type, compress_level = compression
    try:
        for archive, doomed in drop_by_archive.items():
            if not doomed or _SHUTDOWN.is_set() or _CANCEL.is_set():
                continue
            part = archive + ".part"
            before = _safe_size(archive)
            lock = _ArchiveLock(archive)
            if not lock.acquire():
                report["error"] = "another Blender instance is using this archive"
                continue
            with lock:
                _require_free_space(os.path.dirname(archive) or ".", before)
                if os.path.isfile(part):
                    os.remove(part)
                with zipfile.ZipFile(archive, "r") as src, \
                        zipfile.ZipFile(part, "w", allowZip64=True) as dst:
                    keep = [i for i in src.infolist() if i.filename not in doomed]
                    for number, info in enumerate(keep, 1):
                        if _SHUTDOWN.is_set() or _CANCEL.is_set():
                            raise RuntimeError("cancelled")
                        _progress_set(stage="Rewriting %s" % os.path.basename(archive),
                                      done=number, total=len(keep),
                                      fraction=number / float(len(keep) or 1))
                        out = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                        out.compress_type = compress_type
                        if compress_level is not None:
                            out._compresslevel = compress_level
                        with src.open(info) as fsrc, dst.open(out, "w") as fdst:
                            while True:
                                chunk = fsrc.read(4 * 1024 * 1024)
                                if not chunk:
                                    break
                                fdst.write(chunk)
                                lock.heartbeat()
                with zipfile.ZipFile(part, "r") as check:
                    if check.testzip() is not None:
                        raise zipfile.BadZipFile("rewritten archive failed verification")
                    if len(check.namelist()) != len(keep):
                        raise zipfile.BadZipFile("entry count mismatch after pruning")
                if keep:
                    _replace_with_retry(part, archive)
                else:
                    # Nothing survives, so the archive file itself goes.
                    os.remove(part)
                    os.remove(archive)
                report["removed"] += len(doomed)
                report["freed"] += max(0, before - _safe_size(archive))
    except Exception as exc:  # noqa: BLE001
        report["error"] = "%s: %s" % (type(exc).__name__, exc)
        for archive in drop_by_archive:
            part = archive + ".part"
            try:
                if os.path.isfile(part):
                    os.remove(part)
            except OSError:
                pass
    report["duration"] = time.time() - report["started"]
    _progress_reset()
    _RESULTS.put(report)


def _file_compression_pref():
    """Blender's Save & Load > Compress toggle, or None when unreachable."""
    try:
        return bpy.context.preferences.filepaths
    except AttributeError:
        return None


def _apply_compression_preference(force):
    """
    Switch Blender's Compress option off so future saves stay uncompressed.

    Measured on a real 34 MB project file: Blender's own zstd leaves 34.1 MB
    that LZMA can only take to 29.8 MB, while the same file saved raw is 65.1 MB
    and LZMA takes it to 15.1 MB. Archiving uncompressed versions is therefore
    about half the size, at the cost of a larger working file on disk.
    """
    filepaths = _file_compression_pref()
    if filepaths is None or not force:
        return
    if _ORIGINAL_COMPRESSION["value"] is None:
        _ORIGINAL_COMPRESSION["value"] = bool(filepaths.use_file_compression)
    if filepaths.use_file_compression:
        filepaths.use_file_compression = False
        _log("Turned off Save & Load > Compress so archived versions stay small.",
             force=True)


def _restore_compression_preference():
    """Put Blender's Compress option back the way we found it."""
    original = _ORIGINAL_COMPRESSION.get("value")
    _ORIGINAL_COMPRESSION["value"] = None
    if original is None:
        return
    filepaths = _file_compression_pref()
    if filepaths is not None:
        filepaths.use_file_compression = original


def _compression_pref_update(self, context):
    """Called when the user flips the add-on's own toggle."""
    if self.force_uncompressed:
        _apply_compression_preference(True)
    else:
        _restore_compression_preference()


def _stale_part_files(blend_path, prefs):
    """
    Leftover ``.part`` files from a run that was cut short.

    Quitting Blender mid-job is safe by design — the real archive is untouched
    and no source is deleted — but the scratch file survives, and for a large
    project that is hundreds of megabytes. Anything a job is using right now is
    excluded so a running pass is never sabotaged.
    """
    if not blend_path:
        return []

    with _ACTIVE_LOCK:
        busy = _project_key(blend_path, prefs) in _ACTIVE_PROJECTS
    if busy:
        return []

    found = []
    directory = _archive_dir(blend_path, prefs)
    base, _num = _split_increment(os.path.splitext(os.path.basename(blend_path))[0])
    base_key = os.path.normcase(base)

    try:
        for name in os.listdir(directory):
            if not name.endswith(".part"):
                continue
            match = ARCHIVE_RE.match(name[:-len(".part")])
            if not match:
                continue
            other_base, _other = _split_increment(os.path.splitext(match.group("stem"))[0])
            if os.path.normcase(other_base) == base_key:
                found.append(os.path.join(directory, name))
    except OSError:
        pass

    # Restores write "<version>.blend.part" beside the current file.
    if not _RESTORE_STATE.get("busy"):
        blend_dir = os.path.dirname(blend_path)
        try:
            for name in os.listdir(blend_dir):
                if name.endswith(".blend.part"):
                    found.append(os.path.join(blend_dir, name))
        except OSError:
            pass

    return found


def _sweep_stale_parts(blend_path, prefs):
    """Remove interrupted scratch files. Returns (count, bytes reclaimed)."""
    removed, freed = 0, 0
    for path in _stale_part_files(blend_path, prefs):
        size = _safe_size(path)
        try:
            os.remove(path)
        except OSError as exc:
            _log("Could not remove %s: %s" % (os.path.basename(path), exc))
            continue
        removed += 1
        freed += size
        print("%s Discarded interrupted scratch file %s (%s reclaimed)." % (
            LOG_PREFIX, os.path.basename(path), _fmt_size(size)))
    if removed:
        print("%s Your archive was never at risk: it is only replaced once a run "
              "completes and verifies." % LOG_PREFIX)
        _LAST_REPORT["text"] = "Cleaned up %d interrupted run(s), %s reclaimed" % (
            removed, _fmt_size(freed))
        _LAST_REPORT["detail"] = []
    return removed, freed


def _require_free_space(directory, needed_bytes):
    """Refuse to start rather than fill the disk mid-archive."""
    try:
        free = shutil.disk_usage(directory).free
    except OSError:
        return
    # The temporary copy means peak usage is roughly twice the archive size.
    margin = int(needed_bytes * 2) + (32 * 1024 * 1024)
    if free < margin:
        raise OSError("not enough free space in %s (need ~%s, have %s)" % (
            directory, _fmt_size(margin), _fmt_size(free)))


def _compression_settings(prefs):
    """Map the preference enum onto (zipfile constant, compresslevel)."""
    method = prefs.compression if prefs else "DEFLATE"

    if method == "LZMA":
        if hasattr(zipfile, "ZIP_LZMA"):
            try:
                import lzma  # noqa: F401
                return zipfile.ZIP_LZMA, None
            except ImportError:
                _log("LZMA unavailable in this Python build, falling back to Deflate.", force=True)
        method = "DEFLATE"

    if method == "BZIP2":
        if hasattr(zipfile, "ZIP_BZIP2"):
            try:
                import bz2  # noqa: F401
                return zipfile.ZIP_BZIP2, int(prefs.compress_level) if prefs else 9
            except ImportError:
                _log("BZip2 unavailable in this Python build, falling back to Deflate.", force=True)
        method = "DEFLATE"

    if method == "STORE":
        return zipfile.ZIP_STORED, None

    try:
        import zlib  # noqa: F401
    except ImportError:
        return zipfile.ZIP_STORED, None

    return zipfile.ZIP_DEFLATED, int(prefs.compress_level) if prefs else 9


# --------------------------------------------------------------------------- #
# Discovery — which files are stale enough to archive?
# --------------------------------------------------------------------------- #

def _numeric_group(stem):
    """Split a file stem into (base, number). Returns None when unnumbered."""
    match = TRAILING_NUM_RE.match(stem)
    if not match:
        return None
    return match.group("base"), int(match.group("num"))


def _split_increment(stem):
    """
    Split a stem into (base, number), treating an unnumbered stem as number 0.

    Blender's Save Incremental produces ``Project.blend`` -> ``Project1.blend``
    -> ``Project2.blend``, so the very first file of a chain carries no digits
    at all yet is still part of the group.
    """
    group = _numeric_group(stem)
    if group is None:
        return stem, 0
    return group


def _archive_basename(blend_path):
    """
    Name shared by every increment of a project.

    ``/proj/shot_v012.blend`` -> ``shot``   (so all increments share one archive)
    ``/proj/shot.blend``      -> ``shot``
    """
    stem = os.path.splitext(os.path.basename(blend_path))[0]
    group = _numeric_group(stem)
    if group is not None:
        stem = group[0]
        # Drop a trailing version marker ("shot_v012" -> "shot"). A separator is
        # required before the "v" so names like "shot_rev012" survive intact.
        trimmed = re.sub(r"[ ._\-]+[vV]$", "", stem)
        if trimmed:
            stem = trimmed
    stem = stem.rstrip(" ._-")
    return stem or "blendfile"


def _archive_dir(path, prefs):
    """Where archives for the file at ``path`` live."""
    directory = os.path.dirname(path)
    if prefs and prefs.use_subfolder:
        subfolder = (prefs.subfolder_name or "_archive").strip()
        directory = os.path.join(directory, subfolder)
    return directory


def _archive_path_for(version_path, prefs):
    """
    The archive that holds this version: ``Project1.blend`` -> ``Project1.blend.zip``.

    One archive per version rather than one shared archive per project. A
    version's rolling backups belong with it, so ``Project1.blend2`` maps to the
    same file. Keeping them separate means a save never has to copy a growing
    shared archive, pruning is a file deletion, and damage to one version cannot
    touch the others.
    """
    name = os.path.basename(version_path)
    backup = BACKUP_RE.match(name)
    if backup:
        name = backup.group("stem")          # "Project1.blend2" -> "Project1.blend"
    return os.path.join(_archive_dir(version_path, prefs), name + ".zip")


def _project_key(blend_path, prefs):
    """Identity of a project group, used to serialise jobs within one Blender."""
    base, _num = _split_increment(os.path.splitext(os.path.basename(blend_path))[0])
    return "%s|%s" % (os.path.normcase(os.path.abspath(_archive_dir(blend_path, prefs))),
                      os.path.normcase(base))


def _group_by_archive(paths, prefs):
    """Map each candidate onto the archive it belongs in."""
    groups = {}
    for path in paths:
        groups.setdefault(_archive_path_for(path, prefs), []).append(path)
    return groups


def _list_backups(blend_path):
    """
    Blender's own rolling backups for one .blend, newest first.

    ``.blend1`` is the most recent previous version, ``.blend2`` the one
    before that, and so on.
    """
    directory = os.path.dirname(blend_path) or "."
    target = os.path.basename(blend_path)

    found = []
    try:
        entries = os.listdir(directory)
    except OSError:
        return found

    for name in entries:
        match = BACKUP_RE.match(name)
        if not match:
            continue
        if match.group("stem").lower() != target.lower():
            continue
        full = os.path.join(directory, name)
        if os.path.isfile(full):
            found.append((int(match.group("idx")), full))

    found.sort(key=lambda item: item[0])  # .blend1 first == newest
    return [path for _idx, path in found]


def _list_increments(blend_path):
    """
    Older sibling incremental saves of the current file, newest first.

    For ``Project2.blend`` this finds ``Project1.blend`` and ``Project.blend``;
    for ``shot_v005.blend`` it finds ``shot_v004.blend`` and downwards.

    Only *older* versions are returned. Anything numbered above the open file is
    deliberately ignored, so opening an old version and archiving can never
    delete newer work.
    """
    directory = os.path.dirname(blend_path) or "."
    stem = os.path.splitext(os.path.basename(blend_path))[0]
    base, current_num = _split_increment(stem)
    base_key = os.path.normcase(base)
    current_key = os.path.normcase(os.path.abspath(blend_path))

    found = []
    try:
        entries = os.listdir(directory)
    except OSError:
        return found

    for name in entries:
        other_stem, ext = os.path.splitext(name)
        if ext.lower() != ".blend":
            continue
        other_base, other_num = _split_increment(other_stem)
        if os.path.normcase(other_base) != base_key or other_num >= current_num:
            continue
        full = os.path.join(directory, name)
        if os.path.normcase(os.path.abspath(full)) == current_key:
            continue
        if os.path.isfile(full):
            found.append((other_num, full))

    found.sort(key=lambda item: item[0], reverse=True)  # highest number == newest
    return [path for _num, path in found]


def _collect_candidates(blend_path, prefs):
    """
    Build the list of files that may be archived for ``blend_path``.

    Returns a de-duplicated list of absolute paths, excluding anything that
    must be protected (the open file and the newest N versions).
    """
    blend_path = os.path.abspath(blend_path)
    protected = {os.path.normcase(blend_path)}
    candidates = []

    def add(paths):
        for path in paths:
            key = os.path.normcase(os.path.abspath(path))
            if key in protected:
                continue
            protected.add(key)
            candidates.append(os.path.abspath(path))

    if prefs.archive_increments:
        increments = _list_increments(blend_path)
        keep = max(0, int(prefs.keep_increments))
        # Newest `keep` increments stay untouched...
        for path in increments[:keep]:
            protected.add(os.path.normcase(os.path.abspath(path)))
        stale_increments = increments[keep:]
        add(stale_increments)
        # ...and each archived increment drags its own backups along.
        if prefs.archive_backups:
            for path in stale_increments:
                add(_list_backups(path))

    if prefs.archive_backups:
        backups = _list_backups(blend_path)
        keep = max(0, int(prefs.keep_backups))
        for path in backups[:keep]:
            protected.add(os.path.normcase(os.path.abspath(path)))
        add(backups[keep:])

    return candidates


# --------------------------------------------------------------------------- #
# Worker — runs off the main thread, touches nothing but the filesystem
# --------------------------------------------------------------------------- #

def _unique_arcname(existing, base_name):
    """Return a name not already present in ``existing`` (a set, updated in place)."""
    if base_name not in existing:
        existing.add(base_name)
        return base_name

    stem, ext = os.path.splitext(base_name)
    counter = 1
    while True:
        candidate = "%s_%d%s" % (stem, counter, ext)
        if candidate not in existing:
            existing.add(candidate)
            return candidate
        counter += 1


def _make_arcname(path, existing):
    """
    Entry name inside the archive: just the file's own name.

    Each archive holds a single version and its backups, so names cannot clash
    the way they would in a shared archive — and opening the zip in any file
    manager shows exactly what it contains. The uniqueness fallback only comes
    into play if a restored version is later archived again.
    """
    return _unique_arcname(existing, os.path.basename(path))


def _verify_entries(archive_path, entries, check_crc):
    """
    Confirm every freshly written entry is readable and complete.

    Reading through ``ZipFile.open`` makes zipfile validate the CRC for us,
    so a corrupt entry raises instead of silently passing. ``expected_size`` is
    None for transcoded entries, whose stored length is the decompressed one
    and so cannot be matched against the file on disk.
    """
    with zipfile.ZipFile(archive_path, "r") as zf:
        for arcname, expected_size in entries:
            info = zf.getinfo(arcname)
            if expected_size is not None and info.file_size != expected_size:
                raise zipfile.BadZipFile(
                    "size mismatch for %s (%d != %d)" % (arcname, info.file_size, expected_size)
                )
            if not info.file_size:
                raise zipfile.BadZipFile("empty entry for %s" % arcname)
            if check_crc:
                with zf.open(arcname, "r") as handle:
                    while handle.read(1024 * 1024):
                        pass


def _archive_one(archive_path, files, settings, report):
    """
    Put ``files`` into one archive and, on success, delete them.

    The live archive is never written to directly. Appending to a zip in place
    overwrites its central directory first, so an interrupted append (Blender
    quitting, a drive being unplugged) leaves the archive unreadable by normal
    tools even though every earlier entry is still physically present. Instead
    the work happens on a sibling ``.part`` file which replaces the original in
    a single atomic rename once it has been verified. Interrupt it at any point
    and the archive on disk is still the last known-good one.
    """
    compress_type, compress_level = settings["compression"]
    smart = settings.get("smart", False)
    written = []                      # (arcname, source, size, expected_or_None)
    part_path = archive_path + ".part"

    directory = os.path.dirname(archive_path)
    if directory:
        os.makedirs(directory, exist_ok=True)

    # Never pile new versions onto a damaged archive: zipfile would append a
    # second archive to it and the older entries would drop out of sight.
    if not _archive_is_usable(archive_path):
        print("%s %s cannot be read as a zip; leaving it untouched and starting a "
              "new part." % (LOG_PREFIX, os.path.basename(archive_path)))
        print("%s Run Check Archive to see what is still recoverable from it." % LOG_PREFIX)
        archive_path = _rotated_archive_path(archive_path)
        part_path = archive_path + ".part"
        report["archive_was_broken"] = True
    report["archives"].append(archive_path)

    existing_size = _safe_size(archive_path) if os.path.isfile(archive_path) else 0
    _require_free_space(directory or ".", existing_size + sum(_safe_size(p) for p in files))

    lock = _ArchiveLock(archive_path)
    if not lock.acquire():
        raise RuntimeError("another Blender instance is archiving %s"
                           % os.path.basename(archive_path))

    try:
        if os.path.isfile(part_path):
            os.remove(part_path)      # leftover from an interrupted run
        if existing_size:
            shutil.copy2(archive_path, part_path)
            mode = "a"
        else:
            mode = "w"

        with zipfile.ZipFile(part_path, mode, compression=compress_type,
                             allowZip64=True) as zf:
            existing = set(zf.namelist())
            for path in files:
                if _SHUTDOWN.is_set() or _CANCEL.is_set():
                    break
                if not os.path.isfile(path):
                    continue
                arcname = None
                try:
                    source_size = os.path.getsize(path)
                    arcname = _make_arcname(path, existing)
                    _progress_set(stage=os.path.basename(path))

                    # Everything streams, so progress and cancellation work the
                    # same whether or not the source gets unwrapped.
                    stream = _open_decompressed(path) if settings.get("transcode") else None
                    transcoded = stream is not None
                    if transcoded:
                        entry_type, entry_level = compress_type, compress_level
                    else:
                        entry_type, entry_level = _entry_compression(
                            path, compress_type, compress_level, smart)
                        stream = open(path, "rb")

                    info = zipfile.ZipInfo(
                        arcname, date_time=time.localtime(os.path.getmtime(path))[:6])
                    info.compress_type = entry_type
                    if entry_level is not None:
                        info._compresslevel = entry_level

                    cancelled = False
                    with stream, zf.open(info, "w") as target:
                        while True:
                            if _SHUTDOWN.is_set() or _CANCEL.is_set():
                                cancelled = True
                                break
                            chunk = stream.read(4 * 1024 * 1024)
                            if not chunk:
                                break
                            target.write(chunk)
                            lock.heartbeat()
                            _progress_advance(len(chunk))
                    if cancelled:
                        break
                    written.append((arcname, path, source_size,
                                    None if transcoded else source_size))
                except (OSError, ValueError, RuntimeError) as exc:
                    if arcname is not None:
                        existing.discard(arcname)
                    report["failed"].append((path, str(exc)))

        if _CANCEL.is_set() or not written:
            if os.path.isfile(part_path):
                os.remove(part_path)
            return

        # Nothing is published or deleted before the new archive proves itself.
        if settings["verify"]:
            _progress_set(stage="Verifying %s" % os.path.basename(archive_path))
            lock.heartbeat()
            _verify_entries(part_path, [(a, e) for a, _p, _s, e in written],
                            settings["verify_crc"])

        landed = []
        with zipfile.ZipFile(part_path, "r") as zf:
            for arcname, path, source_size, _expected in written:
                info = zf.getinfo(arcname)
                landed.append((path, source_size, info.compress_size))

        # Single atomic step: either the old archive or the complete new one.
        # Only once it succeeds has anything actually been archived, so the
        # report is filled in after it rather than before.
        _replace_with_retry(part_path, archive_path)

        for path, source_size, packed_size in landed:
            report["archived"].append((path, source_size, packed_size))
            report["raw_bytes"] += source_size
            report["packed_bytes"] += packed_size

        if settings["delete_source"]:
            for _arcname, path, _size, _expected in written:
                try:
                    os.remove(path)
                    report["deleted"].append(path)
                except OSError as exc:
                    report["failed"].append((path, "delete failed: %s" % exc))
    finally:
        try:
            if os.path.isfile(part_path):
                os.remove(part_path)
        except OSError:
            pass
        lock.release()


def _archive_worker(groups, settings):
    """
    Archive each version into its own file.

    ``groups`` maps an archive path to the files that belong in it. Each one is
    handled independently, so a failure on a single version cannot take the
    others down with it.
    """
    report = {
        "archives": [], "archived": [], "failed": [], "deleted": [],
        "raw_bytes": 0, "packed_bytes": 0, "error": None,
        "started": time.time(), "duration": 0.0,
    }

    total = sum(_safe_size(p) for paths in groups.values() for p in paths) or 1
    _progress_set(stage="Starting", done=0, total=sum(len(v) for v in groups.values()),
                  fraction=0.0, bytes_total=total, bytes_done=0)

    for archive_path, files in sorted(groups.items()):
        if _SHUTDOWN.is_set() or _CANCEL.is_set():
            break
        try:
            _archive_one(archive_path, files, settings, report)
        except Exception as exc:  # noqa: BLE001 - one version must not stop the rest
            report["failed"].append((archive_path, "%s: %s" % (type(exc).__name__, exc)))
            if report["error"] is None:
                report["error"] = "%s: %s" % (type(exc).__name__, exc)

    if _CANCEL.is_set() and not report["archived"]:
        report["cancelled"] = True
    report["duration"] = time.time() - report["started"]
    return report


def _thread_entry(project_key, groups, settings):
    try:
        report = _archive_worker(groups, settings)
    except Exception as exc:  # noqa: BLE001
        report = {"archives": list(groups), "error": "%s: %s" % (type(exc).__name__, exc),
                  "archived": [], "failed": [], "deleted": [],
                  "raw_bytes": 0, "packed_bytes": 0, "duration": 0.0}
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_PROJECTS.discard(project_key)
        _progress_reset()
    _RESULTS.put(report)


def _start_job(blend_path, prefs, manual=False):
    """
    Queue a background archiving job. Returns (started, message).

    Every bpy access happens here on the main thread; the worker only ever
    sees plain paths and a settings dict.
    """
    if not blend_path or not os.path.isfile(blend_path):
        return False, "File is not saved to disk yet."

    key = _project_key(blend_path, prefs)

    # A burst of incremental saves must not lose work. One job runs at a time per
    # project; anything that arrives while it runs is remembered and re-scanned
    # once the job finishes, instead of being dropped on the floor.
    with _ACTIVE_LOCK:
        if key in _ACTIVE_PROJECTS:
            _PENDING_RESCAN[key] = blend_path
            return False, "Busy - queued a follow-up pass."

    files = _collect_candidates(blend_path, prefs)
    if not files:
        return False, "No stale versions to archive."
    groups = _group_by_archive(files, prefs)

    with _ACTIVE_LOCK:
        if key in _ACTIVE_PROJECTS:      # a job may have started during the scan
            _PENDING_RESCAN[key] = blend_path
            return False, "Busy - queued a follow-up pass."
        _ACTIVE_PROJECTS.add(key)

    _CANCEL.clear()
    try:
        settings = {
            "compression": _compression_settings(prefs),
            "smart": prefs.compression != "STORE",
            "transcode": bool(prefs.transcode) and prefs.compression != "STORE",
            "verify": bool(prefs.verify_archive),
            "verify_crc": bool(prefs.verify_archive and prefs.verify_crc),
            "delete_source": bool(prefs.delete_source),
        }

        _log("Archiving %d version(s) into %d archive(s)" % (len(files), len(groups)),
             force=manual or prefs.verbose)
        for archive_path, paths in sorted(groups.items()):
            _log("  %s" % os.path.basename(archive_path))
            for path in paths:
                _log("    + %s (%s)" % (os.path.basename(path), _fmt_size(_safe_size(path))))

        thread = threading.Thread(
            target=_thread_entry,
            args=(key, groups, settings),
            name="IncrementalCompressor",
            daemon=True,
        )
        _THREADS.append(thread)
        thread.start()
    except Exception as exc:  # noqa: BLE001
        # Releasing the slot matters more than the failure itself: a stuck flag
        # would silently disable archiving for this project until Blender restarts.
        with _ACTIVE_LOCK:
            _ACTIVE_PROJECTS.discard(key)
        _log("Could not start archiving job: %s" % exc, force=True)
        return False, "Could not start archiving job: %s" % exc

    return True, "Archiving %d file(s) in the background..." % len(files)


def _flush_pending_rescans():
    """Re-run archiving for projects that were busy when a save came in."""
    prefs = _prefs()
    if prefs is None or not prefs.enabled:
        return

    with _ACTIVE_LOCK:
        ready = [(key, path) for key, path in _PENDING_RESCAN.items()
                 if key not in _ACTIVE_PROJECTS]
        for key, _path in ready:
            _PENDING_RESCAN.pop(key, None)

    for _key, path in ready:
        # Prefer the file that is open now: the user may have saved several more
        # times while the previous pass was running.
        live = bpy.data.filepath
        if live and os.path.normcase(os.path.dirname(os.path.abspath(live))) == \
                os.path.normcase(os.path.dirname(os.path.abspath(path))):
            path = live
        started, message = _start_job(path, prefs)
        _log("Follow-up pass: %s" % message, force=started and prefs.verbose)


# --------------------------------------------------------------------------- #
# Main-thread result drain
# --------------------------------------------------------------------------- #

def _print_restore_report(report):
    if report.get("error"):
        print("%s Restore failed: %s" % (LOG_PREFIX, report["error"]))
        return "Restore failed: %s" % report["error"]
    print("%s Restored %s (%s) in %.2fs" % (
        LOG_PREFIX, report["target"], _fmt_size(report["size"]), report.get("duration", 0.0)))
    return "Restored %s (%s)" % (report["label"], _fmt_size(report["size"]))


def _print_prune_report(report):
    if report.get("error"):
        print("%s Pruning failed: %s" % (LOG_PREFIX, report["error"]))
        print("%s The archive was left exactly as it was." % LOG_PREFIX)
        return "Pruning failed: %s" % report["error"]
    print("%s Pruned %d version(s), %s reclaimed in %.1fs" % (
        LOG_PREFIX, report["removed"], _fmt_size(report["freed"]),
        report.get("duration", 0.0)))
    return "Pruned %d version(s), %s reclaimed" % (report["removed"], _fmt_size(report["freed"]))


def _print_verify_report(report):
    if report.get("error"):
        print("%s Check stopped: %s" % (LOG_PREFIX, report["error"]))
        return "Check stopped: %s" % report["error"]
    bad = report.get("bad", [])
    if not bad:
        print("%s Checked %d version(s); every one reads back cleanly." % (
            LOG_PREFIX, report["checked"]))
        return "Checked %d version(s), all good" % report["checked"]
    print("%s %d of %d version(s) are damaged:" % (LOG_PREFIX, len(bad), report["checked"]))
    for name, reason in bad:
        print("%s   %s -> %s" % (LOG_PREFIX, name, reason))
    return "%d of %d version(s) are damaged - see the console" % (len(bad), report["checked"])


def _print_report(report):
    if report.get("kind") == "verify":
        return _print_verify_report(report)
    if report.get("kind") == "restore":
        return _print_restore_report(report)
    if report.get("kind") == "prune":
        return _print_prune_report(report)

    archives = report.get("archives") or ["?"]
    archive = archives[0] if len(archives) == 1 else "%d archives" % len(archives)

    if report.get("error"):
        print("%s ERROR while writing %s -> %s" % (LOG_PREFIX, archive, report["error"]))
        print("%s Source files were NOT deleted." % LOG_PREFIX)
        return "Failed: %s" % report["error"]

    if report.get("cancelled"):
        print("%s Cancelled. Nothing was archived and no original was removed." % LOG_PREFIX)
        return "Cancelled - nothing was changed."

    archived = report.get("archived", [])
    if not archived:
        for path, reason in report.get("failed", []):
            print("%s Skipped %s (%s)" % (LOG_PREFIX, os.path.basename(path), reason))
        return "Nothing archived."

    raw = report["raw_bytes"]
    packed = report["packed_bytes"]
    saved = raw - packed
    ratio = (packed / raw * 100.0) if raw else 100.0

    print("%s Archived %d file(s) -> %s" % (LOG_PREFIX, len(archived), archive))
    if len(archives) > 1:
        for path in archives:
            print("%s   %s" % (LOG_PREFIX, os.path.basename(path)))
    for path, source_size, packed_size in archived:
        print("%s   %-40s %10s -> %10s" % (
            LOG_PREFIX, os.path.basename(path), _fmt_size(source_size), _fmt_size(packed_size)))

    deleted = report.get("deleted", [])
    if deleted:
        print("%s Removed %d uncompressed original(s)." % (LOG_PREFIX, len(deleted)))
    else:
        print("%s Originals kept (deletion disabled)." % LOG_PREFIX)

    for path, reason in report.get("failed", []):
        print("%s   ! %s -> %s" % (LOG_PREFIX, os.path.basename(path), reason))

    print("%s Total %s -> %s (%.1f%% of original, %s saved) in %.2fs" % (
        LOG_PREFIX, _fmt_size(raw), _fmt_size(packed), ratio, _fmt_size(saved),
        report.get("duration", 0.0)))
    if ratio >= 99.0:
        print("%s   (these files were already compressed by Blender's own Compress "
              "option, so only the file count went down)" % LOG_PREFIX)

    return "%d file(s), %s saved (%.1f%% of original)" % (len(archived), _fmt_size(saved), ratio)


def _tag_preferences_redraw():
    window_manager = getattr(bpy.context, "window_manager", None)
    if not window_manager:
        return
    for window in window_manager.windows:
        for area in window.screen.areas:
            if area.type == "PREFERENCES":
                area.tag_redraw()


def _tag_sidebar_redraw():
    window_manager = getattr(bpy.context, "window_manager", None)
    if not window_manager:
        return
    for window in window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def _drain_results():
    """Timer callback — always runs on the main thread."""
    drained = False
    while True:
        try:
            report = _RESULTS.get_nowait()
        except queue.Empty:
            break
        drained = True
        summary = _print_report(report)
        _LAST_REPORT["text"] = summary
        _LAST_REPORT["detail"] = [os.path.basename(p) for p, _s, _c in report.get("archived", [])]
        if report.get("kind") == "restore":
            _RESTORE_STATE["busy"] = False
            _RESTORE_STATE["last"] = summary
            _RESTORE_STATE["path"] = "" if report.get("error") else report.get("target", "")

    # Drop finished threads so the list cannot grow without bound.
    _THREADS[:] = [t for t in _THREADS if t.is_alive()]

    window_manager = getattr(bpy.context, "window_manager", None)
    if window_manager is not None and hasattr(window_manager, "incremental_compressor_progress"):
        percent = int(_progress_get().get("fraction", 0.0) * 100)
        if window_manager.incremental_compressor_progress != percent:
            window_manager.incremental_compressor_progress = percent
        if _THREADS:
            _tag_sidebar_redraw()

    if drained:
        _tag_preferences_redraw()
        _tag_sidebar_redraw()
        _refresh_version_list()
        _flush_pending_rescans()

    return _TIMER_INTERVAL


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #

def _resolve_saved_path(args):
    """
    Blender 3.x/4.x pass the saved filepath to save_pre/save_post; 2.9x passes a dummy.

    Using the handler argument matters for "Save Copy", where the copy's path
    differs from ``bpy.data.filepath``.
    """
    for arg in args:
        if isinstance(arg, str) and arg:
            return bpy.path.abspath(arg)
    return bpy.data.filepath or ""


def _is_incremental_save(previous, target):
    """
    True when ``target`` is a higher-numbered sibling of ``previous``.

    This is what File > Save Incremental does (``Project.blend`` ->
    ``Project1.blend``), and it equally covers Save As / Save Copy where the
    user bumps the number by hand (``shot_v004.blend`` -> ``shot_v005.blend``).
    A plain Ctrl+S keeps the same path, so it never qualifies.
    """
    if not previous or not target:
        return False

    previous = os.path.abspath(previous)
    target = os.path.abspath(target)
    if os.path.normcase(previous) == os.path.normcase(target):
        return False
    if os.path.normcase(os.path.dirname(previous)) != os.path.normcase(os.path.dirname(target)):
        return False

    prev_base, prev_num = _split_increment(os.path.splitext(os.path.basename(previous))[0])
    next_base, next_num = _split_increment(os.path.splitext(os.path.basename(target))[0])

    if os.path.normcase(prev_base) != os.path.normcase(next_base):
        return False
    return next_num > prev_num


def _deferred_run(blend_path):
    """One-shot timer so Blender has fully finished writing before we look."""
    prefs = _prefs()
    if prefs is None or not prefs.enabled:
        return None
    started, message = _start_job(blend_path, prefs)
    if not started:
        _log(message)
    return None


@persistent
def incremental_compressor_save_pre(*args):
    """
    Remember where the file lived *before* this save.

    At save_pre time Blender has already resolved the destination but has not
    yet moved ``bpy.data.filepath``, so this is the only place where both the
    old and the new path are visible at once.
    """
    _PENDING_SAVE["previous"] = bpy.data.filepath or ""
    _PENDING_SAVE["target"] = _resolve_saved_path(args)

    prefs = _prefs()
    if prefs is not None and prefs.force_uncompressed:
        # Keep it off if something else switched it back on this session.
        _apply_compression_preference(True)


@persistent
def incremental_compressor_load_post(*args):
    """A different file is open now, so the sidebar list belongs to the old one."""
    _RESTORE_STATE["busy"] = False
    _RESTORE_STATE["last"] = ""
    _RESTORE_STATE["path"] = ""
    _VERSION_CACHE["signature"] = ""

    prefs = _prefs()
    if prefs is not None and bpy.data.filepath:
        _sweep_stale_parts(bpy.data.filepath, prefs)
    _refresh_version_list(force=True)


@persistent
def incremental_compressor_save_post(*args):
    prefs = _prefs()

    previous = _PENDING_SAVE.get("previous", "")
    _PENDING_SAVE["previous"] = ""
    _PENDING_SAVE["target"] = ""

    if prefs is None or not prefs.enabled:
        return

    blend_path = _resolve_saved_path(args)
    if not blend_path:
        return

    if prefs.trigger_mode == "INCREMENTAL":
        if not _is_incremental_save(previous, blend_path):
            _log("Skipped: %s is not an incremental save of %s" % (
                os.path.basename(blend_path),
                os.path.basename(previous) if previous else "(unsaved)"))
            return
        _log("Incremental save detected: %s -> %s" % (
            os.path.basename(previous), os.path.basename(blend_path)), force=True)

    delay = max(0.0, float(prefs.delay_seconds))
    bpy.app.timers.register(
        lambda path=blend_path: _deferred_run(path),
        first_interval=delay,
    )


# --------------------------------------------------------------------------- #
# Operators
# --------------------------------------------------------------------------- #

class INCCOMP_OT_archive_now(Operator):
    bl_idname = "incremental_compressor.archive_now"
    bl_label = "Archive Previous Versions Now"
    bl_description = "Compress the stale backup and incremental files of the current .blend right away"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return bool(bpy.data.filepath)

    def execute(self, context):
        prefs = _prefs()
        if prefs is None:
            self.report({"ERROR"}, "Add-on preferences unavailable.")
            return {"CANCELLED"}

        started, message = _start_job(bpy.data.filepath, prefs, manual=True)
        self.report({"INFO"} if started else {"WARNING"}, message)
        return {"FINISHED"} if started else {"CANCELLED"}


class INCCOMP_OT_scan(Operator):
    bl_idname = "incremental_compressor.scan"
    bl_label = "Scan (Dry Run)"
    bl_description = "List the files that would be archived, without touching anything"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return bool(bpy.data.filepath)

    def execute(self, context):
        prefs = _prefs()
        if prefs is None:
            self.report({"ERROR"}, "Add-on preferences unavailable.")
            return {"CANCELLED"}

        blend_path = bpy.data.filepath
        files = _collect_candidates(blend_path, prefs)
        archive_path = _archive_path_for(blend_path, prefs)

        print("%s Dry run for %s" % (LOG_PREFIX, blend_path))
        print("%s Target archive: %s" % (LOG_PREFIX, archive_path))
        if not files:
            print("%s   (nothing stale — every version is within the keep limits)" % LOG_PREFIX)
            _LAST_REPORT["text"] = "Dry run: nothing to archive."
            _LAST_REPORT["detail"] = []
            self.report({"INFO"}, "Nothing to archive.")
            return {"FINISHED"}

        total = 0
        for path in files:
            size = _safe_size(path)
            total += size
            print("%s   %-40s %10s" % (LOG_PREFIX, os.path.basename(path), _fmt_size(size)))
        print("%s   %d file(s), %s total" % (LOG_PREFIX, len(files), _fmt_size(total)))

        _LAST_REPORT["text"] = "Dry run: %d file(s), %s" % (len(files), _fmt_size(total))
        _LAST_REPORT["detail"] = [os.path.basename(p) for p in files]
        self.report({"INFO"}, "%d file(s) would be archived (%s)" % (len(files), _fmt_size(total)))
        return {"FINISHED"}


class INCCOMP_VersionItem(PropertyGroup):
    """One archived version, as listed in the sidebar."""
    arcname: StringProperty()
    archive: StringProperty()
    label: StringProperty()
    when: StringProperty()
    raw_size: IntProperty()
    packed_size: IntProperty()


class INCCOMP_UL_versions(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_prop, index):
        row = layout.row(align=True)
        row.label(text=item.label, icon="FILE_BLEND")
        sub = row.row(align=True)
        sub.alignment = "RIGHT"
        sub.label(text=item.when)
        sub.label(text=_fmt_size(item.raw_size))


def _refresh_version_list(force=False):
    """Repopulate the sidebar list when the archive has changed."""
    window_manager = getattr(bpy.context, "window_manager", None)
    if window_manager is None or not hasattr(window_manager, "incremental_compressor_versions"):
        return

    prefs = _prefs()
    try:
        blend_path = bpy.data.filepath
    except AttributeError:
        # During register() Blender hands out a restricted bpy.data. The
        # deferred refresh below picks this up once the context is live.
        return
    if prefs is None or not blend_path:
        window_manager.incremental_compressor_versions.clear()
        _VERSION_CACHE["signature"] = ""
        return

    signature = "%s##%s" % (blend_path, _archive_signature(blend_path, prefs))
    if not force and signature == _VERSION_CACHE.get("signature"):
        return
    _VERSION_CACHE["signature"] = signature

    collection = window_manager.incremental_compressor_versions
    collection.clear()
    for version in _read_versions(blend_path, prefs):
        item = collection.add()
        item.arcname = version["arcname"]
        item.archive = version["archive"]
        item.label = version["label"]
        item.when = version["when"]
        item.raw_size = version["raw_size"]
        item.packed_size = version["packed_size"]

    if window_manager.incremental_compressor_index >= len(collection):
        window_manager.incremental_compressor_index = max(0, len(collection) - 1)
    _tag_sidebar_redraw()


def _initial_refresh():
    """One-shot timer: tidy up after any interrupted run, then list versions."""
    prefs = _prefs()
    try:
        blend_path = bpy.data.filepath
    except AttributeError:
        return None
    if prefs is not None and blend_path:
        _sweep_stale_parts(blend_path, prefs)
    _refresh_version_list(force=True)
    return None


class INCCOMP_OT_refresh_versions(Operator):
    bl_idname = "incremental_compressor.refresh_versions"
    bl_label = "Refresh"
    bl_description = "Re-read the archive and list the versions it holds"
    bl_options = {"REGISTER"}

    def execute(self, context):
        _refresh_version_list(force=True)
        count = len(context.window_manager.incremental_compressor_versions)
        self.report({"INFO"}, "%d archived version(s)." % count)
        return {"FINISHED"}


class INCCOMP_OT_restore_version(Operator):
    bl_idname = "incremental_compressor.restore_version"
    bl_label = "Restore Selected Version"
    bl_description = ("Extract only the selected version out of the archive, next to the "
                      "current file. Nothing else is unpacked and nothing is overwritten")
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        window_manager = context.window_manager
        return (bool(bpy.data.filepath)
                and len(window_manager.incremental_compressor_versions) > 0
                and not _RESTORE_STATE.get("busy"))

    def execute(self, context):
        window_manager = context.window_manager
        versions = window_manager.incremental_compressor_versions
        index = window_manager.incremental_compressor_index
        if not (0 <= index < len(versions)):
            self.report({"WARNING"}, "Select a version first.")
            return {"CANCELLED"}

        item = versions[index]
        directory = os.path.dirname(bpy.data.filepath)
        target = _restore_target(directory, item.label)

        _RESTORE_STATE["busy"] = True
        _RESTORE_STATE["last"] = "Restoring %s..." % item.label
        _RESTORE_STATE["path"] = ""

        try:
            thread = threading.Thread(
                target=_restore_worker,
                args=(item.archive, item.arcname, target),
                name="IncrementalCompressorRestore",
                daemon=True,
            )
            _THREADS.append(thread)
            thread.start()
        except Exception as exc:  # noqa: BLE001
            _RESTORE_STATE["busy"] = False
            self.report({"ERROR"}, "Could not start restore: %s" % exc)
            return {"CANCELLED"}

        print("%s Restoring %s -> %s" % (LOG_PREFIX, item.arcname, target))
        self.report({"INFO"}, "Restoring %s in the background..." % os.path.basename(target))
        return {"FINISHED"}


class INCCOMP_OT_cancel(Operator):
    bl_idname = "incremental_compressor.cancel"
    bl_label = "Cancel"
    bl_description = ("Stop the running archiving pass. Nothing is written and no original "
                      "is removed; the pass repeats on your next incremental save")
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return any(t.is_alive() for t in _THREADS)

    def execute(self, context):
        _CANCEL.set()
        self.report({"INFO"}, "Cancelling; the archive is left as it was.")
        return {"FINISHED"}


class INCCOMP_OT_prune(Operator):
    bl_idname = "incremental_compressor.prune"
    bl_label = "Prune Archive"
    bl_description = ("Thin out old versions inside the archive according to the retention "
                      "rules. Rewrites the archive, so it takes a while")
    bl_options = {"REGISTER"}

    dry_run: BoolProperty(name="Preview Only", default=True)

    @classmethod
    def poll(cls, context):
        return bool(bpy.data.filepath) and not any(t.is_alive() for t in _THREADS)

    def execute(self, context):
        prefs = _prefs()
        if prefs is None:
            return {"CANCELLED"}

        versions = _read_versions(bpy.data.filepath, prefs)
        doomed = _versions_to_prune(versions, prefs)
        if not doomed:
            self.report({"INFO"}, "Nothing to prune: every version is within the rules.")
            return {"CANCELLED"}

        freed = sum(v["packed_size"] for v in doomed)
        if self.dry_run:
            print("%s Pruning would remove %d version(s), about %s:" % (
                LOG_PREFIX, len(doomed), _fmt_size(freed)))
            for version in doomed:
                print("%s   %s  (%s)" % (LOG_PREFIX, version["label"], version["when"]))
            _LAST_REPORT["text"] = "Preview: %d version(s) would go, about %s" % (
                len(doomed), _fmt_size(freed))
            self.report({"INFO"}, "%d version(s) would be removed (~%s). See the console." % (
                len(doomed), _fmt_size(freed)))
            return {"FINISHED"}

        archives = sorted({v["archive"] for v in doomed})
        keep_by_archive = {}
        for version in versions:
            if version["archive"] in archives:
                keep_by_archive.setdefault(version["archive"], [])
        drop = {v["archive"]: set() for v in doomed}
        for version in doomed:
            drop[version["archive"]].add(version["arcname"])

        _CANCEL.clear()
        thread = threading.Thread(
            target=_prune_worker, args=(drop, _compression_settings(prefs)),
            name="IncrementalCompressorPrune", daemon=True)
        _THREADS.append(thread)
        thread.start()
        self.report({"INFO"}, "Pruning %d version(s) in the background..." % len(doomed))
        return {"FINISHED"}


class INCCOMP_OT_delete_version(Operator):
    bl_idname = "incremental_compressor.delete_version"
    bl_label = "Delete Selected Version"
    bl_description = ("Remove just this version from the archive for good. The archive is "
                      "rewritten without it, so this takes a while and cannot be undone")
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        window_manager = context.window_manager
        return (bool(bpy.data.filepath)
                and len(window_manager.incremental_compressor_versions) > 1
                and not any(t.is_alive() for t in _THREADS))

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        prefs = _prefs()
        window_manager = context.window_manager
        versions = window_manager.incremental_compressor_versions
        index = window_manager.incremental_compressor_index
        if prefs is None or not (0 <= index < len(versions)):
            self.report({"WARNING"}, "Select a version first.")
            return {"CANCELLED"}

        item = versions[index]
        # Refuse to throw away the last copy of a version that is not on disk.
        siblings = [v for v in versions if v.archive == item.archive]
        if len(siblings) <= 1 and len(versions) <= 1:
            self.report({"WARNING"}, "This is the only archived version.")
            return {"CANCELLED"}

        print("%s Deleting %s from %s" % (LOG_PREFIX, item.label, os.path.basename(item.archive)))
        _CANCEL.clear()
        thread = threading.Thread(
            target=_prune_worker,
            args=({item.archive: {item.arcname}}, _compression_settings(prefs)),
            name="IncrementalCompressorDelete", daemon=True)
        _THREADS.append(thread)
        thread.start()
        self.report({"INFO"}, "Removing %s from the archive..." % item.label)
        return {"FINISHED"}


class INCCOMP_OT_verify_archive(Operator):
    bl_idname = "incremental_compressor.verify_archive"
    bl_label = "Check Archive"
    bl_description = ("Read every archived version back and confirm it still decompresses "
                      "cleanly. Thorough, so it takes a while on a large archive")
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return bool(bpy.data.filepath) and not any(t.is_alive() for t in _THREADS)

    def execute(self, context):
        prefs = _prefs()
        if prefs is None:
            return {"CANCELLED"}
        archives = _archive_parts(bpy.data.filepath, prefs)
        if not archives:
            self.report({"WARNING"}, "No archive for this project yet.")
            return {"CANCELLED"}
        _CANCEL.clear()
        thread = threading.Thread(target=_verify_archive_worker, args=(archives,),
                                  name="IncrementalCompressorVerify", daemon=True)
        _THREADS.append(thread)
        thread.start()
        self.report({"INFO"}, "Checking %d archive file(s) in the background..." % len(archives))
        return {"FINISHED"}


class INCCOMP_OT_open_restored(Operator):
    bl_idname = "incremental_compressor.open_restored"
    bl_label = "Open Restored File"
    bl_description = "Open the version that was just restored. Unsaved changes are lost"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return bool(_RESTORE_STATE.get("path")) and os.path.isfile(_RESTORE_STATE["path"])

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        path = _RESTORE_STATE.get("path")
        if not path or not os.path.isfile(path):
            self.report({"WARNING"}, "Nothing restored yet.")
            return {"CANCELLED"}
        bpy.ops.wm.open_mainfile(filepath=path)
        return {"FINISHED"}


class INCCOMP_PT_versions(Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Incremental Compressor"
    bl_label = "Archived Versions"

    def draw(self, context):
        layout = self.layout
        window_manager = context.window_manager
        prefs = _prefs()

        if not bpy.data.filepath:
            layout.label(text="Save the file first.", icon="INFO")
            return
        if prefs is None:
            layout.label(text="Add-on preferences unavailable.", icon="ERROR")
            return

        header = layout.row(align=True)
        header.label(text=os.path.basename(bpy.data.filepath), icon="FILE_BLEND")
        header.operator(INCCOMP_OT_refresh_versions.bl_idname, text="", icon="FILE_REFRESH")

        versions = window_manager.incremental_compressor_versions
        if not versions:
            layout.label(text="No archived versions yet.", icon="INFO")
        else:
            layout.template_list("INCCOMP_UL_versions", "", window_manager,
                                 "incremental_compressor_versions", window_manager,
                                 "incremental_compressor_index", rows=6)

            index = window_manager.incremental_compressor_index
            if 0 <= index < len(versions):
                item = versions[index]
                box = layout.box()
                box.label(text=item.label, icon="FILE_BLEND")
                box.label(text="Saved %s" % item.when)
                box.label(text="%s in the file, %s in the archive" % (
                    _fmt_size(item.raw_size), _fmt_size(item.packed_size)))

        busy = any(t.is_alive() for t in _THREADS)
        column = layout.column()
        column.enabled = not _RESTORE_STATE.get("busy") and not busy
        column.operator(INCCOMP_OT_restore_version.bl_idname, icon="IMPORT")
        row = column.row()
        row.enabled = len(versions) > 1
        row.operator(INCCOMP_OT_delete_version.bl_idname, text="Delete From Archive",
                     icon="TRASH")

        if busy:
            progress = _progress_get()
            box = layout.box()
            box.label(text=progress.get("stage") or "Working...", icon="SORTTIME")
            if progress.get("total"):
                box.label(text="File %d of %d" % (progress["done"], progress["total"]))
            fraction = progress.get("fraction") or 0.0
            row = box.row()
            row.enabled = False
            row.prop(context.window_manager, "incremental_compressor_progress",
                     text="%d%%" % int(fraction * 100), slider=True)
            box.operator(INCCOMP_OT_cancel.bl_idname, icon="CANCEL")

        if _RESTORE_STATE.get("busy"):
            layout.label(text="Restoring in the background...", icon="SORTTIME")
        if _RESTORE_STATE.get("last"):
            layout.label(text=_RESTORE_STATE["last"], icon="INFO")
        if _RESTORE_STATE.get("path"):
            layout.operator(INCCOMP_OT_open_restored.bl_idname, icon="FILE_TICK")

        layout.separator()
        row = layout.row(align=True)
        row.enabled = not busy
        row.operator(INCCOMP_OT_scan.bl_idname, text="Dry Run", icon="VIEWZOOM")
        row.operator(INCCOMP_OT_archive_now.bl_idname, text="Archive Now", icon="FILE_ARCHIVE")
        row.operator(INCCOMP_OT_open_archive_folder.bl_idname, text="", icon="FILE_FOLDER")
        row = layout.row(align=True)
        row.enabled = not busy
        row.operator(INCCOMP_OT_verify_archive.bl_idname, icon="CHECKMARK")

        if prefs.prune_enabled and versions:
            doomed = _versions_to_prune(list(_read_versions(bpy.data.filepath, prefs)), prefs)
            box = layout.box()
            box.label(text="Retention", icon="TRASH")
            if doomed:
                box.label(text="%d version(s) are past the rules (~%s)" % (
                    len(doomed), _fmt_size(sum(v["packed_size"] for v in doomed))))
            else:
                box.label(text="Every version is within the rules.")
            row = box.row(align=True)
            row.enabled = not busy
            row.operator(INCCOMP_OT_prune.bl_idname, text="Preview").dry_run = True
            sub = row.row(align=True)
            sub.enabled = bool(doomed) and not busy
            sub.operator(INCCOMP_OT_prune.bl_idname, text="Prune Now").dry_run = False


class INCCOMP_OT_convert_uncompressed(Operator):
    bl_idname = "incremental_compressor.convert_uncompressed"
    bl_label = "Re-save This File Uncompressed"
    bl_description = ("Save the current .blend without Blender's own compression. Every "
                      "later save inherits that, so future versions archive far smaller")
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return bool(bpy.data.filepath)

    def execute(self, context):
        path = bpy.data.filepath
        if not _is_already_compressed(path):
            self.report({"INFO"}, "This file is already saved uncompressed.")
            return {"CANCELLED"}

        before = _safe_size(path)
        try:
            bpy.ops.wm.save_as_mainfile(filepath=path, compress=False)
            # Writing the file uncompressed is not enough: Blender keeps the
            # compression flag it read at load time, and a later Ctrl+S would
            # compress again. Re-opening the file we just wrote refreshes it, so
            # every subsequent save and Save Incremental stays uncompressed.
            bpy.ops.wm.open_mainfile(filepath=path)
        except RuntimeError as exc:
            self.report({"ERROR"}, "Could not re-save: %s" % exc)
            return {"CANCELLED"}

        after = _safe_size(path)
        message = "Re-saved uncompressed: %s -> %s on disk, but future versions " \
                  "archive about half the size." % (_fmt_size(before), _fmt_size(after))
        print("%s %s" % (LOG_PREFIX, message))
        self.report({"INFO"}, message)
        return {"FINISHED"}


class INCCOMP_OT_open_archive_folder(Operator):
    bl_idname = "incremental_compressor.open_archive_folder"
    bl_label = "Open Archive Folder"
    bl_description = "Open the folder that holds the archive for the current .blend"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return bool(bpy.data.filepath)

    def execute(self, context):
        prefs = _prefs()
        if prefs is None:
            return {"CANCELLED"}
        folder = os.path.dirname(_archive_path_for(bpy.data.filepath, prefs))
        if not os.path.isdir(folder):
            self.report({"WARNING"}, "Archive folder does not exist yet.")
            return {"CANCELLED"}
        bpy.ops.wm.path_open(filepath=folder)
        return {"FINISHED"}


# --------------------------------------------------------------------------- #
# Preferences
# --------------------------------------------------------------------------- #

class IncrementalCompressorPreferences(AddonPreferences):
    bl_idname = ADDON_ID

    enabled: BoolProperty(
        name="Archive Automatically",
        description="Run the archiving pass in the background after a qualifying save",
        default=True,
    )
    trigger_mode: EnumProperty(
        name="Trigger",
        description="Which saves start an archiving pass",
        items=(
            ("INCREMENTAL", "Incremental Saves Only",
             "Only when the save creates a higher-numbered sibling, as File > Save "
             "Incremental does (Project.blend to Project1.blend). Plain Ctrl+S is ignored"),
            ("EVERY_SAVE", "Every Save",
             "Run after any save, including plain Ctrl+S"),
        ),
        default="INCREMENTAL",
    )
    delay_seconds: IntProperty(
        name="Delay After Save",
        description="Wait this many seconds after a save before scanning, so Blender can finish writing",
        default=2, min=0, max=60, subtype="TIME",
    )

    archive_backups: BoolProperty(
        name="Archive .blend1/.blend2 Backups",
        description="Include Blender's own rolling backup files",
        default=True,
    )
    keep_backups: IntProperty(
        name="Keep Newest Backups",
        description="How many of the newest backups stay uncompressed. 1 keeps .blend1 instantly available",
        default=1, min=0, max=32,
    )

    archive_increments: BoolProperty(
        name="Archive Numbered Increments",
        description="Include sibling incremental saves such as shot_v001.blend, shot_v002.blend",
        default=True,
    )
    keep_increments: IntProperty(
        name="Keep Newest Increments",
        description=(
            "How many older incremental saves stay uncompressed. 0 archives every "
            "previous version, leaving only the file you just saved"
        ),
        default=0, min=0, max=200,
    )

    compression: EnumProperty(
        name="Method",
        description="Compression algorithm used for the archive entries",
        items=(
            ("LZMA", "LZMA (Recommended)",
             "About half the size of Deflate on real .blend data (23% against 43% of the "
             "original) for roughly twice the time, which is spent on a background thread"),
            ("DEFLATE", "Deflate (Fast)", "Standard ZIP compression. Fast, universally readable"),
            ("BZIP2", "BZip2 (Balanced)", "Between Deflate and LZMA in both ratio and speed"),
            ("STORE", "Store (None)", "No compression, just bundle the files together"),
        ),
        default="LZMA",
    )
    compress_level: IntProperty(
        name="Level",
        description="Compression level for Deflate and BZip2 (9 = smallest)",
        default=9, min=1, max=9,
    )

    delete_source: BoolProperty(
        name="Delete Originals After Archiving",
        description="Remove the uncompressed files once they are safely inside the archive",
        default=True,
    )
    verify_archive: BoolProperty(
        name="Verify Before Deleting",
        description="Re-open the archive and confirm every new entry is complete before removing originals",
        default=True,
    )
    verify_crc: BoolProperty(
        name="Full CRC Check",
        description="Decompress each new entry to validate its checksum. Safest, but roughly doubles the work",
        default=True,
    )

    use_subfolder: BoolProperty(
        name="Store Archive in Subfolder",
        description="Place the archive in a subfolder next to the .blend instead of beside it",
        default=False,
    )
    subfolder_name: StringProperty(
        name="Subfolder",
        description="Name of the subfolder that holds the archives",
        default="_archive",
    )

    prune_enabled: BoolProperty(
        name="Enable Pruning",
        description=(
            "Allow old versions to be thinned out of the archive. Pruning never runs on "
            "its own - you always press the button, and Preview shows what would go"
        ),
        default=False,
    )
    prune_keep_days: IntProperty(
        name="Keep Everything For",
        description="Versions saved within this many days are never pruned",
        default=30, min=0, max=3650, subtype="UNSIGNED",
    )
    prune_keep_per_day: IntProperty(
        name="Then Keep Per Day",
        description="Beyond that window, keep this many versions from each day",
        default=1, min=1, max=100,
    )

    transcode: BoolProperty(
        name="Unwrap Blender's Compression",
        description=(
            "Decompress each version as it goes into the archive, so the archiver sees "
            "the real data instead of a zstd stream. Roughly halves the archive and "
            "leaves your working files untouched. Entries extract as uncompressed "
            ".blend files, which Blender opens normally"
        ),
        default=True,
    )
    force_uncompressed: BoolProperty(
        name="Also Keep Blender's Compress Option Off",
        description=(
            "Switch off Save & Load > Compress while this add-on is enabled. Only "
            "worth it if Unwrap is unavailable: it makes your working files about "
            "twice as large for the same archive size. Restored when the add-on is "
            "disabled"
        ),
        default=False,
        update=_compression_pref_update,
    )

    verbose: BoolProperty(
        name="Verbose Console Output",
        description="Print detailed progress to the system console",
        default=True,
    )

    def draw(self, context):
        layout = self.layout

        header = layout.box()
        row = header.row()
        row.prop(self, "enabled", toggle=False)
        sub = header.column()
        sub.enabled = self.enabled
        sub.prop(self, "trigger_mode")
        sub.prop(self, "delay_seconds")
        if self.enabled and self.trigger_mode == "INCREMENTAL":
            sub.label(text="Plain Ctrl+S is ignored; only File > Save Incremental counts.",
                      icon="INFO")

        col = layout.column()

        box = col.box()
        box.label(text="What to Archive", icon="FILE_BACKUP")
        row = box.row(align=True)
        row.prop(self, "archive_backups")
        sub = row.row(align=True)
        sub.enabled = self.archive_backups
        sub.prop(self, "keep_backups")

        row = box.row(align=True)
        row.prop(self, "archive_increments")
        sub = row.row(align=True)
        sub.enabled = self.archive_increments
        sub.prop(self, "keep_increments")

        box = col.box()
        box.label(text="Compression", icon="FILE_ARCHIVE")
        row = box.row(align=True)
        row.prop(self, "compression", text="")
        sub = row.row(align=True)
        sub.enabled = self.compression in {"DEFLATE", "BZIP2"}
        sub.prop(self, "compress_level")
        if self.compression != "STORE":
            box.label(text="Files that cannot be compressed further are stored as-is.",
                      icon="INFO")
        if self.compression == "LZMA":
            box.label(text="LZMA is much slower, but the only method that still gains")
            box.label(text="on large .blend files Blender already compressed.")

        box = col.box()
        box.label(text="Safety", icon="CHECKMARK")
        box.prop(self, "delete_source")
        sub = box.column()
        sub.enabled = self.delete_source
        sub.prop(self, "verify_archive")
        crc_row = sub.row()
        crc_row.enabled = self.verify_archive
        crc_row.prop(self, "verify_crc")
        if self.delete_source and not self.verify_archive:
            box.label(text="Originals will be deleted without verification.", icon="ERROR")

        box = col.box()
        box.label(text="Blender's Own Compression", icon="BLENDER")
        box.prop(self, "transcode")
        if self.transcode:
            if _transcoding_available():
                box.label(text="Versions are unwrapped before archiving: about half", icon="CHECKMARK")
                box.label(text="the archive size, working files left as they are.")
            else:
                box.label(text="Unavailable: this Blender has no zstandard module.", icon="ERROR")
                box.label(text="Tick the option below instead.")
        box.prop(self, "force_uncompressed")
        filepaths = _file_compression_pref()
        if filepaths is not None:
            state = "ON" if filepaths.use_file_compression else "OFF"
            box.label(text="Save & Load > Compress is currently %s." % state)

        box = col.box()
        box.label(text="Location", icon="FILE_FOLDER")
        row = box.row(align=True)
        row.prop(self, "use_subfolder")
        sub = row.row(align=True)
        sub.enabled = self.use_subfolder
        sub.prop(self, "subfolder_name", text="")

        box = col.box()
        box.label(text="Current File", icon="BLENDER")
        if bpy.data.filepath:
            box.label(text=os.path.basename(bpy.data.filepath))
            box.label(text="Archives in: %s" % (_archive_dir(bpy.data.filepath, self) or "."))
            # Be upfront about where the disk saving actually comes from.
            if _is_already_compressed(bpy.data.filepath):
                warn = box.column()
                warn.label(text="This file is still saved with Blender's own compression,",
                           icon="ERROR")
                warn.label(text="so its versions archive to about twice the size they need.")
                warn.operator(INCCOMP_OT_convert_uncompressed.bl_idname, icon="FILE_TICK")
            if _stale_part_files(bpy.data.filepath, self):
                box.label(text="An interrupted run left a .part file; it is discarded",
                          icon="INFO")
                box.label(text="automatically on the next run. Your archive is intact.")
        else:
            box.label(text="Unsaved file — nothing to archive yet.", icon="INFO")

        row = box.row(align=True)
        row.operator(INCCOMP_OT_scan.bl_idname, icon="VIEWZOOM")
        row.operator(INCCOMP_OT_archive_now.bl_idname, icon="FILE_ARCHIVE")
        row.operator(INCCOMP_OT_open_archive_folder.bl_idname, icon="FILE_FOLDER", text="")

        running = len([t for t in _THREADS if t.is_alive()])
        if running:
            box.label(text="Archiving in background (%d job(s))..." % running, icon="SORTTIME")
        if _LAST_REPORT["text"]:
            box.label(text="Last run: %s" % _LAST_REPORT["text"], icon="INFO")

        col.prop(self, "verbose")


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #

_CLASSES = (
    INCCOMP_VersionItem,
    IncrementalCompressorPreferences,
    INCCOMP_OT_archive_now,
    INCCOMP_OT_scan,
    INCCOMP_OT_convert_uncompressed,
    INCCOMP_OT_open_archive_folder,
    INCCOMP_OT_refresh_versions,
    INCCOMP_OT_restore_version,
    INCCOMP_OT_cancel,
    INCCOMP_OT_prune,
    INCCOMP_OT_delete_version,
    INCCOMP_OT_verify_archive,
    INCCOMP_OT_open_restored,
    INCCOMP_UL_versions,
    INCCOMP_PT_versions,
)


_HANDLERS = (
    ("save_pre", "incremental_compressor_save_pre", lambda: incremental_compressor_save_pre),
    ("save_post", "incremental_compressor_save_post", lambda: incremental_compressor_save_post),
    ("load_post", "incremental_compressor_load_post", lambda: incremental_compressor_load_post),
)


def _remove_stale_handlers():
    """Drop handlers left behind by a previous load of this module."""
    for attr, func_name, _getter in _HANDLERS:
        handlers = getattr(bpy.app.handlers, attr)
        for handler in list(handlers):
            if getattr(handler, "__name__", "") == func_name:
                handlers.remove(handler)


def register():
    _SHUTDOWN.clear()

    for cls in _CLASSES:
        bpy.utils.register_class(cls)

    bpy.types.WindowManager.incremental_compressor_versions = CollectionProperty(
        type=INCCOMP_VersionItem)
    bpy.types.WindowManager.incremental_compressor_index = IntProperty(
        name="Version", description="Archived version to restore", default=0)
    # Read-only slider used purely to draw a progress bar.
    bpy.types.WindowManager.incremental_compressor_progress = IntProperty(
        name="Progress", min=0, max=100, default=0, subtype="PERCENTAGE")

    _remove_stale_handlers()
    for attr, _func_name, getter in _HANDLERS:
        getattr(bpy.app.handlers, attr).append(getter())

    if not bpy.app.timers.is_registered(_drain_results):
        bpy.app.timers.register(_drain_results, first_interval=_TIMER_INTERVAL, persistent=True)

    prefs = _prefs()
    if prefs is not None and prefs.force_uncompressed:
        _apply_compression_preference(True)

    # bpy.data is restricted inside register(), so do the first scan on the
    # next tick. This also covers enabling the add-on with a file already open,
    # where load_post never fires.
    bpy.app.timers.register(_initial_refresh, first_interval=0.2)

    print("%s Registered. Automatic archiving is %s." % (
        LOG_PREFIX, "ON" if (_prefs() is None or _prefs().enabled) else "OFF"))


def unregister():
    _SHUTDOWN.set()
    _CANCEL.set()
    _restore_compression_preference()
    _PENDING_RESCAN.clear()
    _PENDING_SAVE["previous"] = ""
    _PENDING_SAVE["target"] = ""

    _remove_stale_handlers()

    if bpy.app.timers.is_registered(_drain_results):
        try:
            bpy.app.timers.unregister(_drain_results)
        except ValueError:
            pass

    # Give running jobs a brief chance to finish; they are daemon threads and
    # only touch the filesystem, so we never block the UI waiting on them.
    for thread in list(_THREADS):
        if thread.is_alive():
            thread.join(timeout=0.5)
    alive = [t for t in _THREADS if t.is_alive()]
    if alive:
        print("%s %d job(s) were still running and are being abandoned." % (LOG_PREFIX, len(alive)))
        print("%s Nothing is lost: the archive is only swapped in after a run "
              "verifies, and no original is deleted before that. The pass repeats "
              "on your next incremental save." % LOG_PREFIX)
    _THREADS.clear()

    for attr in ("incremental_compressor_versions", "incremental_compressor_index",
                 "incremental_compressor_progress"):
        if hasattr(bpy.types.WindowManager, attr):
            delattr(bpy.types.WindowManager, attr)
    _VERSION_CACHE["signature"] = ""
    _RESTORE_STATE.update({"busy": False, "last": "", "path": ""})

    for cls in reversed(_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass

    print("%s Unregistered." % LOG_PREFIX)


if __name__ == "__main__":
    register()
