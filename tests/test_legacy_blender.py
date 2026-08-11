"""
The legacy add-on path, for Blender versions with no extensions system.

There the module is installed under scripts/addons and loaded by its plain name,
`bl_info` supplies the metadata, there is no `zstandard` in some builds and no
`save_mainfile(incremental=True)` before 4.2 — so archiving has to be reachable
through a hand-numbered Save As instead.
"""
import os, sys, shutil, zipfile
import bpy, addon_utils

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(PROJECT, "incremental_compressor")
MODULE = "incremental_compressor"

def hr(t): print("\n=== %s ===" % t, flush=True)

scripts = bpy.utils.user_resource('SCRIPTS', path="addons", create=True)
dest = os.path.join(scripts, MODULE)
shutil.rmtree(dest, ignore_errors=True)
shutil.copytree(SRC, dest, ignore=shutil.ignore_patterns("__pycache__"))
# Dropping files into scripts/addons at runtime does not put them on sys.path;
# Blender only picks that up on a rescan.
bpy.utils.refresh_script_paths()

print("Blender %s, Python %s" % (bpy.app.version_string, sys.version.split()[0]))
print("installed as a legacy add-on at:", dest)

hr("bl_info is what identifies it here")
info = [m.bl_info for m in addon_utils.modules() if m.__name__ == MODULE]
assert info, "the add-on was not discovered in scripts/addons"
print("name=%r category=%r blender>=%s" % (
    info[0].get("name"), info[0].get("category"), info[0].get("blender")))
assert info[0]["category"] == "System"

hr("it enables")
ok = addon_utils.enable(MODULE, default_set=True, persistent=True)
assert ok is not None, "the add-on failed to enable"
mod = sys.modules[MODULE]
print("ADDON_ID =", mod.ADDON_ID)
assert mod.ADDON_ID == MODULE, "outside the extensions namespace it is the plain module name"
prefs = bpy.context.preferences.addons[MODULE].preferences
assert mod._prefs() is not None, "preferences must resolve under the legacy name"
prefs.delay_seconds = 0
print("trigger=%s keep_inc=%d method=%s transcode=%s (available=%s)" % (
    prefs.trigger_mode, prefs.keep_increments, prefs.compression,
    prefs.transcode, mod._transcoding_available()))

hr("handlers and the sidebar panel exist")
names = [getattr(h, "__name__", "") for h in bpy.app.handlers.save_post]
assert "incremental_compressor_save_post" in names
assert hasattr(bpy.types, "INCCOMP_PT_versions")
print("save_post:", names)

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

work = "/tmp/inccomp_legacy"
shutil.rmtree(work, ignore_errors=True)
os.makedirs(work)

hr("a hand-numbered Save As is the trigger on old Blender")
has_incremental = "incremental" in [
    p.identifier for p in bpy.ops.wm.save_mainfile.get_rna_type().properties]
print("this build has Save Incremental:", has_incremental)

bpy.ops.mesh.primitive_monkey_add()
bpy.ops.wm.save_as_mainfile(filepath=os.path.join(work, "shot_v001.blend"))
scheduled.clear()
bpy.ops.wm.save_mainfile()
assert not scheduled, "plain Ctrl+S must not trigger"

bpy.ops.mesh.primitive_cube_add()
bpy.ops.wm.save_as_mainfile(filepath=os.path.join(work, "shot_v002.blend"))
assert scheduled, "bumping the number by hand must trigger"
settle()
print("on disk:", sorted(n for n in os.listdir(work) if n.endswith(".blend")))

archive = os.path.join(work, "shot_v001.blend.zip")
assert os.path.isfile(archive), "an archive named after the version should exist"
with zipfile.ZipFile(archive) as zf:
    assert zf.testzip() is None
    stored = sorted(zf.namelist())
print("archived:", stored)
assert "shot_v001.blend" in stored
assert not os.path.exists(os.path.join(work, "shot_v001.blend")), "the old version was removed"

hr("the sidebar lists and restores")
bpy.ops.incremental_compressor.refresh_versions()
wm = bpy.context.window_manager
labels = [v.label for v in wm.incremental_compressor_versions]
print("listed:", labels)
assert "shot_v001.blend" in labels
wm.incremental_compressor_index = labels.index("shot_v001.blend")
before = set(os.listdir(work))
assert bpy.ops.incremental_compressor.restore_version() == {"FINISHED"}
settle()
new = sorted(set(os.listdir(work)) - before)
print("restored:", new)
assert new == ["shot_v001.blend"]
bpy.ops.wm.open_mainfile(filepath=os.path.join(work, "shot_v001.blend"))
print("it opens, %d objects" % len(bpy.data.objects))
assert len(bpy.data.objects) > 0

hr("disabling cleans up")
addon_utils.disable(MODULE, default_set=True)
assert "incremental_compressor_save_post" not in [
    getattr(h, "__name__", "") for h in bpy.app.handlers.save_post]

shutil.rmtree(work, ignore_errors=True)
shutil.rmtree(dest, ignore_errors=True)
print("\nLEGACY: ALL CHECKS PASSED")
