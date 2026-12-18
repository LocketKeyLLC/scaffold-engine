#!/usr/bin/env bash
# §17.3163 — scaffold.local always points at this computer, whatever address the router gives it.
#
#   scaffold_lan_name.sh run         the service loop (systemd --user unit scaffold-lan-name runs this)
#   scaffold_lan_name.sh tick        one pass of the loop, then exit (tests; a manual refresh)
#   scaffold_lan_name.sh check       PASS/FAIL: the service is running, lan.json is fresh, the name resolves to this
#                                    computer's current address (make doctor and deploy_smoke.sh call this)
#   scaffold_lan_name.sh install     write + start the user unit (no password needed); keeps the service running after logout
#   scaffold_lan_name.sh uninstall   stop + remove it
#
# Why: the laptop's DHCP address moved .43 → .45 → .42 and every URL the engine handed out (the runner install line,
# the phone's ntfy subscription, alert links) carried the old one. A name does not move: every pass reads this host's
# LAN IPv4 -- the `src` of the default route (`ip -4 route get 1.1.1.1`; the machine hostname is no use, avahi
# advertises it on the Docker bridges too) -- and keeps `avahi-publish -a -R <name> <address>` running for exactly
# that address (restarted when it changes, or when the console asks: <state>/republish.request). Each pass writes
# <state>/lan.json atomically: {name, address, interface, prefix, network, changed_at, previous_address, updated_at,
# connected, publisher: {available, running, error}}. The engine reads it (mounted read-write at /var/lib/scaffold-lan)
# for Settings › Network, the URLs it hands out, and the one "the engine moved" notification.
#
# A pass happens every SCAFFOLD_LAN_NAME_INTERVAL seconds (15), and at once when `ip monitor` reports an address or
# route change. Settings, read as text from the checkout's .env (never sourced) or the environment:
#   SCAFFOLD_LAN_NAME (scaffold.local; must end in .local), SCAFFOLD_LAN_STATE_DIR (~/.cache/scaffold-ops/lan).
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${SCAFFOLD_ENV_FILE:-$REPO/.env}"
UNIT=scaffold-lan-name
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

env_value() {   # NAME — the environment first, else the last NAME= line of .env, quotes removed
    local n="$1" v=""
    if [[ -n "${!n:-}" ]]; then printf '%s' "${!n}"; return; fi
    [[ -r "$ENV_FILE" ]] && v="$(sed -n "s/^[[:space:]]*$n=//p" "$ENV_FILE" | tail -n 1 | tr -d '"'"'"'' | tr -d '[:space:]')"
    printf '%s' "$v"
}

STATE_DIR="$(env_value SCAFFOLD_LAN_STATE_DIR)"
STATE_DIR="${STATE_DIR:-$HOME/.cache/scaffold-ops/lan}"
NAME="$(env_value SCAFFOLD_LAN_NAME)"
NAME="${NAME:-scaffold.local}"
INTERVAL="${SCAFFOLD_LAN_NAME_INTERVAL:-15}"
PUBLISH="${SCAFFOLD_LAN_AVAHI_PUBLISH:-avahi-publish}"   # the publisher command (a test names a missing one)
LAN_JSON="$STATE_DIR/lan.json"
PIDFILE="$STATE_DIR/.publisher"
REQUEST="$STATE_DIR/republish.request"

name_ok() { [[ "$1" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.local$ ]]; }

# "ADDRESS INTERFACE PREFIX" of the default route's source, or nothing when there is no route (offline)
host_address() {
    local route addr dev prefix
    route="$(ip -4 route get 1.1.1.1 2>/dev/null | head -n 1)"
    addr="$(sed -n 's/.* src \([0-9.]*\).*/\1/p' <<< "$route")"
    dev="$(sed -n 's/.* dev \([^ ]*\).*/\1/p' <<< "$route")"
    [[ "$addr" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 0
    prefix="$(ip -4 -o addr show dev "$dev" 2>/dev/null | sed -n "s#.* inet $addr/\([0-9]*\) .*#\1#p" | head -n 1)"
    printf '%s %s %s\n' "$addr" "${dev:--}" "${prefix:-24}"
}

json_field() {  # FIELD < lan.json — one top-level value ('' when absent/null)
    python3 -I -c 'import json,sys
try:
    v = json.load(sys.stdin).get(sys.argv[1])
except Exception:
    v = None
print("" if v is None else v)' "$1" 2>/dev/null
}

publisher_alive() {   # prints the address the running publisher advertises; false when none runs
    local pid addr
    [[ -r "$PIDFILE" ]] || return 1
    read -r pid addr < "$PIDFILE" || return 1
    [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null || return 1
    tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q avahi-publish || return 1
    printf '%s' "$addr"
}

stop_publisher() {
    local pid _a
    if [[ -r "$PIDFILE" ]] && read -r pid _a < "$PIDFILE" && [[ "$pid" =~ ^[0-9]+$ ]]; then
        if tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q avahi-publish; then
            kill "$pid" 2>/dev/null
            for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
            kill -9 "$pid" 2>/dev/null
        fi
    fi
    rm -f "$PIDFILE"
}

PUB_ERROR=""
start_publisher() {   # ADDRESS
    stop_publisher
    : > "$STATE_DIR/avahi.log"
    if command -v setsid >/dev/null 2>&1; then
        setsid "$PUBLISH" -a -R "$NAME" "$1" >> "$STATE_DIR/avahi.log" 2>&1 < /dev/null &
    else
        "$PUBLISH" -a -R "$NAME" "$1" >> "$STATE_DIR/avahi.log" 2>&1 < /dev/null &
    fi
    local pid=$!
    printf '%s %s\n' "$pid" "$1" > "$PIDFILE"
    sleep "${SCAFFOLD_LAN_NAME_SETTLE:-1}"
    if ! kill -0 "$pid" 2>/dev/null; then
        # e.g. "Failed to add address: Local name collision" -- another machine already answers to this name
        PUB_ERROR="$(grep -v '^Established' "$STATE_DIR/avahi.log" | tail -n 1 | cut -c1-200)"
        PUB_ERROR="${PUB_ERROR:-avahi-publish exited at once}"
        rm -f "$PIDFILE"
    fi
}

write_lan_json() {  # ADDRESS DEV PREFIX CONNECTED CHANGED_AT PREVIOUS AVAILABLE RUNNING ERROR
    local tmp
    tmp="$(mktemp "$STATE_DIR/.lan.XXXXXX")" || return 1
    if python3 -I -c 'import ipaddress,json,sys,datetime
a = sys.argv[1:]
addr, dev, prefix = a[1] or None, a[2] if a[2] not in ("", "-") else None, int(a[3] or 24)
net = str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False)) if addr else None
print(json.dumps({"version": 1, "name": a[0], "address": addr, "interface": dev, "prefix": prefix if addr else None,
    "network": net, "connected": a[4] == "1", "changed_at": a[5] or None, "previous_address": a[6] or None,
    "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    "publisher": {"available": a[7] == "1", "running": a[8] == "1", "error": a[9] or None}}, indent=2))' \
        "$NAME" "$@" > "$tmp"; then
        chmod 0644 "$tmp"
        mv -f "$tmp" "$LAN_JSON"
    else
        rm -f "$tmp"
        return 1
    fi
}

tick() {
    mkdir -p "$STATE_DIR" 2>/dev/null
    local now addr dev prefix prev changed previous connected=1 available=0 running=0 current
    now="$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"
    read -r addr dev prefix <<< "$(host_address)"
    prev="$(json_field address < "$LAN_JSON" 2>/dev/null)"
    changed="$(json_field changed_at < "$LAN_JSON" 2>/dev/null)"
    previous="$(json_field previous_address < "$LAN_JSON" 2>/dev/null)"
    if [[ -z "$addr" ]]; then              # offline: keep the last address, say so
        connected=0
        addr="$prev"; dev="${dev:--}"; prefix="$(json_field prefix < "$LAN_JSON" 2>/dev/null)"
    elif [[ -n "$prev" && "$prev" != "$addr" ]]; then
        changed="$now"; previous="$prev"
        echo "scaffold-lan-name: this computer moved from $prev to $addr; $NAME follows it"
    elif [[ -z "$prev" ]]; then
        changed="${changed:-$now}"
    fi
    PUB_ERROR=""
    command -v "$PUBLISH" >/dev/null 2>&1 && available=1
    if [[ $available == 1 && $connected == 1 ]]; then
        current="$(publisher_alive)" || current=""
        if [[ "$current" != "$addr" || -e "$REQUEST" ]]; then
            [[ -e "$REQUEST" ]] && echo "scaffold-lan-name: re-publishing $NAME (asked from the console)"
            rm -f "$REQUEST"
            start_publisher "$addr"
        fi
        publisher_alive >/dev/null && running=1
    else
        rm -f "$REQUEST"
        [[ $available == 0 ]] && PUB_ERROR="avahi-publish is not installed (package avahi-utils)"
    fi
    write_lan_json "$addr" "${dev:--}" "${prefix:-24}" "$connected" "$changed" "$previous" "$available" "$running" "$PUB_ERROR"
}

run() {
    name_ok "$NAME" || { echo "scaffold-lan-name: SCAFFOLD_LAN_NAME '$NAME' must be one label followed by .local" >&2; exit 2; }
    trap 'stop_publisher; exit 0' TERM INT
    local mon_ok=0 _line
    if coproc MON { exec ip -4 monitor address route 2>/dev/null; }; then mon_ok=1; fi
    while :; do
        tick
        if [[ $mon_ok == 1 ]] && kill -0 "${MON_PID:-0}" 2>/dev/null; then
            # wake at the first address/route event, or after INTERVAL; then let a burst of events settle
            if read -r -t "$INTERVAL" -u "${MON[0]}" _line 2>/dev/null; then
                sleep 2
                while read -r -t 0.2 -u "${MON[0]}" _line 2>/dev/null; do :; done
            fi
        else
            sleep "$INTERVAL" & wait $!
        fi
    done
}

check() {
    local fails=0 addr _d _p resolved age state
    read -r addr _d _p <<< "$(host_address)"
    if command -v systemctl >/dev/null 2>&1; then
        state="$(systemctl --user is-active "$UNIT" 2>/dev/null)"
        if [[ "$state" == active ]]; then
            echo "PASS  name service $UNIT: running"
        else
            echo "FAIL  name service $UNIT: ${state:-not installed} — start it: make lan-name-install (no password needed)"
            fails=$((fails + 1))
        fi
    fi
    if [[ -r "$LAN_JSON" ]]; then
        age="$(python3 -I -c 'import json,sys,datetime
u = json.load(open(sys.argv[1])).get("updated_at")
print(int((datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(u)).total_seconds()))' "$LAN_JSON" 2>/dev/null)"
        if [[ -n "$age" && "$age" -le $(( INTERVAL * 4 + 30 )) ]]; then
            echo "PASS  $LAN_JSON: updated ${age}s ago"
        else
            echo "FAIL  $LAN_JSON: not updated for ${age:-?}s — the name service is not running"
            fails=$((fails + 1))
        fi
    else
        echo "FAIL  $LAN_JSON: missing — the name service has never run"
        fails=$((fails + 1))
    fi
    if [[ -z "$addr" ]]; then
        echo "FAIL  this computer has no default route (offline?) — nothing to point $NAME at"
        return 1
    fi
    if command -v avahi-resolve >/dev/null 2>&1; then
        resolved="$(timeout 5 avahi-resolve -4 -n "$NAME" 2>/dev/null | awk '{print $2}' | head -n 1)"
    else
        resolved="$(timeout 5 getent ahostsv4 "$NAME" 2>/dev/null | awk '{print $1}' | head -n 1)"
    fi
    if [[ "$resolved" == "$addr" ]]; then
        echo "PASS  $NAME resolves to $addr (this computer's current address)"
    else
        echo "FAIL  $NAME resolves to ${resolved:-nothing}, but this computer is at $addr — phones use http://$addr:8000 meanwhile"
        fails=$((fails + 1))
    fi
    [[ $fails -eq 0 ]]
}

unit_text() {
    cat <<UNIT
# §17.3163 — written by scripts/scaffold_lan_name.sh install; remove with: make lan-name-uninstall
[Unit]
Description=Scaffold Engine network name ($NAME follows this computer's address)
After=network-online.target

[Service]
Type=simple
ExecStart=/bin/bash $REPO/scripts/scaffold_lan_name.sh run
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
UNIT
}

install_unit() {
    name_ok "$NAME" || { echo "SCAFFOLD_LAN_NAME '$NAME' must be one label followed by .local" >&2; exit 2; }
    mkdir -p "$UNIT_DIR" "$STATE_DIR"
    unit_text > "$UNIT_DIR/$UNIT.service"
    systemctl --user daemon-reload
    systemctl --user enable --now "$UNIT.service" >/dev/null
    systemctl --user restart "$UNIT.service"
    # keep it running while nobody is logged in (allowed for your own account without a password on most desktops)
    if [[ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != yes ]]; then
        loginctl enable-linger "$(id -un)" 2>/dev/null \
            || echo "note: $NAME is published only while you are logged in (loginctl enable-linger was refused)"
    fi
    command -v avahi-publish >/dev/null 2>&1 \
        || echo "note: avahi-publish is not installed, so $NAME cannot be published; devices use this computer's address instead (shown in the console, Settings › Network)"
    echo "✓ $UNIT started: $NAME follows this computer's address"
}

uninstall_unit() {
    systemctl --user disable --now "$UNIT.service" 2>/dev/null || true
    rm -f "$UNIT_DIR/$UNIT.service"
    systemctl --user daemon-reload 2>/dev/null || true
    stop_publisher
    echo "✓ $UNIT removed"
}

case "${1:-}" in
    run) run ;;
    tick) name_ok "$NAME" || { echo "bad SCAFFOLD_LAN_NAME '$NAME'" >&2; exit 2; }; tick ;;
    check) check ;;
    install) install_unit ;;
    uninstall) uninstall_unit ;;
    print-unit) unit_text ;;
    *) echo "usage: $0 run|tick|check|install|uninstall|print-unit" >&2; exit 64 ;;
esac
