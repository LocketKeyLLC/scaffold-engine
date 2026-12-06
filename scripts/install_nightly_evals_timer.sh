#!/usr/bin/env bash
# §17.2249 — schedule scripts/nightly_evals.sh (and §17.2247's volume-size recorder) as a systemd USER timer.
#
# Installs ~/.config/systemd/user/scaffold-nightly-evals.{service,timer}:
#   - daily at --at (default 04:30 local, an hour after the 03:30 backup); NOT Persistent: a night missed while the
#     machine was off is skipped, not run at the next login on top of the operator's work;
#   - first records the Docker volume sizes (scripts/record_volume_usage.sh; its failure does not stop the evals);
#   - idle CPU/IO priority, 4 h ceiling.
# Each run records itself in system_flags.last_nightly_evals; the engine alerts on a failed or stale run.
#
# Usage: scripts/install_nightly_evals_timer.sh [--at HH:MM] [--print] [--uninstall]
#   --print   write the two unit files to stdout and change nothing
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AT="04:30"
PRINT=0
UNINSTALL=0
while [ $# -gt 0 ]; do
    case "$1" in
        --at) AT="${2:?--at needs HH:MM}"; shift 2 ;;
        --print) PRINT=1; shift ;;
        --uninstall) UNINSTALL=1; shift ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
case "$AT" in [0-2][0-9]:[0-5][0-9]) ;; *) echo "--at must be HH:MM, got '$AT'" >&2; exit 2 ;; esac

UNIT_DIR="$HOME/.config/systemd/user"
NAME=scaffold-nightly-evals

service_unit() {
    echo "[Unit]"
    echo "Description=scaffold-engine nightly evals (integration lane, goldens, retrieval golden) — §17.2249"
    echo
    echo "[Service]"
    echo "Type=oneshot"
    echo "WorkingDirectory=$REPO_ROOT"
    echo "ExecStartPre=-/bin/bash $REPO_ROOT/scripts/record_volume_usage.sh"
    echo "ExecStart=/bin/bash $REPO_ROOT/scripts/nightly_evals.sh"
    echo "TimeoutStartSec=4h"
    echo "Nice=10"
    echo "IOSchedulingClass=idle"
}
timer_unit() {
    echo "[Unit]"
    echo "Description=Nightly scaffold-engine evals — §17.2249"
    echo
    echo "[Timer]"
    echo "OnCalendar=*-*-* $AT:00"
    echo "Persistent=false"
    echo "RandomizedDelaySec=5min"
    echo
    echo "[Install]"
    echo "WantedBy=timers.target"
}

if [ "$PRINT" = 1 ]; then
    echo "# $UNIT_DIR/$NAME.service"; service_unit
    echo; echo "# $UNIT_DIR/$NAME.timer"; timer_unit
    exit 0
fi

if [ "$UNINSTALL" = 1 ]; then
    systemctl --user disable --now "$NAME.timer" 2>/dev/null || true
    rm -f "$UNIT_DIR/$NAME.service" "$UNIT_DIR/$NAME.timer"
    systemctl --user daemon-reload
    echo "✓ $NAME timer removed"
    exit 0
fi

mkdir -p "$UNIT_DIR"
service_unit > "$UNIT_DIR/$NAME.service"
timer_unit > "$UNIT_DIR/$NAME.timer"
systemctl --user daemon-reload
systemctl --user enable --now "$NAME.timer"
echo "✓ $NAME.timer installed (daily $AT)"
systemctl --user list-timers "$NAME.timer" --no-pager | head -3
