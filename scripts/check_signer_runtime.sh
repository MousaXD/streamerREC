#!/usr/bin/env bash
# Hosted CI only: verify a previously built canonical runtime image.
# No provider SDK, real credentials, admission permits, provider I/O,
# builds or pulls. The gate test uses a public non-secret sentinel only.
set -euo pipefail

[[ $# == 1 && "$1" =~ ^sha256:[0-9a-f]{64}$ ]] || {
  echo 'Usage: bash scripts/check_signer_runtime.sh <local-image-id>' >&2
  exit 2
}
image="$1"
[[ "$(docker image inspect --format '{{.Id}}' "$image")" == "$image" ]]
[[ "$(docker image inspect --format '{{.Config.User}}' "$image")" == '999:999' ]]
[[ "$(docker image inspect --format '{{json .Config.Entrypoint}}' "$image")" == '["/usr/local/bin/ttl-live-api"]' ]]
[[ "$(docker image inspect --format '{{json .Config.Cmd}}' "$image")" == '["--help"]' ]]
echo "Canonical signer image: $image"

run=(docker run --rm --pull never --network none --read-only --cap-drop ALL
     --security-opt no-new-privileges --user 999:999
     --env TTL_SESSION_COOKIE= --env TTL_SESSION_FILE=/tmp/no-session
     --env RUST_LOG=off)

# Verify effective runtime controls, not just the image metadata.
"${run[@]}" --env API_KEYS= --entrypoint /bin/sh "$image" -ec '
  test "$(id -u)" = 999
  test "$(id -g)" = 999
  test -x /usr/local/bin/ttl-live-api
  command -v curl >/dev/null
  command -v sha256sum >/dev/null
  test -s /usr/share/doc/ttl-live-api/registry-notices/INDEX.json
  test -s /usr/share/doc/ttl-live-api/registry-notices/aws-lc-sys-0.47.0/aws-lc/LICENSE
  test -s /usr/share/doc/ttl-live-api/registry-notices/rquickjs-sys-0.14.0/quickjs/LICENSE
  awk '"'"'$1 == "CapEff:" { cap = ($2 == "0000000000000000") }
       $1 == "NoNewPrivs:" { nnp = ($2 == "1") }
       END { exit !(cap && nnp) }'"'"' /proc/self/status
  awk '"'"'$2 == "/" { ro = ($4 ~ /(^|,)ro(,|$)/) }
       END { exit !ro }'"'"' /proc/mounts
  test ! -e /signer/webmssdk.js
  test ! -e /signer-state/startup-permit
  test ! -e /signer-state/startup-attempted
  test ! -e /signer-state/runtime-blocked
  test ! -e /tmp/no-session
'

# Passing explicit arguments exercises the real image entrypoint, rather
# than the harmless default --help. Exact error and exit code distinguish
# intended policy rejection from Docker, loader or CLI errors.
expect_failure() {
  local expected="$1" output status=0
  shift
  output=$("${run[@]}" "$@" "$image" --bind 127.0.0.1:0 --bundle /signer/webmssdk.js 2>&1) || status=$?
  if [[ "$status" != 1 || "$output" != "Error: $expected" ]]; then
    printf 'Unexpected startup result (exit %s); expected exact error: %s\n' "$status" "$expected" >&2
    return 1
  fi
  printf 'Verified fail-closed startup (exit 1): %s\n' "$expected"
}

expect_failure 'The isolated broker requires its configured egress proxy' --env TTL_EVENT_PROXY= --env API_KEYS=
expect_failure 'Isolated broker requires API_KEYS' --env TTL_EVENT_PROXY=egress:3128 --env API_KEYS=

# main checks API_KEYS, binds loopback, reads a nonempty bundle and builds
# the HTTP client before RuntimeGate::start. Supply only inert local bytes
# and a public sentinel, never provider credentials or an actual SDK.
# Hosted Linux runners have passwordless sudo and a rootful Docker daemon;
# UID 999 must actually own the private writable state directory.
fixture="$(mktemp -d)"
cleanup() {
  local status=$?
  trap - EXIT
  # Preserve unexpected admission evidence instead of deleting its contents.
  if [[ -d "$fixture/state" ]] && ! rmdir -- "$fixture/state"; then
    echo 'Unexpected fixture state retained for inspection.' >&2
    exit 1
  fi
  rm -f -- "$fixture/inert.js"
  rmdir -- "$fixture"
  exit "$status"
}
trap cleanup EXIT
chmod 700 "$fixture"
mkdir -m 700 "$fixture/state"
printf '%s\n' '// Inert CI fixture; must never execute.' > "$fixture/inert.js"
chmod 400 "$fixture/inert.js"
sudo -n chown 999:999 "$fixture/state" "$fixture/inert.js"
mounts=(--mount "type=bind,src=$fixture/state,dst=/signer-state"
        --mount "type=bind,src=$fixture/inert.js,dst=/signer/webmssdk.js,readonly")
"${run[@]}" "${mounts[@]}" --entrypoint /bin/sh "$image" -ec '
  test "$(stat -c "%a:%u:%g" /signer-state)" = 700:999:999
  test -w /signer-state
  test -s /signer/webmssdk.js
  test ! -e /signer-state/startup-permit
  test ! -e /signer-state/startup-attempted
  test ! -e /signer-state/runtime-blocked
'
expect_failure 'Isolated broker startup admission blocked' \
  "${mounts[@]}" --env TTL_EVENT_PROXY=egress:3128 \
  --env API_KEYS=public-ci-sentinel=ci-no-admission
state_entry="$(sudo -n find "$fixture/state" -mindepth 1 -maxdepth 1 -print -quit)"
[[ -z "$state_entry" ]] || {
  echo 'Missing permit rejection unexpectedly changed private state.' >&2
  exit 1
}
echo 'Private admission state remained empty; no startup or runtime marker created.'
