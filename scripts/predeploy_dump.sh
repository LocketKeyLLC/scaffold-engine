#!/usr/bin/env bash
# §17.2198 — a Postgres dump before every `make build`.
#
# Migrations run in place when the new orchestrator starts (SQL runner + alembic), and nothing took a copy first:
# the only pre-deploy dumps on this host were the ones taken by hand. This one is automatic, quick (pg_dump -Fc,
# ~40 MB / a few seconds) and kept short: the newest PREDEPLOY_KEEP (default 5) in .backups/predeploy/.
#
# Postgres not running (a first install) → nothing to keep, exit 0. A dump that fails while Postgres IS running
# stops the build; SKIP_PREDEPLOY_DUMP=1 overrides that for a one-off.
#
# Usage: scripts/predeploy_dump.sh      (from `make build`)
set -euo pipefail
# §17.2854 — database dumps hold every secret the engine stores: owner-only from the moment they are created (the
# host umask 0002 made them -rw-rw-r--; a checkout under /opt on the server guest is world-traversable).
umask 077

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [ -n "${SKIP_PREDEPLOY_DUMP:-}" ]; then
    echo "  ⚠ pre-deploy dump skipped (SKIP_PREDEPLOY_DUMP set)"
    exit 0
fi
if ! docker ps --format '{{.Names}}' | grep -x scaffold-postgres >/dev/null; then
    echo "  pre-deploy dump: scaffold-postgres is not running — nothing to keep"
    exit 0
fi

PGUSER="$(grep -E '^POSTGRES_USER=' .env 2>/dev/null | cut -d= -f2- || true)"
PGUSER="${PGUSER:-scaffold}"
DIR=".backups/predeploy"
mkdir -p "$DIR"
chmod 700 .backups "$DIR"   # §17.2854 — directories made before the umask was set, too
OUT="$DIR/$(date -u +%Y%m%d_%H%M%SZ)_$(git rev-parse --short HEAD 2>/dev/null || echo nogit).dump"

if ! docker exec scaffold-postgres pg_dump -U "$PGUSER" -Fc scaffold_engine > "$OUT.part"; then
    rm -f -- "$OUT.part"
    echo "✗ pre-deploy dump FAILED — not deploying without a copy of the database. SKIP_PREDEPLOY_DUMP=1 to override." >&2
    exit 1
fi
mv -- "$OUT.part" "$OUT"
echo "  ✓ pre-deploy dump: $OUT ($(du -h "$OUT" | cut -f1))"

# keep the newest N (names sort by time)
KEEP="${PREDEPLOY_KEEP:-5}"
mapfile -t ALL < <(ls -1 "$DIR"/*.dump 2>/dev/null | sort)
if [ "${#ALL[@]}" -gt "$KEEP" ]; then
    for old in "${ALL[@]:0:${#ALL[@]}-KEEP}"; do rm -f -- "$old"; done
fi
