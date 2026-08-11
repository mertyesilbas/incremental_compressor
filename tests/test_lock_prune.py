"""Cross-process lock, retention rules and pruning, without Blender."""
import os, sys, shutil, subprocess, tempfile, time, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import stub_bpy                                    # noqa: F401
from stub_bpy import default_prefs
import incremental_compressor as ic

root = tempfile.mkdtemp(prefix="inccomp_lock_")

print("=== the lock is exclusive ===")
archive = os.path.join(root, "a.zip")
first = ic._ArchiveLock(archive)
assert first.acquire(timeout=0.5) is True
print("  first holder acquired:", os.path.basename(first.path))
second = ic._ArchiveLock(archive)
t0 = time.time()
assert second.acquire(timeout=1.0) is False, "a second holder must be refused"
print("  second holder refused after %.1fs" % (time.time() - t0))
first.release()
assert not os.path.exists(first.path), "releasing removes the lock file"
assert second.acquire(timeout=0.5) is True, "the lock is reusable once released"
second.release()
print("  released cleanly")

print("\n=== a lock left by a dead process goes stale ===")
stale = ic._ArchiveLock(archive)
assert stale.acquire()
old = time.time() - (ic._ArchiveLock.STALE_AFTER + 60)
os.utime(stale.path, (old, old))
taker = ic._ArchiveLock(archive)
assert taker.acquire(timeout=0.5) is True, "a stale lock must be taken over"
taker.release()
print("  stale lock taken over")

print("\n=== a second process cannot archive the same project ===")
work = os.path.join(root, "proj")
os.makedirs(work)
def mk(name, kb=64):
    p = os.path.join(work, name)
    open(p, "wb").write((b"BLENDER" + os.urandom(48)) * (kb * 18))
    return p
mk("P.blend"); current = mk("P1.blend")
prefs = default_prefs(keep_increments=0, keep_backups=0, compression="STORE")
held = ic._ArchiveLock(ic._archive_path_for(os.path.join(work, "P.blend"), prefs))
assert held.acquire()
settings = {"compression": ic._compression_settings(prefs), "smart": True, "transcode": False,
            "verify": True, "verify_crc": True, "delete_source": True}
candidates = ic._collect_candidates(current, prefs)
report = ic._archive_worker(ic._group_by_archive(candidates, prefs), settings)
print(" ", report["error"])
assert report["error"] and "another Blender instance" in report["error"]
assert os.path.isfile(os.path.join(work, "P.blend")), "a blocked pass must not delete anything"
assert not report["deleted"]
held.release()
report = ic._archive_worker(
    ic._group_by_archive(ic._collect_candidates(current, prefs), prefs), settings)
assert report["error"] is None and report["deleted"], "it works once the lock is free"
print("  blocked while held, succeeded once free")

print("\n=== retention rules ===")
def version(day, hour, name="v.blend", packed=1000):
    return {"when": "2026-08-%02d %02d:00" % (day, hour), "label": name, "packed_size": packed,
            "arcname": "%02d%02d_%s" % (day, hour, name), "archive": "x.zip", "raw_size": packed}

today = time.strftime("%Y-%m-%d")
recent = [{"when": time.strftime("%Y-%m-%d %H:%M"), "label": "now.blend", "packed_size": 10,
           "arcname": "now", "archive": "x.zip", "raw_size": 10}]
old = [version(1, h) for h in range(5)] + [version(2, h) for h in range(3)]
prefs = default_prefs(prune_enabled=True, prune_keep_days=1, prune_keep_per_day=1)
doomed = ic._versions_to_prune(recent + old, prefs)
labels = sorted(v["arcname"] for v in doomed)
print("  keep 1/day beyond 1 day -> dropping %d of %d" % (len(doomed), len(recent + old)))
assert len(doomed) == 6, doomed          # 5 from day 1 and 3 from day 2, minus one each
assert all(v["arcname"] != "now" for v in doomed), "recent versions are kept"

prefs_off = default_prefs(prune_enabled=False)
assert ic._versions_to_prune(recent + old, prefs_off) == [], "disabled means never prune"
prefs_wide = default_prefs(prune_enabled=True, prune_keep_days=3650, prune_keep_per_day=1)
assert ic._versions_to_prune(recent + old, prefs_wide) == [], "inside the window means keep"
print("  disabled and wide windows keep everything")

print("\n=== pruning rewrites the archive safely ===")
arc = os.path.join(root, "prune.zip")
with zipfile.ZipFile(arc, "w", zipfile.ZIP_DEFLATED) as zf:
    for i in range(6):
        zf.writestr("20260801-0%d0000_V%d.blend" % (i, i), b"BLENDER" + (b"payload%d" % i) * 2000)
before_size = os.path.getsize(arc)
drop = {arc: {"20260801-010000_V1.blend", "20260801-030000_V3.blend"}}
ic._prune_worker(drop, (zipfile.ZIP_DEFLATED, 9))
report = ic._RESULTS.get_nowait()
print(" ", ic._print_report(report))
assert report["error"] is None
with zipfile.ZipFile(arc) as zf:
    names = zf.namelist()
    assert zf.testzip() is None
    assert len(names) == 4, names
    assert not any("V1.blend" in n or "V3.blend" in n for n in names)
assert os.path.getsize(arc) < before_size
assert not os.path.exists(arc + ".part")
print("  4 of 6 entries kept, archive valid, no scratch left")

print("\n=== a cancelled prune leaves the archive alone ===")
with zipfile.ZipFile(arc, "r") as zf:
    intact = zf.namelist()
snapshot = open(arc, "rb").read()
ic._CANCEL.set()
ic._prune_worker({arc: {names[0]}}, (zipfile.ZIP_DEFLATED, 9))
report = ic._RESULTS.get_nowait()
ic._CANCEL.clear()
print("  error:", report["error"])
assert open(arc, "rb").read() == snapshot, "a cancelled prune must change nothing"
assert not os.path.exists(arc + ".part")
print("  archive byte-identical")

shutil.rmtree(root)
print("\nLOCK + PRUNE: ALL CHECKS PASSED")
