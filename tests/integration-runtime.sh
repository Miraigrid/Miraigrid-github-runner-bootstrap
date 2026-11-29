#!/usr/bin/env bash
# Disposable fake registration: never connects to GitHub or touches real runners.
set -Eeuo pipefail
export BOOTSTRAP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
export RUNNER_IMAGE="${RUNNER_IMAGE:-miraigrid-runner:test}"
fixture="$(mktemp -d "$BOOTSTRAP_DIR/.integration.XXXXXX")"
export COMPOSE_PROJECT="miraigrid-runtime-test-$(basename "$fixture" | tr '[:upper:].' '[:lower:]-')"
export RUNNER_NAME=runtime-test RUNNER_DIR="$fixture/state" RUNNER_CACHE_DIR="$fixture/cache"
export DOCKER_GID="$(stat -c '%g' /var/run/docker.sock)"
export CACHE_MAX_MB=64 MIN_FREE_MB=0 MIN_FREE_PERCENT=0
image="$COMPOSE_PROJECT:smoke"
compose() { docker compose -p "$COMPOSE_PROJECT" -f "$BOOTSTRAP_DIR/compose.yml" "$@"; }
cleanup() {
  compose down --volumes >/dev/null 2>&1 || true
  docker image rm "$image" >/dev/null 2>&1 || true
  python3 - "$fixture" "$BOOTSTRAP_DIR" <<'PY'
import pathlib,shutil,sys
path=pathlib.Path(sys.argv[1]); root=pathlib.Path(sys.argv[2])
assert path.resolve().parent == root.resolve() and path.name.startswith('.integration.')
shutil.rmtree(path)
PY
}
trap cleanup EXIT
mkdir -p "$RUNNER_DIR" "$RUNNER_CACHE_DIR" "$fixture/context"
printf '{"agentName":"runtime-test"}' > "$RUNNER_DIR/.runner"
printf '#!/usr/bin/env bash\nexec sleep 600\n' > "$RUNNER_DIR/run.sh"
chmod 755 "$fixture" "$RUNNER_DIR/run.sh"
chown -R 1001:1001 "$RUNNER_DIR" "$RUNNER_CACHE_DIR"
compose up -d
id="$(compose ps -q runner)"
buildkit="$(compose ps -q buildkit)"
for _ in $(seq 1 30); do
  if docker exec "$id" test -f /cache/.miraigrid-cache.json && docker exec "$id" docker buildx inspect "$COMPOSE_PROJECT" --bootstrap >/dev/null 2>&1; then break; fi
  sleep 2
done
[[ "$(docker inspect -f '{{.HostConfig.LogConfig.Type}}' "$id")" == none ]]
[[ "$(docker inspect -f '{{.HostConfig.LogConfig.Type}}' "$buildkit")" == none ]]
docker exec "$id" bash -ec 'echo warm > /cache/npm/preserve; test -x /cache/tools/node/20.19.5/x64/bin/node; test -x /cache/tools/go/1.23.12/x64/bin/go'
printf 'FROM scratch\nCOPY hello /hello\n' > "$fixture/context/Dockerfile"
printf 'built without fetching a base image\n' > "$fixture/context/hello"
docker cp "$fixture/context" "$id:/cache/tmp/context"
docker exec "$id" docker build -t "$image" /cache/tmp/context
docker image inspect "$image" >/dev/null
docker exec "$id" cp /bin/sleep /cache/tmp/Runner.Worker
docker exec -d "$id" /cache/tmp/Runner.Worker 30
docker exec "$id" sudo -n --preserve-env=RUNNER_DIR,RUNNER_NAME,CACHE_MAX_MB,MIN_FREE_MB,MIN_FREE_PERCENT \
  python3 /opt/miraigrid/runtime/maintenance.py idle | python3 -c 'import json,sys; assert json.load(sys.stdin).get("skipped") == "runner job is active"'
docker exec "$id" pkill -x Runner.Worker
docker run --rm --network none --entrypoint bash -v "$RUNNER_CACHE_DIR:/cache" \
  -v "$BOOTSTRAP_DIR/tests:/tests:ro" "$RUNNER_IMAGE" /tests/smoke-runtime.sh
compose up -d --force-recreate runner
id="$(compose ps -q runner)"
docker exec "$id" grep -qx warm /cache/npm/preserve
echo 'Runtime integration passed: private BuildKit, image load, no logs, offline browser, persistent cache.'
