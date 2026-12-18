# shellcheck shell=bash
# §17.3000 — what `make deploy` (scripts/deploy.sh) and scripts/deploy_smoke.sh agree on: which compose profiles the
# stack runs and which services they enable. Source it; do not run it.
#
#   . "$REPO/scripts/deploy_lib.sh"
#   dl_resolve            # fills DL_PROJECT, DL_PROFILES[], DL_PROFILE_ARGS[], DL_ROWS[] (TSV, see deploy_helper.py)
#   dl_compose "${DL_PROFILE_ARGS[@]}" up -d
#
# Rules:
#   * The running profiles are READ, never hard-coded: COMPOSE_PROFILES (environment, else the .env line read as
#     text) plus the profile of every container this compose project has, running or stopped. The 2026-12-15 rebuild
#     left open-webui stopped on its old image and never touched scaffold-phoenix (profile observability, not in
#     COMPOSE_PROFILES) because `make build` named three services. DEPLOY_PROFILES=a,b overrides the whole list.
#   * .env is never sourced (bash strips JSON quotes and the shell copy then wins over compose's own read); compose
#     runs with SCAFFOLD_API_KEY removed from its environment for the same reason.

DL_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DL_HELPER="$DL_REPO/scripts/deploy_helper.py"

# The value of NAME: the environment first, else the last NAME= line of $SCAFFOLD_ENV_FILE (default the repo .env),
# one pair of surrounding quotes removed. Empty when neither has it.
dl_env_value() {
    local name="$1"
    if [[ -n "${!name:-}" ]]; then
        printf '%s' "${!name}"
        return 0
    fi
    local env_file="${SCAFFOLD_ENV_FILE:-$DL_REPO/.env}"
    [[ -r "$env_file" ]] || return 0
    local line value=""
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?${name}=(.*)$ ]] || continue
        value="${BASH_REMATCH[2]}"
    done < "$env_file"
    value="${value%"${value##*[![:space:]]}"}"
    if [[ ${#value} -ge 2 ]]; then
        if [[ "${value:0:1}" == '"' && "${value: -1}" == '"' ]] || [[ "${value:0:1}" == "'" && "${value: -1}" == "'" ]]; then
            value="${value:1:${#value}-2}"
        fi
    fi
    printf '%s' "$value"
}

dl_compose() {
    env -u SCAFFOLD_API_KEY docker compose "$@"
}

# `docker inspect NAME` reduced to "status health image started" (deploy_helper.py cstate).
dl_cstate() {
    docker inspect "$1" 2>/dev/null | python3 "$DL_HELPER" cstate
}

dl_resolve() {
    DL_MODEL="$(mktemp)"
    # shellcheck disable=SC2064
    trap "rm -f -- '$DL_MODEL'" EXIT
    if ! (cd "$DL_REPO" && dl_compose --profile '*' config --format json) > "$DL_MODEL"; then
        echo "✗ docker compose config failed — cannot tell which services this stack runs" >&2
        return 1
    fi
    DL_PROJECT="$(python3 "$DL_HELPER" jget name < "$DL_MODEL")"
    if [[ -z "$DL_PROJECT" ]]; then
        echo "✗ docker compose config gave no project name" >&2
        return 1
    fi
    local present=() svc
    while IFS= read -r svc; do
        [[ -n "$svc" ]] && present+=("$svc")
    done < <(docker ps -a --filter "label=com.docker.compose.project=$DL_PROJECT" \
                 --format '{{.Label "com.docker.compose.service"}}')
    DL_PROFILES=()
    local p
    if [[ -n "${DEPLOY_PROFILES:-}" ]]; then
        IFS=',' read -r -a DL_PROFILES <<< "$DEPLOY_PROFILES"
    else
        while IFS= read -r p; do
            [[ -n "$p" ]] && DL_PROFILES+=("$p")
        done < <(python3 "$DL_HELPER" profiles "$DL_MODEL" --present "${present[@]}" \
                     --env-profiles "$(dl_env_value COMPOSE_PROFILES)")
    fi
    DL_PROFILE_ARGS=()
    for p in "${DL_PROFILES[@]}"; do
        [[ -n "$p" ]] && DL_PROFILE_ARGS+=(--profile "$p")
    done
    DL_ROWS=()
    local row
    while IFS= read -r row; do
        [[ -n "$row" ]] && DL_ROWS+=("$row")
    done < <(python3 "$DL_HELPER" services "$DL_MODEL" --repo "$DL_REPO" --profiles "${DL_PROFILES[@]}")
    if [[ ${#DL_ROWS[@]} -eq 0 ]]; then
        echo "✗ the compose model enables no services" >&2
        return 1
    fi
}

# Field N (1-based) of the row for SERVICE; empty when the service is not active.
dl_field() {
    local svc="$1" n="$2" row
    for row in "${DL_ROWS[@]}"; do
        if [[ "${row%%$'\t'*}" == "$svc" ]]; then
            cut -f"$n" <<< "$row"
            return 0
        fi
    done
}

dl_active() {
    local svc="$1" row
    for row in "${DL_ROWS[@]}"; do
        [[ "${row%%$'\t'*}" == "$svc" ]] && return 0
    done
    return 1
}

# §17.3060 — export ENGINE_COMMIT / ENGINE_VERSION (scripts/engine_version.sh) for the image build
# (docker-compose.yml build.args) and for deploy_smoke.sh's "the running engine is this commit" check.
# The checkout is the truth; a value already in the environment is kept only where the checkout has none (a build
# from an exported tree that was told its version).
dl_engine_version() {
    local c v
    c="$(bash "$DL_REPO/scripts/engine_version.sh" commit)"
    v="$(bash "$DL_REPO/scripts/engine_version.sh" version)"
    ENGINE_COMMIT="${c:-${ENGINE_COMMIT:-}}"
    ENGINE_VERSION="${v:-${ENGINE_VERSION:-}}"
    export ENGINE_COMMIT ENGINE_VERSION
}

# The env var compose reads for a service's scaffold.build-context-hash label (docker-compose.yml build.labels).
dl_ctxhash_var() {
    local v="${1^^}"
    printf 'SCAFFOLD_CTXHASH_%s' "${v//-/_}"
}

# §17.3190 — Phoenix (the tracing UI) protected without anyone typing a secret. `make deploy` calls
# dl_phoenix_auth_before before its `up -d` (scripts/phoenix_auth.py secrets: PHOENIX_SECRET + PHOENIX_ADMIN_PASSWORD
# go into .env when missing, so the recreate brings Phoenix back with its sign-in on) and dl_phoenix_auth_after after
# it (phoenix_auth.py key: when no PHOENIX_API_KEY is saved, mint one and save it, then recreate the orchestrator so
# its span exporter sends it). If minting fails right after THIS run turned the sign-in on, the .env backup goes back
# and Phoenix and the orchestrator are recreated as they were — never left protected with an engine that cannot send
# — and later deploys stop retrying until `make phoenix-auth` (the marker file below). Skipped when scaffold-phoenix
# is not active, or PHOENIX_AUTH_AUTO=false. No secret is printed: phoenix_auth.py reports names only.
DL_PHOENIX_BACKUP=""
DL_PHOENIX_FAILED_MARK="$DL_REPO/.backups/env/phoenix_auth.failed"

dl_phoenix_auto_off() {
    local v
    v="$(dl_env_value PHOENIX_AUTH_AUTO)"
    [[ "${v,,}" =~ ^(false|0|no|off)$ ]]
}

dl_phoenix_auth_before() {
    DL_PHOENIX_BACKUP=""
    dl_active scaffold-phoenix || return 0
    if dl_phoenix_auto_off; then
        echo "  Phoenix sign-in: the automatic step is off (PHOENIX_AUTH_AUTO=false)"
        return 0
    fi
    if [[ -e "$DL_PHOENIX_FAILED_MARK" ]]; then
        echo "  ⚠ Phoenix sign-in: an earlier deploy could not finish it, so it is not retried here — run make phoenix-auth"
        return 0
    fi
    local out
    if ! out="$(python3 "$DL_REPO/scripts/phoenix_auth.py" secrets)"; then
        echo "  ⚠ Phoenix sign-in: could not prepare it (above); Phoenix stays as it was"
        return 0
    fi
    printf '  %s\n' "$out"
    if [[ "$out" =~ \(backup\ (.+)\)$ ]]; then
        DL_PHOENIX_BACKUP="${BASH_REMATCH[1]}"
    fi
}

# dl_phoenix_auth_after PROFILE_ARGS... — after `up -d`
dl_phoenix_auth_after() {
    dl_active scaffold-phoenix || return 0
    dl_phoenix_auto_off && return 0
    [[ -e "$DL_PHOENIX_FAILED_MARK" && -z "$DL_PHOENIX_BACKUP" ]] && return 0
    local out rc=0
    out="$(python3 "$DL_REPO/scripts/phoenix_auth.py" key --wait "${PHOENIX_AUTH_WAIT_S:-120}" 2>&1)" || rc=$?
    printf '  %s\n' "$out"
    if [[ $rc -eq 0 ]]; then
        rm -f -- "$DL_PHOENIX_FAILED_MARK"
        if [[ "$out" == *minted* ]]; then
            echo "  Phoenix sign-in: on; recreating the orchestrator so it sends its new key"
            (cd "$DL_REPO" && dl_compose "$@" up -d --no-build scaffold-orchestrator)
        fi
        return 0
    fi
    mkdir -p "$(dirname "$DL_PHOENIX_FAILED_MARK")"
    date -u +%Y-%m-%dT%H:%M:%SZ > "$DL_PHOENIX_FAILED_MARK"
    if [[ -n "$DL_PHOENIX_BACKUP" ]]; then
        echo "  ⚠ Phoenix sign-in could not be finished (above): putting .env back so Phoenix runs as it did before"
        python3 "$DL_REPO/scripts/phoenix_auth.py" restore "$DL_PHOENIX_BACKUP"
        (cd "$DL_REPO" && dl_compose "$@" up -d --no-build scaffold-phoenix scaffold-orchestrator)
    else
        echo "  ⚠ Phoenix's sign-in is on but the engine has no key to send its traces — fix the cause above, then run make phoenix-auth"
    fi
    return 0
}

# `make phoenix-auth`: the same two steps now, forced (clears the "earlier deploy failed" marker).
dl_phoenix_auth_now() {
    rm -f -- "$DL_PHOENIX_FAILED_MARK"
    if ! dl_active scaffold-phoenix; then
        python3 "$DL_REPO/scripts/phoenix_auth.py" secrets
        echo "Phoenix is not running here (compose profile observability). Its sign-in is ready for when it starts;"
        echo "make deploy then mints the engine's key by itself."
        return 0
    fi
    dl_phoenix_auth_before
    (cd "$DL_REPO" && dl_compose "${DL_PROFILE_ARGS[@]}" up -d --no-build scaffold-phoenix scaffold-orchestrator)
    dl_phoenix_auth_after "${DL_PROFILE_ARGS[@]}"
    python3 "$DL_REPO/scripts/phoenix_auth.py" status
}
