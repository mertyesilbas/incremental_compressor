"""Start a long archiving job, then let Blender exit while it runs."""
import os, sys, shutil, time
import bpy, addon_utils

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "incremental_compressor")
MODULE = "bl_ext.user_default.incremental_compressor"
WORK = sys.argv[-2]
MODE = sys.argv[-1]          # "graceful" | "return" | "hang"

ext_root = bpy.utils.user_resource('EXTENSIONS', path="user_default", create=True)
dest = os.path.join(ext_root, "incremental_compressor")
shutil.rmtree(dest, ignore_errors=True)
shutil.copytree(SRC, dest, ignore=shutil.ignore_patterns("__pycache__"))
addon_utils.enable(MODULE, default_set=True, persistent=True)
mod = sys.modules[MODULE]
prefs = bpy.context.preferences.addons[MODULE].preferences
prefs.compression = "LZMA"
prefs.delay_seconds = 0
prefs.transcode = False          # keep the payload incompressible on purpose

scheduled = []
bpy.app.timers.register = lambda fn, first_interval=0.0, persistent=False: scheduled.append(fn)

# A stale version big enough that LZMA needs many seconds.
os.makedirs(WORK, exist_ok=True)
victim = os.path.join(WORK, "Proj.blend")
with open(victim, "wb") as f:
    f.write(b"BLENDER-v500" + os.urandom(48 * 1024 * 1024))
# The current version must be a real .blend so the next session can open it.
current = os.path.join(WORK, "Proj1.blend")
bpy.ops.mesh.primitive_monkey_add()
bpy.ops.wm.save_as_mainfile(filepath=current)
scheduled.clear()

# A pre-existing archive, so the run has something to protect.
import zipfile
archive = os.path.join(WORK, "Proj_archive.zip")
with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
    for i in range(3):
        z.writestr("earlier_%d.blend" % i, ("BLENDER old version %d " % i) * 4000)
before = open(archive, "rb").read()
open(os.path.join(WORK, "archive.sha"), "wb").write(before)
print("archive seeded: %d bytes, %d entries" % (len(before), 3), flush=True)

started, message = mod._start_job(current, prefs, manual=True)
print("job started:", started, message, flush=True)
time.sleep(2.0)                  # let it get well into writing the .part
print("mid-job listing:", sorted(os.listdir(WORK)), flush=True)
print("MODE=%s -> leaving Blender now" % MODE, flush=True)
sys.stdout.flush()

if MODE == "graceful":
    bpy.ops.wm.quit_blender()    # what the File > Quit menu does
elif MODE == "hang":
    time.sleep(180)              # stay alive so an external signal can land
# "return": script ends, background Blender exits on its own
