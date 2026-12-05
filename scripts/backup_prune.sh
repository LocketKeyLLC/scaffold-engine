#!/usr/bin/env bash
# §17.2179b — backup retention that counts only COMPLETE backups.
#
# Usage: scripts/backup_prune.sh <backups dir> <keep N> [<dir to spare>]
#
# A backup is complete when its manifest.json exists (backup.sh writes it last). The old prune counted every
# YYYYMMDD_HHMMSSZ dir, so six failed runs (partial dirs, no manifest) plus one good run made the newest 7 mostly
# junk and deleted every good backup older than them. Now:
#   - the newest N COMPLETE backups are kept, older complete ones are removed;
#   - a partial dir (no manifest.json) older than an hour is removed -- it is a run that died, never a backup;
#   - the dir named as the third argument (the run in progress) is never touched.
# Matches ONLY the YYYYMMDD_HHMMSSZ dirs, so ad-hoc exports (eng_partition_pre_*.json) are never touched.
set -euo pipefail

DIR="${1:?usage: backup_prune.sh <backups dir> <keep N> [<dir to spare>]}"
KEEP="${2:?usage: backup_prune.sh <backups dir> <keep N> [<dir to spare>]}"
SPARE="${3:-}"
case "$KEEP" in ''|*[!0-9]*) echo "backup_prune: keep must be a number, got '$KEEP'" >&2; exit 2;; esac
if [ "$KEEP" -lt 1 ]; then
    echo "backup_prune: refusing to keep fewer than 1 backup" >&2
    exit 2
fi
[ -d "$DIR" ] || exit 0

SPARE_REAL=""
[ -n "$SPARE" ] && [ -d "$SPARE" ] && SPARE_REAL="$(cd "$SPARE" && pwd)"

complete=()
partial=()
for d in "$DIR"/[0-9]*Z; do
    [ -d "$d" ] || continue
    case "$(basename "$d")" in
        [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]_[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;;
        *) continue ;;
    esac
    [ -n "$SPARE_REAL" ] && [ "$(cd "$d" && pwd)" = "$SPARE_REAL" ] && continue
    if [ -f "$d/manifest.json" ]; then
        complete+=("$d")
    else
        partial+=("$d")
    fi
done

if [ "${#complete[@]}" -gt "$KEEP" ]; then
    mapfile -t _old < <(printf '%s\n' "${complete[@]}" | sort -r | tail -n +$((KEEP + 1)))
    echo "  retention (keep $KEEP complete): pruning ${#_old[@]} older backup(s):"
    for d in "${_old[@]}"; do rm -rf -- "$d" && echo "    removed $d"; done
fi

for d in "${partial[@]+"${partial[@]}"}"; do
    if [ -n "$(find "$d" -maxdepth 0 -mmin +60 2>/dev/null)" ]; then
        rm -rf -- "$d" && echo "    removed partial $d (no manifest.json: a run that died)"
    fi
done
