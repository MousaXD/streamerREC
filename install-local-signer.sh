#!/usr/bin/env bash
# Reproducible, opt-in install for the isolated broker. Never stops recordings.
set -euo pipefail
cd -- "$(dirname -- "$0")"
revision=e7866d477bc169b63354e20fd22a6db24e64bb22
bundle_sha=dee22566273d398e074df6db40f39cfd827f6b8efd6fc382de03c44c501299ac
check_deployment() {
  # Compose cannot enforce the internal flag on an externally managed network.
  # Check it without creating, connecting, or restarting any container.
  local network
  network="$(docker network inspect --format '{{.Internal}} {{.Driver}}' streamerrec_isolated)" || return 1
  [[ "$network" == 'true bridge' ]] || {
    echo 'Expected the internal streamerrec_isolated bridge; refusing unsafe signer configuration.' >&2
    return 1
  }
  docker compose -p streamrec-signer -f compose.signer.yml config --quiet
}
ensure_signer_stopped() {
  local state
  state="$(docker ps --all --filter 'name=^/streamrec-local-signer$' --format '{{.State}}')" || return 1
  case "$state" in
    ''|created|exited) ;;
    *) echo 'Stop only the local signer before reinstalling; the recorder does not need to stop.' >&2; return 1 ;;
  esac
}
require_build_space() {
  local available
  available="$(df -Pk -- "$1" | awk 'NR==2 {print $4}')"
  # Conservative preflight for a locked Rust build. This is not a quota.
  [[ "$available" =~ ^[0-9]+$ ]] && (( available >= 5 * 1024 * 1024 )) || {
    echo "At least 5 GiB of free space is required before building the signer ($1)." >&2
    return 1
  }
}
if [[ "$#" == 1 && ( "$1" == --check || "$1" == --check-strict ) ]]; then
  check_deployment
  docker image inspect --format '{{.Id}}' streamerrec-streamrec:latest >/dev/null
  [[ -d .local-signer && ! -L .local-signer && -d backup-control && ! -L backup-control ]] || {
    echo 'Missing or invalid signer asset directory.' >&2
    exit 1
  }
  for asset in .local-signer/ttl-live-api .local-signer/webmssdk.js .local-signer/revision .local-signer/broker.key backup-control/local-signer.key; do
    [[ -f "$asset" && ! -L "$asset" && -s "$asset" ]] || { echo "Missing or invalid signer asset: $asset" >&2; exit 1; }
  done
  [[ -x .local-signer/ttl-live-api ]] || { echo 'Signer binary is not executable.' >&2; exit 1; }
  # New installs record a digest in the completion marker. The old one-line
  # format is accepted only as explicitly unverified legacy evidence.
  python3 - "$revision" "$1" <<'PY'
import hashlib, hmac, os, re, stat, sys

def open_regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    f = os.fdopen(fd, 'rb')
    if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
        f.close()
        raise OSError('Not a regular file')
    return f

try:
    with open_regular('.local-signer/revision') as marker:
        data = marker.read(256)
    prefix = sys.argv[1].encode('ascii') + b'\n'
    if data == prefix:
        if sys.argv[2] == '--check-strict':
            raise SystemExit('Legacy signer marker has no binary digest; strict check requires a verified reinstall.')
        print('Warning: legacy signer marker; binary digest is unverified. Use --check-strict to require verification.', file=sys.stderr)
    elif not data.startswith(prefix):
        raise SystemExit('Signer revision does not match the pinned revision.')
    else:
        match = re.fullmatch(rb'binary_sha256=([0-9a-f]{64})\n', data[len(prefix):])
        if not match:
            raise SystemExit('Invalid signer binary digest marker.')
        digest = hashlib.sha256()
        with open_regular('.local-signer/ttl-live-api') as binary:
            for chunk in iter(lambda: binary.read(1024 * 1024), b''):
                digest.update(chunk)
        if not hmac.compare_digest(digest.hexdigest().encode('ascii'), match.group(1)):
            raise SystemExit('Signer binary checksum does not match.')
except OSError:
    raise SystemExit('Could not read signer revision or binary.')
PY
  printf '%s  %s\n' "$bundle_sha" .local-signer/webmssdk.js | sha256sum --status -c || {
    echo 'Signer SDK checksum does not match.' >&2
    exit 1
  }
  # Read bounded, regular key files without printing their contents or putting
  # them in command arguments. Named-user ACLs are expected; other access is not.
  python3 - <<'PY'
import hmac, os, re, stat

def read_key(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o007:
            raise ValueError
        key = f.read(66)
        if not re.fullmatch(rb'[0-9a-f]{64}\n?', key):
            raise ValueError
        return key

try:
    broker = read_key('.local-signer/broker.key')
    recorder = read_key('backup-control/local-signer.key')
    if not hmac.compare_digest(broker, recorder):
        raise ValueError
except (OSError, ValueError):
    raise SystemExit('Signer key files are invalid, insecure or do not match.')
PY
  echo 'Signer configuration, isolated network, local image and installed assets checked; no containers changed.'
  exit 0
fi
[[ "$#" == 0 ]] || { echo 'Usage: install-local-signer.sh [--check | --check-strict]' >&2; exit 1; }
for tool in git cargo curl sha256sum setfacl getfacl python3 docker; do
  command -v "$tool" >/dev/null || { echo "Missing required tool: $tool" >&2; exit 1; }
done
test -d backup-control && test ! -L backup-control || { echo 'Install the host backup worker first.' >&2; exit 1; }
check_deployment
ensure_signer_stopped
build_root="$(cd -- "${TMPDIR:-/tmp}" && pwd -P)"
require_build_space "$build_root"
# Cargo may cache dependencies on a different filesystem from its target.
cargo_cache="${CARGO_HOME:-$HOME/.cargo}"
if [[ "$cargo_cache" == /* ]]; then
  while [[ ! -d "$cargo_cache" ]]; do cargo_cache="$(dirname -- "$cargo_cache")"; done
  require_build_space "$cargo_cache"
fi
uid="$(printenv STREAMREC_HOST_UID || true)"
if [[ -z "$uid" ]]; then
  uid="$(getfacl -cpn backup-control | awk -F: '$1=="user" && $2~/^[0-9]+$/ {print $2}')"
fi
[[ "$uid" =~ ^[0-9]+$ ]] || { echo 'Set STREAMREC_HOST_UID to the recorder mapped host UID.' >&2; exit 1; }
umask 077
test ! -L .local-signer
mkdir -p .local-signer
chmod 700 .local-signer
# Build in an isolated disposable directory, never from an unpinned checkout.
build=''
stage=''
tmp=''
cleanup() {
  if [[ -n "$tmp" ]]; then rm -f -- "$tmp"; fi
  if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
  if [[ -n "$build" ]]; then rm -rf -- "$build"; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
build="$(mktemp -d "$build_root/streamrec-signer-build.XXXXXX")"
echo "Building pinned fork in $build"
git -C "$build" init -q
git -C "$build" fetch --depth 1 https://github.com/MousaXD/tiktok-signer.git "$revision"
git -C "$build" checkout --detach FETCH_HEAD
test "$(git -C "$build" rev-parse HEAD)" = "$revision"
(cd "$build"; nice -n 15 env CARGO_TARGET_DIR="$build/target" CARGO_BUILD_JOBS=1 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 cargo build --locked -p ttl-live-api)
curl --fail --silent --show-error --proto '=https' --max-time 30 --max-filesize 1048576 \
  -o "$build/webmssdk.js" \
  'https://sf16-website-login.neutral.ttwstatic.com/obj/tiktok_web_login_static/webmssdk/1.0.0.388/webmssdk.js'
printf '%s  %s\n' "$bundle_sha" "$build/webmssdk.js" | sha256sum -c
# Recheck after the potentially long build before touching installed assets.
check_deployment
ensure_signer_stopped
# Stage before moving; preserve the existing local key if present.
python3 - <<'PY'
import os, pathlib, re, secrets, stat
p=pathlib.Path('.local-signer/broker.key')
try:
    fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
except FileExistsError:
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as f:
        info=os.fstat(f.fileno())
        assert stat.S_ISREG(info.st_mode) and not info.st_mode&7
        assert re.fullmatch(rb'[0-9a-f]{64}\n?',f.read(66)), 'Invalid existing broker key'
else:
    with os.fdopen(fd,'w') as f:f.write(secrets.token_hex(32)+'\n')
PY
stage="$(mktemp -d .local-signer/.install.XXXXXX)"
install -m 700 "$build/target/debug/ttl-live-api" "$stage/ttl-live-api"
install -m 600 "$build/webmssdk.js" "$stage/webmssdk.js"
setfacl -m "u:$uid:r-x" .local-signer "$stage/ttl-live-api"
setfacl -m "u:$uid:r--" "$stage/webmssdk.js" .local-signer/broker.key
tmp="$(mktemp backup-control/.local-signer-key.XXXXXX)"
install -m 600 .local-signer/broker.key "$tmp"
setfacl -m "u:$uid:r--" "$tmp"
binary_digest="$(sha256sum < "$stage/ttl-live-api")"
binary_digest="${binary_digest%% *}"
[[ "$binary_digest" =~ ^[0-9a-f]{64}$ ]] || { echo 'Could not hash staged signer binary.' >&2; exit 1; }
printf '%s\nbinary_sha256=%s\n' "$revision" "$binary_digest" > "$stage/revision"
ensure_signer_stopped
# The marker is the completion record. Invalidate it before the first asset
# replacement so an interrupted reinstall cannot pass the manual preflight.
rm -f -- .local-signer/revision
mv -T "$stage/ttl-live-api" .local-signer/ttl-live-api
mv -T "$stage/webmssdk.js" .local-signer/webmssdk.js
mv -T "$tmp" backup-control/local-signer.key
mv -T "$stage/revision" .local-signer/revision
echo 'Installed. Start with: docker compose -p streamrec-signer -f compose.signer.yml up -d --no-deps local-signer'
echo 'Before a later manual start, use: ./install-local-signer.sh --check-strict'
echo 'Temporary build checkout and staging files are removed on exit.'
