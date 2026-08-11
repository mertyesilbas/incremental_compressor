"""End-to-end behaviour inside a real Blender: triggers, bursts, unwrapping, restore."""
import os, sys, shutil, zipfile
import bpy, addon_utils

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(PROJECT, "incremental_compressor")
MODULE = "bl_ext.user_default.incremental_compressor"

def hr(t): print("\n=== %s ===" % t, flush=True)
def magic(p): return "zstd" if open(p, "rb").read(4) == b"\x28\xb5\x2f\xfd" else "RAW"
def blends(w): return sorted(n for n in os.listdir(w) if n.endswith(".blend"))
def archives(w):
    return sorted(n for n in os.listdir(w) if n.endswith(".zip"))
def entries(archive):
    with zipfile.ZipFile(archive) as z:
        return sorted(z.namelist())

dest = os.path.join(bpy.utils.user_resource('EXTENSIONS', path="user_default", create=True),
                    "incremental_compressor")
shutil.rmtree(dest, ignore_errors=True)
shutil.copytree(SRC, dest, ignore=shutil.ignore_patterns("__pycache__"))

# Blender's own default differs by version (4.2 ships it off, 5.1 on), so the
# test is that enabling the add-on does not move it, whatever it happens to be.
compress_before = bpy.context.preferences.filepaths.use_file_compression
addon_utils.enable(MODULE, default_set=True, persistent=True)
mod = sys.modules[MODULE]
prefs = bpy.context.preferences.addons[MODULE].preferences
prefs.delay_seconds = 0

hr("defaults")
print("trigger=%s keep_inc=%d keep_bak=%d method=%s transcode=%s force_uncompressed=%s" % (
    prefs.trigger_mode, prefs.keep_increments, prefs.keep_backups, prefs.compression,
    prefs.transcode, prefs.force_uncompressed))
assert prefs.trigger_mode == "INCREMENTAL"
assert prefs.transcode is True and prefs.force_uncompressed is False
assert mod._transcoding_available(), "Blender ships zstandard"
print("Blender's Compress setting: %s before, %s after enabling" % (
    compress_before, bpy.context.preferences.filepaths.use_file_compression))
assert bpy.context.preferences.filepaths.use_file_compression == compress_before, \
    "the add-on must leave Blender's Compress setting alone by default"

hr("handlers and sidebar are registered")
names = [getattr(h, "__name__", "") for h in bpy.app.handlers.save_post]
assert "incremental_compressor_save_post" in names
assert [getattr(h, "__name__", "") for h in bpy.app.handlers.save_pre]
panel = bpy.types.INCCOMP_PT_versions
assert (panel.bl_space_type, panel.bl_region_type, panel.bl_category) == (
    "VIEW_3D", "UI", "Incremental Compressor")
print("save_pre/save_post/load_post installed; sidebar tab %r" % panel.bl_category)

scheduled = []
bpy.app.timers.register = lambda fn, first_interval=0.0, persistent=False: scheduled.append(fn)
def settle():
    for _ in range(50):
        for t in list(mod._THREADS):
            t.join(timeout=300)
        while scheduled:
            scheduled.pop(0)()
        mod._drain_results()
        if not mod._THREADS and not mod._PENDING_RESCAN and mod._RESULTS.empty():
            return
def fired():
    return bool(scheduled)

work = "/tmp/inccomp_blender_test"
shutil.rmtree(work, ignore_errors=True)
os.makedirs(work)

hr("only incremental saves trigger")
bpy.ops.mesh.primitive_monkey_add()
bpy.ops.wm.save_as_mainfile(filepath=os.path.join(work, "Shot.blend"))
assert not fired(), "first Save As must not trigger"
bpy.ops.wm.save_mainfile()
assert not fired(), "plain Ctrl+S must not trigger"
bpy.ops.wm.save_mainfile(incremental=True)
assert fired(), "Save Incremental must trigger"
settle()
print("Ctrl+S ignored, Save Incremental honoured ->", blends(work))

bpy.ops.wm.save_as_mainfile(filepath=os.path.join(work, "unrelated.blend"))
assert not fired(), "unrelated Save As must not trigger"
bpy.ops.wm.open_mainfile(filepath=os.path.join(work, "Shot1.blend"))
scheduled.clear()

hr("a burst of saves loses nothing")
for _ in range(6):
    bpy.ops.mesh.primitive_cube_add()
    bpy.ops.wm.save_mainfile(incremental=True)
print("scheduled passes:", len(scheduled))
started = 0
while scheduled:
    before = len(mod._THREADS)
    scheduled.pop(0)()
    started += len(mod._THREADS) > before
print("jobs started immediately: %d, queued: %d" % (started, len(mod._PENDING_RESCAN)))
settle()
print("loose:", blends(work))
print("archives:", archives(work))
assert blends(work) == ["Shot7.blend", "unrelated.blend"], blends(work)
# One archive per version, each named after the version it holds.
for n in ("", "1", "2", "3", "4", "5", "6"):
    name = "Shot%s.blend.zip" % n
    assert name in archives(work), "%s missing" % name
    assert "Shot%s.blend" % n in entries(os.path.join(work, name))
assert "Shot7.blend.zip" not in archives(work), "the open version is not archived"
assert not mod._PENDING_RESCAN

hr("entries are unwrapped .blend files")
archive = os.path.join(work, "Shot2.blend.zip")
with zipfile.ZipFile(archive) as z:
    info = z.infolist()[0]
    assert z.open(info).read(7) == b"BLENDER", "entry should be a raw .blend"
    assert z.testzip() is None
print("archive holds decompressed .blend data, CRCs valid")

hr("the sidebar lists them and restores exactly one")
bpy.ops.incremental_compressor.refresh_versions()
wm = bpy.context.window_manager
labels = [v.label for v in wm.incremental_compressor_versions]
print("listed:", labels)
assert "Shot2.blend" in labels
wm.incremental_compressor_index = labels.index("Shot2.blend")
before = set(os.listdir(work))
assert bpy.ops.incremental_compressor.restore_version() == {"FINISHED"}
settle()
new = sorted(set(os.listdir(work)) - before)
print("extracted:", new)
assert new == ["Shot2.blend"], new

bpy.ops.wm.open_mainfile(filepath=os.path.join(work, "Shot2.blend"))
print("restored version opens with %d objects" % len(bpy.data.objects))
assert len(bpy.data.objects) > 0

hr("restoring again never overwrites")
wm = bpy.context.window_manager
bpy.ops.incremental_compressor.refresh_versions()
labels = [v.label for v in wm.incremental_compressor_versions]
wm.incremental_compressor_index = labels.index("Shot2.blend")
bpy.ops.incremental_compressor.restore_version()
settle()
again = sorted(n for n in os.listdir(work) if n.startswith("Shot2"))
print("Shot2 files:", again)
assert any("restored" in n for n in again)

hr("disable leaves nothing behind")
addon_utils.disable(MODULE, default_set=True)
assert not [h for h in bpy.app.handlers.save_post
            if getattr(h, "__name__", "") == "incremental_compressor_save_post"]
addon_utils.enable(MODULE, default_set=True)
assert len([h for h in bpy.app.handlers.save_post
            if getattr(h, "__name__", "") == "incremental_compressor_save_post"]) == 1
addon_utils.disable(MODULE, default_set=True)
print("handlers removed on disable, no duplicates on re-enable")

shutil.rmtree(work, ignore_errors=True)
print("\nBLENDER E2E: ALL CHECKS PASSED")
