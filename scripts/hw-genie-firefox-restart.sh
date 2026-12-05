#!/usr/bin/env bash
# Restart Firefox for the HW-Genie daily refresh.
#
# Intended to be run by a systemd user timer at 11:00 JST. Pinned game tabs
# are restored immediately by Firefox (browser.sessionstore.restore_on_demand
# applies only to unpinned tabs).
set -euo pipefail

DRY_RUN=0
FORCE=0
for arg in "$@"; do
  case "$arg" in
    --dry-run)
      DRY_RUN=1
      ;;
    --force)
      FORCE=1
      ;;
    -h|--help)
      echo "Usage: $0 [--dry-run] [--force]"
      echo "  --dry-run  Show what would happen without touching Firefox."
      echo "  --force    Run outside the 11:00 JST window for a service run."
      echo "             Manual runs (no INVOCATION_ID) bypass the window automatically."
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

firefox_pids() {
  pgrep -u "$(id -u)" -x 'firefox|firefox-esr|firefox-bin' || true
}

# The timer is active, so systemd also fires it on resume from suspend.
# Persistent=false alone cannot skip those runs, so enforce the window here:
# only 11:00 JST is accepted for timer-invoked runs. Manual runs (no
# INVOCATION_ID) and --force skip this guard.
jst_hhmm="$(TZ=Asia/Tokyo date +%H%M)"
window_open=0
if (( 10#$jst_hhmm == 1100 )); then
  window_open=1
fi

if [ "$DRY_RUN" -eq 1 ]; then
  if ! command -v firefox >/dev/null 2>&1; then
    log "dry-run: firefox command not found"
    exit 1
  fi
  log "dry-run: JST ${jst_hhmm} (window 11:00 JST): $([ "$window_open" -eq 1 ] && echo "would allow restart" || echo "would skip outside window")"
  log "dry-run: firefox=$(command -v firefox)"
  pids="$(firefox_pids | tr '\n' ' ')"
  if [ -n "$pids" ]; then
    log "dry-run: running firefox pids: ${pids% }"
    log "dry-run: would send SIGTERM, wait up to 15s, then SIGKILL if needed"
  else
    log "dry-run: firefox is not running"
  fi
  log "dry-run: would launch: firefox"
  exit 0
fi

if [ -n "${INVOCATION_ID:-}" ] && [ "$FORCE" -eq 0 ] && [ "$window_open" -eq 0 ]; then
  log "outside the 11:00 JST window (now ${jst_hhmm}); skipping"
  exit 0
fi

if ! command -v firefox >/dev/null 2>&1; then
  log "firefox command not found"
  exit 1
fi

# The lock lives in the runtime directory; it is also the base for the Wayland
# socket path checked below.
lock_dir="${XDG_RUNTIME_DIR:?XDG_RUNTIME_DIR is not set}"

# Best-effort check that the display session is reachable. A relaunch without
# a usable display cannot work, and killing the running browser first would
# leave the user with no Firefox.
display_ok=0
if [ -n "${WAYLAND_DISPLAY:-}" ] && [ -S "${XDG_RUNTIME_DIR}/${WAYLAND_DISPLAY}" ]; then
  display_ok=1
elif [ -n "${DISPLAY:-}" ] && command -v xset >/dev/null 2>&1; then
  if xset q >/dev/null 2>&1; then
    display_ok=1
  fi
elif [ -n "${DISPLAY:-}" ]; then
  # xset is unavailable, so reachability cannot be verified; proceed.
  display_ok=1
fi
if [ "$display_ok" -ne 1 ]; then
  log "error: display session is not reachable (DISPLAY/WAYLAND_DISPLAY); cannot restart Firefox"
  exit 1
fi

# Serialise overlapping timer/service invocations.
exec 9>"${lock_dir}/hw-genie-firefox-restart.lock"
if ! flock -n 9; then
  log "another restart is already running; exiting"
  exit 0
fi

main_pids="$(firefox_pids)"
if [ -n "$main_pids" ]; then
  if command -v notify-send >/dev/null 2>&1; then
    notify-send -a "HW-Genie" "Firefox を再起動します" "11:00 の日次再起動" || true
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
  setsid firefox >/dev/null 2>&1 9>&- &
else
  nohup firefox >/dev/null 2>&1 9>&- &
fi

# Verify the relaunch before reporting success, so a failed launch is visible
# in the service status instead of being logged as a successful restart.
started=0
for _ in $(seq 1 100); do
  if [ -n "$(firefox_pids)" ]; then
    started=1
    break
  fi
  sleep 0.1
done
if [ "$started" -ne 1 ]; then
  if command -v notify-send >/dev/null 2>&1; then
    notify-send -a "HW-Genie" "Firefox の再起動に失敗しました" "起動を確認できませんでした" || true
  fi
  log "error: firefox did not start after relaunch"
  exit 1
fi
log "firefox launched"
