#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
command -v setfacl >/dev/null || { echo 'Install ACL utilities first.' >&2; exit 1; }
test -d backup-control && test ! -L backup-control || { echo 'Install the host backup worker first.' >&2; exit 1; }
uid="$(printenv STREAMREC_HOST_UID || true)"
if [[ -z "$uid" ]]; then
    uid="$(getfacl -cpn backup-control | awk -F: '$1=="user" && $2~/^[0-9]+$/ {print $2}')"
fi
[[ "$uid" =~ ^[0-9]+$ ]] || { echo 'Set STREAMREC_HOST_UID to the recorder mapped host UID.' >&2; exit 1; }
umask 077
read -r -s -p 'Euler Stream API key (input hidden): ' key
printf '\n'
[[ "$key" =~ ^[A-Za-z0-9_.~-]{8,512}$ ]] || { echo 'Invalid key format.' >&2; exit 1; }
tmp=$(mktemp backup-control/.euler-key.XXXXXX)
trap 'rm -f -- "$tmp"' EXIT
printf '%s\n' "$key" > "$tmp"
unset key
chmod 600 "$tmp"
setfacl -m "u:$uid:r--" "$tmp"
mv -T -- "$tmp" backup-control/euler.key
echo 'Euler key saved locally. Enable Euler Stream public engagement in StreamRec Settings after the upgrade is deployed.'
