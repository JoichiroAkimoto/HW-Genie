#!/usr/bin/env bash
# Restart Firefox for the HW-Genie daily refresh.
#
# Intended to be run by a systemd user timer at 11:00 JST. Pinned game tabs
# are restored immediately by Firefox (browser.sessionstore.restore_on_demand
# applies only to unpinned tabs).
set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
  case "$arg" in
    --dry-run)
      DRY_RUN=1
      ;;
    -h|--help)
      echo "Usage: $0 [--dry-run]"
      echo "  --dry-run  Show what would happen without touching Firefox."
      echo "The 11:00:00-11:00:30 JST window applies to timer/service runs;"
      echo "manual runs (no INVOCATION_ID) bypass it automatically."
      exit 0
      ;;
    *)
      echo "Unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

log() {
  echo "hw-genie-firefox-restart: $*"
}

# The timer is active, so systemd also fires it on resume from suspend.
# Persistent=false alone cannot skip those runs, so enforce the window here:
# only 11:00:00-11:00:30 JST is accepted for timer-invoked runs. Manual runs
# (no INVOCATION_ID) skip this guard. This check runs before any tool lookup so
# a timer outside the window exits 0 even in a minimal service PATH.
jst_hms="$(TZ=Asia/Tokyo date +%H%M%S)"
window_open=0
if (( 10#$jst_hms >= 110000 && 10#$jst_hms <= 110030 )); then
  window_open=1
fi
if [ "$DRY_RUN" -eq 0 ] && [ -n "${INVOCATION_ID:-}" ] && [ "$window_open" -eq 0 ]; then
  log "outside the 11:00:00-11:00:30 JST window (now ${jst_hms}); skipping"
  exit 0
fi

if ! command -v flock >/dev/null 2>&1; then
  log "error: flock not found; cannot serialise restart runs"
  exit 1
fi
if ! command -v timeout >/dev/null 2>&1; then
  log "error: timeout not found; cannot verify the display session"
  exit 1
fi

if ! command -v pgrep >/dev/null 2>&1; then
  log "error: pgrep not found; cannot inspect or verify Firefox processes"
  exit 1
fi

firefox_pids() {
  pgrep -u "$(id -u)" -x 'firefox|firefox-esr|firefox-bin' || true
}

resolve_firefox() {
  for candidate in firefox firefox-esr firefox-bin; do
    if command -v "$candidate" >/dev/null 2>&1; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}

runtime_dir="${XDG_RUNTIME_DIR:?XDG_RUNTIME_DIR is not set}"
lock_file="${runtime_dir}/hw-genie-firefox-restart.lock"

if ! firefox_cmd="$(resolve_firefox)"; then
  log "error: firefox, firefox-esr, and firefox-bin are all missing"
  exit 1
fi

# Best-effort check that the display session is reachable. A relaunch without
# a usable display cannot work, and killing the running browser first would
# leave the user with no Firefox. X11 needs xset or xdpyinfo; without either,
# reachability cannot be verified and the restart fails closed.
check_display() {
  local wayland_socket=""
  if [ -n "${WAYLAND_DISPLAY:-}" ]; then
    case "$WAYLAND_DISPLAY" in
      /*) wayland_socket="$WAYLAND_DISPLAY" ;;
      *) wayland_socket="${runtime_dir}/${WAYLAND_DISPLAY}" ;;
    esac
  fi
  if [ -n "$wayland_socket" ] && [ -S "$wayland_socket" ]; then
    return 0
  fi
  if [ -n "${DISPLAY:-}" ] && command -v xset >/dev/null 2>&1; then
    timeout 5 xset q >/dev/null 2>&1
    return $?
  fi
  if [ -n "${DISPLAY:-}" ] && command -v xdpyinfo >/dev/null 2>&1; then
    timeout 5 xdpyinfo >/dev/null 2>&1
    return $?
  fi
  return 1
}

# Non-blocking probe used by dry-run, which must not keep the real lock.
lock_is_free() {
  exec 8>"$lock_file"
  if flock -n 8; then
    flock -u 8 || true
    exec 8>&-
    return 0
  fi
  exec 8>&-
  return 1
}

if [ "$DRY_RUN" -eq 1 ]; then
  log "dry-run: JST ${jst_hms} (window 11:00:00-11:00:30 JST, timer/service runs only): $([ "$window_open" -eq 1 ] && echo "would allow restart" || echo "would skip outside window")"
  log "dry-run: manual runs (no INVOCATION_ID) bypass the window"
  log "dry-run: firefox=${firefox_cmd}"
  if check_display; then
    log "dry-run: display reachable"
  else
    log "dry-run: display not reachable (a real run would exit 1)"
  fi
  if lock_is_free; then
    log "dry-run: restart lock is free"
  else
    log "dry-run: restart lock is held (a real run would exit 0)"
  fi
  pids="$(firefox_pids | tr '\n' ' ')"
  if [ -n "$pids" ]; then
    log "dry-run: running firefox pids: ${pids% }"
    log "dry-run: would send SIGTERM, wait up to 15s, then SIGKILL if needed"
  else
    log "dry-run: firefox is not running"
  fi
  log "dry-run: would launch: ${firefox_cmd}"
  exit 0
fi

if ! check_display; then
  log "error: display session is not reachable (Wayland socket or an X11 xset/xdpyinfo check is required); cannot restart Firefox"
  exit 1
fi

# Serialise overlapping timer/service invocations.
exec 9>"$lock_file"
if ! flock -n 9; then
  log "another restart is already running; exiting"
  exit 0
fi

main_pids="$(firefox_pids)"
if [ -n "$main_pids" ]; then
  if command -v notify-send >/dev/null 2>&1; then
    notify-send -a "HW-Genie" "Firefox を再起動します" "日次再起動を実行します" || true
  fi
  log "stopping firefox pids: $(echo "$main_pids" | tr '\n' ' ')"
  # shellcheck disable=SC2086
  kill -TERM $main_pids || true
  for _ in $(seq 1 30); do
    if [ -z "$(firefox_pids)" ]; then
      break
    fi
    sleep 0.5
  done
  remaining="$(firefox_pids)"
  if [ -n "$remaining" ]; then
    log "graceful shutdown timed out; SIGKILL pids: $(echo "$remaining" | tr '\n' ' ')"
    # shellcheck disable=SC2086
    kill -KILL $remaining || true
    sleep 1
  fi
else
  log "firefox is not running; launching it"
fi

# Relaunch with no URL so Firefox restores the previous session. Pinned tabs
# load immediately; other tabs stay lazy. KillMode=process in the systemd unit
# keeps this child alive after the oneshot service exits.
#
# Close fd 9 for the child: otherwise Firefox inherits the flock and the lock
# stays held until Firefox exits, so the next run would skip as "already
# running".
if command -v setsid >/dev/null 2>&1; then
  setsid "$firefox_cmd" >/dev/null 2>&1 9>&- &
else
  nohup "$firefox_cmd" >/dev/null 2>&1 9>&- &
fi

# Verify the relaunch before reporting success, so a failed launch is visible
# in the service status instead of being logged as a successful restart.
started=0
for _ in $(seq 1 300); do
  if [ -n "$(firefox_pids)" ]; then
    started=1
    break
  fi
  sleep 0.1
done
if [ "$started" -eq 1 ]; then
  # A profile-lock crash can exit shortly after the first process appears.
  sleep 2
  if [ -z "$(firefox_pids)" ]; then
    started=0
  fi
fi
if [ "$started" -ne 1 ]; then
  if command -v notify-send >/dev/null 2>&1; then
    notify-send -a "HW-Genie" "Firefox の再起動に失敗しました" "起動を確認できませんでした" || true
  fi
  log "error: firefox did not start or exited during the relaunch check"
  exit 1
fi
log "firefox launched"
