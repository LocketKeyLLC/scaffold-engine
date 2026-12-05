#!/usr/bin/env bash
# §17.2198 — schedule scripts/backup.sh nightly as a systemd USER timer.
#
# `make backup` existed since §17.822 but nothing ran it: the newest full backup was 99 days old on 2026-12-05
# and the Milvus corpus had none since. This installs ~/.config/systemd/user/scaffold-backup.{service,timer}:
#   - daily at --at (default 03:30 local), Persistent=true so a run missed while the machine was off happens at
#     the next start;
#   - idle CPU/IO priority;
#   - BACKUP_COPY_DIR (an off-disk copy, see backup.sh) only when --copy-dir is given.
# Each run records itself in system_flags.last_backup; the engine alerts (backup.stale) when it is too old.
#
# Usage: scripts/install_backup_timer.sh [--at HH:MM] [--copy-dir DIR] [--uninstall]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AT="03:30"
COPY_DIR=""
UNINSTALL=0
while [ $# -gt 0 ]; do
    case "$1" in
        --at) AT="${2:?--at needs HH:MM}"; shift 2 ;;
        --copy-dir) COPY_DIR="${2:?--copy-dir needs a directory}"; shift 2 ;;
        --uninstall) UNINSTALL=1; shift ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
case "$AT" in [0-2][0-9]:[0-5][0-9]) ;; *) echo "--at must be HH:MM, got '$AT'" >&2; exit 2 ;; esac

UNIT_DIR="$HOME/.config/systemd/user"
if [ "$UNINSTALL" = 1 ]; then
    systemctl --user disable --now scaffold-backup.timer 2>/dev/null || true
    rm -f "$UNIT_DIR/scaffold-backup.service" "$UNIT_DIR/scaffold-backup.timer"
    systemctl --user daemon-reload
    echo "✓ scaffold-backup timer removed"
    exit 0
fi
if [ -n "$COPY_DIR" ] && { [ ! -d "$COPY_DIR" ] || [ ! -w "$COPY_DIR" ]; }; then
    echo "--copy-dir $COPY_DIR is not a writable directory" >&2
    exit 2
fi

mkdir -p "$UNIT_DIR"
{
    echo "[Unit]"
    echo "Description=scaffold-engine full backup (Postgres + Milvus) — §17.2198"
    echo
    echo "[Service]"
    echo "Type=oneshot"
    echo "WorkingDirectory=$REPO_ROOT"
    echo "ExecStart=/bin/bash $REPO_ROOT/scripts/backup.sh"
    echo "Nice=10"
    echo "IOSchedulingClass=idle"
    if [ -n "$COPY_DIR" ]; then echo "Environment=BACKUP_COPY_DIR=$COPY_DIR"; fi
} > "$UNIT_DIR/scaffold-backup.service"
cat > "$UNIT_DIR/scaffold-backup.timer" <<UNIT
[Unit]
Description=Nightly scaffold-engine backup — §17.2198

[Timer]
OnCalendar=*-*-* $AT:00
Persistent=true
RandomizedDelaySec=5min

[Install]
WantedBy=timers.target
UNIT

systemctl --user daemon-reload
systemctl --user enable --now scaffold-backup.timer
echo "✓ scaffold-backup.timer installed (daily $AT${COPY_DIR:+, copy → $COPY_DIR})"
systemctl --user list-timers scaffold-backup.timer --no-pager | head -3
