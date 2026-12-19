#!/usr/bin/env bash
# §17.3202 — is the Open WebUI pipelines server's auth gate (§17.3200, scripts/pipelines_launch.py) in force?
# One PASS/FAIL line per check, exit 1 when any FAILs. Shared by `make doctor` (scripts/doctor.sh) and the deploy
# smoke test (scripts/deploy_smoke.sh); run it on its own as: bash scripts/pipelines_auth_check.sh
#
#   * a valves read WITHOUT the key, on both route shapes (/{id}/valves and /v1/{id}/valves), is refused (401/403)
#   * a valves read with a WRONG key is refused
#   * a valves read WITH the key (OPENWEBUI_PIPELINES_KEY: the environment, else the .env line, never sourced) answers 200
#
# The key goes to curl on stdin (-H @-), never on argv, and is never printed. Read-only: GET requests only.
# PIPELINES_URL (default http://127.0.0.1:9099), PIPELINES_PROBE_ID (default scaffold_router).
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/deploy_lib.sh
. "$REPO/scripts/deploy_lib.sh"

URL="${PIPELINES_URL:-http://127.0.0.1:9099}"
ID="${PIPELINES_PROBE_ID:-scaffold_router}"
FAILS=0
pass() { printf 'PASS  %s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*"; FAILS=$((FAILS + 1)); }

# code PATH [KEY] — the HTTP status of GET URL/PATH, the key (if any) as a Bearer header read from stdin.
code() {
    local path="$1" key="${2:-}" c
    local get=(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "$URL$path")
    if [[ -n "$key" ]]; then
        c="$(printf 'Authorization: Bearer %s\n' "$key" | "${get[@]}" -H @- 2>/dev/null)"
    else
        c="$("${get[@]}" 2>/dev/null </dev/null)"
    fi
    printf '%s' "${c:-000}"
}

for path in "/$ID/valves" "/v1/$ID/valves"; do
    c="$(code "$path")"
    case "$c" in
        401|403) pass "pipelines: GET $path without the key is refused ($c)" ;;
        000)     fail "pipelines: GET $path — no answer at $URL" ;;
        *)       fail "pipelines: GET $path without the key answered $c — the valves are open to every container on ai-network (redeploy: make deploy; §17.3200)" ;;
    esac
done

key="$(dl_env_value OPENWEBUI_PIPELINES_KEY)"
if [[ -z "$key" ]]; then
    fail "pipelines: OPENWEBUI_PIPELINES_KEY is not set (environment or .env) — cannot check the keyed read"
else
    c="$(code "/$ID/valves" "wrong-${key}")"
    case "$c" in
        401|403) pass "pipelines: GET /$ID/valves with a wrong key is refused ($c)" ;;
        *)       fail "pipelines: GET /$ID/valves with a wrong key answered $c" ;;
    esac
    c="$(code "/$ID/valves" "$key")"
    case "$c" in
        200) pass "pipelines: GET /$ID/valves with OPENWEBUI_PIPELINES_KEY answers 200" ;;
        401|403) fail "pipelines: GET /$ID/valves with OPENWEBUI_PIPELINES_KEY is refused ($c) — the container runs with another key (restart it: make deploy)" ;;
        *)   fail "pipelines: GET /$ID/valves with OPENWEBUI_PIPELINES_KEY answered $c" ;;
    esac
fi

[[ $FAILS -eq 0 ]]
