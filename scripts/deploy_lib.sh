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
