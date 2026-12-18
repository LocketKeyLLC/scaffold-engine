#!/usr/bin/env bash
# Scaffold Engine — host-level bootstrap (audit I1).
#
# Companion to scripts/bootstrap.sh (which is repo-aware: assumes Docker,
# the ai-network, and base volumes are already reachable). This script
# checks the host-level state the engine assumes:
#
#   1. the repo is a real directory at ~/scaffold-engine on the internal disk
#   2. Docker's data-root is the default /var/lib/docker
#   3. ai-network pinned to 172.18.0.0/16 / 172.18.0.1
#   4. Named-volume ownership (chown_named_volumes.sh, X.28)
#
# §17.2179c — steps 1–2 used to check the §17.63 layout (the repo and Docker's data-root on an external SSD mount,
# ~/scaffold-engine a symlink into it). §17.214 reversed that when the SSD enclosure failed: the repo is the real tree
# at ~/scaffold-engine on the NVMe and daemon.json is `{}`. Run on the live host, the old checks told the operator to
# re-create the symlink and move Docker back onto the failed disk.
#
# Idempotent steps auto-apply. Sudo / first-time steps (a data-root move, a
# dockerd restart) are detected and reported with the exact commands to run;
# the script exits non-zero so a CI guard (or an attentive operator) cannot
# miss an incomplete setup.
#
# Run without sudo for read-only checks. Sudo-required steps are
# explicitly named in their warning output — the script never elevates
# itself.
#
# Usage:
#   bash scripts/bootstrap-host.sh          # check + apply idempotent
#   bash scripts/bootstrap-host.sh check    # check only, no changes

set -euo pipefail

# ── ANSI helpers (same shape as bootstrap.sh) ─────────────────────────
if [[ -t 1 ]]; then
    C_OK=$'\033[1;32m'; C_WARN=$'\033[1;33m'; C_ERR=$'\033[1;31m'
    C_INFO=$'\033[1;36m'; C_DIM=$'\033[2m'; C_RST=$'\033[0m'
else
    C_OK=""; C_WARN=""; C_ERR=""; C_INFO=""; C_DIM=""; C_RST=""
fi
ok()   { printf '%s✓%s %s\n' "$C_OK" "$C_RST" "$*"; }
warn() { printf '%s!%s %s\n' "$C_WARN" "$C_RST" "$*"; }
err()  { printf '%sx%s %s\n' "$C_ERR" "$C_RST" "$*" >&2; }
info() { printf '%s>%s %s\n' "$C_INFO" "$C_RST" "$*"; }
hdr()  { printf '\n%s== %s ==%s\n' "$C_INFO" "$*" "$C_RST"; }
dim()  { printf '%s%s%s\n' "$C_DIM" "$*" "$C_RST"; }

# ── Mode parsing ──────────────────────────────────────────────────────
MODE="apply"
for arg in "$@"; do
    case "$arg" in
        check) MODE="check" ;;
        --help|-h)
            cat <<'USAGE'
Usage: bash scripts/bootstrap-host.sh [check]

  (no arg)   Check + apply idempotent steps. Manual steps print
             instructions and the script exits non-zero if any need
             operator action.
  check      Check only — no changes made; same exit-code contract.

What it covers (audit I1; layout per §17.214):
  1. the repo is a real directory at ~/scaffold-engine (not a symlink)
  2. Docker data-root is /var/lib/docker (daemon.json sets none)
  3. ai-network subnet pin 172.18.0.0/16 (auto when missing; manual when wrong)
  4. Named-volume ownership (auto via chown_named_volumes.sh)
  5. The OOM watcher units are active (manual: prints the install)
  6. Sharing on the home network: an older setup prints the one command that switches it

Run on a fresh host BEFORE scripts/bootstrap.sh.
USAGE
            exit 0 ;;
        *) err "Unknown argument: $arg"; exit 2 ;;
    esac
done

# The repo this script belongs to; the canonical place for it is ~/scaffold-engine (§17.214).
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CANONICAL="${SCAFFOLD_REPO_PATH:-$HOME/scaffold-engine}"
DATA_ROOT="/var/lib/docker"
DAEMON_JSON="${SCAFFOLD_DAEMON_JSON:-/etc/docker/daemon.json}"
NEEDS_MANUAL=()

need_manual() {
    NEEDS_MANUAL+=("$1")
}

# ── 1. The repo at ~/scaffold-engine ──────────────────────────────────
hdr "1. the repo at $CANONICAL"

if [[ -L "$CANONICAL" ]]; then
    target="$(readlink -f "$CANONICAL" 2>/dev/null || echo "")"
    warn "$CANONICAL is a symlink to ${target:-<broken>} — the pre-§17.214 layout (repo on an external mount)"
    need_manual "Make $CANONICAL the real tree on the internal disk: copy the repo there (rsync -aHAX <the target>/ <a new dir>/), check it, then replace the symlink with that directory."
elif [[ -d "$CANONICAL" ]]; then
    if [[ "$(cd "$CANONICAL" && pwd -P)" == "$(cd "$REPO_ROOT" && pwd -P)" ]]; then
        ok "$CANONICAL is the repo (a real directory)"
    elif [[ -f "$CANONICAL/docker-compose.yml" ]]; then
        warn "this script runs from $REPO_ROOT, but the canonical repo is $CANONICAL"
        dim "    (a worktree or a second checkout: run the canonical copy's script to check the host)"
    else
        warn "$CANONICAL exists but holds no docker-compose.yml"
        need_manual "Inspect $CANONICAL; the repo belongs there (git clone <url> $CANONICAL)"
    fi
else
    warn "$CANONICAL does not exist"
    need_manual "Place the repo at $CANONICAL (git clone <url> $CANONICAL, or rsync -aHAX from a prior host)"
fi

# ── 2. Docker data-root ───────────────────────────────────────────────
hdr "2. Docker data-root ($DATA_ROOT)"

configured=""
if [[ -f "$DAEMON_JSON" ]]; then
    configured="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("data-root", ""))' "$DAEMON_JSON" 2>/dev/null || echo "?")"
fi
if [[ -z "$configured" || "$configured" == "$DATA_ROOT" ]]; then
    ok "$DAEMON_JSON sets no other data-root"
elif [[ "$configured" == "?" ]]; then
    warn "$DAEMON_JSON could not be read as JSON"
    need_manual "Fix $DAEMON_JSON (sudo): it must parse as JSON; the canonical layout sets no data-root"
else
    warn "$DAEMON_JSON sets data-root=$configured — §17.214 moved Docker back to $DATA_ROOT"
    need_manual "Move Docker's data back to $DATA_ROOT (sudo, dockerd restart):
       sudo systemctl stop docker docker.socket
       sudo rsync -aHAX $configured/ $DATA_ROOT/   # -aHAX keeps hard links, ACLs, xattrs
       remove \"data-root\" from $DAEMON_JSON (keep a .bak), then: sudo systemctl start docker"
fi

# Verify the running daemon agrees with the on-disk config.
if command -v docker >/dev/null 2>&1; then
    actual_root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo "")"
    if [[ "$actual_root" == "$DATA_ROOT" ]]; then
        ok "running dockerd reports DockerRootDir=$DATA_ROOT"
    elif [[ -n "$actual_root" ]]; then
        warn "running dockerd reports DockerRootDir=$actual_root (expected $DATA_ROOT)"
        need_manual "Restart Docker after fixing $DAEMON_JSON: sudo systemctl restart docker"
    fi
fi

# ── 3. ai-network subnet pin ──────────────────────────────────────────
ENV_FILE="$REPO_ROOT/.env"
# §17.3063 — the ai-network pin is a documented variable (SCAFFOLD_NETWORK_SUBNET / _GATEWAY: the environment, else
# the .env line read as text, else the engine's 172.18.0.0/16 default); containers reach a host Ollama at the gateway.
net_var() { local v="${!1:-}"; [[ -n "$v" ]] || v="$(grep -E "^$1=" "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- || true)"; printf '%s' "${v:-$2}"; }
NET_SUBNET="$(net_var SCAFFOLD_NETWORK_SUBNET 172.18.0.0/16)"
NET_GATEWAY="$(net_var SCAFFOLD_NETWORK_GATEWAY 172.18.0.1)"
hdr "3. ai-network subnet pin ($NET_SUBNET, gateway $NET_GATEWAY)"

if ! command -v docker >/dev/null 2>&1; then
    warn "docker CLI not found — install Docker before this step"
elif docker network inspect ai-network >/dev/null 2>&1; then
    actual="$(docker network inspect ai-network --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}' 2>/dev/null)"
    if [[ "$actual" == "$NET_SUBNET" ]]; then
        ok "ai-network present (subnet $NET_SUBNET)"
    else
        warn "ai-network exists but subnet is '${actual:-<unset>}' (expected $NET_SUBNET)"
        dim "    Containers reach the host-installed Ollama at $NET_GATEWAY:11434 (OLLAMA_BASE_URL in .env)."
        need_manual "Stop the stack, recreate the network with the correct pin:
       cd $REPO_ROOT && docker compose down
       docker network rm ai-network
       docker network create --driver bridge --subnet $NET_SUBNET --gateway $NET_GATEWAY ai-network"
    fi
else
    if [[ "$MODE" == "apply" ]]; then
        info "creating ai-network with subnet pin"
        docker network create \
            --driver bridge \
            --subnet "$NET_SUBNET" \
            --gateway "$NET_GATEWAY" \
            ai-network >/dev/null
        ok "ai-network created (subnet $NET_SUBNET, gateway $NET_GATEWAY)"
    else
        warn "ai-network missing"
        need_manual "docker network create --driver bridge --subnet $NET_SUBNET --gateway $NET_GATEWAY ai-network"
    fi
fi

# ── 4. Named-volume ownership ─────────────────────────────────────────
hdr "4. Named-volume ownership (UID 10001 = scaffold user, X.28)"

CHOWN_SCRIPT="$REPO_ROOT/scripts/chown_named_volumes.sh"
if ! command -v docker >/dev/null 2>&1; then
    warn "docker CLI not found — skipping"
elif [[ ! -f "$CHOWN_SCRIPT" ]]; then
    warn "$CHOWN_SCRIPT not found (repo not at $REPO_ROOT?)"
else
    # Probe one of the chown-target volumes. If it doesn't exist yet,
    # the volume will be created at first compose-up — re-run this
    # script then to confirm ownership.
    v="scaffold-engine_scaffold-logs"
    if docker volume inspect "$v" >/dev/null 2>&1; then
        owner="$(docker run --rm -v "$v:/t" alpine stat -c '%u:%g' /t 2>/dev/null || echo "")"
        if [[ "$owner" == "10001:10001" ]]; then
            ok "$v owned by 10001:10001"
        elif [[ -z "$owner" ]]; then
            warn "could not probe $v ownership"
        else
            warn "$v owned by $owner (expected 10001:10001 — pre-X.28 ownership)"
            if [[ "$MODE" == "apply" ]]; then
                info "running chown_named_volumes.sh"
                bash "$CHOWN_SCRIPT"
                ok "volume ownership corrected"
            else
                need_manual "bash $CHOWN_SCRIPT  (run with the orchestrator stopped)"
            fi
        fi
    else
        dim "    $v does not exist yet — will be created on first \`docker compose up\`"
        dim "    re-run this script after \`make build\` to verify the post-creation ownership"
    fi
fi

# ── 5. OOM watchers (§17.2855) ────────────────────────────────────────
# Both units shipped in scripts/ and neither ran on this host (2026-12-12: inactive/inactive): an OOM kill was
# visible only to whoever happened to read the kernel log. This script never elevates, so it names the install.
hdr "5. OOM watchers (container + host kernel)"
if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl not found — skipping"
else
    for unit in scaffold-oom-watcher scaffold-host-oom-watcher; do
        if systemctl is-active --quiet "$unit" 2>/dev/null; then
            ok "$unit is active"
        else
            warn "$unit is not active"
            need_manual "Install the $unit unit (fills in your user and checkout):
    sed \"s#youruser#\$USER#g; s#/home/\$USER/scaffold-engine#$REPO_ROOT#g\" $REPO_ROOT/scripts/$unit.service | sudo tee /etc/systemd/system/$unit.service >/dev/null
    sudo systemctl daemon-reload && sudo systemctl enable --now $unit"
        fi
    done
fi

# ── 6. Home network (§17.3164) ────────────────────────────────────────
# Only when the engine is shared on the home network. An older setup (tied to one address: a DHCP move broke it) is
# switched by ONE command that asks for the password once; nothing else here needs it.
hdr "6. Home network (phones and other devices)"
if lan_msg="$(bash "$REPO_ROOT/scripts/lan_setup.sh" needs-switch 2>/dev/null)"; then
    warn "the engine is shared on your network the older way"
    need_manual "$lan_msg"
else
    bash "$REPO_ROOT/scripts/lan_setup.sh" status 2>/dev/null || true
fi

# ── Summary ───────────────────────────────────────────────────────────
hdr "Summary"

if (( ${#NEEDS_MANUAL[@]} == 0 )); then
    ok "host bootstrap is complete — nothing to do"
    exit 0
fi

err "${#NEEDS_MANUAL[@]} step(s) need manual action:"
for i in "${!NEEDS_MANUAL[@]}"; do
    printf '\n%s[%d]%s %s\n' "$C_WARN" "$((i+1))" "$C_RST" "${NEEDS_MANUAL[$i]}"
done
echo
exit 2
