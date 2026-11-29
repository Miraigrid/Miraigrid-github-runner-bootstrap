#!/usr/bin/env bash
set -Eeuo pipefail
if [[ "${1:-}" != "./run.sh" ]]; then
  exec "$@"
fi
: "${RUNNER_DIR:?RUNNER_DIR is required}"
: "${RUNNER_NAME:?RUNNER_NAME is required}"
sudo -n --preserve-env=RUNNER_DIR,RUNNER_NAME,CACHE_MAX_MB,MIN_FREE_MB,MIN_FREE_PERCENT \
  python3 /opt/miraigrid/runtime/maintenance.py initialize
if [[ -n "${BUILDX_BUILDER:-}" ]] && ! docker buildx inspect "$BUILDX_BUILDER" >/dev/null 2>&1; then
  docker buildx create --name "$BUILDX_BUILDER" --driver remote \
    --driver-opt default-load=true unix:///run/miraigrid-buildkit/buildkitd.sock >/dev/null
fi
if [[ -n "${BUILDX_BUILDER:-}" ]]; then
  timeout 60s docker buildx inspect "$BUILDX_BUILDER" --bootstrap >/dev/null
fi
"$@" &
listener=$!
(
  while kill -0 "$listener" 2>/dev/null; do
    sleep 60
    sudo -n --preserve-env=RUNNER_DIR,RUNNER_NAME,CACHE_MAX_MB,MIN_FREE_MB,MIN_FREE_PERCENT \
      python3 /opt/miraigrid/runtime/maintenance.py idle >/dev/null 2>&1 || true
  done
) &
janitor=$!
cleanup() {
  trap - EXIT INT TERM
  kill -TERM "$listener" "$janitor" 2>/dev/null || true
  wait "$listener" 2>/dev/null || true
}
trap cleanup EXIT INT TERM
wait "$listener"
