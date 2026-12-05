#!/usr/bin/env bash
# §17.822 (audit C11 / plan 6.4) — restore Postgres + Milvus from a scripts/backup.sh dir.
#
# Usage:
#   scripts/restore.sh                    # newest .backups/<ts>, interactive confirm
#   scripts/restore.sh 20260825_120000Z   # a specific backup
#   scripts/restore.sh <ts> --yes         # skip the confirm (scripted use)
#
# Postgres: pg_restore --clean --if-exists (drops + recreates objects, so the
# database ends exactly at the dump's state). Milvus: upsert by entry_id into
# toon_v2 (auto-created with the canonical schema if missing — the
# post-`compose down` empty-collection state this tool exists for).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

PGUSER="$(grep -E '^POSTGRES_USER=' .env 2>/dev/null | cut -d= -f2- || true)"
PGUSER="${PGUSER:-scaffold}"

ARG="${1:-}"
YES="${2:-}"
[[ "$ARG" == "--yes" ]] && { YES="--yes"; ARG=""; }

if [[ -n "$ARG" ]]; then
    DEST=".backups/$ARG"
else
    # §17.2179c — the newest COMPLETE backup (its manifest.json is written last): a run that died left a dir
    # without one, and "newest dir" picked it and stopped at "incomplete backup".
    DEST="$(ls -1d .backups/*/manifest.json 2>/dev/null | sort | tail -1 | sed 's:/manifest.json$::')"
fi
if [[ -z "${DEST:-}" || ! -d "$DEST" ]]; then
    echo "FATAL: no backup found (${DEST:-.backups/ empty}) — run 'make backup' first" >&2
    exit 1
fi
for f in pg_scaffold_engine.dump.gz toon_v2.jsonl.gz manifest.json; do
    [[ -f "$DEST/$f" ]] || { echo "FATAL: $DEST/$f missing — incomplete backup" >&2; exit 1; }
done

for c in scaffold-postgres scaffold-orchestrator; do
    # grep -x (not -q): -q exits at the first match and, under pipefail, docker's SIGPIPE fails the check
    if ! docker ps --format '{{.Names}}' | grep -x "$c" >/dev/null; then
        echo "FATAL: $c is not running — start the stack first (docker compose up -d)" >&2
        exit 1
    fi
done

echo "▶ restoring from $DEST"
sed 's/^/    /' "$DEST/manifest.json"

if [[ "$YES" != "--yes" ]]; then
    printf 'This OVERWRITES current Postgres state and upserts the Milvus corpus. Continue? [y/N] '
    read -r reply
    [[ "$reply" == "y" || "$reply" == "Y" ]] || { echo "aborted"; exit 1; }
fi

STATUS=0
echo "  postgres: pg_restore --clean --if-exists…"
# --clean emits harmless "does not exist" notices on a fresh DB; -e would abort
# mid-restore on them, so rely on pg_restore's own exit status without -e.
# §17.2179c — and that status is READ, not left to `set -e`: a partial restore used to end the script right here,
# silently, skipping the Milvus half and the verification that would have said how much landed.
set +e
zcat "$DEST/pg_scaffold_engine.dump.gz" \
    | docker exec -i scaffold-postgres pg_restore -U "$PGUSER" -d scaffold_engine \
        --clean --if-exists --no-owner
PG_RC=("${PIPESTATUS[@]}")
set -e
if [[ "${PG_RC[0]}" != 0 || "${PG_RC[1]}" != 0 ]]; then
    echo "✗ POSTGRES RESTORE FAILED (zcat exit ${PG_RC[0]}, pg_restore exit ${PG_RC[1]}) — continuing to verify what landed" >&2
    STATUS=1
fi

echo "  milvus: upserting toon_v2…"
# python -c (not docker cp): read-only rootfs + tmpfs /tmp; stdin stays free
# for the data stream.
set +e
zcat "$DEST/toon_v2.jsonl.gz" \
    | docker exec -i scaffold-orchestrator python -c "$(cat scripts/milvus_import.py)"
MV_RC=("${PIPESTATUS[@]}")
set -e
if [[ "${MV_RC[0]}" != 0 || "${MV_RC[1]}" != 0 ]]; then
    echo "✗ MILVUS IMPORT FAILED (zcat exit ${MV_RC[0]}, importer exit ${MV_RC[1]})" >&2
    STATUS=1
fi

echo "  verifying against manifest…"
JOBS="$(docker exec scaffold-postgres psql -U "$PGUSER" -d scaffold_engine -Atc 'SELECT count(*) FROM jobs' || echo '(unreadable)')"
NODES="$(docker exec scaffold-postgres psql -U "$PGUSER" -d scaffold_engine -Atc 'SELECT count(*) FROM dag_nodes' || echo '(unreadable)')"
WANT_JOBS="$(grep -o '"jobs": [0-9]*' "$DEST/manifest.json" | grep -o '[0-9]*')"
WANT_NODES="$(grep -o '"dag_nodes": [0-9]*' "$DEST/manifest.json" | grep -o '[0-9]*')"
if [[ "$JOBS" == "$WANT_JOBS" && "$NODES" == "$WANT_NODES" ]]; then
    echo "✓ postgres matches manifest (jobs=$JOBS dag_nodes=$NODES)"
else
    echo "✗ POSTGRES MISMATCH: jobs=$JOBS (want $WANT_JOBS) dag_nodes=$NODES (want $WANT_NODES)" >&2
    STATUS=1
fi
echo "  (milvus row_count printed above by the importer; compare to manifest"
echo "   entities — Milvus stats can lag briefly after flush)"
echo "▶ restart the orchestrator so in-process caches re-read restored state:"
echo "    docker restart scaffold-orchestrator"
exit $STATUS
