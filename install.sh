#!/usr/bin/env bash
# Explicit local-image staging only. No builds, pulls, provider I/O or starts.
set -euo pipefail
cd -- "$(dirname -- "$0")"

fail() { printf '%s\n' "$*" >&2; exit 1; }
export COMPOSE_PROFILES=
compose=(docker compose --env-file /dev/null -p streamerrec -f docker-compose.yml)
signer=("${compose[@]}" --profile signer)

require_tool() { command -v "$1" >/dev/null || fail "Missing required host tool: $1"; }
require_uid() {
  [[ "${STREAMREC_HOST_UID:-}" =~ ^[1-9][0-9]*$ ]] ||
    fail 'Set STREAMREC_HOST_UID to the verified non-root host mapping for container UID 999.'
}
assets() {
  require_uid
  require_tool python3
  python3 scripts/prepare_deployment_assets.py "$1" "$STREAMREC_HOST_UID" "${@:2}"
}
require_image() {
  [[ "$1" =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'Provide a full reviewed local image ID.'
  local resolved
  resolved="$(docker image inspect --format '{{.Id}}' "$1")"
  [[ "$resolved" == "$1" ]] || fail 'Local image does not match reviewed identity.'
}
check_base() {
  require_tool docker
  "${compose[@]}" config --quiet
}

check_local_docker() {
  require_tool docker
  local endpoint
  [[ -z "${DOCKER_CONTEXT:-}" || -z "${DOCKER_HOST:-}" ]] ||
    fail 'Select one verified local Docker context or Unix socket.'
  endpoint="${DOCKER_HOST:-}"
  if [[ -z "$endpoint" ]]; then
    endpoint="$(docker context inspect --format '{{.Endpoints.docker.Host}}')"
  fi
  [[ "$endpoint" == unix:///* ]] || fail 'Use a verified local Docker Unix socket.'
}
check_docker_storage() {
  require_tool df
  require_tool awk
  local root free
  check_local_docker
  root="$(docker info --format '{{.DockerRootDir}}')"
  [[ "$root" == /* && -d "$root" ]] ||
    fail 'Docker storage filesystem is inaccessible; arrange approved local inspection.'
  free="$(df -Pk -- "$root" | awk 'NR==2 {print $4}')"
  [[ "$free" =~ ^[0-9]+$ ]] && ((free >= 20*1024*1024)) ||
    fail 'Less than 20 GiB free or unverified Docker storage.'
}

# Check the Compose labels and fixed name, including renamed legacy containers.
# Do not inspect secret-bearing configuration or print Docker environment.
check_conflicts() {
  local legacy existing state
  legacy="$(docker ps --all --filter 'label=com.docker.compose.project=streamrec-signer' \
    --filter 'label=com.docker.compose.service=local-signer' --format '{{.State}}')"
  while IFS= read -r state; do
    case "$state" in
      ''|created|exited) ;;
      *) fail 'Legacy signer is active or its state is uncertain; defer migration.' ;;
    esac
  done <<< "$legacy"
  existing="$(docker ps --all --filter 'name=^/streamrec-local-signer$' \
    --format '{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.service"}}|{{.State}}')"
  case "$existing" in
    ''|'streamerrec|local-signer|created'|'streamerrec|local-signer|exited') ;;
    *) fail 'Signer name is occupied by a legacy, active or unverified container; defer migration.' ;;
  esac
  existing_signer="$existing"
  legacy_signer="$legacy"
}
check_network() {
  local network
  network="$(docker network inspect --format '{{.Internal}} {{.Driver}}' streamerrec_isolated)"
  [[ "$network" == 'true bridge' ]] || fail 'Expected the internal streamerrec_isolated bridge.'
}
# The Compose config hash protects against accidentally reusing a stopped
# container from a different checkout, mount layout or image configuration.
config_hash() {
  local line
  line="$("${signer[@]}" config --hash "$1")"
  [[ "$line" =~ ^$1[[:space:]]([0-9a-f]{64})$ ]] || fail 'Compose service config identity is unverified.'
  printf '%s\n' "${BASH_REMATCH[1]}"
}
check_container() {
  local id="$1" expected_image="$2" service="$3" actual expected_hash
  expected_hash="$(config_hash "$service")"
  actual="$(docker container inspect --format '{{.Image}} {{.State.Status}} {{index .Config.Labels "com.docker.compose.config-hash"}}' "$id")"
  [[ "$actual" == "$expected_image created $expected_hash" ]] ||
    fail 'Existing container image, configuration or never-started state does not match the reviewed candidate; preserve it.'
}
base_containers() {
  local entries service id expected
  entries="$(docker ps --all --filter 'label=com.docker.compose.project=streamerrec' \
    --format '{{.Label "com.docker.compose.service"}}|{{.ID}}')"
  base_count=0
  declare -A seen=()
  while IFS='|' read -r service id; do
    [[ -n "$service" || -n "$id" ]] || continue
    case "$service" in
      egress) expected="$STREAMREC_EGRESS_IMAGE" ;;
      streamrec) expected="$STREAMREC_RECORDER_IMAGE" ;;
      ingress) expected="$STREAMREC_INGRESS_IMAGE" ;;
      *) fail 'Existing project has unexpected services; use the upgrade runbook.' ;;
    esac
    [[ "$id" =~ ^[0-9a-f]{12,64}$ && -z "${seen[$service]:-}" ]] ||
      fail 'Ambiguous existing recorder project; preserve it.'
    check_container "$id" "$expected" "$service"
    seen[$service]=1
    ((base_count+=1))
  done <<< "$entries"
}
select_signer() {
  check_docker_storage
  require_image "$1"
  # Use the immutable image ID for creation, even when the image was imported
  # using a GHCR digest. A mutable tag must never select the actual candidate.
  export STREAMREC_SIGNER_IMAGE="$1"
  "${signer[@]}" config --quiet
  check_network
  check_conflicts
  assets check-signer
  if [[ -n "$existing_signer" ]]; then
    check_container streamrec-local-signer "$1" local-signer
  fi
}

case "${1:-}" in
  --check)
    [[ $# == 1 ]] || fail 'Usage: install.sh --check'
    check_base
    echo 'Default recorder Compose configuration checked; no containers changed.'
    ;;
  --prepare-recorder)
    [[ $# == 1 ]] || fail 'Usage: STREAMREC_HOST_UID=<uid> install.sh --prepare-recorder'
    assets prepare-recorder
    echo 'Private recorder directories prepared or verified; no containers changed.'
    ;;
  --prepare-signer)
    [[ $# == 2 ]] || fail 'Usage: STREAMREC_HOST_UID=<uid> install.sh --prepare-signer <offline-sdk-file>'
    check_local_docker
    check_conflicts
    [[ -z "$existing_signer" ]] || fail 'Existing unified signer; do not modify its assets.'
    assets prepare-signer "$2"
    echo 'Signer key pair and SDK prepared or verified; no admission created.'
    ;;
  --enroll-first-signer)
    [[ $# == 2 && "$2" == --confirm-first-attempt ]] ||
      fail 'Usage: STREAMREC_HOST_UID=<uid> install.sh --enroll-first-signer --confirm-first-attempt'
    check_local_docker
    check_conflicts
    [[ -z "$existing_signer" && -z "$legacy_signer" ]] ||
      fail 'Existing signer history; first admission is not available.'
    assets enroll-first-signer
    echo 'First startup admission created; no containers started.'
    ;;
  --install-recorder)
    [[ $# == 4 ]] || fail 'Usage: install.sh --install-recorder <egress-id> <recorder-id> <ingress-id>'
    check_docker_storage
    require_image "$2"
    require_image "$3"
    require_image "$4"
    export STREAMREC_EGRESS_IMAGE="$2" STREAMREC_RECORDER_IMAGE="$3" STREAMREC_INGRESS_IMAGE="$4"
    check_base
    assets check-recorder
    existing_network="$(docker network ls --filter 'name=^streamerrec_isolated$' --format '{{.Name}}')"
    if [[ -n "$existing_network" ]]; then
      [[ "$existing_network" == streamerrec_isolated ]] || fail 'Ambiguous isolated network.'
      check_network
    fi
    base_containers
    if [[ "$base_count" != 3 ]]; then
      "${compose[@]}" create --no-build --pull never --no-recreate egress streamrec ingress
      base_containers
      [[ "$base_count" == 3 ]] || fail 'Incomplete recorder staging; preserve the staged containers.'
    fi
    check_network
    echo 'Reviewed recorder containers staged, not started. Review before explicitly starting them.'
    ;;
  --check-signer)
    [[ $# == 2 ]] || fail 'Usage: install.sh --check-signer <reviewed-local-image-id>'
    require_tool docker
    select_signer "$2"
    echo "Signer staging preconditions checked; local image: $2"
    echo 'No containers changed. This is not runtime readiness or authorization to start.'
    ;;
  --upgrade-signer)
    [[ $# == 2 ]] || fail 'Usage: install.sh --upgrade-signer <reviewed-local-image-id>'
    require_tool docker
    select_signer "$2"
    if [[ -z "$existing_signer" ]]; then
      # The signer has no depends_on entries. Never recreate any container.
      "${signer[@]}" create --no-build --pull never --no-recreate local-signer
      check_container streamrec-local-signer "$2" local-signer
    fi
    echo 'Reviewed signer container staged, not started. Separate startup authorization is required.'
    ;;
  *)
    fail 'Usage: install.sh --check | --prepare-recorder | --prepare-signer <offline-sdk> | --enroll-first-signer --confirm-first-attempt | --install-recorder <egress-id> <recorder-id> <ingress-id> | --check-signer <id> | --upgrade-signer <id>'
    ;;
esac
