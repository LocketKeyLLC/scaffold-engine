# shellcheck shell=bash
# §17.2941 — the one way a host script reads the engine's API key and sends it. Source it; do not run it.
#
#   . "$REPO_ROOT/scripts/engine_key.sh"
#   key="$(scaffold_api_key)"                     # "" when there is none
#   scaffold_curl -sS --max-time 5 "$URL/health"  # any curl call; X-API-Key added when a key exists
#
# Why a helper:
#   * /health gives its per-dependency detail only to a keyed caller (§17.2940); doctor.sh and the
#     repopulate scripts read that detail, so they must send the key.
#   * Never `source .env` in a build shell: bash strips JSON quotes and the shell copy then wins over
#     compose's own read. The key is read as text from the one SCAFFOLD_API_KEY= line instead.
#   * The key never goes on curl's command line (where `ps` shows it): curl reads the header from stdin
#     (`-H @-`, curl >= 7.55) and printf is a bash builtin, so no process argv ever holds it.
#     Consequence: a scaffold_curl call cannot also read a request body from stdin (`-d @-`); pass the
#     body as an argument or a file.
#
# Key source, first hit wins: $SCAFFOLD_API_KEY in the environment, else the last SCAFFOLD_API_KEY= line
# of $SCAFFOLD_ENV_FILE (default: the repo's .env next to this script's directory).

_SCAFFOLD_ENGINE_KEY_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

scaffold_api_key() {
    if [[ -n "${SCAFFOLD_API_KEY:-}" ]]; then
        printf '%s' "$SCAFFOLD_API_KEY"
        return 0
    fi
    local env_file="${SCAFFOLD_ENV_FILE:-$_SCAFFOLD_ENGINE_KEY_REPO/.env}"
    [[ -r "$env_file" ]] || return 0
    local line value=""
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?SCAFFOLD_API_KEY=(.*)$ ]] || continue
        value="${BASH_REMATCH[2]}"
    done < "$env_file"
    # trailing blanks, then one pair of matching surrounding quotes
    value="${value%"${value##*[![:space:]]}"}"
    if [[ ${#value} -ge 2 ]]; then
        if [[ "${value:0:1}" == '"' && "${value: -1}" == '"' ]] || [[ "${value:0:1}" == "'" && "${value: -1}" == "'" ]]; then
            value="${value:1:${#value}-2}"
        fi
    fi
    printf '%s' "$value"
}

scaffold_curl() {
    local key
    key="$(scaffold_api_key)"
    if [[ -z "$key" ]]; then
        curl "$@"
        return
    fi
    printf 'X-API-Key: %s\n' "$key" | curl -H @- "$@"
}
