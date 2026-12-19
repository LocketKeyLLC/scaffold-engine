#!/usr/bin/env bash
# Scaffold Engine — health audit (Sprint D.3)
#
# Read-only diagnostic. Probes every dependency, verifies the API key
# is in sync between .env and the running orchestrator container, and
# reports schema-migration tip. Exits non-zero if any check fails.
#
# Run from repo root:  bash scripts/doctor.sh   (or: make doctor)

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO_ROOT/.env"
# §17.2941 — scaffold_curl sends X-API-Key (read from env/.env as text, never on argv): /health gives its
# per-dependency detail only to a keyed caller (§17.2940).
# shellcheck source=engine_key.sh
. "$REPO_ROOT/scripts/engine_key.sh"
EXPLAIN=0

for arg in "$@"; do
    case "$arg" in
        --explain|-e) EXPLAIN=1 ;;
        --help|-h)
            cat <<USAGE
Usage: bash scripts/doctor.sh [--explain]

  --explain, -e   Print a one-line explanation under each section
                  describing what's being checked and why. Useful when
                  you're debugging or learning the system.
  --help,    -h   This message.
USAGE
            exit 0 ;;
    esac
done

# ---- ANSI helpers -----------------------------------------------------
if [[ -t 1 ]]; then
    C_OK=$'\033[1;32m'; C_WARN=$'\033[1;33m'; C_ERR=$'\033[1;31m'
    C_INFO=$'\033[1;36m'; C_DIM=$'\033[2m'; C_RST=$'\033[0m'
else
    C_OK=""; C_WARN=""; C_ERR=""; C_INFO=""; C_DIM=""; C_RST=""
fi

FAIL=0
WARN_COUNT=0

pass()  { printf '  %sPASS%s  %s\n' "$C_OK"   "$C_RST" "$*"; }
fail()  { printf '  %sFAIL%s  %s\n' "$C_ERR"  "$C_RST" "$*"; FAIL=$((FAIL+1)); }
warn()  { printf '  %sWARN%s  %s\n' "$C_WARN" "$C_RST" "$*"; WARN_COUNT=$((WARN_COUNT+1)); }
info()  { printf '  %sINFO%s  %s\n' "$C_INFO" "$C_RST" "$*"; }
hdr()   { printf '\n%s== %s ==%s\n' "$C_INFO" "$*" "$C_RST"; }
# Print a one-line section explanation when --explain is set. Each
# call documents what the section is verifying and why a failure
# would matter for normal operation.
explain() {
    if [[ $EXPLAIN -eq 1 ]]; then
        printf '  %s%s%s\n' "$C_DIM" "$*" "$C_RST"
    fi
}

# §17.205 — opening banner so a new operator knows what's about to be
# probed before any section runs. Mirrors the section names declared
# below; needs a manual update when sections are added or renamed,
# but the cost is one line per change and the operator-facing clarity
# is worth it.
printf '%s┌── make doctor ──%s pre-flight diagnostic, read-only.%s\n' \
    "$C_INFO" "$C_RST" "$C_RST"
printf '%s│%s   1. .env                          (required secrets present)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s   2. Docker network + volumes      (ai-network, postgres + milvus data)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s   3. Containers                    (5 core services + owui profile)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s   4. Orchestrator /health          (per-subsystem latencies)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s   5. Ollama (host)                 (CPU model registry reachable)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s   6. OpenAI provider               (cloud key configured if used)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s   7. API key sync                  (.env ↔ container env ↔ bashrc ↔ valves.json)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s   8. Auth posture                  (gate enabled / SCAFFOLD_AUTH_DISABLED honored / OWUI single-operator)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s   9. Schema migrations             (highest applied vs db/migrations/)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s  10. Cold-backup mount guard       (no /mnt/adamssd in compose/.env/volumes — §17.213)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s  11. API key 6-surface sync        (read-side: .env + 5x valves.json + bashrc + 2 containers)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s  12. MODEL_RERANKER default drift  (Dockerfile ARG ↔ app/config.py ↔ .env.example — §17.245)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s  13. Docker disk                   (/ free, dangling images, build cache)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s  14. Scheduled ops                 (backup + nightly-evals timers installed — §17.2249)\n' \
    "$C_INFO" "$C_RST"
printf '%s│%s  15. Home network                  (scaffold.local resolves here, name service + protection — §17.3163)\n' \
    "$C_INFO" "$C_RST"
printf '%s└──%s pass --explain to see what each section verifies inline.\n\n' \
    "$C_INFO" "$C_RST"

# ---- 1. .env file ----------------------------------------------------
hdr ".env"
explain "Verifies the required runtime secrets exist (the two OWUI secrets only with the owui profile, §17.824) and that .env beats valves.json on key rotation."

# §17.824 — resolved here (was section 2) because the required-secrets set
# depends on it: the OWUI keys are owui-profile-only since the compose
# interpolations became soft defaults (a hard :? broke native-only `up -d`).
_compose_profiles="${COMPOSE_PROFILES:-$(grep -E '^COMPOSE_PROFILES=' "$REPO_ROOT/.env" 2>/dev/null | cut -d= -f2- || true)}"

if [[ ! -f "$ENV_FILE" ]]; then
    fail ".env not found at $ENV_FILE — run 'make bootstrap'"
else
    pass ".env present"
    REQUIRED_VARS=(SCAFFOLD_API_KEY POSTGRES_PASSWORD)
    if [[ ",${_compose_profiles}," == *",owui,"* ]]; then
        REQUIRED_VARS+=(WEBUI_SECRET_KEY OPENWEBUI_PIPELINES_KEY)
    fi
    for v in "${REQUIRED_VARS[@]}"; do
        if grep -qE "^${v}=.+" "$ENV_FILE"; then
            pass "$v set"
        else
            fail "$v missing or empty in .env"
        fi
    done
    if [[ ",${_compose_profiles}," != *",owui,"* ]]; then
        info "owui profile off — WEBUI_SECRET_KEY / OPENWEBUI_PIPELINES_KEY not required"
    fi
    if grep -qE "^SCAFFOLD_VALVES_ENV_OVERRIDE=(true|1|yes|on)" "$ENV_FILE"; then
        pass "SCAFFOLD_VALVES_ENV_OVERRIDE=true (env wins over valves.json)"
    else
        warn "SCAFFOLD_VALVES_ENV_OVERRIDE not enabled — valves.json beats .env on rotation"
    fi
fi

# ---- 2. Docker network + volumes ------------------------------------
hdr "Docker network + external volumes"
explain "The ai-network bridge connects all containers; missing it means compose can't bring the stack up. Volumes persist Postgres data, OWUI state, and the Milvus collection across restarts."

for n in ai-network; do
    if docker network inspect "$n" >/dev/null 2>&1; then
        pass "network $n exists"
    else
        fail "network $n missing — run 'make bootstrap'"
    fi
done
# (_compose_profiles resolved in section 1 — §17.824.)
for vol in milvus-data-v3 scaffold-postgres-data-18; do   # §17.3100 Milvus 2.6, §17.3110 PostgreSQL 18 (milvus-data-v2 / scaffold-postgres-data are the rollback copies)
    if docker volume inspect "$vol" >/dev/null 2>&1; then
        pass "volume $vol exists"
    else
        fail "volume $vol missing — run 'make bootstrap'"
    fi
done
# §17.821 — the open-webui volume matters only when the owui profile is on.
if [[ ",${_compose_profiles}," == *",owui,"* ]]; then
    if docker volume inspect open-webui >/dev/null 2>&1; then
        pass "volume open-webui exists (owui profile)"
    else
        fail "volume open-webui missing — run 'make bootstrap'"
    fi
else
    info "owui profile off — open-webui volume not required"
fi

# ---- 3. Containers ---------------------------------------------------
hdr "Containers"
explain "§17.821 — 5 always-on containers (orchestrator hosts the API; postgres holds job state; milvus is the vector store; redis backs the embedding cache; searxng is the web-search backend for /research) plus the EDA sidecars. open-webui + pipelines are the optional 'owui' compose profile (chat front-end; the /ui SPA is the native front door) — checked only when COMPOSE_PROFILES enables them."

for c in scaffold-orchestrator scaffold-postgres milvus-standalone scaffold-redis searxng; do
    state="$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null || echo missing)"
    case "$state" in
        running) pass "$c $state" ;;
        missing) fail "$c not found — 'docker compose up -d'" ;;
        *)       fail "$c $state" ;;
    esac
done

# §17.821 — owui-profile containers: required when the profile is enabled
# (in .env COMPOSE_PROFILES or the ambient environment), informational
# otherwise. (_compose_profiles resolved in section 2.)
if [[ ",${_compose_profiles}," == *",owui,"* ]]; then
    for c in open-webui open-webui-pipelines; do
        state="$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null || echo missing)"
        case "$state" in
            running) pass "$c $state (owui profile)" ;;
            missing) fail "$c not found — 'docker compose up -d' (owui profile is enabled)" ;;
            *)       fail "$c $state" ;;
        esac
    done
else
    info "owui profile not enabled — open-webui + pipelines not expected (set COMPOSE_PROFILES=owui in .env to opt in)"
fi

# ---- 4. Orchestrator health ------------------------------------------
hdr "Orchestrator /health"
explain "The /health endpoint runs concurrent dependency probes (Postgres, Ollama, Milvus, Redis) and is the canonical 'is the system actually working' check. If this fails, all other failures are downstream."

HEALTH_JSON="$(SCAFFOLD_ENV_FILE="$ENV_FILE" scaffold_curl -sf --max-time 5 http://localhost:8000/health 2>/dev/null || true)"
if [[ -z "$HEALTH_JSON" ]]; then
    fail "orchestrator /health unreachable at http://localhost:8000"
else
    pass "/health responding"
    # Pretty-parse subsystems if jq present, else grep.
    if command -v jq >/dev/null 2>&1 \
        && [[ "$(printf '%s' "$HEALTH_JSON" | jq -r '.detail // "full"' 2>/dev/null)" == "liveness" ]]; then
        # §17.2940 — the key was missing or refused: only the verdict came back, not the per-subsystem detail.
        warn "/health says '$(printf '%s' "$HEALTH_JSON" | jq -r '.status')' but gave no detail — no valid key (SCAFFOLD_API_KEY in the environment or $ENV_FILE)"
    elif command -v jq >/dev/null 2>&1; then
        for sub in postgresql ollama milvus redis; do
            status="$(printf '%s' "$HEALTH_JSON" | jq -r ".checks.${sub}.status // \"?\"" 2>/dev/null)"
            case "$status" in
                ok|healthy|up|true) pass "$sub: $status" ;;
                "?")  warn "$sub: status field absent" ;;
                *)    fail "$sub: $status" ;;
            esac
        done
        # §17.2246 — /health's advisory warnings were never shown here; the alert-destination one is the reason
        # (alerts that reach nobody). Each warning is one WARN line.
        while IFS= read -r w; do
            [[ -n "$w" ]] && warn "$w"
        done < <(printf '%s' "$HEALTH_JSON" | jq -r '.warnings[]? // empty' 2>/dev/null)
        reach="$(printf '%s' "$HEALTH_JSON" | jq -r '.checks.alerts.reaches_someone // "?"' 2>/dev/null)"
        case "$reach" in
            true) pass "alerts are pushed to: $(printf '%s' "$HEALTH_JSON" | jq -r '.checks.alerts.push | join(", ")')" ;;
            false) : ;;   # already said by the /health warning above
            *) warn "/health does not say where alerts go (pre-§17.2246 image?)" ;;
        esac
    else
        info "jq not installed — skipping per-subsystem parse; raw response:"
        printf '         %s\n' "$HEALTH_JSON" | head -c 400
        echo
    fi
fi

# ---- 5. Ollama reachable from host bridge ---------------------------
hdr "Ollama (host)"
# §17.3063 — probe the URL the containers are configured with (OLLAMA_BASE_URL, read from .env as text), not a literal
DOCTOR_OLLAMA_URL="$(grep -E '^OLLAMA_BASE_URL=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"' || true)"
DOCTOR_OLLAMA_URL="${DOCTOR_OLLAMA_URL:-http://172.18.0.1:11434}"
explain "Ollama runs on the host (not in a container). Containers reach it at OLLAMA_BASE_URL ($DOCTOR_OLLAMA_URL; default: the ai-network bridge gateway). host.docker.internal isn't available on native Linux Docker without an extra_hosts entry, which is why the bridge IP is the default."

if curl -sf --max-time 3 "$DOCTOR_OLLAMA_URL/api/tags" >/dev/null 2>&1; then
    pass "Ollama reachable at $DOCTOR_OLLAMA_URL (OLLAMA_BASE_URL)"
elif curl -sf --max-time 3 http://localhost:11434/api/tags >/dev/null 2>&1; then
    warn "Ollama reachable at localhost but not at $DOCTOR_OLLAMA_URL — containers may fail (OLLAMA_HOST=0.0.0.0?)"
else
    warn "Ollama not reachable — install Ollama or set MODEL_*_PROVIDER to a cloud provider"
fi

# ---- 6. OpenAI provider (if configured) -----------------------------
hdr "OpenAI provider"
explain "Only run if any MODEL_*_PROVIDER=openai. Probes /models with the current key. OPENAI_BASE_URL can point at any OpenAI-compatible server (vLLM, LocalAI, Ollama-OpenAI-mode), so a 401 here means key drift, not necessarily that you're talking to api.openai.com."

if [[ -f "$ENV_FILE" ]]; then
    OPENAI_KEY="$(grep -E '^OPENAI_API_KEY=' "$ENV_FILE" | head -1 | cut -d= -f2-)"
    OPENAI_URL="$(grep -E '^OPENAI_BASE_URL=' "$ENV_FILE" | head -1 | cut -d= -f2- | tr -d '"')"
    OPENAI_URL="${OPENAI_URL:-https://api.openai.com/v1}"

    OPENAI_BOUND_ROLES="$(grep -E '^MODEL_[A-Z_]+_PROVIDER=openai' "$ENV_FILE" | sed -E 's/^(MODEL_[A-Z_]+_PROVIDER)=.*/\1/' || true)"

    if [[ -z "${OPENAI_KEY:-}" ]] && [[ -z "$OPENAI_BOUND_ROLES" ]]; then
        info "OPENAI_API_KEY empty; no role bound to 'openai' — provider unused (OK)"
    elif [[ -z "${OPENAI_KEY:-}" ]] && [[ -n "$OPENAI_BOUND_ROLES" ]]; then
        fail "MODEL_*_PROVIDER=openai is set for: $(echo $OPENAI_BOUND_ROLES | tr '\n' ' ') but OPENAI_API_KEY is empty"
    else
        # Probe /models — read-only, ~150ms when reachable
        HTTP_CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 \
            -H "Authorization: Bearer $OPENAI_KEY" \
            "${OPENAI_URL%/}/models" 2>/dev/null || echo 000)"
        case "$HTTP_CODE" in
            200) pass "OpenAI reachable at $OPENAI_URL (key OK)" ;;
            401) fail "OpenAI 401 — OPENAI_API_KEY invalid; rotate at the provider console" ;;
            403) fail "OpenAI 403 — key lacks access to the configured base URL" ;;
            429) warn "OpenAI 429 — rate-limited; key works but quota exhausted" ;;
            000) warn "OpenAI unreachable at $OPENAI_URL (network or DNS)" ;;
            *)   fail "OpenAI returned HTTP $HTTP_CODE at $OPENAI_URL/models" ;;
        esac
        if [[ -n "$OPENAI_BOUND_ROLES" ]]; then
            info "roles routed to openai: $(echo $OPENAI_BOUND_ROLES | tr '\n' ' ')"
        fi
    fi
fi

# ---- 7. API-key sync between .env and orchestrator container --------
hdr "API key sync"
explain "SCAFFOLD_API_KEY lives in up to 5 places that must stay aligned (.env, valves.json per pipeline, ~/.bashrc, the orchestrator container env, the OWUI pipelines container env — the last two pipeline surfaces exist only with the owui profile, §17.821). This check verifies the orchestrator container is running with the same value as .env. Drift here is the #1 cause of mysterious 401s."

if [[ -f "$ENV_FILE" ]] && docker ps --format '{{.Names}}' | grep -qx scaffold-orchestrator; then
    ENV_KEY="$(grep -E '^SCAFFOLD_API_KEY=' "$ENV_FILE" | head -1 | cut -d= -f2-)"
    CON_KEY="$(docker exec scaffold-orchestrator printenv SCAFFOLD_API_KEY 2>/dev/null || true)"
    if [[ -z "$ENV_KEY" ]]; then
        warn "SCAFFOLD_API_KEY empty in .env"
    elif [[ -z "$CON_KEY" ]]; then
        warn "SCAFFOLD_API_KEY not set in orchestrator container"
    elif [[ "$ENV_KEY" == "$CON_KEY" ]]; then
        pass ".env and orchestrator agree on SCAFFOLD_API_KEY"
    else
        fail ".env SCAFFOLD_API_KEY != orchestrator container value (restart compose to reload)"
    fi
fi

# ---- 7b. Auth posture (§17.96) --------------------------------------
hdr "Auth posture"
explain "SCAFFOLD_AUTH_DISABLED=true bypasses the X-API-Key gate entirely — every endpoint is reachable without a key. The orchestrator surfaces this in /health.auth_enabled so misconfiguration is visible to operators without grepping boot logs. RED if disabled."

if docker ps --format '{{.Names}}' | grep -qx scaffold-orchestrator; then
    AUTH_ENABLED="$(SCAFFOLD_ENV_FILE="$ENV_FILE" scaffold_curl -sS --max-time 5 http://localhost:8000/health 2>/dev/null \
        | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("auth_enabled"))
except Exception: print("")' 2>/dev/null || true)"
    case "$AUTH_ENABLED" in
        True)  pass "API key gate is in force (auth_enabled=true)" ;;
        False) fail "AUTH DISABLED — every endpoint is reachable without an X-API-Key. Set SCAFFOLD_AUTH_DISABLED=false (or unset it) in .env and restart compose." ;;
        *)     warn "could not read /health.auth_enabled — orchestrator may not be ready, or running a pre-§17.96 image" ;;
    esac
fi

# §17.2812 — the OWUI chat front door is SINGLE-OPERATOR unless its key is a
# service key: the pipelines send one engine key for every OWUI user, so with the
# admin key a second OWUI account (or open sign-up) can do anything the admin can —
# bypassing the §17.810 ownership/RBAC layer. §17.2960: with a service key each
# OWUI user is its own engine principal. Read-only: one SELECT on OWUI's own user
# table, printenvs, the pipelines key's hash and one SELECT on api_keys.
if docker ps --format '{{.Names}}' | grep -qx open-webui; then
    OWUI_USERS="$(docker exec open-webui python3 -c 'import sqlite3
try:
    print(sqlite3.connect("file:/app/backend/data/webui.db?mode=ro", uri=True).execute("select count(*) from user").fetchone()[0])
except Exception:
    print("")' 2>/dev/null || true)"
    # §17.3151 — the EFFECTIVE value: Open WebUI keeps a saved ui.enable_signup in its own config table and that wins
    # over ENABLE_SIGNUP (2026-12-18: env false, sign-up still open). Read what OWUI itself reports (/api/config),
    # else its stored value, and only then the env var. Read-only.
    OWUI_SIGNUP="$(docker exec open-webui python3 -c 'import json, sqlite3, urllib.request
v = None
try:
    v = json.load(urllib.request.urlopen("http://127.0.0.1:8080/api/config", timeout=5))["features"]["enable_signup"]
except Exception:
    try:
        row = sqlite3.connect("file:/app/backend/data/webui.db?mode=ro", uri=True).execute(
            "select value from config where key = ?", ("ui.enable_signup",)).fetchone()
        v = json.loads(row[0]) if row else None
    except Exception:
        v = None
print("" if v is None else str(bool(v)).lower())  # enable_signup' 2>/dev/null || true)"
    [[ -z "$OWUI_SIGNUP" ]] && OWUI_SIGNUP="$(docker exec open-webui printenv ENABLE_SIGNUP 2>/dev/null || true)"
    MULTI_USER="$(docker exec scaffold-orchestrator printenv MULTI_USER_ENABLED 2>/dev/null || true)"
    # §17.2960 — the pipelines send each OWUI user's id (X-Scaffold-On-Behalf-Of); the engine acts as that user
    # only when the pipelines' key is a live SERVICE key (api_keys.acts_for_users). Read-only: the key's SHA-256
    # (as the router resolves it: valve, else env; env first under SCAFFOLD_VALVES_ENV_OVERRIDE), then one SELECT.
    OWUI_KEY_HASH="$(docker exec open-webui-pipelines python3 -c 'import hashlib, json, os
try:
    k = json.load(open("/app/pipelines/scaffold_router/valves.json")).get("api_key") or ""
except Exception:
    k = ""
env = os.getenv("SCAFFOLD_API_KEY", "")
if env and os.getenv("SCAFFOLD_VALVES_ENV_OVERRIDE", "").strip().lower() in ("1", "true", "yes", "on"):
    k = env
k = k or env
print(hashlib.sha256(k.encode()).hexdigest() if k else "")' 2>/dev/null || true)"
    OWUI_SERVICE_KEY=""
    if [[ "$OWUI_KEY_HASH" =~ ^[0-9a-f]{64}$ ]]; then
        OWUI_SERVICE_KEY="$(docker exec scaffold-postgres psql -U "${POSTGRES_USER:-scaffold}" -d scaffold_engine -tAc \
            "SELECT acts_for_users FROM api_keys WHERE key_hash = '$OWUI_KEY_HASH' AND revoked_at IS NULL" 2>/dev/null \
            | tr -d '[:space:]' || true)"
    fi
    OWUI_WHY="every OWUI user acts on the engine with the ONE key the pipelines send (the admin key unless it is a service key)"
    [[ "${MULTI_USER,,}" =~ ^(1|true|yes|on)$ ]] && OWUI_WHY="$OWUI_WHY, so multi_user_enabled ownership does not apply to them"
    OWUI_WHY="$OWUI_WHY; give each their own workspace in the engine console: Settings › Access › Open WebUI (one switch, nothing to paste)"
    # §17.3184 — what the ENGINE says about per-person Open WebUI workspaces (the console's switch, §17.3180): its mode
    # and one plain sentence. Read-only; the answer carries no key.
    FD_JSON="$(SCAFFOLD_ENV_FILE="$ENV_FILE" scaffold_curl -sS --max-time 5 http://localhost:8000/admin/frontdoor/owui 2>/dev/null || true)"
    read -r FD_MODE FD_TONE <<< "$(python3 -c 'import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
mode = d.get("mode") or "?"
bad = mode == "per_user" and not (d.get("pipelines_token_configured") and d.get("key_readable"))
wait = mode == "per_user" and not bad and not d.get("collected_at")
print(mode, "fail" if bad else "warn" if wait else "ok")' <<< "$FD_JSON" 2>/dev/null || echo "? ok")"
    FD_SUMMARY="$(python3 -c 'import json, sys
try:
    print(json.load(sys.stdin).get("summary") or "")
except Exception:
    print("")' <<< "$FD_JSON" 2>/dev/null || true)"
    if [[ "$FD_MODE" == per_user ]]; then
        case "$FD_TONE" in
            fail) fail "Open WebUI: $FD_SUMMARY" ;;
            warn) warn "Open WebUI: $FD_SUMMARY" ;;
            *)    pass "Open WebUI: $FD_SUMMARY (Settings › Access › Open WebUI)" ;;
        esac
        OWUI_SERVICE_KEY=t
        MULTI_USER=true   # the managed key is accepted with MULTI_USER_ENABLED off (§17.3181)
    elif [[ "$FD_MODE" == shared ]]; then
        info "Open WebUI: $FD_SUMMARY"
    fi
    if [[ "$FD_MODE" == per_user ]]; then
        :
    elif [[ "$OWUI_SERVICE_KEY" == t && "${MULTI_USER,,}" =~ ^(1|true|yes|on)$ ]]; then
        pass "Open WebUI pipelines use a service key — each OWUI account acts as its own engine user (§17.2960; make key-delegates lists them)"
    elif [[ "$OWUI_USERS" =~ ^[0-9]+$ ]] && (( OWUI_USERS > 1 )); then
        warn "Open WebUI has $OWUI_USERS accounts — $OWUI_WHY. Keep one OWUI account (the operator), or use the /ui SPA with per-user keys."
    elif [[ -z "$OWUI_USERS" ]]; then
        info "could not count Open WebUI accounts (webui.db unreadable) — OWUI is single-operator: $OWUI_WHY"
    else
        pass "Open WebUI has ${OWUI_USERS} account — single-operator, as the pipelines assume"
    fi
    if [[ "$OWUI_SERVICE_KEY" == t && "${MULTI_USER,,}" =~ ^(1|true|yes|on)$ ]]; then
        if [[ "${OWUI_SIGNUP,,}" != "false" ]]; then
            info "Open WebUI sign-up is open — an approved account becomes a user-role engine principal of its own (never admin unless mapped)"
        fi
    elif [[ "${OWUI_SIGNUP,,}" != "false" ]]; then
        warn "Open WebUI sign-up is not disabled (ENABLE_SIGNUP=${OWUI_SIGNUP:-<unset, OWUI default on>}) — new accounts start pending, but one an admin approves acts with the engine's admin key. Turn it off in Open WebUI › Admin Panel › Settings › General (a saved value there wins over the ENABLE_SIGNUP env var, which compose now sets false)."
    fi
fi

# §17.3202 — the Open WebUI pipelines server answers only with its key (§17.3200: every route but GET /): a valves read
# without the key (both route shapes) or with a wrong one is refused, and one with OPENWEBUI_PIPELINES_KEY works.
# Shared with the deploy smoke test (scripts/pipelines_auth_check.sh); the key goes on curl's stdin, never printed.
if docker ps --format '{{.Names}}' | grep -qx open-webui-pipelines; then
    while IFS= read -r line; do
        case "$line" in
            "PASS  "*) pass "${line#PASS  }" ;;
            "FAIL  "*) fail "${line#FAIL  }" ;;
        esac
    done < <(SCAFFOLD_ENV_FILE="$ENV_FILE" bash "$REPO_ROOT/scripts/pipelines_auth_check.sh" 2>&1)
fi

# §17.3192 — Phoenix (the tracing UI, profile observability): does it ask for a sign-in, and can the engine send its
# traces? .env read as text by scripts/phoenix_auth.py; no secret is printed.
if docker ps --format '{{.Names}}' | grep -qx scaffold-phoenix; then
    PHX_STATUS="$(SCAFFOLD_ENV_FILE="$ENV_FILE" python3 "$REPO_ROOT/scripts/phoenix_auth.py" status 2>/dev/null || true)"
    case "$PHX_STATUS" in
        *"PROTECTED —"*) pass "Phoenix: ${PHX_STATUS#phoenix_auth: }" ;;
        "")              warn "Phoenix: could not read its sign-in state (python3 scripts/phoenix_auth.py status)" ;;
        *)               warn "Phoenix: ${PHX_STATUS#phoenix_auth: }" ;;
    esac
fi

# ---- 8. Schema migrations -------------------------------------------
hdr "Schema migrations"
explain "Reports the highest applied migration. The runner auto-applies new files in db/migrations/ at lifespan startup; opt out with SCAFFOLD_RUN_MIGRATIONS_ON_STARTUP=false. Lagging here means startup didn't complete the migration phase."

if docker ps --format '{{.Names}}' | grep -qx scaffold-postgres; then
    PG_USER="${POSTGRES_USER:-scaffold}"
    HIGHEST="$(docker exec scaffold-postgres psql -U "$PG_USER" -d scaffold_engine -tAc \
        "SELECT filename FROM schema_migrations ORDER BY filename DESC LIMIT 1" 2>/dev/null | tr -d '[:space:]' || true)"
    if [[ -n "$HIGHEST" ]]; then
        pass "highest applied migration: $HIGHEST"
    else
        warn "could not query schema_migrations (DB unreachable or table missing)"
    fi
fi

# ---- 9. Cold-backup mount guard (§17.215 candidate) ------------------
# Repo moved to internal NVMe in §17.214 after the AM8180 USB-NVMe
# enclosure hung the host under write pressure (§17.213). /mnt/adamssd
# is demoted to cold-backup-only; ANY runtime reference to it from
# compose, .env, or a docker volume re-creates that crash risk class.
# This guard fires LOUD so a stray bind-mount can't sneak back in
# unnoticed during a future edit.
hdr "Cold-backup mount guard"
explain "Scans every compose file, every .env*, and every named docker volume for paths under /mnt/adamssd/. Post-§17.214 that path is cold-backup-only — the AM8180 USB-NVMe enclosure that mounts there hangs the host under sustained write load (§17.213). A regression that re-introduces it would silently re-arm the enclosure-crash failure mode."

COLD_PATH="/mnt/adamssd"
COLD_HITS=0

# Compose files
shopt -s nullglob
for cf in "$REPO_ROOT"/docker-compose*.yml; do
    if grep -nE "${COLD_PATH}" "$cf" >/dev/null 2>&1; then
        # Print every offending line with file:line for fast triage
        while IFS=: read -r lineno line; do
            fail "${cf#$REPO_ROOT/}:$lineno references $COLD_PATH — $(echo "$line" | sed 's/^[[:space:]]*//' | head -c 120)"
            COLD_HITS=$((COLD_HITS+1))
        done < <(grep -nE "${COLD_PATH}" "$cf")
    fi
done

# .env files (.env, .env.example, .env.local, …)
for ef in "$REPO_ROOT"/.env*; do
    [[ -f "$ef" ]] || continue
    if grep -nE "${COLD_PATH}" "$ef" >/dev/null 2>&1; then
        while IFS=: read -r lineno line; do
            fail "${ef#$REPO_ROOT/}:$lineno references $COLD_PATH — $(echo "$line" | sed 's/^[[:space:]]*//' | head -c 120)"
            COLD_HITS=$((COLD_HITS+1))
        done < <(grep -nE "${COLD_PATH}" "$ef")
    fi
done
shopt -u nullglob

# Docker named volumes — inspect Mountpoint + Options.device of every
# volume. A volume created with `--opt device=/mnt/adamssd/...` is the
# stealth-regression shape: nothing in the repo references the path,
# but the running stack still binds it.
if command -v docker >/dev/null 2>&1; then
    while IFS= read -r vol; do
        [[ -z "$vol" ]] && continue
        # -f templating keeps this fast (~5ms per volume) vs jq.
        offenders="$(docker volume inspect -f '{{.Mountpoint}}{{"\n"}}{{range $k,$v := .Options}}{{$v}}{{"\n"}}{{end}}' "$vol" 2>/dev/null | grep -F "$COLD_PATH" || true)"
        if [[ -n "$offenders" ]]; then
            fail "docker volume '$vol' binds $COLD_PATH ($(echo "$offenders" | tr '\n' ' ' | head -c 120))"
            COLD_HITS=$((COLD_HITS+1))
        fi
    done < <(docker volume ls --format '{{.Name}}' 2>/dev/null)
fi

if [[ $COLD_HITS -eq 0 ]]; then
    pass "no $COLD_PATH references in compose / .env* / docker volumes"
else
    printf '  %s┃%s %sREGRESSION:%s %d reference(s) to %s found — post-§17.214 this path is cold-backup-only.\n' \
        "$C_ERR" "$C_RST" "$C_ERR" "$C_RST" "$COLD_HITS" "$COLD_PATH"
    printf '  %s┃%s Restore by moving the offending mount to internal NVMe (~/scaffold-engine) and recreating the affected service or volume.\n' \
        "$C_ERR" "$C_RST"
fi

# ---- 10. API-key 6-surface read-side sync (§17.35 follow-up) ---------
# `make sync-api-key` is the write path; this is the read-side guard
# that catches drift after a one-off manual edit, a partial sync, or
# a container that wasn't restarted post-rotation. Loud-fails on any
# of the six surfaces disagreeing with .env.
hdr "API key 6-surface sync (read-side)"
explain "Reads SCAFFOLD_API_KEY from every place it must agree on: .env, every pipelines/*/valves.json, ~/.bashrc, the scaffold-orchestrator container env, and (owui profile only, §17.821) the open-webui-pipelines container env. Section 7 above only covers .env↔orchestrator; this section covers the full §17.35 surface so a stale valves.json or unsourced bashrc shows up here, not as a mysterious 401 mid-job."

if [[ ! -f "$ENV_FILE" ]]; then
    warn ".env missing — cannot establish reference value for 6-surface sync"
else
    REF_KEY="$(grep -E '^SCAFFOLD_API_KEY=' "$ENV_FILE" | head -1 | cut -d= -f2-)"
    if [[ -z "$REF_KEY" ]]; then
        warn "SCAFFOLD_API_KEY empty in .env — cannot reference-check downstream surfaces"
    else
        # Render a short fingerprint for log readability (full key never printed)
        ref_fp="${REF_KEY:0:11}…${REF_KEY: -4}"
        info "reference (.env): $ref_fp"
        SYNC_MISMATCH=0

        # (a) pipelines/*/valves.json — every Pipeline valves file. We
        # only check files that declare an `api_key` field; vendor
        # subdirs like pipelines/_next_actions and pipelines/_sse_events
        # ship `{}` valves.json (no Pipeline class, no api_key surface)
        # and aren't part of the 5-place sync invariant.
        shopt -s nullglob
        for valves in "$REPO_ROOT"/pipelines/*/valves.json; do
            name="$(basename "$(dirname "$valves")")"
            # §17.251 — symmetric with §17.250's sync-side guard: skip
            # `_*`-prefixed subdirs (the vendor-helper naming convention
            # per §17.212). The pre-§17.251 `has_key=ABSENT` branch
            # below silently skipped only when valves.json was `{}`;
            # a leftover dir whose `valves.json` got a populated
            # api_key by manual edit (post-§17.250 sync-api-key would
            # also skip it, so this is the only way) would slip
            # through as a "matching" surface — extra agreeing noise.
            # Explicit prefix-skip surfaces the convention.
            if [[ "$name" == _* ]]; then
                info "pipelines/$name/valves.json skipped (vendor-helper dir per §17.251)"
                continue
            fi
            # has_key returns "PRESENT" or "ABSENT"; vkey is "" when absent.
            read -r has_key vkey < <(python3 -c '
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    print("ABSENT", "")
    sys.exit(0)
if "api_key" in data:
    print("PRESENT", data.get("api_key", ""))
else:
    print("ABSENT", "")
' "$valves" 2>/dev/null)
            if [[ "$has_key" != "PRESENT" ]]; then
                # Vendor / non-Pipeline valves — silently skip.
                continue
            fi
            if [[ -z "$vkey" ]]; then
                fail "pipelines/$name/valves.json — api_key empty (run: make sync-api-key)"
                SYNC_MISMATCH=$((SYNC_MISMATCH+1))
            elif [[ "$vkey" != "$REF_KEY" ]]; then
                fail "pipelines/$name/valves.json — api_key drift (${vkey:0:11}…${vkey: -4} ≠ $ref_fp)"
                SYNC_MISMATCH=$((SYNC_MISMATCH+1))
            else
                pass "pipelines/$name/valves.json matches .env"
            fi
        done
        shopt -u nullglob

        # (b) ~/.bashrc — operator-shell surface. We grep verbatim;
        # `source ~/.bashrc` is the operator's responsibility, but the
        # written value must match so a fresh shell picks the right key.
        BASHRC="${HOME:-/root}/.bashrc"   # §17.1618b — a systemd unit has no HOME
        if [[ ! -f "$BASHRC" ]]; then
            warn "~/.bashrc not found — operator-shell surface unverifiable"
        else
            bkey="$(grep -E '^export SCAFFOLD_API_KEY=' "$BASHRC" | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'")"
            if [[ -z "$bkey" ]]; then
                fail "~/.bashrc — no 'export SCAFFOLD_API_KEY=' line (run: make sync-api-key)"
                SYNC_MISMATCH=$((SYNC_MISMATCH+1))
            elif [[ "$bkey" != "$REF_KEY" ]]; then
                fail "~/.bashrc — api_key drift (${bkey:0:11}…${bkey: -4} ≠ $ref_fp)"
                SYNC_MISMATCH=$((SYNC_MISMATCH+1))
            else
                pass "~/.bashrc matches .env"
            fi
        fi

        # (c) scaffold-orchestrator container env. Section 7 above also
        # checks this; repeating here keeps the 6-surface report
        # self-contained and lets `make doctor | grep -A1 '6-surface'`
        # show the full picture in one block.
        if docker ps --format '{{.Names}}' | grep -qx scaffold-orchestrator; then
            okey="$(docker exec scaffold-orchestrator printenv SCAFFOLD_API_KEY 2>/dev/null || true)"
            if [[ -z "$okey" ]]; then
                fail "scaffold-orchestrator container — SCAFFOLD_API_KEY unset"
                SYNC_MISMATCH=$((SYNC_MISMATCH+1))
            elif [[ "$okey" != "$REF_KEY" ]]; then
                fail "scaffold-orchestrator container — api_key drift (${okey:0:11}…${okey: -4} ≠ $ref_fp; restart compose)"
                SYNC_MISMATCH=$((SYNC_MISMATCH+1))
            else
                pass "scaffold-orchestrator container matches .env"
            fi
        else
            warn "scaffold-orchestrator container not running — env unverifiable"
        fi

        # (d) open-webui-pipelines container env. OWUI pipelines read
        # the key when they call the orchestrator over the bridge; drift
        # here surfaces as 401s on /ideate, /research, /gt, /optimize.
        if docker ps --format '{{.Names}}' | grep -qx open-webui-pipelines; then
            pkey="$(docker exec open-webui-pipelines printenv SCAFFOLD_API_KEY 2>/dev/null || true)"
            if [[ -z "$pkey" ]]; then
                fail "open-webui-pipelines container — SCAFFOLD_API_KEY unset"
                SYNC_MISMATCH=$((SYNC_MISMATCH+1))
            elif [[ "$pkey" != "$REF_KEY" ]]; then
                fail "open-webui-pipelines container — api_key drift (${pkey:0:11}…${pkey: -4} ≠ $ref_fp; restart compose)"
                SYNC_MISMATCH=$((SYNC_MISMATCH+1))
            else
                pass "open-webui-pipelines container matches .env"
            fi
        elif [[ ",${_compose_profiles}," == *",owui,"* ]]; then
            warn "open-webui-pipelines container not running — env unverifiable"
        else
            info "open-webui-pipelines not running (owui profile off) — container env check skipped"
        fi

        if [[ $SYNC_MISMATCH -eq 0 ]]; then
            pass "all 6 surfaces agree on SCAFFOLD_API_KEY ($ref_fp)"
        else
            printf '  %s┃%s %sDRIFT:%s %d surface(s) disagree with .env. Fix: %smake sync-api-key%s (no arg → propagate .env value).\n' \
                "$C_ERR" "$C_RST" "$C_ERR" "$C_RST" "$SYNC_MISMATCH" "$C_INFO" "$C_RST"
        fi
    fi
fi

# ---- 12. MODEL_RERANKER default drift (§17.245) ----------------------
#
# Closes §17.244's open follow-up. The reranker model name appears as
# a default in three places:
#   * app/config.py:173  — runtime canonical (settings.model_reranker)
#   * Dockerfile         — ARG MODEL_RERANKER=<default>
#   * .env.example       — commented-out reference for operators
# §17.244 reduced the drift risk by making the Dockerfile ARG default
# track app/config.py and forwarding .env via build.args. This check
# is the regression guard: a future edit that touches one site but
# not the others fires red on the next `make doctor`.
hdr "MODEL_RERANKER default drift"
explain() { :; }  # no-op if not defined elsewhere (defensive)
explain "Asserts the model name default matches across the three sites that ship it (Dockerfile ARG, app/config.py field default, .env.example comment). A future edit that updates one without the others would silently produce a Dockerfile that pre-bakes the wrong reranker — caught at build time but invisible until then. Source-of-truth chain: .env -> compose build.args -> Dockerfile ARG -> snapshot_download; app/config.py provides the runtime fallback. See §17.244 + §17.245."

reranker_dockerfile=$(grep -E '^ARG MODEL_RERANKER=' Dockerfile 2>/dev/null | head -1 | sed 's/^ARG MODEL_RERANKER=//')
reranker_config=$(grep -E '^    model_reranker: str = ' app/config.py 2>/dev/null | head -1 | sed 's/^    model_reranker: str = "\(.*\)"$/\1/')
reranker_envexample=$(grep -E '^# MODEL_RERANKER=' .env.example 2>/dev/null | head -1 | sed 's/^# MODEL_RERANKER=//')

# Report missing extractions individually so the operator sees which
# file failed parsing (the regex may have drifted) before the
# equality check fires.
if [[ -z "$reranker_dockerfile" ]]; then
    fail "could not extract MODEL_RERANKER from Dockerfile (expected line: 'ARG MODEL_RERANKER=...')"
elif [[ -z "$reranker_config" ]]; then
    fail "could not extract model_reranker from app/config.py (expected line: '    model_reranker: str = \"...\"')"
elif [[ -z "$reranker_envexample" ]]; then
    fail "could not extract MODEL_RERANKER from .env.example (expected line: '# MODEL_RERANKER=...')"
else
    info "Dockerfile  : $reranker_dockerfile"
    info "config.py   : $reranker_config"
    info ".env.example: $reranker_envexample"
    if [[ "$reranker_dockerfile" == "$reranker_config" && \
          "$reranker_config" == "$reranker_envexample" ]]; then
        pass "all 3 sites agree on '$reranker_config'"
    else
        fail "MODEL_RERANKER default drift across 3 sites — see values above. Fix: pick the canonical value and update the other 2."
    fi
fi

# ---- §17.1177: memory headroom ---------------------------------------
# The §17.160 header's cap math was corrected twice in place (§17.1010) and the
# conclusion — "do not run a full suite and heavy host-side Ollama inference at
# once" — became operating advice nothing measured. mem_limit is a LIMIT, not a
# reservation, so oversubscription is normal and fine; what makes it dangerous
# here is that the premise the math leans on ("swap stays as the last-resort
# overflow") can be false, and a host-level overcommit with nowhere to spill is
# not contained to one cgroup. This states the three numbers so the operator can
# decide, rather than leaving it to a comment.
hdr "Memory headroom"

caps_mb=$(grep -oE '^[[:space:]]*mem_limit:[[:space:]]*[0-9.]+[gGmM]' docker-compose.yml 2>/dev/null \
    | grep -oE '[0-9.]+[gGmM]' \
    | awk 'BEGIN{t=0} /[gG]$/{t+=substr($0,1,length($0)-1)*1024; next} {t+=substr($0,1,length($0)-1)} END{printf "%d", t}')
ram_mb=$(awk '/MemTotal/{printf "%d", $2/1024}' /proc/meminfo 2>/dev/null)
swap_free_mb=$(awk '/SwapFree/{printf "%d", $2/1024}' /proc/meminfo 2>/dev/null)
swap_total_mb=$(awk '/SwapTotal/{printf "%d", $2/1024}' /proc/meminfo 2>/dev/null)

if [[ -z "$caps_mb" || -z "$ram_mb" || "$ram_mb" -eq 0 ]]; then
    warn "could not read compose caps or /proc/meminfo — skipping"
else
    info "compose mem_limit total: $((caps_mb / 1024)) GiB across all services"
    info "host RAM:                $((ram_mb / 1024)) GiB"
    info "swap free:               $((swap_free_mb)) MiB of $((swap_total_mb)) MiB"
    if [[ "$caps_mb" -le "$ram_mb" ]]; then
        pass "caps fit in RAM with $(( (ram_mb - caps_mb) / 1024 )) GiB to spare"
    elif [[ "$swap_total_mb" -gt 0 && "$swap_free_mb" -lt $(( swap_total_mb / 10 )) ]]; then
        fail "caps exceed RAM by $(( (caps_mb - ram_mb) / 1024 )) GiB AND swap is $(( swap_free_mb * 100 / (swap_total_mb > 0 ? swap_total_mb : 1) ))% free — an overcommit has nowhere to spill and the kernel OOM killer picks the victim, which is NOT contained to one container. Free swap, or lower a cap (the orchestrator's 8g is the largest)."
    else
        warn "caps exceed RAM by $(( (caps_mb - ram_mb) / 1024 )) GiB — fine while real usage stays below cap (it normally does), but the margin is swap. Watch this line if the host starts swapping."
    fi
fi

# ---- 13. Docker disk ---------------------------------------------------
# §17.1180e — dangling images accumulate one per build and nothing removed
# them: 96 had piled up (33 GB) before anyone counted. `make build` now prunes
# those older than 24h, but the count is reported here too, because a machine
# that stops building stops pruning — and this filesystem has hit 100% from
# Docker before (§project_docker_build_cache_disk_full).
#
# NB on the numbers: `docker system df` reports images as 81% "reclaimable",
# which is not what you get back. Layers shared between near-identical builds
# only free when the siblings go together, so the true figure sits between the
# per-image unique sizes and that headline. Neither predicts it; report the
# COUNT and the free space, which are facts.
hdr "Docker disk"

# §17.2841 — docker's human size ("15.59GB", "910.2MB", "0B") → whole GB, for the build-cache threshold.
_size_to_gb() {
    awk -v s="$1" 'BEGIN {
        n = s + 0; u = s; sub(/^[0-9.]+/, "", u)
        f = (u == "TB") ? 1000 : (u == "GB") ? 1 : (u == "MB") ? 0.001 : (u == "kB" || u == "KB") ? 0.000001 : 0
        printf "%d\n", n * f
    }'
}
# §17.2841 — above this the build cache gets a WARN (it reached 15.6 GB on 2026-12-12 and once filled / with
# Postgres, Milvus and the backups on it). The durable control is the daemon's builder GC (operator step).
BUILD_CACHE_WARN_GB=${BUILD_CACHE_WARN_GB:-20}

if ! command -v docker >/dev/null 2>&1; then
    warn "docker not on PATH — skipping"
else
    dangling=$(docker images -qf dangling=true 2>/dev/null | wc -l | tr -d ' ')
    cache=$(docker system df --format '{{.Type}}\t{{.Size}}' 2>/dev/null | awk -F'\t' '/Build Cache/{print $2}')
    root_avail_g=$(df -BG --output=avail / 2>/dev/null | tail -1 | tr -dc '0-9')
    root_pct=$(df --output=pcent / 2>/dev/null | tail -1 | tr -dc '0-9')

    info "dangling images: ${dangling:-?}"
    info "build cache:     ${cache:-?} (regrows to ~10 GB on the next build; pruning it is recurring, not a fix)"
    info "/ free:          ${root_avail_g:-?} GiB (${root_pct:-?}% used)"
    cache_gb=$(_size_to_gb "${cache:-0B}")
    gc_on=no
    if [[ -r /etc/docker/daemon.json ]] && grep -q '"gc"' /etc/docker/daemon.json 2>/dev/null; then gc_on=yes; fi
    info "builder GC:      ${gc_on} (/etc/docker/daemon.json builder.gc)"

    if [[ -n "$root_pct" && "$root_pct" -ge 90 ]]; then
        fail "/ is ${root_pct}% full. Reclaim now: make prune-images; docker builder prune -f"
    elif [[ -n "$dangling" && "$dangling" -ge 40 ]]; then
        warn "${dangling} dangling images — 'make build' prunes those over 24h, so this many means builds have outpaced it or SKIP_PRUNE is set. Run: make prune-images PRUNE_UNTIL=1h"
    elif [[ "$cache_gb" -ge "$BUILD_CACHE_WARN_GB" ]]; then
        warn "build cache is ${cache} (>= ${BUILD_CACHE_WARN_GB} GB). Reclaim: make prune-images (prunes cache older than 72h). Durable: enable the daemon's builder GC — /etc/docker/daemon.json {\"builder\":{\"gc\":{\"enabled\":true,\"defaultKeepStorage\":\"20GB\"}}} then restart docker (builder GC on: ${gc_on})"
    elif [[ -n "$root_pct" && "$root_pct" -ge 80 ]]; then
        warn "/ is ${root_pct}% full — not urgent, but this host has filled it from Docker before."
    else
        pass "disk and image count are healthy"
    fi
fi

# ---- 14. Scheduled ops (§17.2249) ---------------------------------------
# The engine alerts on a STALE backup or nightly-eval record, but a timer that was never installed records
# nothing, and "never recorded" is silent for the nightly by design. Say here which of them is not scheduled.
hdr "Scheduled ops"
if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl not on PATH — cannot see the backup / nightly-evals timers"
else
    for t in "scaffold-backup:scripts/install_backup_timer.sh" "scaffold-nightly-evals:scripts/install_nightly_evals_timer.sh" \
             ; do
        unit="${t%%:*}"; installer="${t#*:}"
        if systemctl --user is-enabled "$unit.timer" >/dev/null 2>&1; then
            pass "$unit.timer enabled ($(systemctl --user show "$unit.timer" -p NextElapseUSecRealtime --value 2>/dev/null || echo '?'))"
        else
            warn "$unit.timer is not installed — nothing runs it. Install: bash $installer"
        fi
    done
    # §17.2854 — a database dump readable by anyone but the owner (made before the backup scripts set umask 077)
    loose=$(find "$REPO_ROOT/.backups" \( -name '*.dump' -o -name '*.dump.gz' -o -name '*.jsonl.gz' \) \
                -perm /077 2>/dev/null | wc -l | tr -d ' ')
    if [[ "${loose:-0}" -gt 0 ]]; then
        warn "$loose backup file(s) under .backups/ are group/world-readable. Fix: chmod -R go-rwx $REPO_ROOT/.backups"
    fi
    # §17.2855 — the OOM watchers are system units (they read docker events / the kernel log)
    for unit in scaffold-oom-watcher scaffold-host-oom-watcher; do
        if systemctl is-active --quiet "$unit" 2>/dev/null; then
            pass "$unit active"
        else
            warn "$unit is not active — OOM kills go unreported. Install: bash scripts/bootstrap-host.sh check (prints the command)"
        fi
    done
fi

# ---- 15. Home network (§17.3163/3164) --------------------------------
# Only when the engine is shared on the home network (docker-compose.lan.yml in COMPOSE_FILE): devices use
# http://scaffold.local:8000, so the name must resolve to this computer's CURRENT address and its user service must
# run; the firewall protection must be the current (address-free, self-applying) kind.
hdr "Home network"
explain "Phones and other devices reach the engine by name; this checks the name points here and who guards the port."
lan_compose="$(sed -n 's/^COMPOSE_FILE=//p' "$ENV_FILE" 2>/dev/null | tail -n 1 | tr -d '"'"'"'')"
if [[ ":$lan_compose:" != *":docker-compose.lan.yml:"* ]]; then
    info "not shared on the home network (turn it on: bash scripts/lan_setup.sh on)"
else
    while IFS= read -r line; do
        case "$line" in
            "PASS  "*) pass "${line#PASS  }" ;;
            "FAIL  "*) fail "${line#FAIL  }" ;;
        esac
    done < <(bash "$REPO_ROOT/scripts/scaffold_lan_name.sh" check 2>&1)
    if lan_msg="$(bash "$REPO_ROOT/scripts/lan_setup.sh" needs-switch 2>/dev/null)"; then
        warn "the firewall protection is the older kind (tied to one address). Switch once: bash scripts/lan_setup.sh on"
    elif systemctl is-active --quiet scaffold-lan-gate.path 2>/dev/null; then
        pass "protection: scaffold-lan-gate.path is watching the allowed-devices list"
    else
        warn "protection: scaffold-lan-gate.path is not active — changes in Settings › Network will not apply. Fix: bash scripts/lan_setup.sh on"
    fi
fi

# ---- summary ---------------------------------------------------------
hdr "Summary"

if [[ $FAIL -eq 0 && $WARN_COUNT -eq 0 ]]; then
    printf '%sAll checks passed.%s\n' "$C_OK" "$C_RST"
    exit 0
elif [[ $FAIL -eq 0 ]]; then
    printf '%s%d warnings, no failures.%s\n' "$C_WARN" "$WARN_COUNT" "$C_RST"
    exit 0
else
    printf '%s%d failures, %d warnings.%s\n' "$C_ERR" "$FAIL" "$WARN_COUNT" "$C_RST"
    exit 1
fi
