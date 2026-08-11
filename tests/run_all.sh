#!/bin/bash
# Run every suite against one Blender. Usage: tests/run_all.sh [path-to-blender]
#
# Blender 4.2 introduced the extensions system; older builds load the add-on the
# legacy way, so a different set of in-Blender suites applies to each.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
BL="${1:-${BLENDER:-$(command -v blender || true)}}"
if [ -z "${BL:-}" ] || [ ! -x "$BL" ]; then
  echo "Blender not found. Pass its path: tests/run_all.sh /path/to/blender" >&2
  exit 2
fi
cd "$HERE/.."
rm -rf incremental_compressor/__pycache__ tests/__pycache__
FAIL=0

VERSION_LINE="$("$BL" --version 2>/dev/null | head -1)"
VER="$(printf '%s' "$VERSION_LINE" | grep -oE '[0-9]+\.[0-9]+' | head -1)"
MAJOR="${VER%%.*}"; MINOR="${VER##*.}"
HAS_EXTENSIONS=0
if [ "${MAJOR:-0}" -gt 4 ] 2>/dev/null; then
  HAS_EXTENSIONS=1
elif [ "${MAJOR:-0}" -eq 4 ] && [ "${MINOR:-0}" -ge 2 ] 2>/dev/null; then
  HAS_EXTENSIONS=1
fi

run () {   # run <label> <command...>
  local label="$1"; shift
  local out
  out="$("$@" 2>&1)"
  if grep -q "ALL CHECKS PASSED" <<<"$out"; then
    printf '  %-22s PASS\n' "$label"
  else
    printf '  %-22s FAIL\n' "$label"
    printf '%s\n' "$out" | tail -20 | sed 's/^/      /'
    FAIL=1
  fi
}

bl_run () {   # bl_run <label> <script>
  local label="$1" script="$2" tmp
  tmp="$(mktemp -d)"
  run "$label" env BLENDER_USER_RESOURCES="$tmp" "$BL" \
      --background --factory-startup --python "$script"
  rm -rf "$tmp"
}

echo "Blender: ${VERSION_LINE:-unknown}  (extensions system: $([ $HAS_EXTENSIONS -eq 1 ] && echo yes || echo no))"
echo
echo "Pure Python:"
run "logic"          python3 tests/test_logic.py
run "lock + prune"   python3 tests/test_lock_prune.py
run "crash safety"   python3 tests/test_crash_safety.py
run "io failures"    python3 tests/test_io_failures.py

echo
echo "Inside Blender:"
if [ $HAS_EXTENSIONS -eq 1 ]; then
  bl_run "end to end"  tests/test_blender.py
  bl_run "two saves"   tests/test_two_saves.py
else
  printf '  %-22s SKIP (needs the extensions system)\n' "end to end"
  printf '  %-22s SKIP (needs the extensions system)\n' "two saves"
fi
bl_run "legacy install" tests/test_legacy_blender.py

echo
echo "Shutdown scenarios:"
if [ $HAS_EXTENSIONS -eq 1 ]; then
  out="$(BLENDER="$BL" bash tests/quit_suite.sh 2>&1)"
  if grep -q "QUIT SUITE: ALL CHECKS PASSED" <<<"$out"; then
    printf '  %-22s PASS\n' "quit during job"
  else
    printf '  %-22s FAIL\n' "quit during job"
    printf '%s\n' "$out" | tail -20 | sed 's/^/      /'
    FAIL=1
  fi
else
  printf '  %-22s SKIP (needs the extensions system)\n' "quit during job"
fi

echo
echo "Packaging:"
if [ $HAS_EXTENSIONS -eq 1 ]; then
  if "$BL" --command extension validate incremental_compressor 2>&1 | grep -q "^Success"; then
    printf '  %-22s PASS\n' "manifest validate"
  else
    printf '  %-22s FAIL\n' "manifest validate"; FAIL=1
  fi
else
  printf '  %-22s SKIP (no extensions system)\n' "manifest validate"
fi

echo
[ $FAIL -eq 0 ] && echo "ALL SUITES PASSED" || { echo "SOME SUITES FAILED"; exit 1; }
