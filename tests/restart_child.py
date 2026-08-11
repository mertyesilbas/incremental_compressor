"""Next session: the add-on should tidy up the interrupted run by itself."""
import os, sys, shutil
import bpy, addon_utils
SRC=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),"incremental_compressor")
MODULE="bl_ext.user_default.incremental_compressor"
W=sys.argv[-1]
dest=os.path.join(bpy.utils.user_resource('EXTENSIONS', path="user_default", create=True),"incremental_compressor")
shutil.rmtree(dest, ignore_errors=True); shutil.copytree(SRC, dest, ignore=shutil.ignore_patterns("__pycache__"))
addon_utils.enable(MODULE, default_set=True, persistent=True)
mod=sys.modules[MODULE]
# Open the project so the add-on knows which folder it is looking at, exactly
# as it would when the user reopens their file.
# Reopening the project is what a real user does after restarting Blender.
bpy.ops.wm.open_mainfile(filepath=os.path.join(W,"Proj1.blend"))
print("acilan dosya:", bpy.data.filepath)
prefs=bpy.context.preferences.addons[MODULE].preferences
mod._initial_refresh()
print("SONUC: son rapor ->", mod._LAST_REPORT["text"] or "(bos)")
