#!/usr/bin/env bash
# §17.875 / §17.3000 — refuse a deploy while assist turns are IN FLIGHT: restarting the orchestrator kills their
# background drivers mid-conversation. One copy, used by `make build` and `make deploy` (scripts/deploy.sh).
# FORCE_BUILD=1 (or FORCE_DEPLOY=1) overrides. Postgres not running → nothing in flight.
set -uo pipefail
RUNNING=$(docker exec scaffold-postgres psql -U scaffold -d scaffold_engine -t -A \
    -c "SELECT count(*) FROM assist_turn_runs WHERE status='running'" 2>/dev/null || echo 0)
RUNNING="${RUNNING//[[:space:]]/}"
if [ -n "$RUNNING" ] && [ "$RUNNING" != "0" ] && [ -z "${FORCE_BUILD:-}${FORCE_DEPLOY:-}" ]; then
    printf '\033[1;31m✗ %s assist turn(s) IN FLIGHT — deploying now would kill them mid-conversation (§17.875).\033[0m\n' "$RUNNING"
    printf '  Wait for them to finish, or FORCE_BUILD=1 make build / FORCE_DEPLOY=1 make deploy.\n'
    exit 1
fi
exit 0
