#!/bin/bash
# Quitting Blender mid-job: every shutdown flavour, then the next session.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"
BL="${BLENDER:-$(command -v blender || true)}"
if [ -z "${BL:-}" ] || [ ! -x "$BL" ]; then
  echo "Blender not found. Set BLENDER=/path/to/blender" >&2
  exit 2
fi
cd "$HERE"
rm -rf "$HERE/../incremental_compressor/__pycache__"
FAIL=0

run_case () {
  MODE="$1"; W="/tmp/quit_$MODE"; R="$HERE/bltmp_$MODE"
  rm -rf "$W" "$R"; mkdir -p "$R"
  echo ""
  echo "################ $MODE ################"
  if [ "$MODE" = "sigterm" ] || [ "$MODE" = "sigkill" ]; then
    BLENDER_USER_RESOURCES="$R" nice -n 5 "$BL" --background --factory-startup \
      --python quit_child.py -- "$W" hang > "/tmp/log_$MODE.txt" 2>&1 &
    PID=$!
    until grep -q "leaving Blender now" "/tmp/log_$MODE.txt" 2>/dev/null; do sleep 0.5; done
    sleep 1
    [ "$MODE" = "sigterm" ] && kill -TERM $PID || kill -KILL $PID
    wait $PID 2>/dev/null
  else
    BLENDER_USER_RESOURCES="$R" nice -n 5 "$BL" --background --factory-startup \
      --python quit_child.py -- "$W" "$MODE" > "/tmp/log_$MODE.txt" 2>&1
  fi

  echo "--- kapandiktan hemen sonra ---"
  python3 - "$W" <<'PY'
import sys, os, zipfile
W = sys.argv[1]
arc = os.path.join(W, "Proj_archive.zip")
ref = open(os.path.join(W, "archive.sha"), "rb").read()
ok = True
intact = os.path.isfile(arc) and open(arc, "rb").read() == ref
print("  arsiv bayt bayt saglam :", intact)
try:
    z = zipfile.ZipFile(arc); print("  testzip / girdi        :", z.testzip(), "/", len(z.namelist()))
except Exception as e:
    print("  ACILAMIYOR:", e); ok = False
src = os.path.isfile(os.path.join(W, "Proj.blend"))
print("  kaynak dosya duruyor   :", src)
parts = [n for n in os.listdir(W) if n.endswith(".part")]
print("  yetim .part            :", parts or "yok")
if not (intact and src and ok):
    print("  >>> BASARISIZ"); sys.exit(1)
PY
  [ $? -ne 0 ] && FAIL=1

  echo "--- Blender yeniden aciliyor (temizlik calismali) ---"
  BLENDER_USER_RESOURCES="$R" nice -n 5 "$BL" --background --factory-startup \
    --python restart_child.py -- "$W" 2>&1 | grep -E "Discarded|never at risk|SONUC" | head -5

  python3 - "$W" <<'PY'
import sys, os, zipfile
W = sys.argv[1]
parts = [n for n in os.listdir(W) if n.endswith(".part")]
arc = os.path.join(W, "Proj_archive.zip")
ref = open(os.path.join(W, "archive.sha"), "rb").read()
print("  temizlik sonrasi .part :", parts or "yok")
print("  arsiv hala saglam      :", open(arc, "rb").read() == ref)
print("  kaynak hala duruyor    :", os.path.isfile(os.path.join(W, "Proj.blend")))
if parts or not os.path.isfile(os.path.join(W, "Proj.blend")):
    print("  >>> BASARISIZ"); sys.exit(1)
PY
  [ $? -ne 0 ] && FAIL=1
}

for m in graceful return sigterm sigkill; do run_case "$m"; done

echo ""
if [ $FAIL -eq 0 ]; then echo "QUIT SUITE: ALL CHECKS PASSED"; else echo "QUIT SUITE: FAILURES"; exit 1; fi
