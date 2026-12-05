#!/usr/bin/env bash
# §17.1418 — only SCAFFOLD_LAN_ALLOW may reach the engine on SCAFFOLD_LAN_ADDRESS:8000.
#
# A DOCKER-USER rule, because ufw cannot filter a Docker-published port. It
# matches the ORIGINAL destination (before Docker's DNAT), so loopback use of
# 127.0.0.1:8000 is untouched. Idempotent: run it as often as you like.
# Run by scripts/scaffold-lan-gate.service before docker.service starts.
#
# §17.2180b — SCAFFOLD_LAN_ALLOW may name several clients (`a,b` or `a b`): one RETURN rule per client, above ONE
# DROP for everyone else. It used to be a single `! -s "$ALLOW"`, which iptables refuses for a list ("! not allowed
# with multiple source or destination IP addresses") -- the script failed at boot, and the unit (WantedBy=) let
# docker start anyway, with the port open to the whole LAN. Every value is checked before any rule is touched, and
# any failure exits non-zero; the unit is RequiredBy=docker.service, so a failed gate keeps Docker down (closed).
set -euo pipefail
ENV_FILE=${1:?usage: scaffold_lan_gate.sh /path/to/scaffold-engine/.env}
val() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1 | tr -d '"'"'"' '; }
ADDR=$(val SCAFFOLD_LAN_ADDRESS)
# the list may be comma- or space-separated: spaces become commas before val()'s space-strip could glue them
ALLOW_RAW=$(sed -n "s/^SCAFFOLD_LAN_ALLOW=//p" "$ENV_FILE" | tail -n 1 | tr -d '"'"'"'' | tr -s ' \t' ',' | sed 's/^,//; s/,$//')
PORTS=8000
# §17.1618 — with the chat UI published on the LAN too (docker-compose.lan-ui.yml), gate its port the same way
[ "$(val SCAFFOLD_LAN_UI)" = "1" ] && PORTS="8000 3000"
if [ -z "$ADDR" ] || [ -z "$ALLOW_RAW" ]; then
    echo "scaffold-lan-gate: SCAFFOLD_LAN_ADDRESS / SCAFFOLD_LAN_ALLOW not set in $ENV_FILE -- nothing to gate"
    exit 0
fi

ipv4_ok() {      # a dotted IPv4 address, optionally /prefix
    local a="${1%/*}" p="" o
    [[ "$1" == */* ]] && p="${1#*/}"
    [[ "$a" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 1
    IFS=. read -r -a o <<< "$a"
    for x in "${o[@]}"; do [ "$x" -le 255 ] || return 1; done
    [ -z "$p" ] || { [[ "$p" =~ ^[0-9]{1,2}$ ]] && [ "$p" -le 32 ]; }
}
ipv4_ok "$ADDR" || { echo "scaffold-lan-gate: SCAFFOLD_LAN_ADDRESS '$ADDR' is not an IPv4 address" >&2; exit 1; }
ALLOW=()
for a in ${ALLOW_RAW//,/ }; do
    ipv4_ok "$a" || { echo "scaffold-lan-gate: SCAFFOLD_LAN_ALLOW entry '$a' is not an IPv4 address" >&2; exit 1; }
    ALLOW+=("$a")
done
[ "${#ALLOW[@]}" -gt 0 ] || { echo "scaffold-lan-gate: SCAFFOLD_LAN_ALLOW names no address" >&2; exit 1; }

# Docker keeps an existing DOCKER-USER chain; creating it here, before docker.service,
# means the rule is in place before any container publishes the port.
iptables -N DOCKER-USER 2>/dev/null || true
for PORT in $PORTS; do
    # `--ctdir ORIGINAL`: judge only packets travelling TOWARD the engine. The conntrack ORIGINAL tuple
    # is the same for both directions of a connection, so without it the engine's REPLIES (source
    # 172.18.x, "not ALLOW") matched too and every connection died -- the allowed one included.
    # Measured 2026-10-07: CT 111 timed out, 30 packets on the DROP counter. (§17.1418b)
    TO=(-p tcp -m conntrack --ctdir ORIGINAL --ctorigdst "$ADDR" --ctorigdstport "$PORT")
    # the earlier single-client shapes: §17.1418 (also dropped the replies) and §17.1418b (`! -s ALLOW`)
    for a in "${ALLOW[@]}" "$ALLOW_RAW"; do
        for OLD in "-p tcp -m conntrack --ctorigdst $ADDR --ctorigdstport $PORT ! -s $a -j DROP" \
                   "-p tcp -m conntrack --ctdir ORIGINAL --ctorigdst $ADDR --ctorigdstport $PORT ! -s $a -j DROP"; do
            # shellcheck disable=SC2086
            if iptables -C DOCKER-USER $OLD 2>/dev/null; then
                iptables -D DOCKER-USER $OLD
                echo "scaffold-lan-gate: removed the earlier rule '$OLD'"
            fi
        done
    done
    # ONE drop for everyone, then each allowed client re-inserted ABOVE it (so the order is right however the
    # chain was left: a client added later, or the drop re-created)
    if iptables -C DOCKER-USER "${TO[@]}" -j DROP 2>/dev/null; then
        echo "scaffold-lan-gate: drop already in place ($ADDR:$PORT)"
    else
        iptables -I DOCKER-USER 1 "${TO[@]}" -j DROP
        echo "scaffold-lan-gate: drop installed ($ADDR:$PORT)"
    fi
    for a in "${ALLOW[@]}"; do
        for _ in 1 2 3 4 5 6 7 8; do
            iptables -C DOCKER-USER "${TO[@]}" -s "$a" -j RETURN 2>/dev/null || break
            iptables -D DOCKER-USER "${TO[@]}" -s "$a" -j RETURN
        done
        iptables -I DOCKER-USER 1 "${TO[@]}" -s "$a" -j RETURN
    done
    echo "scaffold-lan-gate: $ADDR:$PORT open to ${ALLOW[*]} only"
done
