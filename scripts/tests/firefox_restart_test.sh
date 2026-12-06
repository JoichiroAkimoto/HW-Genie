#!/usr/bin/env bash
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

BIN="${TMP}/bin"
MINBIN="${TMP}/minbin"
RUNTIME="${TMP}/runtime"
mkdir -p "$BIN" "$MINBIN" "$RUNTIME"

PGREP_FILE="${TMP}/pgrep.txt"
KILL_LOG="${TMP}/kill.log"
LAUNCH_LOG="${TMP}/launch.log"
NOTIFY_LOG="${TMP}/notify.log"
OUT="${TMP}/out.log"

: > "$PGREP_FILE"
: > "$KILL_LOG"
: > "$LAUNCH_LOG"
: > "$NOTIFY_LOG"

make_stub() {
  local name="$1"
  shift
  {
    echo '#!/bin/bash'
    printf '%s\n' "$@"
  } > "${BIN}/${name}"
  chmod +x "${BIN}/${name}"
}

make_stub date 'echo "${FAKE_JST_HMS:-110000}"'
make_stub pgrep 'if [ -s "$PGREP_FILE" ]; then cat "$PGREP_FILE"; else exit 1; fi'
make_stub firefox 'exit 0'
make_stub setsid 'echo "$*" >> "$LAUNCH_LOG"; if [ "${LAUNCH_OK:-1}" -eq 1 ]; then echo 4321 > "$PGREP_FILE"; fi'
make_stub notify-send 'echo "$*" >> "$NOTIFY_LOG"'
make_stub sleep '/usr/bin/sleep 0.001'
make_stub xset 'exit "${XSET_OK:-0}"'
make_stub xdpyinfo 'exit "${XDPYINFO_OK:-1}"'

# Minimal PATH for the timer-outside-window case: no pgrep/firefox/XDG.
{
  echo '#!/bin/bash'
  echo 'echo "${FAKE_JST_HMS:-110000}"'
} > "${MINBIN}/date"
chmod +x "${MINBIN}/date"

kill() {
  echo "$*" >> "$KILL_LOG"
  : > "$PGREP_FILE"
}
export -f kill

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

reset_case() {
  : > "$PGREP_FILE"
  : > "$KILL_LOG"
  : > "$LAUNCH_LOG"
  : > "$NOTIFY_LOG"
  : > "$OUT"
  XSET_OK=0
  XDPYINFO_OK=1
  LAUNCH_OK=1
  rm -f "${RUNTIME}/hw-genie-firefox-restart.lock"
}

run_script() {
  local status
  local envargs=(
    "PATH=${BIN}:/usr/bin:/bin"
    "XDG_RUNTIME_DIR=${RUNTIME}"
    "DISPLAY=:99"
    "FAKE_JST_HMS=${FAKE_JST_HMS:-110000}"
    "PGREP_FILE=${PGREP_FILE}"
    "KILL_LOG=${KILL_LOG}"
    "LAUNCH_LOG=${LAUNCH_LOG}"
    "NOTIFY_LOG=${NOTIFY_LOG}"
    "XSET_OK=${XSET_OK}"
    "XDPYINFO_OK=${XDPYINFO_OK}"
    "LAUNCH_OK=${LAUNCH_OK}"
  )
  if [ -n "${INVOCATION_ID:-}" ]; then
    envargs+=("INVOCATION_ID=${INVOCATION_ID}")
  fi
  set +e
  env "${envargs[@]}" bash "$SCRIPT" "$@" > "$OUT" 2>&1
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

# 1. Timer run outside the window exits 0 even without pgrep/firefox/XDG.
reset_case
set +e
env -u XDG_RUNTIME_DIR -u DISPLAY PATH="$MINBIN" INVOCATION_ID=svc \
  FAKE_JST_HMS=115959 /bin/bash "$SCRIPT" > "$OUT" 2>&1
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
XSET_OK=0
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
set +e
env \
  -u DISPLAY -u WAYLAND_DISPLAY \
  PATH="${BIN}:/usr/bin:/bin" \
  XDG_RUNTIME_DIR="${RUNTIME}" \
  FAKE_JST_HMS="${FAKE_JST_HMS}" \
  PGREP_FILE="$PGREP_FILE" \
  KILL_LOG="$KILL_LOG" \
  LAUNCH_LOG="$LAUNCH_LOG" \
  XSET_OK=0 XDPYINFO_OK=1 LAUNCH_OK=1 \
  bash "$SCRIPT" > "$OUT" 2>&1
status=$?
set -e
assert_status 1 "$status" "display unreachable"
assert_contains "display unreachable" "display session is not reachable"
if [ -s "$KILL_LOG" ]; then
  fail "display unreachable: kill must not run"
fi

echo "firefox_restart_test: all cases passed"
