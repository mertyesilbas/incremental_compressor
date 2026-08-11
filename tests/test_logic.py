"""Discovery, retention and archive-writing logic, without Blender."""
import os, sys, shutil, tempfile, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import stub_bpy                                    # noqa: F401  (installs the fake bpy)
from stub_bpy import default_prefs
import incremental_compressor as ic

root = tempfile.mkdtemp(prefix="inccomp_logic_")
proj = os.path.join(root, "proj")
os.makedirs(proj)

def make(name, size_kb=64, offset=0):
    path = os.path.join(proj, name)
    with open(path, "wb") as f:
        f.write((b"BLENDER-v500RENDdata\x00\x01\x02" * (size_kb * 40))[:size_kb * 1024])
    os.utime(path, (1700000000 + offset, 1700000000 + offset))
    return path

def base_settings(prefs, **over):
    settings = {
        "compression": ic._compression_settings(prefs),
        "smart": prefs.compression != "STORE",
        "transcode": False,
        "verify": True, "verify_crc": True, "delete_source": True,
    }
    settings.update(over)
    return settings

def archive_all(current, prefs, **over):
    """Run a full pass the way _start_job would, and return the report."""
    files = ic._collect_candidates(current, prefs)
    return ic._archive_worker(ic._group_by_archive(files, prefs), base_settings(prefs, **over)), files

print("=== incremental save detection ===")
cases = [
    ("/p/Project.blend",  "/p/Project1.blend", True,  "Blender's Save Incremental"),
    ("/p/Project1.blend", "/p/Project2.blend", True,  "chain continues"),
    ("/p/shot_v004.blend", "/p/shot_v005.blend", True, "hand-bumped number"),
    ("/p/Project1.blend", "/p/Project1.blend", False, "plain Ctrl+S"),
    ("/p/Project2.blend", "/p/final.blend",    False, "unrelated Save As"),
    ("/p/Project2.blend", "/p/Project1.blend", False, "going backwards"),
    ("",                  "/p/Project.blend",  False, "first ever save"),
    ("/a/Project1.blend", "/b/Project2.blend", False, "different folder"),
]
for previous, target, expected, why in cases:
    got = ic._is_incremental_save(previous, target)
    print("  %-38s -> %-5s  (%s)" % ("%s -> %s" % (
        os.path.basename(previous) or "(none)", os.path.basename(target)), got, why))
    assert got is expected, why

print("\n=== the unnumbered original counts as version 0 ===")
for name in ("Project.blend", "Project1.blend", "Project2.blend", "Project3.blend"):
    make(name)
prefs = default_prefs()
older = ic._list_increments(os.path.join(proj, "Project3.blend"))
print("  older than Project3:", [os.path.basename(p) for p in older])
assert [os.path.basename(p) for p in older] == [
    "Project2.blend", "Project1.blend", "Project.blend"]

print("\n=== newer versions are never touched ===")
older = ic._list_increments(os.path.join(proj, "Project1.blend"))
print("  older than Project1:", [os.path.basename(p) for p in older])
assert [os.path.basename(p) for p in older] == ["Project.blend"]

print("\n=== retention ===")
make("Project3.blend1"); make("Project3.blend2"); make("Project3.blend3")
current = os.path.join(proj, "Project3.blend")
for keep_inc, keep_bak, expected in (
        (0, 1, ["Project.blend", "Project1.blend", "Project2.blend",
                "Project3.blend2", "Project3.blend3"]),
        (1, 1, ["Project.blend", "Project1.blend", "Project3.blend2", "Project3.blend3"]),
        (9, 0, ["Project3.blend1", "Project3.blend2", "Project3.blend3"])):
    p = default_prefs(keep_increments=keep_inc, keep_backups=keep_bak)
    got = sorted(os.path.basename(x) for x in ic._collect_candidates(current, p))
    print("  keep_inc=%d keep_bak=%d -> %s" % (keep_inc, keep_bak, got))
    assert got == sorted(expected), (got, expected)
    assert "Project3.blend" not in got, "the open file must never be archived"

print("\n=== one archive per version, named after it ===")
for name, expected in (("shot_v005.blend", "shot_v005.blend.zip"),
                       ("Project2.blend", "Project2.blend.zip"),
                       ("scene.blend", "scene.blend.zip"),
                       # a version's rolling backups belong with that version
                       ("Project2.blend1", "Project2.blend.zip"),
                       ("Project2.blend12", "Project2.blend.zip")):
    got = os.path.basename(ic._archive_path_for("/p/%s" % name, default_prefs()))
    print("  %-22s -> %s" % (name, got))
    assert got == expected, (name, got, expected)

print("\n=== candidates are split across per-version archives ===")
groups = ic._group_by_archive(
    ["/p/Project.blend", "/p/Project.blend1", "/p/Project1.blend", "/p/Project1.blend1"],
    default_prefs())
for archive, paths in sorted(groups.items()):
    print("  %-24s <- %s" % (os.path.basename(archive),
                             [os.path.basename(x) for x in paths]))
assert len(groups) == 2, groups
assert all(len(v) == 2 for v in groups.values())

print("\n=== unrelated projects in the same folder are not mixed up ===")
prefs_p = default_prefs()
assert ic._project_key("/p/Project7.blend", prefs_p) == ic._project_key("/p/Project2.blend", prefs_p)
assert ic._project_key("/p/Project7.blend", prefs_p) != ic._project_key("/p/Character2.blend", prefs_p)

print("\n=== a pass writes one archive per version ===")
prefs = default_prefs(keep_increments=0, keep_backups=1)
report, candidates = archive_all(current, prefs)
assert report["error"] is None, report["error"]
assert len(report["deleted"]) == len(candidates)
for path in candidates:
    assert not os.path.exists(path)
assert os.path.exists(current), "the open file survives"
written = sorted(n for n in os.listdir(proj) if n.endswith(".zip"))
print("  archives written:", written)
assert written == ["Project.blend.zip", "Project1.blend.zip", "Project2.blend.zip",
                   "Project3.blend.zip"], written
for name in written:
    zf = zipfile.ZipFile(os.path.join(proj, name))
    assert zf.testzip() is None
    print("    %-22s %s" % (name, sorted(zf.namelist())))
# a version and its own backups travel together, under their real names
assert sorted(zipfile.ZipFile(os.path.join(proj, "Project3.blend.zip")).namelist()) == [
    "Project3.blend2", "Project3.blend3"]

print("\n=== a later pass only touches the versions it archives ===")
before = {n: open(os.path.join(proj, n), "rb").read() for n in written}
make("Project4.blend"); make("Project5.blend")
current2 = os.path.join(proj, "Project5.blend")
report2, involved = archive_all(current2, prefs)
assert report2["error"] is None
touched = {os.path.basename(ic._archive_path_for(p, prefs)) for p in involved}
print("  this pass wrote:", sorted(touched))
# Project3's archive is legitimately extended: it already held that version's
# backups, and now the version itself joins them.
assert "Project3.blend.zip" in touched
for name, blob in before.items():
    if name in touched:
        continue
    assert open(os.path.join(proj, name), "rb").read() == blob, \
        "%s was rewritten even though this pass did not archive that version" % name
print("  left byte-identical:", sorted(set(before) - touched))
assert sorted(zipfile.ZipFile(os.path.join(proj, "Project3.blend.zip")).namelist()) == [
    "Project3.blend", "Project3.blend1", "Project3.blend2", "Project3.blend3"]
print("  now present:", sorted(n for n in os.listdir(proj) if n.endswith(".zip")))

print("\n=== already-compressed files below the threshold are stored ===")
small = os.path.join(proj, "small.blend")
open(small, "wb").write(b"\x28\xb5\x2f\xfd" + os.urandom(200000))
big = os.path.join(proj, "big.blend")
open(big, "wb").write(b"\x28\xb5\x2f\xfd" + os.urandom(9 * 1024 * 1024))
assert ic._entry_compression(small, zipfile.ZIP_LZMA, None, True)[0] == zipfile.ZIP_STORED
assert ic._entry_compression(big, zipfile.ZIP_LZMA, None, True)[0] == zipfile.ZIP_LZMA
raw = os.path.join(proj, "raw.blend")
open(raw, "wb").write(b"BLENDER" + b"DATA\x00" * 40000)
assert ic._entry_compression(raw, zipfile.ZIP_LZMA, None, True)[0] == zipfile.ZIP_LZMA
print("  small compressed -> STORE, large compressed -> LZMA, raw -> LZMA")

print("\n=== unsaved file is a no-op ===")
started, message = ic._start_job("", default_prefs())
print(" ", started, message)
assert started is False

shutil.rmtree(root)
print("\nLOGIC: ALL CHECKS PASSED")
