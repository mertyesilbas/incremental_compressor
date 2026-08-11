"""
What happens when the storage misbehaves mid-job.

Faithful for the failures that matter on a removable drive: the destination
disappearing, going read-only, running out of room, and a source vanishing while
the batch is in flight. In every case the rule is the same — the archive that was
already on disk stays valid and no original is deleted.
"""
import os, stat, sys, shutil, tempfile, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import stub_bpy                                    # noqa: F401
from stub_bpy import default_prefs
import incremental_compressor as ic

root = tempfile.mkdtemp(prefix="inccomp_io_")
prefs = default_prefs(keep_increments=0, keep_backups=0, compression="STORE", transcode=False)

def settings(**over):
    base = {"compression": ic._compression_settings(prefs), "smart": True, "transcode": False,
            "verify": True, "verify_crc": True, "delete_source": True}
    base.update(over)
    return base

def make_project(name, entries=3, victim_kb=64):
    """
    A project with P.blend already partly archived and P1.blend open.

    The pass under test therefore has to append to an existing archive — the
    case where an interruption could do real damage.
    """
    work = os.path.join(root, name)
    os.makedirs(work)
    archive = os.path.join(work, "P.blend.zip")     # one archive per version
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for i in range(1, entries + 1):
            zf.writestr("P.blend%d" % i, b"BLENDER" + (b"old %d " % i) * 2000)
    for label in ("P.blend", "P1.blend"):
        with open(os.path.join(work, label), "wb") as f:
            f.write((b"BLENDER" + os.urandom(40)) * (victim_kb * 20))
    return work, archive, os.path.join(work, "P1.blend")

def assert_unharmed(archive, snapshot, sources, label, allow_scratch=False):
    assert open(archive, "rb").read() == snapshot, "%s: archive was modified" % label
    with zipfile.ZipFile(archive) as zf:
        assert zf.testzip() is None, "%s: archive corrupt" % label
    for path in sources:
        assert os.path.isfile(path), "%s: source %s was deleted" % (label, os.path.basename(path))
    leftovers = [n for n in os.listdir(os.path.dirname(archive)) if n.endswith(".part")]
    if not allow_scratch:
        assert not leftovers, "%s: scratch file left behind: %r" % (label, leftovers)
    return leftovers

print("=== 1. the drive disappears mid-job (destination folder goes away) ===")
work, archive, current = make_project("vanish")
snapshot = open(archive, "rb").read()
candidates = ic._collect_candidates(current, prefs)
holding = os.path.join(root, "vanish_moved")

# Rename the whole folder the moment the archive copy exists: an open handle
# survives on POSIX, but the final atomic swap has nowhere to land.
real_replace = ic._replace_with_retry
def replace_after_yank(source, target, attempts=5):
    os.rename(work, holding)
    return real_replace(source, target, attempts)
ic._replace_with_retry = replace_after_yank
report = ic._archive_worker({archive: candidates}, settings())
ic._replace_with_retry = real_replace
os.rename(holding, work)

print("  error:", report["error"])
assert report["error"], "a vanished destination must be reported as an error"
assert not report["deleted"], "nothing may be deleted when the swap failed"
assert not report["archived"]
# A drive that is gone cannot be tidied up, so the scratch file is expected here.
leftovers = assert_unharmed(archive, snapshot, candidates, "vanished drive", allow_scratch=True)
print("  archive untouched, sources intact; scratch left on the drive:", leftovers)
removed, freed = ic._sweep_stale_parts(current, prefs)
print("  once the drive is back, the sweep reclaims %d file(s), %s" % (removed, ic._fmt_size(freed)))
assert removed == len(leftovers) and not [
    n for n in os.listdir(work) if n.endswith(".part")]

print("\n=== 2. the destination is read-only ===")
work, archive, current = make_project("readonly")
snapshot = open(archive, "rb").read()
candidates = ic._collect_candidates(current, prefs)
mode = os.stat(work).st_mode
os.chmod(work, stat.S_IRUSR | stat.S_IXUSR)
try:
    report = ic._archive_worker({archive: candidates}, settings())
finally:
    os.chmod(work, mode)
print("  error:", report["error"])
assert report["error"], "a read-only destination must fail loudly"
assert not report["deleted"]
assert_unharmed(archive, snapshot, candidates, "read-only")
print("  archive untouched, sources intact")

print("\n=== 3. not enough free space ===")
work, archive, current = make_project("nospace")
snapshot = open(archive, "rb").read()
candidates = ic._collect_candidates(current, prefs)
real_usage = shutil.disk_usage
shutil.disk_usage = lambda path: type("U", (), {"total": 1 << 40, "used": 1 << 40, "free": 4096})()
try:
    report = ic._archive_worker({archive: candidates}, settings())
finally:
    shutil.disk_usage = real_usage
print("  error:", report["error"])
assert report["error"] and "free space" in report["error"], report["error"]
assert not report["deleted"], "a refused run must not delete anything"
assert_unharmed(archive, snapshot, candidates, "disk full")
print("  refused before writing anything")

print("\n=== 4. one source vanishes while the batch runs ===")
work, archive, current = make_project("partial")
extra = os.path.join(work, "P0.blend")
shutil.copyfile(os.path.join(work, "P.blend"), extra)
candidates = ic._collect_candidates(current, prefs)
assert len(candidates) >= 2, candidates
doomed = candidates[0]
real_open = ic._open_decompressed
def vanish_first(path):
    if path == candidates[1] and os.path.exists(doomed):
        os.remove(doomed)                    # disappears after the batch started
    return real_open(path)
ic._open_decompressed = vanish_first
report = ic._archive_worker({archive: candidates}, settings(transcode=True))
ic._open_decompressed = real_open
print("  archived:", len(report["archived"]), "failed:", len(report["failed"]),
      "error:", report["error"])
assert report["error"] is None, "one missing file must not abort the batch"
assert len(report["archived"]) >= 1, "the readable files still get archived"
with zipfile.ZipFile(archive) as zf:
    assert zf.testzip() is None
for path in report["deleted"]:
    assert not os.path.exists(path)
print("  the rest of the batch completed, archive valid")

print("\n=== 5. the archive on disk is damaged ===")
work, archive, current = make_project("corrupt")
candidates = ic._collect_candidates(current, prefs)
# Truncation is what a half-finished write leaves behind, and it destroys the
# central directory. zipfile in append mode would bolt a second archive on and
# push the older entries out of sight, so the add-on must refuse to append.
with open(archive, "r+b") as f:
    f.truncate(os.path.getsize(archive) // 2)
broken = open(archive, "rb").read()
assert ic._archive_is_usable(archive) is False
report = ic._archive_worker({archive: candidates}, settings())
written_to = report["archives"][0]
print("  wrote to:", os.path.basename(written_to),
      "| started a new part:", report.get("archive_was_broken"))
assert written_to != archive, "a damaged archive must not be appended to"
assert report.get("archive_was_broken")
assert report["error"] is None and report["archived"], "the new work still gets archived"
assert open(archive, "rb").read() == broken, "the damaged file must be left for recovery"
with zipfile.ZipFile(written_to) as zf:
    assert zf.testzip() is None
print("  damaged file preserved untouched, new versions went to a fresh part")

print("\n=== 6. Check Archive finds a damaged entry ===")
work, archive, current = make_project("verify", entries=4)
with zipfile.ZipFile(archive) as zf:
    target = zf.infolist()[2]
with open(archive, "r+b") as f:                 # scribble inside one entry's data
    f.seek(target.header_offset + 40)
    f.write(b"\xff" * 64)
ic._verify_archive_worker([archive])
report = ic._RESULTS.get_nowait()
summary = ic._print_report(report)
print(" ", summary)
assert report["bad"], "the damaged entry must be reported"
assert report["checked"] >= 3
print("  reported %d bad of %d checked" % (len(report["bad"]), report["checked"]))

shutil.rmtree(root, ignore_errors=True)
print("\nIO FAILURES: ALL CHECKS PASSED")
