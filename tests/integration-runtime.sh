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
export BUILDKIT_MODE=private
image="$COMPOSE_PROJECT:smoke"
compose() {
  files=(-f "$BOOTSTRAP_DIR/compose.yml")
  if [[ "$BUILDKIT_MODE" == private ]]; then files+=(-f "$BOOTSTRAP_DIR/compose.buildkit.yml"); fi
  docker compose -p "$COMPOSE_PROJECT" "${files[@]}" "$@"
}
cleanup() {
  docker compose -p "$COMPOSE_PROJECT" -f "$BOOTSTRAP_DIR/compose.yml" -f "$BOOTSTRAP_DIR/compose.buildkit.yml" down --volumes --remove-orphans >/dev/null 2>&1 || true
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
printf '#!/usr/bin/env bash\nprintf "%%s" "${BUILDX_BUILDER:-none}" > fixture-builder-mode\nexec sleep 600\n' > "$RUNNER_DIR/run.sh"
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
# Reproduce the real ownership boundary: checkout by uid 1001, post hook via sudo.
workspace="$RUNNER_DIR/_work/miraigrid-frontend/miraigrid-frontend"
docker exec -e GITHUB_WORKSPACE="$workspace" "$id" bash -ec '
  mkdir -p "$GITHUB_WORKSPACE"; cd "$GITHUB_WORKSPACE"
  git init -q
  printf "/node_modules/\n/out/\n" > .gitignore
  echo "tracked source" > source.txt; git add .gitignore source.txt
  mkdir node_modules out; echo generated > node_modules/generated; echo bundle > out/index.html
  dd if=/dev/zero of="$TMPDIR/finishing-job.tmp" bs=1M count=8 status=none
'
docker exec -e GITHUB_REPOSITORY=Miraigrid/miraigrid-frontend -e GITHUB_WORKSPACE="$workspace" \
  -e CACHE_MAX_MB=1 "$id" /opt/miraigrid/runtime/job-completed.sh
docker exec -e GITHUB_WORKSPACE="$workspace" "$id" bash -ec '
  test ! -e "$GITHUB_WORKSPACE/node_modules"; test ! -e "$GITHUB_WORKSPACE/out"
  grep -qx "tracked source" "$GITHUB_WORKSPACE/source.txt"; grep -qx warm /cache/npm/preserve
'
docker run --rm --network none --entrypoint bash -v "$RUNNER_CACHE_DIR:/cache" \
  -v "$BOOTSTRAP_DIR/tests:/tests:ro" "$RUNNER_IMAGE" /tests/smoke-runtime.sh
compose up -d --force-recreate runner
id="$(compose ps -q runner)"
docker exec "$id" grep -qx warm /cache/npm/preserve
# Explicit host mode must accept ordinary jobs without any privileged service.
export BUILDKIT_MODE=host
docker exec "$id" rm -f "$RUNNER_DIR/fixture-builder-mode"
compose up -d --force-recreate --remove-orphans runner
id="$(compose ps -q runner)"
for _ in $(seq 1 30); do
  if docker exec "$id" grep -qx none "$RUNNER_DIR/fixture-builder-mode" 2>/dev/null; then break; fi
  sleep 1
done
docker exec "$id" grep -qx none "$RUNNER_DIR/fixture-builder-mode"
[[ -z "$(docker ps -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT" --filter label=com.docker.compose.service=buildkit)" ]]
docker exec "$id" grep -qx warm /cache/npm/preserve
echo 'Runtime integration passed: private/host modes, sudo post hook, image load, no logs, offline browser, persistent cache.'
