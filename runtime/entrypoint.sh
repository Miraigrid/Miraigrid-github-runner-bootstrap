#!/usr/bin/env bash
set -Eeuo pipefail
if [[ "${1:-}" != "./run.sh" ]]; then
  exec "$@"
fi
: "${RUNNER_DIR:?RUNNER_DIR is required}"
: "${RUNNER_NAME:?RUNNER_NAME is required}"
sudo -n --preserve-env=RUNNER_DIR,RUNNER_NAME,CACHE_MAX_MB,MIN_FREE_MB,MIN_FREE_PERCENT \
  python3 /opt/miraigrid/runtime/maintenance.py initialize
case "${BUILDKIT_MODE:-private}" in
  private)
    : "${BUILDX_BUILDER:?Private BuildKit needs a unique builder name}"
    if ! docker buildx inspect "$BUILDX_BUILDER" >/dev/null 2>&1; then
      docker buildx create --name "$BUILDX_BUILDER" --driver remote \
        --driver-opt default-load=true unix:///run/miraigrid-buildkit/buildkitd.sock >/dev/null
    fi
    timeout 60s docker buildx inspect "$BUILDX_BUILDER" --bootstrap >/dev/null
    ;;
  host)
    # Explicit LXC opt-out: ordinary jobs can start without a privileged daemon.
    # Host build cache is outside the private BuildKit GC budget.
    unset BUILDX_BUILDER
    docker buildx use default
    ;;
  *) echo 'Invalid BUILDKIT_MODE; use private or host.' >&2; exit 1 ;;
esac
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
