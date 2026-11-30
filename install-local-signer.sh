#!/usr/bin/env bash
# Reproducible, opt-in install for the isolated broker. Never stops recordings.
set -euo pipefail
cd -- "$(dirname -- "$0")"
revision=e7866d477bc169b63354e20fd22a6db24e64bb22
bundle_sha=dee22566273d398e074df6db40f39cfd827f6b8efd6fc382de03c44c501299ac
for tool in git cargo curl sha256sum setfacl getfacl python3 docker; do
  command -v "$tool" >/dev/null || { echo "Missing required tool: $tool" >&2; exit 1; }
done
test -d backup-control && test ! -L backup-control || { echo 'Install the host backup worker first.' >&2; exit 1; }
if [[ "$(docker inspect streamrec-local-signer --format '{{.State.Running}}' 2>/dev/null || true)" == true ]]; then
  echo 'Stop only the local signer before reinstalling; the recorder does not need to stop.' >&2
  exit 1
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
build="$(mktemp -d /tmp/streamrec-signer-build.XXXXXX)"
echo "Building pinned fork in $build"
git -C "$build" init -q
git -C "$build" fetch --depth 1 https://github.com/MousaXD/tiktok-signer.git "$revision"
git -C "$build" checkout --detach FETCH_HEAD
test "$(git -C "$build" rev-parse HEAD)" = "$revision"
(cd "$build"; nice -n 15 env CARGO_BUILD_JOBS=1 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 cargo build --locked -p ttl-live-api)
curl --fail --silent --show-error --proto '=https' --max-time 30 --max-filesize 1048576 \
  -o "$build/webmssdk.js" \
  'https://sf16-website-login.neutral.ttwstatic.com/obj/tiktok_web_login_static/webmssdk/1.0.0.388/webmssdk.js'
printf '%s  %s\n' "$bundle_sha" "$build/webmssdk.js" | sha256sum -c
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
install -m 700 "$build/target/debug/ttl-live-api" .local-signer/ttl-live-api.new
install -m 600 "$build/webmssdk.js" .local-signer/webmssdk.js.new
setfacl -m "u:$uid:r-x" .local-signer .local-signer/ttl-live-api.new
setfacl -m "u:$uid:r--" .local-signer/webmssdk.js.new .local-signer/broker.key
mv -T .local-signer/ttl-live-api.new .local-signer/ttl-live-api
mv -T .local-signer/webmssdk.js.new .local-signer/webmssdk.js
tmp="$(mktemp backup-control/.local-signer-key.XXXXXX)"
trap 'rm -f -- "$tmp"' EXIT
install -m 600 .local-signer/broker.key "$tmp"
setfacl -m "u:$uid:r--" "$tmp"
mv -T "$tmp" backup-control/local-signer.key
printf '%s\n' "$revision" > .local-signer/revision
docker compose -p streamrec-signer -f compose.signer.yml config --quiet
echo 'Installed. Start with: docker compose -p streamrec-signer -f compose.signer.yml up -d --no-deps local-signer'
echo "Temporary build checkout retained at $build for inspection; remove it when no longer needed."
