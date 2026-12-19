#!/usr/bin/env bash
# §17.1618 — the engine deploys ITSELF onto a guest: run as root inside the guest, from a checkout of this repo.
#
#   bash scripts/deploy_on_guest.sh /root/scaffold-deploy.env
#
# The settings file holds plain KEY=VALUE lines (no secrets): the engine's .env keys to set (MODEL_*, *_PROVIDER,
# SCAFFOLD_LAN_ADDRESS, SCAFFOLD_LAN_ALLOW, …) plus these deploy-only keys:
#   OLLAMA_COMPOSE_DIR   a compose project that runs Ollama in this guest (e.g. /opt/ollama): it joins ai-network so
#                        the engine reaches it at 172.18.0.1:11434 exactly as on a host-installed Ollama
#   OLLAMA_CONTAINER     the container to `ollama pull` the local models into (default: ollama)
#   SCAFFOLD_LAN_UI      1 → also publish Open WebUI on port 3000 (docker-compose.lan-ui.yml)
#
# Secrets (API key, Postgres password, WebUI/pipelines keys) are generated HERE by bootstrap.sh and never printed.
# Idempotent: a second run keeps the .env secrets and re-applies the settings.
set -euo pipefail
# §17.1618b — run from a systemd unit (the engine's detached guest steps), there is no HOME; doctor.sh reads ~/.bashrc
export HOME=${HOME:-/root}
cd "$(dirname "$0")/.."
REPO=$PWD
SETTINGS=${1:?usage: deploy_on_guest.sh SETTINGS_FILE}
[ -f "$SETTINGS" ] || { echo "deploy: no settings file $SETTINGS" >&2; exit 2; }

get() { sed -n "s/^$1=//p" "$SETTINGS" | tail -n 1; }
setkv() {   # set KEY=VALUE in .env, replacing an existing line
    local k=$1 v=$2
    if grep -q "^$k=" .env; then
        python3 - "$k" "$v" <<'PY'
import sys
k, v = sys.argv[1], sys.argv[2]
lines = open(".env").read().splitlines()
open(".env", "w").write("\n".join((f"{k}={v}" if l.startswith(k + "=") else l) for l in lines) + "\n")
PY
    else
        printf '%s=%s\n' "$k" "$v" >> .env
    fi
}

echo "== 0. the guest's CPU runs the engine's image"
# §17.1618c — the image's NumPy needs x86-64-v2 (SSE4.2, POPCNT, SSSE3, CX16, LAHF). Proxmox's default CPU type
# (kvm64) hides them; the orchestrator then dies on import in a restart loop ("NumPy was built with baseline
# optimizations: (X86_V2) but your machine doesn't support"). Live: VM 110, 2026-10-16. Say so before building.
missing=""
for f in sse4_2 popcnt ssse3 cx16 lahf_lm; do grep -qw "$f" /proc/cpuinfo || missing="$missing $f"; done
if [ -n "$missing" ]; then
    echo "deploy: this guest's CPU lacks x86-64-v2 features:$missing -- set the VM's CPU type to 'host' (qm set <id> --cpu host) and restart it" >&2
    exit 3
fi

# §17.3063 — the pin is a variable (SCAFFOLD_NETWORK_SUBNET / _GATEWAY in the environment); default unchanged
NET_SUBNET="${SCAFFOLD_NETWORK_SUBNET:-172.18.0.0/16}"
NET_GATEWAY="${SCAFFOLD_NETWORK_GATEWAY:-172.18.0.1}"
echo "== 1. ai-network ($NET_SUBNET) and the guest's Ollama on it"
OLLAMA_DIR=$(get OLLAMA_COMPOSE_DIR)
if ! docker network inspect ai-network >/dev/null 2>&1; then
    # a compose project's default network may hold 172.18.0.0/16: take it down first so the pin can be made
    if [ -n "$OLLAMA_DIR" ] && [ -f "$OLLAMA_DIR/docker-compose.yml" ]; then (cd "$OLLAMA_DIR" && docker compose down); fi
    docker network create --driver bridge --subnet "$NET_SUBNET" --gateway "$NET_GATEWAY" ai-network >/dev/null
    echo "created ai-network"
fi
if [ -n "$OLLAMA_DIR" ] && [ -f "$OLLAMA_DIR/docker-compose.yml" ]; then
    if [ ! -f "$OLLAMA_DIR/docker-compose.override.yml" ]; then
        printf 'networks:\n  default:\n    name: ai-network\n    external: true\n' > "$OLLAMA_DIR/docker-compose.override.yml"
    fi
    # §17.1631 -- bring it up with the files it RUNS with: compose records them on the container. Live, VM 110
    # 2026-10-17: Ollama ran from an extra docker-compose.nogpu.yml (the P40 detached); a plain `up -d` would recreate
    # it with the GPU reservation, and it cannot start without the card.
    OC=$(get OLLAMA_CONTAINER); OC=${OC:-ollama}
    files=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$OC" 2>/dev/null || true)
    fargs=()
    IFS=',' read -ra _fs <<< "$files"
    for f in "${_fs[@]}"; do [ -f "$f" ] && fargs+=(-f "$f"); done
    [ "${#fargs[@]}" -gt 0 ] && echo "Ollama keeps the compose files it runs with: $files"
    (cd "$OLLAMA_DIR" && docker compose "${fargs[@]}" up -d)
fi

echo "== 2. bootstrap (fresh secrets, volumes, first build + start)"
if [ ! -f .env ]; then
    # bootstrap's exit code is its health verdict; this guest's settings (step 3) and the final start (step 6)
    # come first -- the /health check at the end is this script's verdict (§17.1618b)
    bash scripts/bootstrap.sh --yes || echo "deploy: bootstrap reported problems; applying this guest's settings and starting again"
else
    echo ".env present: keeping its secrets"
fi

echo "== 3. this guest's settings"
while IFS= read -r line; do
    case "$line" in ''|\#*) continue ;; esac
    k=${line%%=*}; v=${line#*=}
    case "$k" in OLLAMA_COMPOSE_DIR|OLLAMA_CONTAINER|SCAFFOLD_LAN_UI) continue ;; esac
    [[ "$k" =~ ^[A-Z][A-Z0-9_]*$ ]] || { echo "deploy: skipping a malformed line"; continue; }
    setkv "$k" "$v"
done < "$SETTINGS"
files="docker-compose.yml"
# §17.3160 — the overlay is address-free now: an allow-list (or the older address setting) turns it on
if [ -n "$(get SCAFFOLD_LAN_ALLOW)$(get SCAFFOLD_LAN_ADDRESS)" ]; then files="$files:docker-compose.lan.yml"; fi
if [ "$(get SCAFFOLD_LAN_UI)" = "1" ]; then files="$files:docker-compose.lan-ui.yml"; setkv SCAFFOLD_LAN_UI 1; fi
setkv COMPOSE_FILE "$files"
echo "COMPOSE_FILE=$files"

echo "== 4. LAN gate (before the ports are published)"
if [ -n "$(get SCAFFOLD_LAN_ALLOW)$(get SCAFFOLD_LAN_ADDRESS)" ]; then
    UNIT_DIR=${SCAFFOLD_SYSTEMD_DIR:-/etc/systemd/system}
    # §17.3160 — the guest has no console-managed list: no access.json at this path, so the gate reads .env's list
    sed "s#/home/youruser/.cache/scaffold-ops/lan#$REPO/.lan#g; s#/home/youruser/scaffold-engine#$REPO#g" \
        scripts/scaffold-lan-gate.service > "$UNIT_DIR/scaffold-lan-gate.service"
    systemctl daemon-reload
    systemctl enable scaffold-lan-gate >/dev/null 2>&1 || true
    bash scripts/scaffold_lan_gate.sh "$REPO/.env"
fi

echo "== 5. local models into Ollama"
OC=$(get OLLAMA_CONTAINER); OC=${OC:-ollama}
if docker inspect "$OC" >/dev/null 2>&1; then
    # §17.1618d — the ROLE values only: MODEL_*_PROVIDER / MODEL_ROLE_LEARNING_* are settings, not models (live: the
    # first deploy pulled "false" -- "pull model manifest: file does not exist")
    roles=$(grep -E '^MODEL_[A-Z_]+=' .env | grep -vE '^MODEL_[A-Z_]*(_PROVIDER|_ENABLED|_CANDIDATES|_URL|_TIMEOUT[A-Z_]*|ROLE_LEARNING[A-Z_]*)=' \
            | sed 's/^[^=]*=//' | sort -u)
    for m in $roles nomic-embed-text; do
        case "$m" in ''|cross-encoder/*|true|false) continue ;; esac
        if docker exec "$OC" ollama list | awk 'NR>1 {print $1}' | grep -qxF "$m"; then
            echo "present: $m"
        elif case "$m" in *-cloud|*:cloud) true ;; *) false ;; esac; then
            # §17.1623 — a cloud tag is a few-KB manifest and serves nothing until pulled (live: the fallback roles
            # named qwen3.5:397b-cloud on a daemon that never had it). The cloud is the FALLBACK, so a refusal (this
            # daemon's key not yet added at ollama.com) warns with the key instead of failing the deploy.
            echo "pulling cloud tag: $m"
            docker exec "$OC" ollama pull "$m" || {
                echo "deploy: WARNING cloud tag $m not registered -- add this daemon's key at https://ollama.com/settings/keys:" >&2
                docker exec "$OC" cat /root/.ollama/id_ed25519.pub >&2 || true; }
        else
            echo "pulling: $m"
            docker exec "$OC" ollama pull "$m" || { echo "deploy: could not pull $m" >&2; exit 1; }
        fi
    done
fi

echo "== 6. external volumes the configured stack declares"
# §17.1618e — bootstrap creates the volumes of the profiles it saw; a profile this guest turns on later (owui) needs its
# own (live: "external volume \"open-webui\" not found" on the third deploy)
for v in $(docker compose config --format json | python3 -c '
import json, sys
c = json.load(sys.stdin)
for k, v in (c.get("volumes") or {}).items():
    if isinstance(v, dict) and v.get("external"):
        print(v.get("name") or k)'); do
    docker volume inspect "$v" >/dev/null 2>&1 || { docker volume create "$v" >/dev/null && echo "created volume $v"; }
done

echo "== 6b. the pipelines container can write its valves"
# §17.1621 — the pipelines service runs as PIPELINES_UID:GID (default 1000) and writes valves.json into the
# bind-mounted ./pipelines. A guest checkout made by root leaves it root-owned, and the container restarts forever
# ("PermissionError: ... ./pipelines/dag_viewer/valves.json"). Live: VM 110, 2026-10-16, 25 restarts.
puid=$(sed -n 's/^PIPELINES_UID=//p' .env | tail -n 1); pgid=$(sed -n 's/^PIPELINES_GID=//p' .env | tail -n 1)
chown -R "${puid:-1000}:${pgid:-1000}" pipelines
echo "pipelines/ owned by ${puid:-1000}:${pgid:-1000}"

echo "== 7. a copy of the database, then build + start with this guest's settings"
# §17.2848 — migrations run in place when the new orchestrator starts; `make build` dumps Postgres first (§17.2198)
# and this path did not. Fails closed on a failed dump; a first install (no Postgres yet) has nothing to keep.
bash scripts/predeploy_dump.sh
docker compose up -d --build
for i in $(seq 1 60); do
    if curl -sf http://localhost:8000/health >/dev/null 2>&1; then echo "engine healthy"; break; fi
    sleep 5
done
curl -sf http://localhost:8000/health >/dev/null 2>&1 || { echo "deploy: /health did not answer" >&2; exit 1; }
docker compose ps --format '{{.Service}} {{.State}}'
