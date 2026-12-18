#!/usr/bin/env bash
# Smoke-test a built image with Docker or rootless Podman:
# - bind mount /app/data is writable by the container process as the host user
# - auth-server starts and answers /health
# - the database is created in the bind mount
#
# Usage: scripts/container-smoke.sh [docker|podman] [image]
set -euo pipefail

RUNTIME="${1:-docker}"
IMAGE="${2:-${HWGENIE_SMOKE_IMAGE:-ghcr.io/joichiroakimoto/hw-genie:latest}}"

case "$RUNTIME" in
  docker|podman) ;;
  *)
    echo "usage: $0 [docker|podman] [image]" >&2
    exit 2
    ;;
esac

if ! command -v "$RUNTIME" >/dev/null 2>&1; then
  echo "$RUNTIME command not found" >&2
  exit 2
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 command not found (required for the health check)" >&2
  exit 2
fi

if [ "$RUNTIME" = "podman" ]; then
  if ! PODMAN_ROOTLESS="$(podman info --format '{{.Host.Security.Rootless}}')"; then
    echo "podman info failed" >&2
    exit 1
  fi
  if [ "$PODMAN_ROOTLESS" != "true" ]; then
    echo "podman must be rootless for this smoke test (rootless=$PODMAN_ROOTLESS)" >&2
    exit 1
  fi
fi

WORKDIR="$(mktemp -d)"
NAME="hw-genie-smoke-$$"

cleanup() {
  "$RUNTIME" rm -f "$NAME" >/dev/null 2>&1 || true
  rm -rf "$WORKDIR"
}
trap cleanup EXIT

# Exercise the entrypoint's privilege-drop path without a bind mount: the
# image's /app/data is owned by uid/gid 65532 and must remain writable.
"$RUNTIME" run --rm "$IMAGE" \
  python3 -c "open('/app/data/.smoke-write', 'w').write('ok')"

# A restrictive data directory reproduces the bind mount permission failure
# when the container UID does not match the host user.
mkdir -m 700 "$WORKDIR/data"

"$RUNTIME" run --rm -v "$WORKDIR/data:/app/data:z" "$IMAGE" \
  python3 -c "open('/app/data/.smoke-write', 'w').write('ok')"
test "$(cat "$WORKDIR/data/.smoke-write")" = "ok"

if stat -c '%u:%g' "$WORKDIR/data/.smoke-write" >/dev/null 2>&1; then
  OWNER="$(stat -c '%u:%g' "$WORKDIR/data/.smoke-write")"
else
  OWNER="$(stat -f '%u:%g' "$WORKDIR/data/.smoke-write")"
fi
if [ "$OWNER" != "$(id -u):$(id -g)" ]; then
  echo "smoke file is owned by $OWNER, expected $(id -u):$(id -g)" >&2
  exit 1
fi

"$RUNTIME" run -d --name "$NAME" \
  -e HW_GENIE_AUTH_HOST=0.0.0.0 \
  -e HW_GENIE_AUTH_PORT=18765 \
  -p "127.0.0.1::18765" \
  -v "$WORKDIR/data:/app/data:z" \
  "$IMAGE" >/dev/null

PORT_MAPPING="$("$RUNTIME" port "$NAME" 18765/tcp 2>/dev/null || true)"
if [ -z "$PORT_MAPPING" ]; then
  echo "failed to resolve published port for $NAME" >&2
  "$RUNTIME" logs "$NAME" >&2 || true
  exit 1
fi
PORT="${PORT_MAPPING##*:}"

healthy=0
for _ in $(seq 1 30); do
  if [ "$("$RUNTIME" inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null || true)" != "true" ]; then
    echo "auth-server exited before becoming healthy" >&2
    "$RUNTIME" logs "$NAME" >&2 || true
    exit 1
  fi
  if python3 -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:${PORT}/health', timeout=3).read() else 1)" 2>/dev/null; then
    healthy=1
    break
  fi
  sleep 2
done
if [ "$healthy" -ne 1 ]; then
  echo "auth-server did not become healthy" >&2
  "$RUNTIME" logs "$NAME" >&2 || true
  exit 1
fi

find "$WORKDIR/data" -maxdepth 1 -name 'hw_genie*.db' | grep -q . || {
  echo "database file was not created in the bind mount" >&2
  ls -la "$WORKDIR/data" >&2 || true
  exit 1
}

echo "container smoke passed ($RUNTIME, $IMAGE)"
