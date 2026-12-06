#!/usr/bin/env bash
# §17.2247 — measure every Docker volume's size on the HOST and record it for the engine's disk.volume_large alert.
#
# The orchestrator container sees only its own two volumes, so it cannot measure the others (the Phoenix volume
# reached 27.9 GB with nothing watching). This reads `docker system df -v` (read-only, ~1 s) and upserts
# system_flags.volume_usage = {"at": <UTC>, "volumes": {<name>: <bytes>}}; the threshold tick compares each to
# ALERT_VOLUME_MAX_GB / ALERT_VOLUME_MAX_GB_BY_NAME. Free disk space the engine measures itself (disk.free_low).
#
# Usage: scripts/record_volume_usage.sh [--dry-run]     (--dry-run prints the record, writes nothing)
# Scheduled by scripts/install_nightly_evals_timer.sh (it runs before the nightly evals).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DRY=0
case "${1:-}" in --dry-run) DRY=1 ;; "") ;; *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;; esac

# `docker system df -v` prints sizes the way go-units HumanSize does: decimal (kB, MB, GB, TB), e.g. "27.89GB".
RECORD="$(docker system df -v --format '{{json .Volumes}}' | python3 -I -c '
import json, re, sys
from datetime import datetime, timezone
UNITS = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12, "PB": 1e15}
vols = {}
for v in json.load(sys.stdin) or []:
    name = str(v.get("Name") or "")
    m = re.fullmatch(r"([0-9.]+)\s*([kKMGTP]?B)", str(v.get("Size") or "").strip())
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) or not m:
        continue
    vols[name] = int(float(m.group(1)) * UNITS[m.group(2)])
print(json.dumps({"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "volumes": vols}))
')"

if [ "$DRY" = 1 ]; then
    printf '%s\n' "$RECORD"
    exit 0
fi

PGUSER="$(grep -E '^POSTGRES_USER=' "$REPO_ROOT/.env" 2>/dev/null | cut -d= -f2- || true)"
PGUSER="${PGUSER:-scaffold}"
# The record goes in as a psql variable (:'rec' quotes it), never spliced into the SQL text.
printf '%s\n' "INSERT INTO system_flags (key, value, updated_at) VALUES ('volume_usage', :'rec'::jsonb, now())
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();" \
  | docker exec -i scaffold-postgres psql -U "$PGUSER" -d scaffold_engine -qAt -v ON_ERROR_STOP=1 -v rec="$RECORD" >/dev/null
echo "✓ volume sizes recorded ($(printf '%s' "$RECORD" | python3 -I -c 'import json,sys; print(len(json.load(sys.stdin)["volumes"]))') volumes)"
