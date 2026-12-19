#!/usr/bin/env bash
# §17.1418 / §17.3160 — only the devices you allow may reach the engine's LAN port; everyone else is dropped.
#
#   scaffold_lan_gate.sh /path/to/scaffold-engine/.env [/path/to/lan/access.json]
#
# A DOCKER-USER rule, because ufw cannot filter a Docker-published port (Docker's DNAT bypasses it). Run as root by
# scaffold-lan-gate.service before docker.service, and again by scaffold-lan-gate-apply.service whenever the access
# file changes (scaffold-lan-gate.path watches it), so a change made in the console applies within seconds, with no
# sudo. Idempotent: run it as often as you like.
#
# §17.3160 — ADDRESS-FREE. The engine is published on 0.0.0.0 (docker-compose.lan.yml), and these rules name no host
# address: they match a connection Docker DNATed (`--ctstate DNAT`) to one of the gated ORIGINAL destination PORTS
# (8000; 3000 too with the LAN chat UI), whatever host address it was sent to. The laptop's DHCP address moved
# .43 → .45 → .42 and each move left `--ctorigdst <old address>` guarding nothing, so the gate had to be re-run with
# sudo; nothing here changes when the address does. Loopback never traverses DOCKER-USER; a container reaching the
# engine through the host's own address (hairpin) comes from a Docker bridge and RETURNs.
#
# Who is allowed, in order:
#   1. the access file (written by Settings › Network; validated by app/modules/lan_access.py, the SAME file the
#      engine validates with -- nothing in it is executed). Invalid: the rules already in place stay, and the run
#      fails visibly; with no rules yet (boot), the gate closes (no device allowed) and Docker still starts.
#   2. no access file: SCAFFOLD_LAN_ALLOW in .env (the pre-§17.3160 setting; Settings › Network moves it into the
#      access file the first time it is opened).
#   3. neither, but COMPOSE_FILE names docker-compose.lan.yml: closed (no device allowed).
#   4. otherwise the LAN overlay is off: nothing to gate.
#
# §17.2180b — each allowed source is its own RETURN, above ONE DROP; §17.2847 — the rules live in a chain of their
# own, rebuilt whole and swapped in (never an empty gate), and DOCKER-USER holds exactly one jump to it.
# The result is recorded in <state dir>/gate.json for the console (Settings › Network: "Protection").
set -euo pipefail
ENV_FILE=${1:?usage: scaffold_lan_gate.sh /path/to/scaffold-engine/.env [/path/to/access.json]}
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VALIDATOR="$REPO/app/modules/lan_access.py"
GATE_VERSION=2

val() { [ -r "$ENV_FILE" ] || return 0; sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1 | tr -d '"'"'"' '; }
# the state directory: the second argument's directory, else SCAFFOLD_LAN_STATE_DIR in .env, else the .env owner's
# ~/.cache/scaffold-ops/lan (the unit runs as root, so $HOME is /root -- the owner's home is the one that matters)
if [ -n "${2:-}" ]; then
    ACCESS="$2"
    STATE_DIR="$(dirname "$ACCESS")"
else
    STATE_DIR="$(val SCAFFOLD_LAN_STATE_DIR)"
    if [ -z "$STATE_DIR" ]; then
        owner_home="$(getent passwd "$(stat -c %U "$ENV_FILE" 2>/dev/null || echo root)" 2>/dev/null | cut -d: -f6)"
        STATE_DIR="${owner_home:-$HOME}/.cache/scaffold-ops/lan"
    fi
    ACCESS="$STATE_DIR/access.json"
fi

record() {   # record OK ERROR SOURCE ENABLED — gate.json, atomically; only into a directory that already exists
    [ -d "$STATE_DIR" ] || return 0
    local tmp
    tmp="$(mktemp "$STATE_DIR/.gate.XXXXXX" 2>/dev/null)" || return 0
    python3 -I -c 'import json,sys,datetime
a=sys.argv
print(json.dumps({"version":int(a[1]),"applied_at":datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
"ok":a[2]=="1","error":a[3] or None,"source":a[4],"enabled":a[5]=="1","allowed":[s for s in a[6].split(",") if s],
"ports":[int(p) for p in a[7].split()],"bridges":[s for s in a[8].split(",") if s]}))' \
        "$GATE_VERSION" "$1" "$2" "$3" "$4" "$(IFS=,; echo "${ALLOW[*]:-}")" "${PORTS:-}" "$(IFS=,; echo "${BRIDGES[*]:-}")" \
        > "$tmp" 2>/dev/null && chmod 0644 "$tmp" && mv -f "$tmp" "$STATE_DIR/gate.json" || rm -f "$tmp"
}

ipv4_ok() {      # a dotted IPv4 address, optionally /prefix
    local a="${1%/*}" p="" o
    [[ "$1" == */* ]] && p="${1#*/}"
    [[ "$a" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 1
    IFS=. read -r -a o <<< "$a"
    for x in "${o[@]}"; do [ "$x" -le 255 ] || return 1; done
    [ -z "$p" ] || { [[ "$p" =~ ^[0-9]{1,2}$ ]] && [ "$p" -le 32 ]; }
}

COMPOSE_FILE_V="$(val COMPOSE_FILE)"
PORTS=8000
# §17.1618 — with the chat UI published on the LAN too (docker-compose.lan-ui.yml), gate its port the same way
if [ "$(val SCAFFOLD_LAN_UI)" = "1" ] || [[ "$COMPOSE_FILE_V" == *docker-compose.lan-ui.yml* ]]; then PORTS="8000 3000"; fi

# ── who is allowed (every value checked before any rule is touched) ───────────────────────────────────────────────
ALLOW=()
ENABLED=1
SOURCE=""
CLOSE_REASON=""
if [ -e "$ACCESS" ] || [ -L "$ACCESS" ]; then   # a dangling link is an invalid list, not "no list"
    SOURCE="access.json"
    if ! out="$(python3 -I "$VALIDATOR" rules "$ACCESS" 2>&1)"; then
        reason="${out##*invalid access file: }"
        echo "scaffold-lan-gate: $ACCESS is not a valid access list: $reason" >&2
        if iptables -S SCAFFOLD-LAN >/dev/null 2>&1; then
            record 0 "$reason (the previous rules stay in place)" "$SOURCE" 0
            echo "scaffold-lan-gate: the previous rules stay in place" >&2
            exit 1
        fi
        CLOSE_REASON="$reason (no device is allowed until it is fixed)"
        ENABLED=0
    else
        ENABLED="$(sed -n 's/^enabled=//p' <<< "$out")"
        while IFS= read -r a; do
            [ -n "$a" ] || continue
            ipv4_ok "$a" || { echo "scaffold-lan-gate: '$a' from the validator is not an IPv4 source" >&2; exit 1; }
            ALLOW+=("$a")
        done < <(sed '1d' <<< "$out")
    fi
else
    # the list may be comma- or space-separated: spaces become commas before val()'s space-strip could glue them
    ALLOW_RAW=$( { [ -r "$ENV_FILE" ] && sed -n "s/^SCAFFOLD_LAN_ALLOW=//p" "$ENV_FILE"; } | tail -n 1 | tr -d '"'"'"'' \
                 | tr -s ' \t' ',' | sed 's/^,//; s/,$//')
    if [ -n "$ALLOW_RAW" ]; then
        SOURCE=".env"
        for a in ${ALLOW_RAW//,/ }; do
            ipv4_ok "$a" || { echo "scaffold-lan-gate: SCAFFOLD_LAN_ALLOW entry '$a' is not an IPv4 address" >&2; exit 1; }
            ALLOW+=("$a")
        done
    elif [[ "$COMPOSE_FILE_V" == *docker-compose.lan.yml* ]]; then
        SOURCE="none"
        ENABLED=0
    else
        echo "scaffold-lan-gate: the LAN overlay is off and no access list exists in $ENV_FILE or $ACCESS -- nothing to gate"
        exit 0
    fi
fi
[ "$ENABLED" = 1 ] || ALLOW=()

# Docker's own bridges RETURN (a container reaching the engine through the host's address): the configured
# ai-network subnet always (Docker is not running yet at boot), plus every bridge network Docker reports when it
# answers. Bridge driver only: a macvlan/ipvlan network sits ON the LAN and must never be waved through.
BRIDGES=()
add_bridge() { ipv4_ok "$1" && [[ "$1" == */* ]] && [[ " ${BRIDGES[*]:-} " != *" $1 "* ]] && BRIDGES+=("$1"); return 0; }
add_bridge "$(val SCAFFOLD_NETWORK_SUBNET | grep . || echo 172.18.0.0/16)"
if command -v docker >/dev/null 2>&1; then
    for n in $(timeout 10 docker network ls -q --filter driver=bridge 2>/dev/null); do
        for s in $(timeout 10 docker network inspect --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' "$n" 2>/dev/null); do
            add_bridge "$s"
        done
    done
fi

# ── the chain ─────────────────────────────────────────────────────────────────────────────────────────────────────
CHAIN=SCAFFOLD-LAN
NEXT=SCAFFOLD-LAN-NEXT
# Docker keeps an existing DOCKER-USER chain; creating it here, before docker.service,
# means the rule is in place before any container publishes the port.
iptables -N DOCKER-USER 2>/dev/null || true
iptables -N "$NEXT" 2>/dev/null || iptables -F "$NEXT"
for PORT in $PORTS; do
    # `--ctstate DNAT`: only a connection Docker forwarded to a PUBLISHED port -- traffic between containers on a
    # bridge (also seen here) and a container's own outbound connection to some other host's port 8000 are not.
    # `--ctdir ORIGINAL`: judge only packets travelling TOWARD the engine; the replies share the original tuple
    # (§17.1418b, measured 2026-10-07: without it every connection died, the allowed one included).
    TO=(-p tcp -m conntrack --ctstate DNAT --ctdir ORIGINAL --ctorigdstport "$PORT")
    for b in "${BRIDGES[@]}"; do
        iptables -A "$NEXT" "${TO[@]}" -s "$b" -j RETURN
    done
    for a in "${ALLOW[@]}"; do
        iptables -A "$NEXT" "${TO[@]}" -s "$a" -j RETURN
    done
    iptables -A "$NEXT" "${TO[@]}" -j DROP
    if [ "${#ALLOW[@]}" -gt 0 ]; then
        echo "scaffold-lan-gate: port $PORT open to ${ALLOW[*]} only (any host address)"
    else
        echo "scaffold-lan-gate: port $PORT closed to every device on the network"
    fi
done
iptables -I DOCKER-USER 1 -j "$NEXT"

# the previous chain's jump(s), and the rules earlier versions put straight into DOCKER-USER: every DROP/RETURN on a
# gated port, whatever address it named (§17.1418 reply-dropping, §17.1418b `! -s`, §17.2180b per-client RETURN + DROP)
while iptables -C DOCKER-USER -j "$CHAIN" 2>/dev/null; do
    iptables -D DOCKER-USER -j "$CHAIN"
done
iptables -S DOCKER-USER | while read -r -a RULE; do
    [ "${RULE[0]:-}" = "-A" ] || continue
    spec=("${RULE[@]:2}")
    line=" ${spec[*]} "
    [[ "$line" == *" --ctorigdst "* ]] || continue
    [[ "$line" == *" --ctorigdstport 8000 "* || "$line" == *" --ctorigdstport 3000 "* ]] || continue
    [[ "$line" == *" -j DROP "* || "$line" == *" -j RETURN "* ]] || continue
    iptables -D DOCKER-USER "${spec[@]}"
    echo "scaffold-lan-gate: removed the earlier rule '${spec[*]}'"
done
if iptables -N "$CHAIN" 2>/dev/null; then iptables -X "$CHAIN"; else iptables -F "$CHAIN"; iptables -X "$CHAIN"; fi
iptables -E "$NEXT" "$CHAIN"

if [ -n "$CLOSE_REASON" ]; then
    record 0 "$CLOSE_REASON" "$SOURCE" 0
    echo "scaffold-lan-gate: closed: $CLOSE_REASON" >&2
else
    record 1 "" "$SOURCE" "$ENABLED"
fi
