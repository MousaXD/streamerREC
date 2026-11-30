#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
root=$(pwd -P)
command -v rclone >/dev/null || { echo 'Install rclone and configure a remote with rclone config first.' >&2; exit 1; }
command -v setfacl >/dev/null || { echo 'Install the ACL utilities first.' >&2; exit 1; }
mkdir -p backup-control "$HOME/.config/systemd/user"
chmod 700 backup-control
# Docker user namespace may remap uid 999. Specify the mapped host UID if needed.
setfacl -m "u:${STREAMREC_HOST_UID:-999}:r-x" backup-control
cat > "$HOME/.config/systemd/user/streamrec-backup.service" <<EOF
[Unit]
Description=StreamRec restricted host backup bridge
[Service]
Type=simple
WorkingDirectory=$root
ExecStart=/usr/bin/python3 "$root/backup_worker.py" --recordings "$root/recordings" --control "$root/backup-control"
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
UMask=0077
[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now streamrec-backup.service
systemctl --user restart streamrec-backup.service
