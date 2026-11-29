#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ORG=Miraigrid
API_VERSION=2026-03-10
RUNNER_IMAGE="${RUNNER_IMAGE:-}"
BUILDKIT_MODE="${BUILDKIT_MODE:-}"
BUILDKIT_IMAGE="${BUILDKIT_IMAGE:-}"
RUNNER_ROOT=/opt/miraigrid-runners
CACHE_ROOT=/opt/miraigrid-runner-cache
RUNNER_NAME=""
RUNNER_LABELS=miraigrid,docker
CACHE_MAX_MB="${CACHE_MAX_MB:-}"
MIN_FREE_MB="${MIN_FREE_MB:-}"
MIN_FREE_PERCENT="${MIN_FREE_PERCENT:-}"

usage() {
  cat <<'EOF'
Usage: sudo ./install.sh --name NAME [--labels LABELS] [--image IMAGE] [--buildkit private|host]
                         [--cache-max-mb MB] [--min-free-mb MB]

Every runner has private state and persistent dependency caches.
For an existing first-generation runner, use migrate.py instead.
EOF
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --name) RUNNER_NAME="${2:?missing name}"; shift 2 ;;
    --labels) RUNNER_LABELS="${2:?missing labels}"; shift 2 ;;
    --image) RUNNER_IMAGE="${2:?missing image}"; shift 2 ;;
    --buildkit) BUILDKIT_MODE="${2:?missing BuildKit mode}"; shift 2 ;;
    --cache-max-mb) CACHE_MAX_MB="${2:?missing cache budget}"; shift 2 ;;
    --min-free-mb) MIN_FREE_MB="${2:?missing free disk threshold}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 1 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo 'Run with sudo.' >&2; exit 1; }
[[ "$RUNNER_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo 'A valid --name is required.' >&2; exit 1; }
RUNNER_SLUG="$(printf '%s' "$RUNNER_NAME" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9_-]+/-/g; s/-+$//')"
RUNNER_DIR="${RUNNER_ROOT}/${RUNNER_SLUG}"
RUNNER_CACHE_DIR="${CACHE_ROOT}/${RUNNER_SLUG}"
COMPOSE_PROJECT="miraigrid-${RUNNER_SLUG}"
META_FILE="${RUNNER_DIR}/.miraigrid-bootstrap"

if ! command -v curl >/dev/null || ! command -v jq >/dev/null || ! command -v python3 >/dev/null || ! command -v docker >/dev/null; then
  command -v apt-get >/dev/null || { echo 'Preinstall curl, jq, Python 3, Docker and Compose v2.' >&2; exit 1; }
  apt-get update
  apt-get install -y --no-install-recommends ca-certificates curl jq python3
  if ! command -v docker >/dev/null; then
    script="$(mktemp)"; curl -fsSL https://get.docker.com -o "$script"; sh "$script"; rm -f "$script"
  fi
fi
stored() { sed -n "s/^${1}=//p" "$META_FILE" | head -n1; }
if [[ -f "$META_FILE" ]]; then
  [[ "$(stored RUNNER_NAME)" == "$RUNNER_NAME" ]] || { echo 'Runner directory belongs to another runner name.' >&2; exit 1; }
  [[ "$(stored RUNNER_DIR)" == "$RUNNER_DIR" && "$(stored RUNNER_CACHE_DIR)" == "$RUNNER_CACHE_DIR" ]] || {
    echo 'Existing metadata needs cache migration before an upgrade.' >&2; exit 1;
  }
  RUNNER_IMAGE="${RUNNER_IMAGE:-$(stored RUNNER_IMAGE)}"
  BUILDKIT_MODE="${BUILDKIT_MODE:-$(stored BUILDKIT_MODE)}"
  BUILDKIT_IMAGE="${BUILDKIT_IMAGE:-$(stored BUILDKIT_IMAGE)}"
  COMPOSE_PROJECT="$(stored COMPOSE_PROJECT)"
  MIN_FREE_MB="${MIN_FREE_MB:-$(stored MIN_FREE_MB)}"
  MIN_FREE_PERCENT="${MIN_FREE_PERCENT:-$(stored MIN_FREE_PERCENT)}"
fi
RUNNER_IMAGE="${RUNNER_IMAGE:-ghcr.io/miraigrid/miraigrid-runner-runtime:2026.11-r1}"
BUILDKIT_MODE="${BUILDKIT_MODE:-private}"
BUILDKIT_IMAGE="${BUILDKIT_IMAGE:-moby/buildkit:v0.20.2}"
[[ "$BUILDKIT_MODE" == private || "$BUILDKIT_MODE" == host ]] || { echo 'BuildKit mode must be private or host.' >&2; exit 1; }
MIN_FREE_MB="${MIN_FREE_MB:-5120}"
MIN_FREE_PERCENT="${MIN_FREE_PERCENT:-20}"
[[ "$COMPOSE_PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || { echo 'Invalid Compose project.' >&2; exit 1; }
[[ "$RUNNER_IMAGE" != *[$'\n\r\t ']* ]] || { echo 'Invalid image reference.' >&2; exit 1; }
for value in "$MIN_FREE_MB" "$MIN_FREE_PERCENT"; do
  [[ "$value" =~ ^[0-9]+$ ]] || { echo 'Disk thresholds must be nonnegative integers.' >&2; exit 1; }
done
(( MIN_FREE_PERCENT < 100 )) || { echo 'MIN_FREE_PERCENT must be below 100.' >&2; exit 1; }
if [[ -z "$CACHE_MAX_MB" ]]; then
  if [[ -f "$META_FILE" ]]; then CACHE_MAX_MB="$(sed -n 's/^CACHE_MAX_MB=//p' "$META_FILE" | head -n1)"; fi
  if [[ -z "$CACHE_MAX_MB" ]]; then
    total_kb="$(df -Pk /opt | awk 'NR==2 {print $2}')"
    if (( total_kb < 32 * 1024 * 1024 )); then CACHE_MAX_MB=3072; else CACHE_MAX_MB=6144; fi
  fi
fi
[[ "$CACHE_MAX_MB" =~ ^[1-9][0-9]*$ ]] || { echo 'Cache budget must be a positive integer.' >&2; exit 1; }
if [[ -f /opt/miraigrid-runner/.runner ]]; then
  legacy_name="$(python3 -c 'import json; print(json.load(open("/opt/miraigrid-runner/.runner", encoding="utf-8-sig")).get("agentName", ""))')"
  [[ "$legacy_name" != "$RUNNER_NAME" ]] || { echo 'Use migrate.py to preserve this legacy runner and its caches.' >&2; exit 1; }
fi
if [[ -f "$META_FILE" ]]; then
  stored_name="$(sed -n 's/^RUNNER_NAME=//p' "$META_FILE" | head -n1)"
  [[ "$stored_name" == "$RUNNER_NAME" ]] || { echo 'Runner directory belongs to another runner name.' >&2; exit 1; }
  docker ps -aq --filter "label=com.docker.compose.project=${COMPOSE_PROJECT}" --filter label=com.docker.compose.service=runner | \
    while read -r id; do
      [[ -z "$id" ]] || docker inspect -f '{{range .Mounts}}{{println .Destination}}{{end}}' "$id" | grep -qx /cache || {
        echo 'Existing container has no managed cache mount; use migrate.py before recreating it.' >&2; exit 1;
      }
    done
fi
docker compose version >/dev/null || { echo 'Docker Compose v2 is required.' >&2; exit 1; }
[[ -S /var/run/docker.sock ]] || { echo 'Docker is not running.' >&2; exit 1; }
if ! docker image inspect "$RUNNER_IMAGE" >/dev/null 2>&1; then
  docker pull "$RUNNER_IMAGE" || { echo 'Publish the runtime workflow or build this Dockerfile before installing.' >&2; exit 1; }
fi
docker run --rm --entrypoint python3 "$RUNNER_IMAGE" -c 'import pathlib; assert pathlib.Path("/opt/miraigrid/runtime/maintenance.py").is_file()'
if [[ "$BUILDKIT_MODE" == private ]] && ! docker image inspect "$BUILDKIT_IMAGE" >/dev/null 2>&1; then
  docker pull "$BUILDKIT_IMAGE"
fi
mkdir -p "$RUNNER_DIR" "$RUNNER_CACHE_DIR"
[[ ! -L "$RUNNER_DIR" && ! -L "$RUNNER_CACHE_DIR" ]] || { echo 'Runner/cache roots cannot be symlinks.' >&2; exit 1; }
python3 - "$RUNNER_DIR" "$RUNNER_CACHE_DIR" <<'PY'
import pathlib,sys
for raw in sys.argv[1:]:
    path=pathlib.Path(raw)
    if path.resolve() != path:
        raise SystemExit('Runner/cache path contains a symlink')
PY
export RUNNER_DIR
if [[ ! -x "$RUNNER_DIR/config.sh" ]]; then
  [[ ! -f "$RUNNER_DIR/.runner" ]] || { echo 'Registered runner has missing application files.' >&2; exit 1; }
  docker run --rm --user 0 --entrypoint bash -e RUNNER_DIR \
    -v "$RUNNER_DIR:$RUNNER_DIR" "$RUNNER_IMAGE" \
    -c 'cp -a /home/runner/. "$RUNNER_DIR"/; chown -R 1001:1001 "$RUNNER_DIR"'
fi
chown 1001:1001 "$RUNNER_CACHE_DIR"
DOCKER_GID="$(stat -c '%g' /var/run/docker.sock)"
BOOTSTRAP_DIR="$SCRIPT_DIR"
export RUNNER_DIR RUNNER_NAME RUNNER_CACHE_DIR COMPOSE_PROJECT RUNNER_IMAGE DOCKER_GID CACHE_MAX_MB MIN_FREE_MB MIN_FREE_PERCENT RUNNER_LABELS BOOTSTRAP_DIR BUILDKIT_MODE BUILDKIT_IMAGE
cat > "$META_FILE" <<EOF
RUNNER_NAME=${RUNNER_NAME}
RUNNER_SLUG=${RUNNER_SLUG}
COMPOSE_PROJECT=${COMPOSE_PROJECT}
RUNNER_DIR=${RUNNER_DIR}
RUNNER_CACHE_DIR=${RUNNER_CACHE_DIR}
RUNNER_IMAGE=${RUNNER_IMAGE}
BOOTSTRAP_DIR=${BOOTSTRAP_DIR}
BUILDKIT_MODE=${BUILDKIT_MODE}
BUILDKIT_IMAGE=${BUILDKIT_IMAGE}
DOCKER_GID=${DOCKER_GID}
CACHE_MAX_MB=${CACHE_MAX_MB}
MIN_FREE_MB=${MIN_FREE_MB}
MIN_FREE_PERCENT=${MIN_FREE_PERCENT}
EOF
chmod 600 "$META_FILE"
COMPOSE_FILES=(-f "$SCRIPT_DIR/compose.yml")
if [[ "$BUILDKIT_MODE" == private ]]; then COMPOSE_FILES+=(-f "$SCRIPT_DIR/compose.buildkit.yml"); fi
compose() { docker compose --env-file "$META_FILE" -p "$COMPOSE_PROJECT" "${COMPOSE_FILES[@]}" "$@"; }
compose config --quiet
if [[ ! -f "$RUNNER_DIR/.runner" ]]; then
  if [[ -z "${GITHUB_ADMIN_TOKEN:-}" ]]; then
    read -r -s -p 'GitHub PAT (organization Self-hosted runners: Read and write): ' GITHUB_ADMIN_TOKEN; echo
  fi
  [[ -n "$GITHUB_ADMIN_TOKEN" ]] || { echo 'GitHub token cannot be empty.' >&2; exit 1; }
  response="$(curl -fsSL -X POST -H 'Accept: application/vnd.github+json' \
    -H "Authorization: Bearer ${GITHUB_ADMIN_TOKEN}" -H "X-GitHub-Api-Version: ${API_VERSION}" \
    "https://api.github.com/orgs/${ORG}/actions/runners/registration-token")"
  REGISTRATION_TOKEN="$(jq -er '.token' <<< "$response")"
  unset GITHUB_ADMIN_TOKEN response
  compose run --rm --no-deps -e RUNNER_REGISTRATION_TOKEN="$REGISTRATION_TOKEN" -e RUNNER_LABELS runner bash -c \
    './config.sh --unattended --url https://github.com/Miraigrid --token "$RUNNER_REGISTRATION_TOKEN" --name "$RUNNER_NAME" --labels "$RUNNER_LABELS" --work _work'
  unset REGISTRATION_TOKEN
fi
if [[ -f "$RUNNER_DIR/.runner" ]]; then
  while read -r id; do
    [[ -n "$id" ]] || continue
    if docker top "$id" -eo comm 2>/dev/null | grep -qx Runner.Worker; then
      echo 'Runner has an active job; retry in an idle maintenance window.' >&2; exit 1
    fi
  done < <(docker ps -q --filter "label=com.docker.compose.project=${COMPOSE_PROJECT}" --filter label=com.docker.compose.service=runner)
fi
compose up -d --remove-orphans runner
compose ps runner
echo "Runner ${RUNNER_NAME} started. Use status.sh --name ${RUNNER_NAME} for storage status."
