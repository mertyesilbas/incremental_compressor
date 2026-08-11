"""Kill an archiving job mid-write; the archive must survive untouched."""
import os, sys, subprocess, tempfile, time, zipfile, shutil

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)

CHILD = '''
import os, sys
sys.path.insert(0, %r)
sys.path.insert(0, %r)
import stub_bpy                          # noqa: F401
import incremental_compressor as ic
work = sys.argv[1]
ic._archive_worker(
    {os.path.join(work, "big_archive.zip"): [os.path.join(work, "victim.bin")]},
    {"compression": (14, None), "smart": True, "transcode": False,
     "verify": True, "verify_crc": True, "delete_source": True},
)
''' % (HERE, PROJECT)

work = tempfile.mkdtemp(prefix="inccomp_crash_")
archive = os.path.join(work, "big_archive.zip")
with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
    for i in range(3):
        zf.writestr("original_%d.txt" % i, ("payload %d " % i) * 5000)
good_bytes = open(archive, "rb").read()
good_names = zipfile.ZipFile(archive).namelist()
print("seeded: %d entries, %d bytes" % (len(good_names), len(good_bytes)))

victim = os.path.join(work, "victim.bin")
with open(victim, "wb") as f:
    f.write(os.urandom(24 * 1024 * 1024))     # incompressible, so LZMA takes real time
print("victim: %.1f MB" % (os.path.getsize(victim) / 1048576))

script = os.path.join(work, "child.py")
open(script, "w").write(CHILD)

proc = subprocess.Popen([sys.executable, script, work])
time.sleep(2.0)
proc.kill()                                   # SIGKILL: power loss / force quit
proc.wait()
print("killed mid-write")

print("\n--- right after the kill ---")
print("files:", sorted(os.listdir(work)))
assert open(archive, "rb").read() == good_bytes, "the archive must be byte-identical"
zf = zipfile.ZipFile(archive)
assert zf.testzip() is None and zf.namelist() == good_names
assert os.path.isfile(victim), "an unfinished run must not delete its source"
assert any(n.endswith(".part") for n in os.listdir(work)), "expected a scratch file"
leftover_lock = [n for n in os.listdir(work) if n.endswith(".lock")]
print("archive intact, source intact; leftover scratch/lock:", leftover_lock)

print("\n--- a later clean run (must not be blocked by the dead process's lock) ---")
subprocess.check_call([sys.executable, script, work], timeout=900)
print("files:", sorted(os.listdir(work)))
zf = zipfile.ZipFile(archive)
assert zf.testzip() is None
assert len(zf.namelist()) == 4, zf.namelist()
assert not os.path.exists(victim), "source removed once the run verified"
assert not any(n.endswith(".part") for n in os.listdir(work)), "scratch file cleaned up"
assert not any(n.endswith(".lock") for n in os.listdir(work)), "lock released"

shutil.rmtree(work)
print("\nCRASH SAFETY: ALL CHECKS PASSED")
