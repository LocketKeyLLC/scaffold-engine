#!/usr/bin/env bash
# §17.3000 — the post-deploy smoke test. One PASS/FAIL line per check; exit 1 when any line FAILs.
# Run by `make deploy` (scripts/deploy.sh) after `up -d`; on its own: `make deploy-smoke` or
#   scripts/deploy_smoke.sh [--since <RFC3339|duration>]     (default: when the orchestrator container started)
#
# Checks, across the compose profiles the stack runs (scripts/deploy_lib.sh):
#   * every container of those profiles is running, and healthy where it has a healthcheck (waits SMOKE_WAIT_S,
#     default 240, for "starting" to settle)
#   * orchestrator /health: "healthy" with full detail WITH the key (scripts/engine_key.sh — never on argv) and
#     liveness-only WITHOUT it
#   * the running engine's commit (/health engine.commit, §17.3060) equals the checkout's HEAD (scripts/engine_version.sh;
#     suffix -dirty when tracked files differ) — a stale image, or one built without ENGINE_COMMIT, fails
#   * alembic_version in Postgres equals the repo's alembic head
#   * the UI_BUILD the orchestrator serves equals app/ui/static/prefs.js
#   * open-webui /api/version equals the tag compose pins (owui profile)
#   * the pipelines server refuses a valves read without (or with a wrong) key and answers with OPENWEBUI_PIPELINES_KEY
#     (owui profile; scripts/pipelines_auth_check.sh, §17.3202)
#   * the pipelines hold no master key (container env, valves.json) and collect a working key of their own from inside
#     their container (owui profile; scripts/pipelines_key_check.sh --collect, §17.3233)
#   * phoenix (observability profile): no "Failed to export spans … 401" in the orchestrator log since --since, and
#     a test span POSTed to /v1/traces gets a 2xx — the 2026-12-15 auth-on image roll 401'd every span silently;
#     the span carries PHOENIX_API_KEY (.env) as a Bearer header when one is set (§17.3073), as the exporter does
#   * ntfy /v1/health is healthy (alerts profile)
#   * each sidecar (every built service but the orchestrator) answers its /health from inside its container
#   * with the LAN overlay on: scaffold.local resolves to this computer's address and its service runs (§17.3163)
#   * no ERROR/CRITICAL line (or Traceback) in the orchestrator log since --since
#
# URLs: API_URL (default http://127.0.0.1:8000), OWUI_URL (http://127.0.0.1:3000), PHOENIX_URL
# (http://127.0.0.1:6006), NTFY_URL (http://127.0.0.1:$NTFY_PORT, default port 8095). Never sources .env.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO" || exit 2
# shellcheck source=scripts/deploy_lib.sh
. "$REPO/scripts/deploy_lib.sh"
# shellcheck source=scripts/engine_key.sh
. "$REPO/scripts/engine_key.sh"

SINCE="${DEPLOY_SINCE:-}"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --since) SINCE="${2:-}"; shift 2 ;;
        --since=*) SINCE="${1#--since=}"; shift ;;
        *) echo "usage: $0 [--since <time>]" >&2; exit 2 ;;
    esac
done

API_URL="${API_URL:-http://127.0.0.1:8000}"
OWUI_URL="${OWUI_URL:-http://127.0.0.1:3000}"
PHOENIX_URL="${PHOENIX_URL:-http://127.0.0.1:6006}"
NTFY_PORT_V="$(dl_env_value NTFY_PORT)"
NTFY_URL="${NTFY_URL:-http://127.0.0.1:${NTFY_PORT_V:-8095}}"
WAIT_S="${SMOKE_WAIT_S:-240}"
POLL_S="${SMOKE_POLL_S:-5}"

FAILS=0
pass() { printf 'PASS  %s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*"; FAILS=$((FAILS + 1)); }
skip() { printf -- '----  %s\n' "$*"; }
jget() { python3 "$DL_HELPER" jget "$1"; }

if ! dl_resolve; then
    fail "compose model: cannot resolve the active services"
    echo "deploy smoke: 1 FAIL"
    exit 1
fi
echo "deploy smoke — project $DL_PROJECT, profiles: ${DL_PROFILES[*]:-(none)}"

ORCH_CN="$(dl_field scaffold-orchestrator 2)"
ORCH_CN="${ORCH_CN:-scaffold-orchestrator}"
if [[ -z "$SINCE" ]]; then
    read -r _st _h _i SINCE <<< "$(dl_cstate "$ORCH_CN")"
    [[ "$SINCE" == "-" ]] && SINCE="10m"
fi

# ── 1. containers: running, and healthy where there is a healthcheck ──────────────────────────────────────────────
declare -A CSTATE=()
deadline=$(( $(date +%s) + WAIT_S ))
while :; do
    settling=0
    for row in "${DL_ROWS[@]}"; do
        IFS=$'\t' read -r name cn _img _b _c _hc _u <<< "$row"
        CSTATE[$name]="$(dl_cstate "$cn")"
        read -r st health _rest <<< "${CSTATE[$name]}"
        case "$st/$health" in
            running/starting|restarting/*|created/*) settling=1 ;;
        esac
    done
    [[ $settling == 0 || $(date +%s) -ge $deadline ]] && break
    sleep "$POLL_S"
done
for row in "${DL_ROWS[@]}"; do
    IFS=$'\t' read -r name cn _img _b _c _hc _u <<< "$row"
    read -r st health _rest <<< "${CSTATE[$name]}"
    if [[ "$st" == running && "$health" == healthy ]]; then
        pass "container $cn: running, healthy"
    elif [[ "$st" == running && "$health" == none ]]; then
        pass "container $cn: running (no healthcheck)"
    else
        fail "container $cn: $st / $health"
    fi
done

# ── 2. orchestrator /health ───────────────────────────────────────────────────────────────────────────────────────
keyed_body=""
if [[ -z "$(scaffold_api_key)" ]]; then
    fail "orchestrator /health with key: no API key (SCAFFOLD_API_KEY in the environment or .env)"
else
    body="$(scaffold_curl -sS --max-time 10 "$API_URL/health" 2>&1)"
    keyed_body="$body"
    st="$(jget status <<< "$body")"; detail="$(jget detail <<< "$body")"
    if [[ "$st" == healthy && "$detail" == full ]]; then
        pass "orchestrator /health with key: healthy, full detail"
    else
        fail "orchestrator /health with key: status=${st:-?} detail=${detail:-?} ${body:0:200}"
    fi
fi
body="$(curl -sS --max-time 10 "$API_URL/health" 2>&1)"
st="$(jget status <<< "$body")"; detail="$(jget detail <<< "$body")"; auth="$(jget auth_enabled <<< "$body")"
if [[ -n "$st" && "$detail" == liveness ]]; then
    pass "orchestrator /health without key: liveness only ($st)"
elif [[ -n "$st" && "$auth" == false ]]; then
    pass "orchestrator /health without key: $st (auth disabled — full detail is expected)"
else
    fail "orchestrator /health without key: status=${st:-?} detail=${detail:-?} ${body:0:200}"
fi

# ── 2b. the running engine is this checkout (§17.3060) ─────────────────────────────────────────────────────────────
dl_engine_version
want_commit="$ENGINE_COMMIT"
got_commit="$(jget engine.commit <<< "$keyed_body")"
if [[ -z "$want_commit" ]]; then
    fail "engine commit: this is not a checkout and ENGINE_COMMIT is unset — nothing to compare the running ${got_commit:-?} to"
elif [[ "$got_commit" == "$want_commit" ]]; then
    pass "engine commit: $got_commit (the deployed HEAD)"
else
    fail "engine commit: running ${got_commit:-?} != deployed HEAD $want_commit (an image built without ENGINE_COMMIT reports unknown)"
fi

# ── 3. alembic head ───────────────────────────────────────────────────────────────────────────────────────────────
repo_head="$(python3 "$DL_HELPER" alembic-head "$REPO/alembic/versions" 2>&1)" || repo_head=""
pguser="$(dl_env_value POSTGRES_USER)"
pg_cn="$(dl_field scaffold-postgres 2)"
db_head="$(docker exec "${pg_cn:-scaffold-postgres}" psql -U "${pguser:-scaffold}" -d scaffold_engine -t -A \
    -c "SELECT version_num FROM alembic_version" 2>/dev/null | tr -d '[:space:]')"
if [[ -n "$repo_head" && "$db_head" == "$repo_head" ]]; then
    pass "alembic_version: $db_head (repo head)"
else
    fail "alembic_version: database ${db_head:-?} != repo head ${repo_head:-?}"
fi

# ── 4. UI_BUILD ───────────────────────────────────────────────────────────────────────────────────────────────────
want_ui="$(python3 "$DL_HELPER" ui-build "$REPO/app/ui/static/prefs.js")"
served_ui="$(scaffold_curl -sS --max-time 10 "$API_URL/ui/static/prefs.js" 2>/dev/null | python3 "$DL_HELPER" ui-build -)"
if [[ -n "$want_ui" && "$served_ui" == "$want_ui" ]]; then
    pass "UI_BUILD served: $served_ui"
else
    fail "UI_BUILD served ${served_ui:-?} != app/ui/static/prefs.js ${want_ui:-?}"
fi

# ── 5. open-webui version ─────────────────────────────────────────────────────────────────────────────────────────
if dl_active open-webui; then
    want_owui="$(python3 "$DL_HELPER" image-tag "$(dl_field open-webui 3)")"
    got_owui="$(curl -sS --max-time 10 "$OWUI_URL/api/version" 2>/dev/null | jget version)"
    got_owui="${got_owui#v}"
    if [[ -n "$want_owui" && "$got_owui" == "$want_owui" ]]; then
        pass "open-webui /api/version: $got_owui (compose tag)"
    else
        fail "open-webui /api/version ${got_owui:-?} != compose tag ${want_owui:-?}"
    fi
else
    skip "open-webui: owui profile not running"
fi

# ── 5b. the pipelines server answers only with its key (§17.3200/3202) ────────────────────────────────────────────
if dl_active pipelines; then
    while IFS= read -r line; do
        case "$line" in
            "PASS  "*) pass "${line#PASS  }" ;;
            "FAIL  "*) fail "${line#FAIL  }" ;;
        esac
    done < <(SCAFFOLD_ENV_FILE="${SCAFFOLD_ENV_FILE:-$REPO/.env}" bash "$REPO/scripts/pipelines_auth_check.sh" 2>&1)
    # §17.3233 — and they reach the engine with their own key, never the master key
    while IFS= read -r line; do
        case "$line" in
            "PASS  "*) pass "${line#PASS  }" ;;
            "FAIL  "*) fail "${line#FAIL  }" ;;
            "INFO  "*) skip "${line#INFO  }" ;;
        esac
    done < <(SCAFFOLD_ENV_FILE="${SCAFFOLD_ENV_FILE:-$REPO/.env}" PIPELINES_CN="$(dl_field pipelines 2)" API_URL="$API_URL" \
             bash "$REPO/scripts/pipelines_key_check.sh" --collect 2>&1)
else
    skip "pipelines: owui profile not running"
fi

ORCH_LOG="$(docker logs --since "$SINCE" "$ORCH_CN" 2>&1)"

# ── 6. phoenix: spans are accepted ────────────────────────────────────────────────────────────────────────────────
if dl_active scaffold-phoenix; then
    n401="$(grep -c 'Failed to export spans.*401' <<< "$ORCH_LOG")"
    if [[ "$n401" == 0 ]]; then
        pass "phoenix: no 401 span-export failures in the orchestrator log since $SINCE"
    else
        fail "phoenix: $n401 'Failed to export spans … 401' line(s) in the orchestrator log since $SINCE"
    fi
    # §17.3073 — with Phoenix's auth on (PHOENIX_SECRET), the test span carries the same key the orchestrator's
    # exporter sends (PHOENIX_API_KEY), so a 401 here means the key the engine uses is missing, wrong or revoked.
    # The key goes to curl on stdin (-H @-), never on argv; the span body is a file for that reason.
    phx_key="$(dl_env_value PHOENIX_API_KEY)"
    phx_note=""
    [[ -n "$phx_key" ]] && phx_note=" (with PHOENIX_API_KEY)"
    span="$(mktemp)"
    python3 "$DL_HELPER" otlp-span > "$span"
    phx_post=(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 -H 'Content-Type: application/x-protobuf'
              --data-binary @"$span" "$PHOENIX_URL/v1/traces")
    if [[ -n "$phx_key" ]]; then
        code="$(printf 'Authorization: Bearer %s\n' "$phx_key" | "${phx_post[@]}" -H @- 2>/dev/null)"
    else
        code="$("${phx_post[@]}" 2>/dev/null </dev/null)"
    fi
    rm -f -- "$span"
    if [[ "$code" =~ ^2[0-9][0-9]$ ]]; then
        pass "phoenix: test span POST /v1/traces$phx_note → $code"
    elif [[ "$code" == 401 && -z "$phx_key" ]]; then
        fail "phoenix: test span POST /v1/traces → 401: Phoenix runs with auth on and no PHOENIX_API_KEY is set (make phoenix-key)"
    elif [[ "$code" == 401 ]]; then
        fail "phoenix: test span POST /v1/traces$phx_note → 401: the key was refused (revoked or from another volume; make phoenix-key)"
    else
        fail "phoenix: test span POST /v1/traces$phx_note → ${code:-no answer}"
    fi
else
    skip "phoenix: observability profile not running"
fi

# ── 7. ntfy ───────────────────────────────────────────────────────────────────────────────────────────────────────
if dl_active scaffold-ntfy; then
    h="$(curl -sS --max-time 10 "$NTFY_URL/v1/health" 2>/dev/null | jget healthy)"
    if [[ "$h" == true ]]; then
        pass "ntfy /v1/health: healthy"
    else
        fail "ntfy /v1/health: ${h:-no answer}"
    fi
else
    skip "ntfy: alerts profile not running"
fi

# ── 8. sidecars answer /health from inside ────────────────────────────────────────────────────────────────────────
PROBE='import sys,urllib.request; sys.exit(0 if urllib.request.urlopen(sys.argv[1], timeout=5).status == 200 else 1)'
for row in "${DL_ROWS[@]}"; do
    IFS=$'\t' read -r name cn _img build _c _hc url <<< "$row"
    [[ "$build" == 1 && "$name" != scaffold-orchestrator ]] || continue
    if [[ "$url" == "-" ]]; then
        fail "sidecar $cn: no /health URL in its healthcheck"
        continue
    fi
    if docker exec "$cn" python3 -c "$PROBE" "$url" >/dev/null 2>&1 \
        || docker exec "$cn" python -c "$PROBE" "$url" >/dev/null 2>&1 \
        || docker exec "$cn" curl -fsS -o /dev/null "$url" >/dev/null 2>&1; then
        pass "sidecar $cn: $url ok"
    else
        fail "sidecar $cn: $url not ok"
    fi
done

# ── 8b. the engine's name on the home network (§17.3163) ──────────────────────────────────────────────────────────
# Only with the LAN overlay on: the name service runs, lan.json is fresh, and scaffold.local resolves to this
# computer's current default-route address (scripts/scaffold_lan_name.sh check — the same check `make doctor` runs).
if [[ ":$(dl_env_value COMPOSE_FILE):" == *":docker-compose.lan.yml:"* ]]; then
    while IFS= read -r line; do
        case "$line" in
            "PASS  "*) pass "network name: ${line#PASS  }" ;;
            "FAIL  "*) fail "network name: ${line#FAIL  }" ;;
        esac
    done < <(SCAFFOLD_ENV_FILE="${SCAFFOLD_ENV_FILE:-$REPO/.env}" bash "$REPO/scripts/scaffold_lan_name.sh" check 2>&1)
else
    skip "network name: the engine is not shared on the home network (docker-compose.lan.yml off)"
fi

# ── 9. no new ERROR lines ─────────────────────────────────────────────────────────────────────────────────────────
errs="$(grep -E '"level": ?"(error|critical)"|^Traceback ' <<< "$ORCH_LOG")"
if [[ -z "$errs" ]]; then
    pass "orchestrator log: no ERROR lines since $SINCE"
else
    fail "orchestrator log: $(grep -c . <<< "$errs") ERROR line(s) since $SINCE; first:"
    head -3 <<< "$errs" | cut -c1-300 | sed 's/^/        /'
fi

if [[ $FAILS -gt 0 ]]; then
    printf 'deploy smoke: %d FAIL\n' "$FAILS"
    exit 1
fi
echo "deploy smoke: all PASS"
