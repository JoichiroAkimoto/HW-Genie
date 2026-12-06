#!/usr/bin/env bash
# Stub bodies are intentionally single-quoted so they expand when the stub runs.
# shellcheck disable=SC2016
# Regression tests for scripts/hw-genie-firefox-restart.sh.
#
# The harness stubs date/pgrep/firefox/setsid/notify-send/xset/sleep and uses
# an exported kill function, so the real script runs without a display or a
# running browser.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="${REPO_ROOT}/scripts/hw-genie-firefox-restart.sh"

TMP="$(mktemp -d "${TMPDIR:-/tmp}/firefox-restart-test.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

BASH_BIN="${BASH:-/bin/bash}"
SLEEP_BIN="$(command -v sleep)"
PYTHON_BIN="$(command -v python3 || command -v python)"
ID_BIN="$(command -v id)"
TR_BIN="$(command -v tr)"
SEQ_BIN="$(command -v seq)"
FLOCK_BIN="$(command -v flock)"
TIMEOUT_BIN="$(command -v timeout)"

BIN="${TMP}/bin"
MINBIN="${TMP}/minbin"
RUNTIME="${TMP}/runtime"
mkdir -p "$BIN" "$MINBIN" "$RUNTIME"

PGREP_FILE="${TMP}/pgrep.txt"
PGREP_BAD_FILE="${TMP}/pgrep-bad.txt"
KILL_LOG="${TMP}/kill.log"
LAUNCH_LOG="${TMP}/launch.log"
NOTIFY_LOG="${TMP}/notify.log"
OUT="${TMP}/out.log"

: > "$PGREP_FILE"
: > "$KILL_LOG"
: > "$LAUNCH_LOG"
: > "$NOTIFY_LOG"

make_stub() {
  local dir="$1" name="$2"
  shift 2
  {
    echo "#!${BASH_BIN}"
    printf '%s\n' "$@"
  } > "${dir}/${name}"
  chmod +x "${dir}/${name}"
}

make_stub "$BIN" date 'echo "${FAKE_JST_HMS:-110000}"'
make_stub "$BIN" pgrep 'if [ "$1" != "-u" ] || [ -z "$2" ] || [ "$3" != "-x" ] || [ "$4" != "firefox|firefox-esr|firefox-bin" ]; then echo "bad pgrep args: $*" > "$PGREP_BAD_FILE"; echo "bad pgrep args: $*" >&2; exit 99; fi
if [ -s "$PGREP_FILE" ]; then cat "$PGREP_FILE"; else exit 1; fi'
make_stub "$BIN" firefox 'exit 0'
make_stub "$BIN" setsid 'echo "$*" >> "$LAUNCH_LOG"; if [ "${LAUNCH_OK:-1}" -eq 1 ]; then echo 4321 > "$PGREP_FILE"; fi'
make_stub "$BIN" notify-send 'echo "$*" >> "$NOTIFY_LOG"'
make_stub "$BIN" sleep "\"${SLEEP_BIN}\" 0.001"
make_stub "$BIN" xset 'exit "${XSET_OK:-0}"'
make_stub "$BIN" xdpyinfo 'exit "${XDPYINFO_OK:-1}"'

# Minimal PATH for the timer-outside-window case: no pgrep/firefox/XDG.
make_stub "$MINBIN" date 'echo "${FAKE_JST_HMS:-110000}"'

# Complete isolated PATH used for missing-tool and no-xset cases.
COMPLETE="${TMP}/complete"
mkdir -p "$COMPLETE"
cp -a "$BIN/." "$COMPLETE/"
for tool in "$ID_BIN" "$TR_BIN" "$SEQ_BIN" "$FLOCK_BIN" "$TIMEOUT_BIN"; do
  ln -s "$tool" "${COMPLETE}/$(basename "$tool")"
done

copy_variant() {
  local dir="$1" skip="$2"
  mkdir -p "$dir"
  cp -a "$COMPLETE/." "$dir/"
  rm -f "${dir}/${skip}"
}
copy_variant "${TMP}/no-pgrep" pgrep
copy_variant "${TMP}/no-flock" flock
copy_variant "${TMP}/no-timeout" timeout
copy_variant "${TMP}/no-xset" xset

kill() {
  echo "$*" >> "$KILL_LOG"
  if [ "$1" = "-TERM" ] && [ "${HOLD_ON_TERM:-0}" = "1" ]; then
    return 0
  fi
  : > "$PGREP_FILE"
}
export -f kill

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

reset_case() {
  : > "$PGREP_FILE"
  : > "$PGREP_BAD_FILE"
  : > "$KILL_LOG"
  : > "$LAUNCH_LOG"
  : > "$NOTIFY_LOG"
  : > "$OUT"
  XSET_OK=0
  XDPYINFO_OK=1
  LAUNCH_OK=1
  HOLD_ON_TERM=0
  DISPLAY_VALUE=":99"
  WAYLAND_VALUE=""
  ACTIVE_PATH="${BIN}:/usr/bin:/bin"
  rm -f "${RUNTIME}/hw-genie-firefox-restart.lock" "${RUNTIME}/wayland-test"
}

run_script() {
  local status
  local envopts=(-u DISPLAY -u WAYLAND_DISPLAY -u INVOCATION_ID)
  local envargs=(
    "PATH=${ACTIVE_PATH}"
    "XDG_RUNTIME_DIR=${RUNTIME}"
    "FAKE_JST_HMS=${FAKE_JST_HMS:-110000}"
    "PGREP_FILE=${PGREP_FILE}"
    "PGREP_BAD_FILE=${PGREP_BAD_FILE}"
    "KILL_LOG=${KILL_LOG}"
    "LAUNCH_LOG=${LAUNCH_LOG}"
    "NOTIFY_LOG=${NOTIFY_LOG}"
    "XSET_OK=${XSET_OK}"
    "XDPYINFO_OK=${XDPYINFO_OK}"
    "LAUNCH_OK=${LAUNCH_OK}"
    "HOLD_ON_TERM=${HOLD_ON_TERM}"
  )
  if [ -n "${DISPLAY_VALUE}" ]; then
    envargs+=("DISPLAY=${DISPLAY_VALUE}")
  fi
  if [ -n "${WAYLAND_VALUE}" ]; then
    envargs+=("WAYLAND_DISPLAY=${WAYLAND_VALUE}")
  fi
  if [ -n "${INVOCATION_ID:-}" ]; then
    envargs+=("INVOCATION_ID=${INVOCATION_ID}")
  fi
  set +e
  env "${envopts[@]}" "${envargs[@]}" "$BASH_BIN" "$SCRIPT" "$@" > "$OUT" 2>&1
  status=$?
  set -e
  echo "$status"
}

assert_status() {
  local expected="$1" actual="$2" name="$3"
  if [ "$actual" -ne "$expected" ]; then
    cat "$OUT" >&2
    fail "$name: expected exit $expected, got $actual"
  fi
}

assert_contains() {
  local name="$1" needle="$2"
  grep -q -- "$needle" "$OUT" || {
    cat "$OUT" >&2
    fail "$name: missing output: $needle"
  }
}

assert_not_contains() {
  local name="$1" needle="$2"
  if grep -q -- "$needle" "$OUT"; then
    cat "$OUT" >&2
    fail "$name: unexpected output: $needle"
  fi
}

assert_file_contains() {
  local name="$1" file="$2" needle="$3"
  grep -q -- "$needle" "$file" || {
    cat "$file" >&2
    fail "$name: missing in $file: $needle"
  }
}

assert_pgrep_args() {
  local name="$1"
  if [ -s "$PGREP_BAD_FILE" ]; then
    cat "$OUT" >&2
    fail "$name: pgrep called without -u/-x"
  fi
}

# 1. Timer run outside the window exits 0 even without pgrep/firefox/XDG.
reset_case
set +e
env -u XDG_RUNTIME_DIR -u DISPLAY PATH="$MINBIN" INVOCATION_ID=svc \
  FAKE_JST_HMS=115959 "$BASH_BIN" "$SCRIPT" > "$OUT" 2>&1
status=$?
set -e
assert_status 0 "$status" "timer outside window"
assert_contains "timer outside window" "outside the 11:00:00-11:00:30 JST window"

# 2. Timer run inside the window kills and relaunches.
reset_case
echo 1234 > "$PGREP_FILE"
FAKE_JST_HMS=110010
INVOCATION_ID=svc
status="$(run_script)"
assert_status 0 "$status" "timer inside window"
assert_contains "timer inside window" "stopping firefox pids: 1234"
assert_contains "timer inside window" "firefox launched"
assert_file_contains "timer inside window" "$KILL_LOG" "-TERM 1234"
assert_file_contains "timer inside window" "$LAUNCH_LOG" "firefox"
assert_pgrep_args "timer inside window"

# 3. A launch that never produces a process exits 1.
reset_case
FAKE_JST_HMS=110010
INVOCATION_ID=svc
LAUNCH_OK=0
status="$(run_script)"
assert_status 1 "$status" "launch failure"
assert_contains "launch failure" "did not start"

# 4. Lock contention exits 0 without touching Firefox.
reset_case
FAKE_JST_HMS=110010
INVOCATION_ID=svc
exec 9>"${RUNTIME}/hw-genie-firefox-restart.lock"
flock -n 9
status="$(run_script)"
exec 9>&-
assert_status 0 "$status" "lock contention"
assert_contains "lock contention" "another restart is already running"
if [ -s "$KILL_LOG" ]; then
  fail "lock contention: kill must not run"
fi

# 5. Dry-run outside the window reports state and exits 0.
reset_case
FAKE_JST_HMS=071500
unset INVOCATION_ID
status="$(run_script --dry-run)"
assert_status 0 "$status" "dry-run outside window"
assert_contains "dry-run outside window" "would skip outside window"
assert_contains "dry-run outside window" "display reachable"
assert_contains "dry-run outside window" "restart lock is free"

# 6. Manual run outside the window bypasses the guard.
reset_case
echo 1234 > "$PGREP_FILE"
FAKE_JST_HMS=071500
unset INVOCATION_ID
status="$(run_script)"
assert_status 0 "$status" "manual outside window"
assert_not_contains "manual outside window" "JST window"
assert_contains "manual outside window" "firefox launched"

# 7. Unreachable display fails closed before killing Firefox.
reset_case
echo 1234 > "$PGREP_FILE"
FAKE_JST_HMS=110010
INVOCATION_ID=svc
DISPLAY_VALUE=""
status="$(run_script)"
assert_status 1 "$status" "display unreachable"
assert_contains "display unreachable" "display session is not reachable"
if [ -s "$KILL_LOG" ]; then
  fail "display unreachable: kill must not run"
fi

# 8. Shutdown timeout escalates to SIGKILL.
reset_case
echo 1234 > "$PGREP_FILE"
FAKE_JST_HMS=110010
INVOCATION_ID=svc
HOLD_ON_TERM=1
status="$(run_script)"
assert_status 0 "$status" "shutdown timeout"
assert_file_contains "shutdown timeout" "$KILL_LOG" "-TERM 1234"
assert_file_contains "shutdown timeout" "$KILL_LOG" "-KILL 1234"

# 9. Wayland socket satisfies the display check.
reset_case
"$PYTHON_BIN" - "$RUNTIME/wayland-test" <<'PY'
import socket
import sys

sock = socket.socket(socket.AF_UNIX)
sock.bind(sys.argv[1])
PY
FAKE_JST_HMS=071500
unset INVOCATION_ID
DISPLAY_VALUE=""
WAYLAND_VALUE="wayland-test"
status="$(run_script --dry-run)"
assert_status 0 "$status" "wayland display"
assert_contains "wayland display" "display reachable"

# 10. xdpyinfo is used when xset is missing.
reset_case
FAKE_JST_HMS=071500
unset INVOCATION_ID
ACTIVE_PATH="${TMP}/no-xset"
XDPYINFO_OK=0
status="$(run_script --dry-run)"
assert_status 0 "$status" "xdpyinfo fallback"
assert_contains "xdpyinfo fallback" "display reachable"

# 11. Dry-run reports a held lock and still exits 0.
reset_case
FAKE_JST_HMS=071500
unset INVOCATION_ID
exec 9>"${RUNTIME}/hw-genie-firefox-restart.lock"
flock -n 9
status="$(run_script --dry-run)"
exec 9>&-
assert_status 0 "$status" "dry-run lock held"
assert_contains "dry-run lock held" "restart lock is held"

# 12. Missing pgrep fails with a clear error.
reset_case
FAKE_JST_HMS=110010
INVOCATION_ID=svc
ACTIVE_PATH="${TMP}/no-pgrep"
status="$(run_script)"
assert_status 1 "$status" "missing pgrep"
assert_contains "missing pgrep" "pgrep not found"

# 13. Missing flock fails with a clear error.
reset_case
FAKE_JST_HMS=110010
INVOCATION_ID=svc
ACTIVE_PATH="${TMP}/no-flock"
status="$(run_script)"
assert_status 1 "$status" "missing flock"
assert_contains "missing flock" "flock not found"

# 14. Missing timeout fails with a clear error.
reset_case
FAKE_JST_HMS=110010
INVOCATION_ID=svc
ACTIVE_PATH="${TMP}/no-timeout"
status="$(run_script)"
assert_status 1 "$status" "missing timeout"
assert_contains "missing timeout" "timeout not found"

echo "firefox_restart_test: all cases passed"
