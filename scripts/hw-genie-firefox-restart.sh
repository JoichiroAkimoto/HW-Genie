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

if ! command -v firefox >/dev/null 2>&1; then
  log "firefox command not found"
  exit 1
fi

if [ "$DRY_RUN" -eq 1 ]; then
  log "dry-run: firefox=$(command -v firefox)"
  pids="$(pgrep -x firefox | tr '\n' ' ' || true)"
  if [ -n "$pids" ]; then
    log "dry-run: running firefox pids: ${pids% }"
    log "dry-run: would send SIGTERM, wait up to 15s, then SIGKILL if needed"
  else
    log "dry-run: firefox is not running"
  fi
  log "dry-run: would launch: firefox"
  exit 0
fi

# Serialise overlapping timer/service invocations.
lock_dir="${XDG_RUNTIME_DIR:-/tmp}"
exec 9>"${lock_dir}/hw-genie-firefox-restart.lock"
if ! flock -n 9; then
  log "another restart is already running; exiting"
  exit 0
fi

main_pids="$(pgrep -x firefox || true)"
if [ -n "$main_pids" ]; then
  if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && command -v notify-send >/dev/null 2>&1; then
    notify-send -a "HW-Genie" "Firefox を再起動します" "11:00 の日次再起動" || true
  fi
  log "stopping firefox pids: $(echo "$main_pids" | tr '\n' ' ')"
  # shellcheck disable=SC2086
  kill -TERM $main_pids
  for _ in $(seq 1 30); do
    if ! pgrep -x firefox >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
  remaining="$(pgrep -x firefox || true)"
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
if command -v setsid >/dev/null 2>&1; then
  setsid firefox >/dev/null 2>&1 &
else
  nohup firefox >/dev/null 2>&1 &
fi
log "firefox launched"
