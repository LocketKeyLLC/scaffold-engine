#!/usr/bin/env bash
# §17.2249 — the Tier 2 / golden evals, unattended, on this machine.
#
# Tier 2 (integration.yml) needs a self-hosted runner and rebuilds the LIVE orchestrator; the Goldens workflow has
# reported "NOT RUN (no self-hosted runner)" every night since §17.1180b. So nothing measured the engine against
# its models. This runs, in order and each with its own log and time limit:
#   integration-lane   make test-integration-lane — all of tests/integration in a THROWAWAY dev container on the
#                      TEST database (own engines/helpers; the §17.2082 corpus guard blocks every Milvus write)
#   goldens            make goldens — routing + verifier on the pinned models (corpus guard on, Redis dead)
#   retrieval-golden   make retrieval-golden — §17.550 corpus set, coverage/MRR floors (read-only, same guard)
#   retrieval-golden-v2  make retrieval-golden-v2 — §17.3053 the harder v2 set (golden_set.json), report-only: its
#                      number is published, but no floor turns the night red (read-only, same guard)
# and records the outcome in system_flags.last_nightly_evals, which the engine's threshold tick turns into
# evals.nightly_failed / evals.nightly_stale alerts. Live Milvus is only ever READ: every step's Python carries the
# write guard, and this script refuses to start if the guard is missing from the checkout.
# §17.3042 — the run also keeps what it measured: meta.json (engine commit, hardware note, dataset hashes) at the
# start, results/ (the retrieval report and the goldens' per-trial JSONL, copied out of the paths the steps overwrite
# every night) after the steps, and scorecard/ (SCORECARD.md + scorecard.json, scripts/scorecard.py) at the end.
# Publishing it to docs/ is the operator's `make scorecard` + commit; the nightly never writes into the checkout.
#
# Usage: scripts/nightly_evals.sh [--dry-run] [--no-record]
#   --dry-run    print the plan (steps, commands, log dir) and exit; runs and writes nothing
#   --no-record  run, but do not write system_flags.last_nightly_evals
# Env: NIGHTLY_STEPS (default "integration-lane goldens retrieval-golden retrieval-golden-v2"),
#      NIGHTLY_STEP_TIMEOUT (s, default 3600),
#      NIGHTLY_LOG_ROOT (default ~/.cache/scaffold-nightly), NIGHTLY_KEEP (log dirs kept, default 14),
#      NIGHTLY_RETRIEVAL_REPORT (where make retrieval-golden leaves its report, default
#      /tmp/ci-tier-2/retrieval_report_ci_tier_2.json), NIGHTLY_RETRIEVAL_V2_REPORT (where make retrieval-golden-v2
#      leaves its report, default /tmp/ci-tier-2/retrieval_report_v2.json).
# Scheduled by scripts/install_nightly_evals_timer.sh (not installed by default).
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

DRY=0
RECORD=1
for a in "$@"; do
    case "$a" in
        --dry-run) DRY=1 ;;
        --no-record) RECORD=0 ;;
        *) echo "usage: $0 [--dry-run] [--no-record]" >&2; exit 2 ;;
    esac
done

STEPS="${NIGHTLY_STEPS:-integration-lane goldens retrieval-golden retrieval-golden-v2}"
STEP_TIMEOUT="${NIGHTLY_STEP_TIMEOUT:-3600}"
LOG_ROOT="${NIGHTLY_LOG_ROOT:-$HOME/.cache/scaffold-nightly}"
KEEP="${NIGHTLY_KEEP:-14}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
LOG_DIR="$LOG_ROOT/$STAMP"
RETRIEVAL_REPORT="${NIGHTLY_RETRIEVAL_REPORT:-/tmp/ci-tier-2/retrieval_report_ci_tier_2.json}"
RETRIEVAL_V2_REPORT="${NIGHTLY_RETRIEVAL_V2_REPORT:-/tmp/ci-tier-2/retrieval_report_v2.json}"

step_cmd() {
    case "$1" in
        integration-lane) echo "make test-integration-lane INTEGRATION_LANE_LOG_DIR=$LOG_DIR/integration-lane" ;;
        goldens) echo "make goldens" ;;
        retrieval-golden) echo "make retrieval-golden" ;;
        retrieval-golden-v2) echo "make retrieval-golden-v2" ;;
        *) return 1 ;;
    esac
}

for s in $STEPS; do
    step_cmd "$s" >/dev/null || { echo "nightly: unknown step '$s' (known: integration-lane goldens retrieval-golden retrieval-golden-v2)" >&2; exit 2; }
done
case "$STEP_TIMEOUT" in ''|*[!0-9]*) echo "nightly: NIGHTLY_STEP_TIMEOUT must be seconds" >&2; exit 2 ;; esac

# The read-only guarantee lives in these files; without them a step would reach the live corpus unguarded.
for f in tests/_corpus_guard_site/sitecustomize.py tests/_live_write_guard.py; do
    [ -f "$f" ] || { echo "nightly: $f is missing — refusing to run evals against the live corpus without the write guard" >&2; exit 3; }
done
grep -q '^_EVAL_GUARD_ENV = .*SCAFFOLD_CORPUS_WRITE_GUARD=1' Makefile \
    || { echo "nightly: the Makefile's _EVAL_GUARD_ENV no longer turns the corpus write guard on — refusing" >&2; exit 3; }

if [ "$DRY" = 1 ]; then
    echo "nightly evals — plan (dry run, nothing runs or is written)"
    echo "  log dir: $LOG_DIR"
    for s in $STEPS; do printf '  %-19s timeout %ss: %s\n' "$s" "$STEP_TIMEOUT" "$(step_cmd "$s")"; done
    if [ "$RECORD" = 1 ]; then echo "  record:  system_flags.last_nightly_evals"; else echo "  record:  (off)"; fi
    echo "  keep:    meta.json, results/, scorecard/ (scripts/scorecard.py)"
    exit 0
fi

# One nightly at a time (a slow night must not overlap the next).
exec 9>"${TMPDIR:-/tmp}/scaffold-nightly-evals.lock"
flock -n 9 || { echo "nightly: another run holds the lock — exiting" >&2; exit 4; }

if ! curl -sf --max-time 10 http://localhost:8000/health >/dev/null; then
    echo "nightly: the orchestrator does not answer /health — the stack is not up; nothing measured" >&2
    exit 5
fi

mkdir -p "$LOG_DIR"
# §17.3042 — what this run measures with: the commit, the eval host, the dataset files as read now. Never fatal.
: > "$LOG_DIR/.started"
COMMIT="$(git rev-parse HEAD 2>/dev/null || true)"
DIRTY=()
if [ -n "$(git status --porcelain --untracked-files=no 2>/dev/null)" ]; then DIRTY=(--dirty); fi
python3 -I scripts/scorecard.py capture-meta --out "$LOG_DIR/meta.json" --commit "$COMMIT" "${DIRTY[@]}" \
    || echo "nightly: could not capture meta.json — the scorecard will say the commit was not recorded" >&2
results=()
failed=()
for s in $STEPS; do
    cmd="$(step_cmd "$s")"
    t0=$SECONDS
    echo "▶ $s: $cmd"
    # the command is one of the fixed strings in step_cmd, split on purpose
    # shellcheck disable=SC2086
    timeout --kill-after=60 "$STEP_TIMEOUT" $cmd >"$LOG_DIR/$s.log" 2>&1
    rc=$?
    secs=$(( SECONDS - t0 ))
    if [ "$rc" = 0 ]; then echo "  ✓ $s (${secs}s)"; else echo "  ✗ $s exit $rc (${secs}s) — $LOG_DIR/$s.log"; failed+=("$s"); fi
    results+=("$s:$rc:$secs")
done

RECORD_JSON="$(python3 -I - "$LOG_DIR" "${results[@]}" <<'PY'
import json, sys
from datetime import datetime, timezone
log_dir, rows = sys.argv[1], sys.argv[2:]
steps = {}
for r in rows:
    name, rc, secs = r.split(":")
    steps[name] = {"rc": int(rc), "secs": int(secs)}
failed = [n for n, v in steps.items() if v["rc"] != 0]
print(json.dumps({"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "ok": not failed,
                  "failed": failed, "steps": steps, "log_dir": log_dir}))
PY
)"
printf '%s\n' "$RECORD_JSON" > "$LOG_DIR/summary.json"

# §17.3042 — keep this run's own result files (the steps overwrite them every night); only ones written during it.
mkdir -p "$LOG_DIR/results"
keep_result() {
    if [ -f "$1" ] && [ "$1" -nt "$LOG_DIR/.started" ]; then cp -- "$1" "$LOG_DIR/results/$2"; fi
}
keep_result "$RETRIEVAL_REPORT" retrieval_report.json
keep_result "$RETRIEVAL_V2_REPORT" retrieval_report_v2.json
keep_result .profiles/ab_routing.jsonl ab_routing.jsonl
keep_result .profiles/ab_verifier.jsonl ab_verifier.jsonl
python3 -I scripts/scorecard.py generate --nightly-dir "$LOG_DIR" --out-dir "$LOG_DIR/scorecard" \
    || echo "nightly: the scorecard was not written (see above); the evals' outcome is unaffected" >&2

if [ "$RECORD" = 1 ]; then
    PGUSER="$(grep -E '^POSTGRES_USER=' .env 2>/dev/null | cut -d= -f2- || true)"
    PGUSER="${PGUSER:-scaffold}"
    printf '%s\n' "INSERT INTO system_flags (key, value, updated_at) VALUES ('last_nightly_evals', :'rec'::jsonb, now())
      ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();" \
      | docker exec -i scaffold-postgres psql -U "$PGUSER" -d scaffold_engine -qAt -v ON_ERROR_STOP=1 -v rec="$RECORD_JSON" >/dev/null \
      || echo "nightly: could not record the run in system_flags — the staleness alert will count the previous one" >&2
fi

# Keep the newest $KEEP runs' logs.
ls -1d "$LOG_ROOT"/*/ 2>/dev/null | sort | head -n "-$KEEP" | while IFS= read -r d; do rm -rf -- "$d"; done

if [ "${#failed[@]}" -gt 0 ]; then
    echo "nightly evals FAILED: ${failed[*]} (logs: $LOG_DIR)"
    exit 1
fi
echo "nightly evals passed (logs: $LOG_DIR)"
