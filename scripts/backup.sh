#!/usr/bin/env bash
# §17.822 (audit C11 / plan 6.4) — full-state backup: Postgres + Milvus + manifest.
#
# Produces .backups/<UTC timestamp>/ containing:
#   pg_scaffold_engine.dump.gz   — pg_dump -Fc of ALL engine state (jobs, DAG
#                                  nodes, sessions, schedules, keys, overrides…)
#   toon_v2.jsonl.gz             — every Milvus entity incl. dense vectors
#                                  (16 canonical fields; BM25 sparse regenerates)
#   manifest.json                — row/entity counts to verify a restore against
#
# Both Postgres and (since §17.855) the Milvus corpus survive `docker compose
# down` on their named volumes — the corpus-loss-on-down bug (embedded etcd on
# the ephemeral overlay) is fixed by pinning etcd onto the volume. Still run me
# BEFORE any upgrade or volume surgery; it's the drill-verified recovery path.
#
# §17.855 — retention: keeps the newest BACKUP_RETENTION (default 7) timestamped
# backups and prunes older ones (.backups shares the data-root fs, which has
# filled before). See the tail of this script.
#
# Usage: scripts/backup.sh            (from the repo root; or `make backup`)
set -euo pipefail
# §17.2854 — database dumps hold every secret the engine stores: owner-only from the moment they are created (the
# host umask 0002 made them -rw-rw-r--; a checkout under /opt on the server guest is world-traversable).
umask 077

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

PGUSER="$(grep -E '^POSTGRES_USER=' .env 2>/dev/null | cut -d= -f2- || true)"
PGUSER="${PGUSER:-scaffold}"

for c in scaffold-postgres scaffold-orchestrator; do
    # grep -x (not -q): -q exits at the first match and, under pipefail, docker's SIGPIPE fails the check
    if ! docker ps --format '{{.Names}}' | grep -x "$c" >/dev/null; then
        echo "FATAL: $c is not running — start the stack first (docker compose up -d)" >&2
        exit 1
    fi
done

TS="$(date -u +%Y%m%d_%H%M%SZ)"
DEST=".backups/$TS"
mkdir -p "$DEST"
chmod 700 .backups "$DEST"   # §17.2854
# §17.2179b — a run that dies leaves no partial dir behind: it is not a backup, and it used to count as one for
# retention. Removed on ANY exit before the manifest (the last file) is written.
_complete=0
trap 'rc=$?; if [ "$_complete" != 1 ]; then rm -rf -- "$DEST"; echo "✗ backup failed (exit $rc): removed the partial $DEST" >&2; fi' EXIT

echo "▶ backup → $DEST"

echo "  postgres: pg_dump -Fc scaffold_engine…"
docker exec scaffold-postgres pg_dump -U "$PGUSER" -Fc scaffold_engine \
    | gzip > "$DEST/pg_scaffold_engine.dump.gz"

echo "  milvus: exporting toon_v2 (query_iterator, 16 fields + vectors)…"
# python -c with the host script's source: the orchestrator rootfs is
# read-only (+ /tmp is a tmpfs docker cp can't reach), and this also runs
# the CURRENT script against older baked images.
docker exec scaffold-orchestrator python -c "$(cat scripts/milvus_export.py)" \
    | gzip > "$DEST/toon_v2.jsonl.gz"

echo "  manifest…"
JOBS="$(docker exec scaffold-postgres psql -U "$PGUSER" -d scaffold_engine -Atc 'SELECT count(*) FROM jobs')"
NODES="$(docker exec scaffold-postgres psql -U "$PGUSER" -d scaffold_engine -Atc 'SELECT count(*) FROM dag_nodes')"
SESSIONS="$(docker exec scaffold-postgres psql -U "$PGUSER" -d scaffold_engine -Atc 'SELECT count(*) FROM research_sessions')"
TABLES="$(docker exec scaffold-postgres psql -U "$PGUSER" -d scaffold_engine -Atc "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'")"
ENTITIES="$(zcat "$DEST/toon_v2.jsonl.gz" | wc -l)"
cat > "$DEST/manifest.json" << MANIFEST
{
  "created_utc": "$TS",
  "postgres": {
    "database": "scaffold_engine",
    "format": "pg_dump -Fc | gzip",
    "public_tables": $TABLES,
    "jobs": $JOBS,
    "dag_nodes": $NODES,
    "research_sessions": $SESSIONS
  },
  "milvus": {
    "collection": "toon_v2",
    "format": "jsonl (16 canonical fields, dense_vector included) | gzip",
    "entities": $ENTITIES
  }
}
MANIFEST
_complete=1

echo "✓ backup complete:"
ls -lh "$DEST" | tail -n +2 | awk '{printf "    %s  %s\n", $5, $9}'
echo "  manifest: jobs=$JOBS dag_nodes=$NODES research_sessions=$SESSIONS toon_v2=$ENTITIES"
echo "  restore with: make restore BACKUP=$TS"

# §17.855 — retention prune. Keep the newest N timestamped backups (this one
# included), remove older. Matches ONLY the YYYYMMDD_HHMMSSZ dirs so ad-hoc
# exports (e.g. eng_partition_pre_*.json) are never touched.
# §17.2179b — counting only COMPLETE backups (a manifest.json): six failed runs plus one good one used to delete
# every good backup older than them.
bash "$REPO_ROOT/scripts/backup_prune.sh" .backups "${BACKUP_RETENTION:-7}" "$DEST"

# §17.2198 — a copy OFF this disk when BACKUP_COPY_DIR names one (every copy used to sit on the data-root fs the
# engine itself runs on). Gentle on purpose: lowest CPU/IO priority and a bandwidth cap, because a USB enclosure
# on this host has hung it under sustained writes (§17.213). The same retention applies there.
COPIED_TO=""
if [ -n "${BACKUP_COPY_DIR:-}" ]; then
    if [ -d "$BACKUP_COPY_DIR" ] && [ -w "$BACKUP_COPY_DIR" ]; then
        echo "  copy → $BACKUP_COPY_DIR/$TS"
        if nice -n 19 ionice -c 3 rsync -a --bwlimit="${BACKUP_COPY_BWLIMIT_KBPS:-20000}" "$DEST" "$BACKUP_COPY_DIR/"; then
            COPIED_TO="$BACKUP_COPY_DIR/$TS"
            bash "$REPO_ROOT/scripts/backup_prune.sh" "$BACKUP_COPY_DIR" "${BACKUP_RETENTION:-7}" "$COPIED_TO"
        else
            echo "  ✗ copy to $BACKUP_COPY_DIR failed — the local backup is complete" >&2
        fi
    else
        echo "  ✗ BACKUP_COPY_DIR=$BACKUP_COPY_DIR is not a writable directory — no off-disk copy" >&2
    fi
fi

# §17.2198 — tell the engine. `system_flags.last_backup` is what the backup-age alert reads; the engine cannot
# see .backups (it is not mounted), and a backup nobody knows the age of is how 99 days passed unnoticed.
PG_BYTES="$(stat -c %s "$DEST/pg_scaffold_engine.dump.gz")"
FLAG="{\"at\": \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\", \"dir\": \"$TS\", \"pg_bytes\": $PG_BYTES, \"public_tables\": $TABLES, \"milvus_entities\": $ENTITIES, \"copied_to\": \"$COPIED_TO\"}"
if ! docker exec scaffold-postgres psql -U "$PGUSER" -d scaffold_engine -qAtc \
    "INSERT INTO system_flags (key, value, updated_at) VALUES ('last_backup', '$FLAG'::jsonb, now())
     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()" >/dev/null; then
    echo "  ✗ could not record the backup in system_flags — the backup-age alert will still count the old one" >&2
fi
