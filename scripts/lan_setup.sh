#!/usr/bin/env bash
# §17.3164 — let your phone and other devices at home use the engine: the whole setup, in one command.
#
#   bash scripts/lan_setup.sh on [--yes] [--no-restart]   share the engine on your home network (asks for your password
#                                                       ONCE, after saying what it installs and why)
#   bash scripts/lan_setup.sh off [--no-restart]          stop sharing (no password): only this computer reaches it
#   bash scripts/lan_setup.sh uninstall [--yes]           off, and remove the firewall pieces (one password prompt)
#   bash scripts/lan_setup.sh status                      what is set up, in plain words
#   bash scripts/lan_setup.sh safe-bind                   print the address the LAN port must bind to until `on` has run
#   bash scripts/lan_setup.sh needs-switch                exit 0 and say so when an older setup should be switched
#                                                       (scripts/deploy.sh and bootstrap-host.sh print it)
# (install.sh asks "Let your phone and other devices at home use the engine?" and runs `on` for a yes.)
#
# What `on` does, and the only part that needs your password:
#   1. [password] installs the firewall protection: scaffold-lan-gate (rules applied before Docker starts, so only the
#      devices you allow get through), scaffold-lan-gate.path + -apply (re-apply those rules by themselves whenever
#      you change the allowed devices in the console), and the folder the engine and the firewall share
#      (~/.cache/scaffold-ops/lan). Also avahi (the piece that answers to scaffold.local) when it is missing and apt
#      is available. Nothing else on the system is changed.
#   2. starts the scaffold-lan-name user service: scaffold.local follows this computer's address (no password)
#   3. writes the first allowed-devices list: the devices an older setup allowed (SCAFFOLD_LAN_ALLOW), else "any
#      device on my home network" (the engine's key is still required); the console's Settings › Network changes it
#   4. adds docker-compose.lan.yml to COMPOSE_FILE in .env, and restarts the engine so it listens on your network
# Re-running is safe: each step is skipped when it is already done. Never sources .env.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${SCAFFOLD_ENV_FILE:-$REPO/.env}"
UNIT_DIR="${SCAFFOLD_SYSTEMD_DIR:-/etc/systemd/system}"
ENGINE_UID="${SCAFFOLD_ENGINE_UID:-10001}"
SUDO="${SCAFFOLD_SUDO-sudo}"
LAN_OVERLAY=docker-compose.lan.yml
UNITS=(scaffold-lan-gate.service scaffold-lan-gate-apply.service scaffold-lan-gate.path)
PH_REPO=/home/youruser/scaffold-engine
PH_STATE=/home/youruser/.cache/scaffold-ops/lan

say()  { printf '%s\n' "$*"; }
ok()   { printf '  ✓ %s\n' "$*"; }
note() { printf '  • %s\n' "$*"; }
die()  { printf '✗ %s\n' "$*" >&2; exit 1; }

env_value() {   # NAME — the last NAME= line of .env, one pair of quotes removed ('' when absent)
    local line value=""
    [[ -r "$ENV_FILE" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?$1=(.*)$ ]] || continue
        value="${BASH_REMATCH[2]}"
    done < "$ENV_FILE"
    if [[ ${#value} -ge 2 && ( "${value:0:1}${value: -1}" == '""' || "${value:0:1}${value: -1}" == "''" ) ]]; then
        value="${value:1:${#value}-2}"
    fi
    printf '%s' "$value"
}

set_env() {     # NAME VALUE — replace (or append) one line of .env atomically, keeping its mode
    local tmp
    [[ -e "$ENV_FILE" ]] || die "$ENV_FILE does not exist — install the engine first"
    tmp="$(mktemp "$ENV_FILE.XXXXXX")" || die "cannot write next to $ENV_FILE"
    if grep -qE "^[[:space:]]*(export[[:space:]]+)?$1=" "$ENV_FILE"; then
        awk -v k="$1" -v v="$2" 'BEGIN{re="^[[:space:]]*(export[[:space:]]+)?" k "="} $0 ~ re {print k "=" v; next} {print}' \
            "$ENV_FILE" > "$tmp"
    else
        { cat "$ENV_FILE"; [[ -s "$ENV_FILE" && "$(tail -c1 "$ENV_FILE")" != "" ]] && echo; printf '%s=%s\n' "$1" "$2"; } > "$tmp"
    fi
    chmod --reference="$ENV_FILE" "$tmp" 2>/dev/null || chmod 600 "$tmp"
    mv -f "$tmp" "$ENV_FILE"
}

STATE_DIR="$(env_value SCAFFOLD_LAN_STATE_DIR)"
STATE_DIR="${STATE_DIR:-$HOME/.cache/scaffold-ops/lan}"
NAME="$(env_value SCAFFOLD_LAN_NAME)"
NAME="${NAME:-scaffold.local}"

overlay_on() { [[ ":$(env_value COMPOSE_FILE):" == *":$LAN_OVERLAY:"* ]]; }

# the protection is installed the current way: the .path unit exists and the boot unit passes the access file
protection_installed() {
    [[ -f "$UNIT_DIR/scaffold-lan-gate.path" && -f "$UNIT_DIR/scaffold-lan-gate-apply.service" ]] || return 1
    grep -q "scaffold_lan_gate.sh $REPO/.env $STATE_DIR/access.json" "$UNIT_DIR/scaffold-lan-gate.service" 2>/dev/null
}
old_gate_installed() { [[ -f "$UNIT_DIR/scaffold-lan-gate.service" ]] && ! protection_installed; }

compose_files_with() {   # +|- — COMPOSE_FILE with the LAN overlays added or removed
    local cur out=() f
    cur="$(env_value COMPOSE_FILE)"
    cur="${cur:-docker-compose.yml}"
    IFS=: read -r -a parts <<< "$cur"
    for f in "${parts[@]}"; do
        [[ -z "$f" || "$f" == "$LAN_OVERLAY" || ( "$1" == - && "$f" == docker-compose.lan-ui.yml ) ]] && continue
        out+=("$f")
    done
    if [[ "$1" == + ]]; then
        local i=0 placed=()
        for f in "${out[@]}"; do placed+=("$f"); i=$((i + 1)); [[ $i == 1 ]] && placed+=("$LAN_OVERLAY"); done
        out=("${placed[@]}")
    fi
    (IFS=:; printf '%s' "${out[*]}")
}

restart_engine() {
    [[ "${NO_RESTART:-0}" == 1 ]] && { note "not restarting the engine (--no-restart): it listens on your network from its next start"; return 0; }
    command -v docker >/dev/null 2>&1 || { note "docker not found: start the engine to apply"; return 0; }
    say "Restarting the engine so the change applies…"
    (cd "$REPO" && env -u SCAFFOLD_API_KEY docker compose up -d scaffold-orchestrator >/dev/null 2>&1) \
        && ok "engine restarted" || note "the engine did not restart cleanly — run: make deploy"
}

explain_password() {
    cat <<EOF

To keep the engine safe on your network, this computer's firewall needs a few
rules that let ONLY the devices you allow reach it. Installing them needs your
password once (it is the password you use to log in to this computer). It installs:

  • scaffold-lan-gate   — the firewall rules, applied before Docker starts
  • a watcher           — re-applies those rules by itself whenever you change the
                          allowed devices in the console (Settings › Network), so you
                          never need your password for that again
  • a shared folder     — $STATE_DIR (the engine and the firewall both read it)
EOF
    if ! command -v avahi-publish >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then
        echo "  • avahi             — lets devices find this computer by the name $NAME"
    fi
    echo
    echo "Nothing else on your system is changed. You can undo it all with: bash scripts/lan_setup.sh uninstall"
    echo
}

# §17.3164c — `-r /dev/tty` is true even with no controlling terminal (Claude Code's `!` prompt, cron, a desktop
# launcher): opening it is the real test. Without one, neither our question nor sudo's password prompt can be asked.
has_tty() { { : < /dev/tty; } 2>/dev/null; }

need_terminal_for_password() {   # say it plainly and stop, before anything is changed
    [[ $(id -u) -eq 0 || -z "$SUDO" ]] && return 0
    has_tty && return 0
    $SUDO -n true 2>/dev/null && return 0           # sudo will not need to ask (already authorised)
    say ""
    say "This step needs your password, and there is no terminal here to ask for it."
    say "Open a Terminal window and run:"
    say ""
    say "    cd $REPO && bash scripts/lan_setup.sh $*"
    say ""
    say "Nothing changed."
    exit 1
}

root_step() {   # root-install|root-uninstall — the ONE privileged command
    local cmd=(bash "$REPO/scripts/lan_setup.sh" "$1" "$(id -un)" "$REPO" "$STATE_DIR")
    if [[ $(id -u) -eq 0 ]]; then "${cmd[@]}"; return; fi
    [[ -n "$SUDO" ]] || die "this step needs administrator rights: run  sudo ${cmd[*]}"
    $SUDO "${cmd[@]}"
}

# §17.3164 — an older setup handed out URLs with this computer's address in them (ALERT_CLICK_BASE_URL for alert
# links, NTFY_BASE_URL for the phone's subscription, SCAFFOLD_LAN_URL): an explicit setting wins over the name, so a
# stale address would keep winning after every DHCP move. One that names a NUMBER address is commented out (kept,
# readable, with why); a name or any other host is left alone.
retire_address_urls() {
    local key v host tmp
    for key in SCAFFOLD_LAN_URL ALERT_CLICK_BASE_URL NTFY_BASE_URL; do
        v="$(env_value "$key")"
        host="$(sed -n 's#^[a-z]*://\([0-9.]*\)\(:[0-9]*\)\{0,1\}\(/.*\)\{0,1\}$#\1#p' <<< "$v")"
        [[ "$host" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || continue
        tmp="$(mktemp "$ENV_FILE.XXXXXX")" || return 0
        awk -v k="$key" 'BEGIN{re="^[[:space:]]*(export[[:space:]]+)?" k "="}
            $0 ~ re {print "# §17.3164 replaced by the name (follows this computer'"'"'s address): " $0; next} {print}' \
            "$ENV_FILE" > "$tmp"
        chmod --reference="$ENV_FILE" "$tmp" 2>/dev/null || chmod 600 "$tmp"
        mv -f "$tmp" "$ENV_FILE"
        ok "$key named an address ($host) that changes with the router — it follows the name now"
    done
}

cmd_on() {
    [[ -e "$ENV_FILE" ]] || die "$ENV_FILE does not exist — install the engine first (scripts/install.sh)"
    command -v python3 >/dev/null 2>&1 || die "python3 is needed (it checks the allowed-devices list)"
    say "Sharing the engine with your devices at home"
    # the privileged step also runs when avahi is missing and apt can add it (Settings › Network sends people here)
    if protection_installed && { command -v avahi-publish >/dev/null 2>&1 || ! command -v apt-get >/dev/null 2>&1; }; then
        ok "firewall protection already installed"
    else
        explain_password
        need_terminal_for_password "${ORIG_ARGS[@]}"
        if [[ "${YES:-0}" != 1 ]] && has_tty; then
            printf 'Continue? [Y/n] ' > /dev/tty
            local reply=""
            read -r reply < /dev/tty || reply=n
            [[ -z "$reply" || "$reply" == y || "$reply" == Y ]] || { say "Nothing changed."; return 1; }
        fi
        root_step root-install || die "the protection was not installed (nothing else was changed). Re-run: bash scripts/lan_setup.sh on"
        ok "firewall protection installed"
    fi
    mkdir -p "$STATE_DIR" 2>/dev/null
    bash "$REPO/scripts/scaffold_lan_name.sh" install | sed 's/^/  /'
    bash "$REPO/scripts/scaffold_lan_name.sh" tick >/dev/null 2>&1
    local net="" addr=""
    if [[ -r "$STATE_DIR/lan.json" ]]; then
        net="$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1])).get("network") or "")' "$STATE_DIR/lan.json" 2>/dev/null)"
        addr="$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1])).get("address") or "")' "$STATE_DIR/lan.json" 2>/dev/null)"
    fi
    local legacy
    legacy="$(env_value SCAFFOLD_LAN_ALLOW | tr -s ' \t' ',')"
    python3 -I "$REPO/app/modules/lan_access.py" init "$STATE_DIR/access.json" "$net" "$legacy" "lan_setup.sh ($(id -un))" \
        | sed 's/^/  ✓ allowed devices /'
    retire_address_urls
    if ! overlay_on; then
        set_env COMPOSE_FILE "$(compose_files_with +)"
        ok "the engine will listen on your network ($LAN_OVERLAY added to COMPOSE_FILE in .env)"
    fi
    restart_engine
    echo
    say "Done. On your phone or another computer at home, open:"
    say "    http://$NAME:8000"
    [[ -n "$addr" ]] && say "    (or http://$addr:8000 — this computer's address today; the name keeps working when it changes)"
    say "In the console, Settings › Network shows who may connect, lets you add a device, and has QR codes for your phone."
}

cmd_off() {
    say "Stopping sharing on your network"
    if overlay_on; then
        set_env COMPOSE_FILE "$(compose_files_with -)"
        ok "the engine will listen on this computer only"
    fi
    if [[ -w "$STATE_DIR/access.json" ]]; then
        python3 -I -c 'import json,sys
sys.path.insert(0, sys.argv[2])
import lan_access as la
d = la.load(sys.argv[1]); d["enabled"] = False; la.write(sys.argv[1], d)' "$STATE_DIR/access.json" "$REPO/app/modules" \
            && ok "no device on the network is allowed now"
    fi
    bash "$REPO/scripts/scaffold_lan_name.sh" uninstall | sed 's/^/  /'
    restart_engine
}

cmd_uninstall() {
    if [[ -f "$UNIT_DIR/scaffold-lan-gate.service" || -f "$UNIT_DIR/scaffold-lan-gate.path" ]]; then
        need_terminal_for_password "${ORIG_ARGS[@]}"
    fi
    cmd_off
    if [[ -f "$UNIT_DIR/scaffold-lan-gate.service" || -f "$UNIT_DIR/scaffold-lan-gate.path" ]]; then
        say "Removing the firewall protection (needs your password once)…"
        root_step root-uninstall && ok "protection removed"
    fi
}

cmd_status() {
    if overlay_on; then ok "sharing on your network: on"; else note "sharing on your network: off"; fi
    if protection_installed; then ok "firewall protection: installed (changes apply by themselves)"
    elif old_gate_installed; then note "firewall protection: an older version — switch with: bash scripts/lan_setup.sh on"
    else note "firewall protection: not installed"; fi
    if [[ -r "$STATE_DIR/lan.json" ]]; then
        python3 -I -c 'import json,sys
d = json.load(open(sys.argv[1]))
p = d.get("publisher") or {}
print(f"  • reachable at http://{d.get(\"name\")}:8000 (address today: {d.get(\"address\") or \"unknown\"})")
print("  • name service: " + ("publishing" if p.get("running") else "NOT publishing: " + str(p.get("error") or "stopped")))' \
            "$STATE_DIR/lan.json"
    else
        note "name service: has not run yet"
    fi
}

cmd_safe_bind() {   # until the address-free protection is installed, publish only where the older gate guards
    # §17.3164b — the overlay publishes on 0.0.0.0 (any address); the older gate matched ONE destination address, so a
    # `git pull && make deploy` before `on` would have opened the port to every device on the network. Until `on` has
    # run, the port stays on the older setup's address (when this computer still has it), else on this computer only.
    # Prints nothing when no override is needed (protection installed, overlay off, or SCAFFOLD_LAN_BIND chosen).
    overlay_on || return 0
    [[ -n "$(env_value SCAFFOLD_LAN_BIND)" ]] && return 0
    protection_installed && return 0
    local addr
    addr="$(env_value SCAFFOLD_LAN_ADDRESS)"
    if [[ -n "$addr" ]] && ip -4 -o addr show 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | grep -qxF "$addr"; then
        echo "$addr"
    else
        echo 127.0.0.1
    fi
}

cmd_needs_switch() {   # exit 0 (and say why) when an older setup is in use
    overlay_on || [[ -n "$(env_value SCAFFOLD_LAN_ADDRESS)" ]] || return 1
    protection_installed && return 1
    local addr
    addr="$(env_value SCAFFOLD_LAN_ADDRESS)"
    cat <<EOF
Your engine is shared on your network the older way${addr:+ (tied to one address, $addr)}: when the router gives this
computer a new address, devices lose it, and changing who is allowed needs a terminal. Switch once to the new
way — devices then use http://$NAME:8000, which follows the address, and you manage them in the console
(Settings › Network). Your allowed devices carry over. Run (it asks for your password once):

    bash $REPO/scripts/lan_setup.sh on
EOF
    return 0
}

# ── the privileged half (run by `on`/`uninstall` through sudo; validates everything it is handed) ─────────────────
root_install() {   # USER REPO STATE_DIR
    local user="$1" repo="$2" state="$3" home gid
    [[ $(id -u) -eq 0 || -n "${SCAFFOLD_LAN_SETUP_TEST:-}" ]] || die "root-install must run as root"
    home="$(getent passwd "$user" | cut -d: -f6)"
    # tests run unprivileged with a scratch HOME (SCAFFOLD_LAN_SETUP_TEST is never set by the real path)
    [[ -n "${SCAFFOLD_LAN_SETUP_TEST:-}" && -n "${SCAFFOLD_TEST_HOME:-}" ]] && home="$SCAFFOLD_TEST_HOME"
    gid="$(id -g "$user" 2>/dev/null)"
    [[ -n "$home" && -n "$gid" ]] || die "no such user: $user"
    [[ "$repo" == /* && -f "$repo/scripts/scaffold_lan_gate.sh" && -f "$repo/app/modules/lan_access.py" ]] \
        || die "$repo is not a scaffold-engine checkout"
    [[ "$state" == "$home"/* && "$state" != *..* ]] || die "the state folder must be inside $home"
    for u in "${UNITS[@]}"; do [[ -f "$repo/scripts/$u" ]] || die "missing $repo/scripts/$u"; done
    if ! command -v avahi-publish >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then
        echo "  installing avahi (answers to the engine's name on your network)…"
        DEBIAN_FRONTEND=noninteractive apt-get install -y -q avahi-daemon avahi-utils >/dev/null \
            || echo "  avahi could not be installed: devices use this computer's address instead"
    fi
    # the shared folder: the engine (uid $ENGINE_UID in its container) owns it, your group may write (setgid keeps it)
    install -d -m 0755 -o "$user" -g "$gid" "$(dirname "$state")"
    mkdir -p "$state"
    chown "$ENGINE_UID:$gid" "$state"
    chmod 2770 "$state"
    for u in "${UNITS[@]}"; do
        sed "s#$PH_STATE#$state#g; s#$PH_REPO#$repo#g" "$repo/scripts/$u" > "$UNIT_DIR/$u.tmp"
        chmod 0644 "$UNIT_DIR/$u.tmp"
        mv -f "$UNIT_DIR/$u.tmp" "$UNIT_DIR/$u"
    done
    systemctl daemon-reload
    systemctl disable scaffold-lan-gate.service >/dev/null 2>&1 || true   # §17.2180b — moves WantedBy= → RequiredBy=
    systemctl enable scaffold-lan-gate.service >/dev/null
    systemctl enable --now scaffold-lan-gate.path >/dev/null
    systemctl restart scaffold-lan-gate.service
}

root_uninstall() {   # USER REPO STATE_DIR
    [[ $(id -u) -eq 0 || -n "${SCAFFOLD_LAN_SETUP_TEST:-}" ]] || die "root-uninstall must run as root"
    systemctl disable --now scaffold-lan-gate.path scaffold-lan-gate.service >/dev/null 2>&1 || true
    for u in "${UNITS[@]}"; do rm -f "$UNIT_DIR/$u"; done
    systemctl daemon-reload
    while iptables -C DOCKER-USER -j SCAFFOLD-LAN 2>/dev/null; do iptables -D DOCKER-USER -j SCAFFOLD-LAN; done
    iptables -F SCAFFOLD-LAN 2>/dev/null && iptables -X SCAFFOLD-LAN 2>/dev/null
    return 0
}

YES=0 NO_RESTART=0
sub="${1:-}"; shift || true
case "$sub" in
    root-install|root-uninstall)
        [[ $# -eq 3 ]] || die "usage: $0 $sub USER REPO STATE_DIR"
        if [[ "$sub" == root-install ]]; then root_install "$@"; else root_uninstall "$@"; fi
        exit $? ;;
esac
for a in "$@"; do
    case "$a" in
        --yes|-y) YES=1 ;;
        --no-restart) NO_RESTART=1 ;;
        *) die "unknown option: $a" ;;
    esac
done
ORIG_ARGS=("$sub" "$@")   # for the "open a Terminal and run" line (§17.3164c)
case "$sub" in
    on) cmd_on ;;
    off) cmd_off ;;
    uninstall) cmd_uninstall ;;
    status) cmd_status ;;
    needs-switch) cmd_needs_switch ;;
    safe-bind) cmd_safe_bind ;;
    *) sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 64 ;;
esac
