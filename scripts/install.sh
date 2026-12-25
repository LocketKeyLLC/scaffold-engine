#!/usr/bin/env bash
# §17.3062 — install a released scaffold-engine on a fresh Linux host.
#
#   curl -fsSL https://github.com/LocketKeyLLC/scaffold-engine/releases/latest/download/install.sh | bash
#   # or, to read it first (recommended):
#   curl -fsSLO https://github.com/LocketKeyLLC/scaffold-engine/releases/latest/download/install.sh
#   less install.sh && bash install.sh --version v1.8.0
#
# What it does, in order (re-running is safe: it never overwrites an existing .env):
#   1. checks prerequisites: docker + compose v2 + a reachable daemon, curl, tar, sha256sum, RAM and free disk
#   2. resolves the version (default: the latest release), downloads that release's bundle + SHA256SUMS, verifies the
#      bundle's sha256 (and, when cosign is installed, the keyless signature on SHA256SUMS), and unpacks it into --dir
#   3. creates the external network and volumes the compose file expects (ai-network, the Postgres + Milvus volumes)
#   4. writes .env ONCE, mode 0600, with freshly generated secrets (API key, secret key, DB password, OWUI keys, and
#      §17.3190 Phoenix's sign-in secret + admin password, so the tracing UI is protected from its first start)
#   5. seeds searxng/settings.yml, pulls the pinned images, checks that Ollama answers FROM the engine's network
#      (or proceeds --cloud-only), and starts the stack
#   6. asks ONE question -- "Let your phone and other devices at home use the engine?" -- and for a yes runs
#      scripts/lan_setup.sh on: it says what it installs and why, asks for your password once (the firewall rules that
#      let only your devices in), starts the scaffold.local name service, and needs nothing else (§17.3164)
#   7. runs the post-install checks (containers healthy, /health with and without the key, the engine reports the
#      release it was installed as) and prints the console URL and how to read the API key
#
# It never sources .env (bash would strip the quotes off JSON values, and a shell copy would then win over the file
# compose reads); values it needs back are read as text. The API key is never put on a command line.
#
# Options:
#   --version vX.Y.Z | latest    release to install (default latest)
#   --dir DIR                    install directory (default $HOME/scaffold-engine)
#   --owui                       also run the Open WebUI chat front-end (compose profile owui)
#   --cloud-only                 proceed when no Ollama answers: models then come from a cloud connection you add in
#                                the console (Models); local embedding/RAG needs an Ollama later
#   --yes                        never prompt
#   --no-start                   stop after writing the files (no pull, no up, no checks)
#   --network yes|no             answer the "use it from your phone and other devices at home?" question up front
#                                (default: ask; with --yes and no --network: no, since sharing needs your password)
#   --uninstall-network          stop sharing the engine on your network and remove the firewall pieces, then exit
# Environment (all optional): SCAFFOLD_INSTALL_REPO (owner/name), SCAFFOLD_INSTALL_BASE_URL (release download base),
#   OLLAMA_BASE_URL (where containers reach Ollama; default the ai-network gateway, port 11434),
#   SCAFFOLD_NETWORK_SUBNET / SCAFFOLD_NETWORK_GATEWAY (the ai-network pin, default 172.18.0.0/16 / 172.18.0.1),
#   SCAFFOLD_INSTALL_MIN_RAM_GB (default 8), SCAFFOLD_INSTALL_MIN_DISK_GB (default 30), SCAFFOLD_INSTALL_WAIT_S (300).
set -euo pipefail

# Everything runs from main(), called on the LAST line: a download cut short by the network defines functions and
# executes nothing.

REPO_SLUG="${SCAFFOLD_INSTALL_REPO:-LocketKeyLLC/scaffold-engine}"
BASE_URL="${SCAFFOLD_INSTALL_BASE_URL:-https://github.com/${REPO_SLUG}/releases/download}"
API_URL="${SCAFFOLD_INSTALL_API_URL:-https://api.github.com/repos/${REPO_SLUG}}"
ENGINE_URL="${SCAFFOLD_INSTALL_ENGINE_URL:-http://127.0.0.1:8000}"
MEMINFO="${SCAFFOLD_INSTALL_MEMINFO:-/proc/meminfo}"
NET_SUBNET="${SCAFFOLD_NETWORK_SUBNET:-172.18.0.0/16}"
NET_GATEWAY="${SCAFFOLD_NETWORK_GATEWAY:-172.18.0.1}"
MIN_RAM_GB="${SCAFFOLD_INSTALL_MIN_RAM_GB:-8}"
MIN_DISK_GB="${SCAFFOLD_INSTALL_MIN_DISK_GB:-30}"
WAIT_S="${SCAFFOLD_INSTALL_WAIT_S:-300}"
POLL_S="${SCAFFOLD_INSTALL_POLL_S:-5}"
SIGNER_RE="^https://github.com/${REPO_SLUG}/\\.github/workflows/release\\.yml@refs/tags/v"
OIDC_ISSUER="https://token.actions.githubusercontent.com"

say()  { printf '\033[1m▶ %s\033[0m\n' "$*"; }
ok()   { printf '  ✓ %s\n' "$*"; }
warn() { printf '  ⚠ %s\n' "$*" >&2; }
die()  { printf '✗ %s\n' "$*" >&2; exit 1; }

# fetch URL OUT — curl with retries; a non-2xx is a failure
fetch() {
    curl -fsSL --retry 4 --retry-all-errors --retry-delay 2 --max-time 600 -o "$2" "$1"
}

# The value of NAME in an env file, read as text (never sourced); one pair of surrounding quotes removed.
env_get() {
    local name="$1" file="$2" line value=""
    [[ -r "$file" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?${name}=(.*)$ ]] || continue
        value="${BASH_REMATCH[2]}"
    done < "$file"
    if [[ ${#value} -ge 2 && ( "${value:0:1}${value: -1}" == '""' || "${value:0:1}${value: -1}" == "''" ) ]]; then
        value="${value:1:${#value}-2}"
    fi
    printf '%s' "$value"
}

rand_hex() {  # rand_hex BYTES
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex "$1"
    else
        head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'
    fi
}

# compose in the install dir, with the secrets compose reads from .env removed from ITS environment so a stale shell
# export can never win over the file
dc() {
    (cd "$DIR" && env -u SCAFFOLD_API_KEY -u POSTGRES_PASSWORD -u SCAFFOLD_SECRET_KEY docker compose "$@")
}

ask_yes_default_yes() {  # QUESTION — Enter means yes; false under --yes or with no terminal
    [[ $YES -eq 1 ]] && return 1
    [[ -r /dev/tty ]] || return 1
    local reply
    printf '? %s [Y/n] ' "$1" > /dev/tty
    read -r reply < /dev/tty || return 1
    [[ -z "$reply" || "$reply" == y || "$reply" == Y || "$reply" == yes ]]
}

# §17.3164 — the home-network question. A yes runs the setup the release bundle carries (scripts/lan_setup.sh): it
# explains, asks for the password ONCE, and is safe to re-run. The engine starts afterwards with the overlay on.
setup_network() {
    local want="$NETWORK"
    if [[ -z "$want" ]]; then
        echo
        echo "  The engine can be used from your phone, tablet or another computer at home (it stays protected:"
        echo "  only devices you allow get in, and they still need the engine's key)."
        if ask_yes_default_yes "Let your phone and other devices at home use the engine?"; then want=yes; else want=no; fi
    fi
    if [[ "$want" != yes ]]; then
        ok "the engine stays on this computer only (turn sharing on later: bash $DIR/scripts/lan_setup.sh on)"
        return 0
    fi
    [[ -f "$DIR/scripts/lan_setup.sh" ]] || { warn "this release has no network setup (scripts/lan_setup.sh)"; return 0; }
    local flags=(on --no-restart)
    [[ $YES -eq 1 ]] && flags+=(--yes)
    if SCAFFOLD_ENV_FILE="$DIR/.env" bash "$DIR/scripts/lan_setup.sh" "${flags[@]}"; then
        NETWORK_ON=1
    else
        warn "sharing on your network was not set up; the engine works on this computer. Retry: bash $DIR/scripts/lan_setup.sh on"
    fi
}

ask_yes() {  # ask_yes QUESTION — false under --yes or with no terminal
    [[ $YES -eq 1 ]] && return 1
    [[ -r /dev/tty ]] || return 1
    local reply
    printf '? %s [y/N] ' "$1" > /dev/tty
    read -r reply < /dev/tty || return 1
    [[ "$reply" == y || "$reply" == Y ]]
}

usage() { sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]:-install.sh}" | sed '$d; s/^# \{0,1\}//'; }

check_prereqs() {
    say "prerequisites"
    local t missing=()
    for t in docker curl tar sha256sum; do
        command -v "$t" >/dev/null 2>&1 || missing+=("$t")
    done
    [[ ${#missing[@]} -eq 0 ]] || die "missing: ${missing[*]} — install them first (docker: https://docs.docker.com/engine/install/)"
    docker info >/dev/null 2>&1 || die "the docker daemon does not answer (is it running, and is $(id -un) in the docker group?)"
    local cv
    cv="$(docker compose version --short 2>/dev/null || true)"
    [[ "${cv#v}" =~ ^([2-9]|[1-9][0-9]+)\. ]] || die "docker compose v2 is required (found: ${cv:-none}); install the compose plugin"
    ok "docker + compose ${cv#v}"
    local kb gb
    kb="$(awk '/^MemTotal:/ {print $2}' "$MEMINFO" 2>/dev/null || true)"
    gb=$(( ${kb:-0} / 1024 / 1024 ))
    if [[ -z "$kb" ]]; then
        warn "could not read total RAM from $MEMINFO"
    elif [[ $gb -lt $MIN_RAM_GB ]]; then
        die "$gb GiB RAM; the stack needs ${MIN_RAM_GB} GiB (16 recommended). SCAFFOLD_INSTALL_MIN_RAM_GB lowers the floor."
    else
        ok "RAM ${gb} GiB"
    fi
    mkdir -p "$DIR"
    local free
    free="$(df -Pk "$DIR" | awk 'NR==2 {print int($4 / 1024 / 1024)}')"
    if [[ ${free:-0} -lt $MIN_DISK_GB ]]; then
        die "${free:-0} GiB free under $DIR; the images and data need ${MIN_DISK_GB} GiB. SCAFFOLD_INSTALL_MIN_DISK_GB lowers the floor."
    fi
    ok "disk ${free} GiB free under $DIR"
}

resolve_version() {
    if [[ "$VERSION" == latest ]]; then
        local meta
        meta="$(curl -fsSL --retry 4 --retry-all-errors --max-time 60 "$API_URL/releases/latest")" \
            || die "could not ask GitHub for the latest release — pass --version vX.Y.Z"
        VERSION="$(printf '%s' "$meta" | sed -n 's/^[[:space:]]*"tag_name":[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)"
    fi
    [[ "$VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$ ]] || die "not a release version: '${VERSION:-?}'"
    ok "release $VERSION"
}

download_release() {
    say "download $VERSION"
    local tmp bundle="scaffold-engine-${VERSION}.tar.gz"
    tmp="$(mktemp -d)"
    # shellcheck disable=SC2064
    trap "rm -rf -- '$tmp'" EXIT
    fetch "$BASE_URL/$VERSION/SHA256SUMS" "$tmp/SHA256SUMS" || die "no SHA256SUMS for $VERSION at $BASE_URL"
    fetch "$BASE_URL/$VERSION/$bundle" "$tmp/$bundle" || die "no $bundle for $VERSION at $BASE_URL"
    local want have
    want="$(awk -v f="$bundle" '$2 == f || $2 == "*" f {print $1}' "$tmp/SHA256SUMS")"
    have="$(sha256sum "$tmp/$bundle" | awk '{print $1}')"
    [[ -n "$want" && "$want" == "$have" ]] || die "$bundle sha256 ${have:0:16}… does not match SHA256SUMS (${want:0:16}…) — not installing"
    ok "bundle sha256 matches SHA256SUMS"
    if command -v cosign >/dev/null 2>&1; then
        fetch "$BASE_URL/$VERSION/SHA256SUMS.sigstore.json" "$tmp/SHA256SUMS.sigstore.json" \
            || die "cosign is installed but the release has no SHA256SUMS.sigstore.json"
        cosign verify-blob --bundle "$tmp/SHA256SUMS.sigstore.json" --certificate-identity-regexp "$SIGNER_RE" \
            --certificate-oidc-issuer "$OIDC_ISSUER" "$tmp/SHA256SUMS" >/dev/null 2>&1 \
            || die "SHA256SUMS is not signed by ${REPO_SLUG}'s release workflow — not installing"
        ok "SHA256SUMS signature verified (cosign, keyless)"
    else
        warn "cosign not installed: the checksum file's signature was not checked (see the release notes to verify)"
    fi
    tar -xzf "$tmp/$bundle" -C "$DIR" --strip-components=1 --no-same-owner
    printf '%s\n' "$VERSION" > "$DIR/RELEASE"
    ok "unpacked into $DIR"
}

ensure_network() {
    if docker network inspect ai-network >/dev/null 2>&1; then
        ok "network ai-network present"
    elif docker network create --driver bridge --subnet "$NET_SUBNET" --gateway "$NET_GATEWAY" ai-network >/dev/null 2>&1; then
        ok "network ai-network created ($NET_SUBNET)"
    else
        # the pinned subnet is taken on this host: let docker choose, and point the engine at that gateway instead
        docker network create --driver bridge ai-network >/dev/null || die "could not create the ai-network network"
        warn "$NET_SUBNET is in use here; ai-network got a docker-chosen subnet"
    fi
    GATEWAY="$(docker network inspect ai-network --format '{{range .IPAM.Config}}{{.Gateway}}{{end}}' 2>/dev/null | head -1)"
    [[ -n "$GATEWAY" ]] || GATEWAY="$NET_GATEWAY"
}

ensure_volumes() {
    local v
    for v in "$@"; do
        if docker volume inspect "$v" >/dev/null 2>&1; then
            ok "volume $v present"
        else
            docker volume create "$v" >/dev/null || die "could not create volume $v"
            ok "volume $v created"
        fi
    done
}

write_env() {
    local env_file="$DIR/.env"
    if [[ -e "$env_file" ]]; then
        ok ".env exists — kept as is (this installer never overwrites it)"
        return 0
    fi
    local profiles=""
    [[ $OWUI -eq 1 ]] && profiles="owui"
    local ollama="${OLLAMA_BASE_URL:-http://${GATEWAY}:11434}"
    ( umask 077; : > "$env_file" )
    {
        printf '# Written by install.sh for scaffold-engine %s on %s. Edit freely; re-running the installer keeps it.\n' \
            "$VERSION" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        printf '# The full list of settings, with what each does: .env.example (next to this file).\n\n'
        printf 'SCAFFOLD_API_KEY=%s\n' "$(rand_hex 32)"
        printf '# encrypts stored provider keys and secrets; never change it by hand\n'
        printf 'SCAFFOLD_SECRET_KEY=%s\n' "$(rand_hex 32)"
        printf 'POSTGRES_USER=scaffold\n'
        printf 'POSTGRES_PASSWORD=%s\n' "$(rand_hex 24)"
        printf 'WEBUI_SECRET_KEY=%s\n' "$(rand_hex 32)"
        printf 'OPENWEBUI_PIPELINES_KEY=%s\n' "$(rand_hex 24)"
        printf '# §17.3190 — Phoenix (the tracing UI, compose profile observability) starts protected: its sign-in secret\n'
        printf '# and admin password (the console shows it: Settings › Traces); make deploy mints the engine key itself\n'
        printf 'PHOENIX_SECRET=%s\n' "$(rand_hex 32)"
        printf 'PHOENIX_ADMIN_PASSWORD=%s\n' "$(rand_hex 16)"
        printf 'COMPOSE_PROJECT_NAME=scaffold-engine\n'
        printf 'COMPOSE_PROFILES=%s\n' "$profiles"
        printf '# where the containers reach Ollama (the ai-network gateway when Ollama runs on this host)\n'
        printf 'OLLAMA_BASE_URL=%s\n' "$ollama"
        printf 'SCAFFOLD_OLLAMA_URL=%s\n' "$ollama"
        printf 'SCAFFOLD_VALVES_ENV_OVERRIDE=true\n'
        printf 'SCAFFOLD_RUN_MIGRATIONS_ON_STARTUP=true\n'
        printf 'LOG_LEVEL=info\n'
    } >> "$env_file"
    chmod 600 "$env_file"
    ok ".env written (mode 600) with fresh secrets"
}

seed_searxng() {
    local d="$DIR/searxng"
    if [[ -f "$d/settings.yml" ]]; then
        ok "searxng/settings.yml present"
        return 0
    fi
    mkdir -p "$d"
    cat > "$d/settings.yml" <<SEARXNG
# Seeded by the scaffold-engine installer — SearXNG reads this at /etc/searxng (:ro).
# json format is REQUIRED (the research agent consumes the JSON API).
use_default_settings: true
general:
 # §17.3550 — searxng 2026.12+: wikipedia/wikidata refuse to load without a contact URL (Wikimedia's API policy)
 contact_url: https://github.com/LocketKeyLLC/scaffold-engine
search:
 formats:
  - html
  - json
server:
 secret_key: "$(rand_hex 16)"
 limiter: false
 image_proxy: true
engines:
 # §17.3550 — searxng 2026.12 made mojeek inactive (never loaded); research asks for it by name.
 # startpage stays inactive: upstream now meets it with a proof-of-work captcha it cannot answer.
 - name: mojeek
   inactive: false
SEARXNG
    # the container reads it as uid 977: world-readable, nothing secret beyond its own cookie key
    chmod 755 "$d"
    chmod 644 "$d/settings.yml"
    ok "searxng/settings.yml seeded"
}

engine_image() {
    awk '/^  scaffold-orchestrator:/ {s=1; next} s && /^    image:/ {print $2; exit}' "$DIR/docker-compose.yml"
}

check_ollama() {
    local url
    url="$(env_get OLLAMA_BASE_URL "$DIR/.env")"
    url="${url:-http://${GATEWAY}:11434}"
    say "Ollama, as the engine will reach it ($url)"
    if docker run --rm --network ai-network --entrypoint curl "$(engine_image)" -fsS --max-time 5 -o /dev/null \
            "$url/api/tags" >/dev/null 2>&1; then
        ok "Ollama answers on the engine's network"
        OLLAMA_UP=1
        return 0
    fi
    OLLAMA_UP=0
    warn "no Ollama answers at $url from inside ai-network."
    warn "  Ollama on this host: make it listen beyond loopback (systemctl edit ollama → Environment=OLLAMA_HOST=0.0.0.0)"
    warn "  Ollama elsewhere: set OLLAMA_BASE_URL and SCAFFOLD_OLLAMA_URL in $DIR/.env, then re-run this installer"
    if [[ $CLOUD_ONLY -eq 1 ]] || ask_yes "Continue without Ollama (cloud models only; add a connection in the console)?"; then
        CLOUD_ONLY=1
        warn "continuing cloud-only: /health reports Ollama down until one is reachable"
        return 0
    fi
    die "no Ollama — fix the above, or re-run with --cloud-only"
}

health_checks() {
    say "post-install checks"
    local fails=0 deadline st health cn
    deadline=$(( $(date +%s) + WAIT_S ))
    while :; do
        st="$(docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
                scaffold-orchestrator 2>/dev/null || echo "missing missing")"
        [[ "$st" == "running healthy" || $(date +%s) -ge $deadline ]] && break
        sleep "$POLL_S"
    done
    local cns=(scaffold-orchestrator scaffold-postgres milvus-standalone scaffold-redis searxng)
    [[ $OWUI -eq 1 ]] && cns+=(open-webui open-webui-pipelines)
    for cn in "${cns[@]}"; do
        read -r st health <<< "$(docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cn" 2>/dev/null || echo "missing missing")"
        if [[ "$st" == running && ( "$health" == healthy || "$health" == none ) ]]; then
            printf 'PASS  container %s: %s\n' "$cn" "$st${health:+ / $health}"
        else
            printf 'FAIL  container %s: %s / %s\n' "$cn" "$st" "$health"; fails=$((fails + 1))
        fi
    done
    local key body status detail commit version
    key="$(env_get SCAFFOLD_API_KEY "$DIR/.env")"
    body="$(printf 'X-API-Key: %s\n' "$key" | curl -sS --max-time 15 -H @- "$ENGINE_URL/health" 2>/dev/null || true)"
    status="$(jget status <<< "$body")"; detail="$(jget detail <<< "$body")"
    if [[ "$detail" == full && ( "$status" == healthy || ( $CLOUD_ONLY -eq 1 && -n "$status" ) ) ]]; then
        printf 'PASS  /health with the key: %s, full detail\n' "$status"
    else
        printf 'FAIL  /health with the key: status=%s detail=%s\n' "${status:-?}" "${detail:-?}"; fails=$((fails + 1))
    fi
    version="$(jget engine.version <<< "$body")"; commit="$(jget engine.commit <<< "$body")"
    if [[ "$version" == "$VERSION" ]]; then
        printf 'PASS  engine reports %s (commit %s)\n' "$version" "${commit:0:12}"
    else
        printf 'FAIL  engine reports %s, installed %s\n' "${version:-?}" "$VERSION"; fails=$((fails + 1))
    fi
    body="$(curl -sS --max-time 15 "$ENGINE_URL/health" 2>/dev/null || true)"
    detail="$(jget detail <<< "$body")"
    if [[ "$detail" == liveness ]]; then
        printf 'PASS  /health without the key: liveness only\n'
    else
        printf 'FAIL  /health without the key: detail=%s (dependency detail must need the key)\n' "${detail:-?}"
        fails=$((fails + 1))
    fi
    local code
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 "$ENGINE_URL/ui/" 2>/dev/null || true)"
    if [[ "$code" == 200 ]]; then
        printf 'PASS  console /ui/ → 200\n'
    else
        printf 'FAIL  console /ui/ → %s\n' "${code:-no answer}"; fails=$((fails + 1))
    fi
    return "$fails"
}

# jget DOTTED.KEY < json — one value of a JSON document, read with a real JSON parser: the host's python3, else the
# engine image's own (always present once pulled). A dotted key walks objects; absent or not JSON prints nothing.
JGET_PY='import json,sys
try:
    v = json.load(sys.stdin)
    for k in sys.argv[1].split("."):
        v = v.get(k, "")
except Exception:
    v = ""
print(v if isinstance(v, str) else json.dumps(v))'
jget() {
    if command -v python3 >/dev/null 2>&1; then
        python3 -c "$JGET_PY" "$1"
    else
        docker run --rm -i --network none --entrypoint python "$(engine_image)" -c "$JGET_PY" "$1"
    fi
}

main() {
    VERSION=latest DIR="${HOME}/scaffold-engine" OWUI=0 CLOUD_ONLY=0 YES=0 START=1 GATEWAY="" OLLAMA_UP=0
    NETWORK="" NETWORK_ON=0 UNINSTALL_NETWORK=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --version) VERSION="${2:?--version needs a value}"; shift 2 ;;
            --version=*) VERSION="${1#*=}"; shift ;;
            --dir) DIR="${2:?--dir needs a value}"; shift 2 ;;
            --dir=*) DIR="${1#*=}"; shift ;;
            --owui) OWUI=1; shift ;;
            --cloud-only) CLOUD_ONLY=1; shift ;;
            --yes|-y) YES=1; shift ;;
            --no-start) START=0; shift ;;
            --network) NETWORK="${2:?--network needs yes or no}"; shift 2 ;;
            --network=*) NETWORK="${1#*=}"; shift ;;
            --uninstall-network) UNINSTALL_NETWORK=1; shift ;;
            -h|--help) usage; exit 0 ;;
            *) die "unknown option: $1 (see --help)" ;;
        esac
    done
    [[ "$(uname -s)" == Linux ]] || die "this installer is for Linux hosts"
    case "$NETWORK" in ""|yes|no) ;; *) die "--network takes yes or no" ;; esac
    if [[ $UNINSTALL_NETWORK -eq 1 ]]; then
        [[ -f "$DIR/scripts/lan_setup.sh" ]] || die "no network setup in $DIR (scripts/lan_setup.sh)"
        SCAFFOLD_ENV_FILE="$DIR/.env" exec bash "$DIR/scripts/lan_setup.sh" uninstall
    fi
    [[ $YES -eq 1 && -z "$NETWORK" ]] && NETWORK=no

    check_prereqs
    resolve_version
    download_release
    say "network and volumes"
    ensure_network
    local vols=(scaffold-postgres-data-18 milvus-data-v3)
    [[ $OWUI -eq 1 ]] && vols+=(open-webui)
    ensure_volumes "${vols[@]}"
    say "configuration"
    write_env
    seed_searxng
    if [[ $START -eq 0 ]]; then
        say "files written to $DIR (--no-start): start with  cd $DIR && docker compose up -d"
        return 0
    fi
    say "your devices at home"
    setup_network
    say "pull images"
    dc pull --quiet
    check_ollama
    say "start"
    dc up -d
    local rc=0
    health_checks || rc=$?
    echo
    printf 'Console:  %s/ui/\n' "$ENGINE_URL"
    if [[ $NETWORK_ON -eq 1 ]]; then
        printf 'Phone:    http://%s:8000/ui/   (on your home network; the console'"'"'s Settings › Network page has a QR code)\n' \
            "$(env_get SCAFFOLD_LAN_NAME "$DIR/.env" | grep . || echo scaffold.local)"
    fi
    printf 'API key:  grep ^SCAFFOLD_API_KEY= %s/.env | cut -d= -f2-     (paste it into the console sign-in)\n' "$DIR"
    printf 'Logs:     cd %s && docker compose logs -f scaffold-orchestrator\n' "$DIR"
    [[ $CLOUD_ONLY -eq 1 && $OLLAMA_UP -eq 0 ]] && printf 'Models:   no Ollama — add a cloud connection in the console (Models) before the first job\n'
    if [[ $rc -ne 0 ]]; then
        printf '\n✗ %d post-install check(s) failed — see above; re-running this installer is safe.\n' "$rc" >&2
        exit 1
    fi
    printf '\n✓ scaffold-engine %s is running.\n' "$VERSION"
}

main "$@"
