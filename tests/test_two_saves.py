"""Exactly what happens on two incremental saves in a row."""
import os, sys, shutil, zipfile
import bpy, addon_utils

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "incremental_compressor")
MODULE = "bl_ext.user_default.incremental_compressor"

def hr(t): print("\n" + "=" * 68 + "\n%s\n" % t + "=" * 68, flush=True)
def loose(w): return sorted(n for n in os.listdir(w) if n.endswith(".blend"))
def arc(w):
    """Every version held in the per-version archives of this folder."""
    names = []
    for n in sorted(os.listdir(w)):
        if n.endswith(".zip"):
            with zipfile.ZipFile(os.path.join(w, n)) as z:
                names += z.namelist()
    return sorted(names)

ext_root = bpy.utils.user_resource('EXTENSIONS', path="user_default", create=True)
dest = os.path.join(ext_root, "incremental_compressor")
shutil.rmtree(dest, ignore_errors=True)
shutil.copytree(SRC, dest, ignore=shutil.ignore_patterns("__pycache__"))
addon_utils.enable(MODULE, default_set=True, persistent=True)
mod = sys.modules[MODULE]
prefs = bpy.context.preferences.addons[MODULE].preferences
print("delay_seconds = %d  (her kayittan sonra bu kadar beklenir)" % prefs.delay_seconds)
print("keep_increments = %d  keep_backups = %d" % (prefs.keep_increments, prefs.keep_backups))

# Capture what the handler schedules, with its delay, instead of letting the
# (absent in background mode) event loop run it.
scheduled = []
bpy.app.timers.register = lambda fn, first_interval=0.0, persistent=False: scheduled.append(
    (first_interval, fn))

def run_next(tag):
    delay, fn = scheduled.pop(0)
    print("  -> t+%.0fs zamanlayici atesledi (%s)" % (delay, tag))
    before = len(mod._THREADS)
    fn()
    started = len(mod._THREADS) > before
    print("     is baslatildi mi: %s | kuyrukta bekleyen: %d" % (
        "EVET" if started else "hayir (mesgul, kuyruga alindi)", len(mod._PENDING_RESCAN)))
    return started

def finish():
    """Drain until nothing is running and nothing is queued.

    A follow-up pass is started from inside _drain_results, so one join+drain
    round is not enough; keep going until the system is quiescent.
    """
    for _ in range(50):
        for t in list(mod._THREADS):
            t.join(timeout=120)
        while scheduled:
            _d, fn = scheduled.pop(0)
            fn()
        mod._drain_results()
        if not mod._THREADS and not mod._PENDING_RESCAN and mod._RESULTS.empty():
            break

def fresh(work):
    shutil.rmtree(work, ignore_errors=True); os.makedirs(work)
    bpy.ops.wm.read_homefile(use_empty=True)
    bpy.ops.mesh.primitive_monkey_add()
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(work, "Shot.blend"))
    scheduled.clear(); mod._PENDING_RESCAN.clear()

# ---------------------------------------------------------------- scenario A
hr("A) Iki kayit arasinda ilk is BITIYOR (normal durum)")
work = "/tmp/two_saves_a"
fresh(work)
print("baslangic:", loose(work))

bpy.ops.mesh.primitive_cube_add()
bpy.ops.wm.save_mainfile(incremental=True)
print("\n1. incremental save -> %s" % os.path.basename(bpy.data.filepath))
print("   diskte:", loose(work), "| zamanlanan is sayisi:", len(scheduled))
run_next("1. kaydin isi"); finish()
print("   is bitti  -> diskte:", loose(work), "| arsivde:", arc(work))

bpy.ops.mesh.primitive_cone_add()
bpy.ops.wm.save_mainfile(incremental=True)
print("\n2. incremental save -> %s" % os.path.basename(bpy.data.filepath))
print("   diskte:", loose(work))
run_next("2. kaydin isi"); finish()
print("   is bitti  -> diskte:", loose(work), "| arsivde:", arc(work))

assert loose(work) == ["Shot2.blend"], loose(work)
assert arc(work) == ["Shot.blend", "Shot1.blend"], arc(work)

# ---------------------------------------------------------------- scenario B
hr("B) Ikinci kayit, ilk is HALA SURERKEN geliyor (hizli ard arda)")
work = "/tmp/two_saves_b"
fresh(work)
print("baslangic:", loose(work))

bpy.ops.mesh.primitive_cube_add()
bpy.ops.wm.save_mainfile(incremental=True)
first = os.path.basename(bpy.data.filepath)
bpy.ops.mesh.primitive_cone_add()
bpy.ops.wm.save_mainfile(incremental=True)
second = os.path.basename(bpy.data.filepath)
print("\niki kayit da yapildi: %s, sonra %s" % (first, second))
print("   diskte:", loose(work))
print("   bekleyen zamanlayici: %d (her kayit birer tane koydu)" % len(scheduled))
assert len(scheduled) == 2

print("\nzamanlayicilar sirayla atesleniyor, ilk is henuz bitmemis:")
run_next("1. kaydin isi")
run_next("2. kaydin isi")          # bu mesgul arsive denk gelir
print("\nisler tamamlaniyor (takip turu dahil):")
finish()
print("   diskte:", loose(work), "| arsivde:", arc(work))

assert loose(work) == ["Shot2.blend"], "sadece son surum kalmali: %r" % loose(work)
assert arc(work) == ["Shot.blend", "Shot1.blend"], "her iki eski surum de arsivde olmali: %r" % arc(work)
assert not mod._PENDING_RESCAN, "kuyruk bosalmali"

# ---------------------------------------------------------------- guard
hr("C) Is calisirken YENI surum yazilirsa o asla silinmez")
work = "/tmp/two_saves_c"
fresh(work)
bpy.ops.wm.save_mainfile(incremental=True)      # Shot1
snapshot = list(scheduled)
bpy.ops.wm.save_mainfile(incremental=True)      # Shot2
bpy.ops.wm.save_mainfile(incremental=True)      # Shot3
print("diskte:", loose(work))
print("\n1. kaydin isi simdi calisiyor; o sirada Shot2 ve Shot3 zaten yazilmis.")
scheduled[:] = snapshot
run_next("1. kaydin isi (eski yol: Shot1)")
finish()
print("   sonuc -> diskte:", loose(work), "| arsivde:", arc(work))
assert "Shot3.blend" in loose(work), "acik olan surum korunmali"
assert "Shot2.blend" in loose(work) or "Shot2.blend" in arc(work)
assert "Shot3.blend" not in arc(work), "daha yeni surum asla arsivlenmemeli"

for w in ("/tmp/two_saves_a", "/tmp/two_saves_b", "/tmp/two_saves_c"):
    shutil.rmtree(w, ignore_errors=True)
addon_utils.disable(MODULE, default_set=True)
print("\nTWO SAVES: ALL CHECKS PASSED")
