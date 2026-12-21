"""§17.3160 / §17.3162 — the LAN gate names no host address, and reads who is allowed from the console's file.

Live (2026-12-18): the laptop's DHCP address moved .43 → .45 → .42. docker-compose.lan.yml published
`${SCAFFOLD_LAN_ADDRESS}:8000` (the bind failed and the orchestrator never started) and scripts/scaffold_lan_gate.sh
matched `--ctorigdst $ADDR` (after a move it guarded an address the host no longer had), so every move needed sudo.
Now the overlay binds 0.0.0.0 and the gate matches the ORIGINAL destination PORT of a connection Docker DNATed --
no address in any rule -- and the allow-list comes from access.json (Settings › Network), re-applied by a root .path
unit, validated by app/modules/lan_access.py (the same file the engine validates with).

The real script runs under bash with a STATEFUL iptables stand-in (real chains, one file per chain) and a `docker`
stand-in that reports the bridge networks; a packet walker evaluates the resulting rules to prove the gate BITES.
"""
from __future__ import annotations

import ipaddress
import json
import os
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).parents[1]
GATE = ROOT / "scripts/scaffold_lan_gate.sh"

#: a stateful iptables with real chains: each chain is a file "$RULES.<chain>", one rule per line, top first.
#: -N fails on an existing chain (as iptables does); -E renames the chain AND the jumps that reference it.
_STATEFUL = "\n".join([
    "#!/bin/bash",
    'echo "iptables $*" >> "$LOG"',
    'f() { printf "%s.%s" "$RULES" "$1"; }',
    'cmd=$1; c=$2; shift 2',
    'case "$cmd" in',
    '  -N) [ -e "$(f "$c")" ] && exit 1; : > "$(f "$c")";;',
    '  -F) [ -e "$(f "$c")" ] || exit 1; : > "$(f "$c")";;',
    '  -X) [ -s "$(f "$c")" ] && exit 1; rm -f "$(f "$c")";;',
    '  -E) mv "$(f "$c")" "$(f "$1")"; for g in "$RULES".*; do sed -i "s/^-j $c\\$/-j $1/" "$g"; done;;',
    '  -A) [ -e "$(f "$c")" ] || exit 1; echo "$*" >> "$(f "$c")";;',
    '  -I) [ -e "$(f "$c")" ] || exit 1; shift; { echo "$*"; cat "$(f "$c")"; } > "$(f "$c").t"; '
    'mv "$(f "$c").t" "$(f "$c")";;',
    '  -C) [ -e "$(f "$c")" ] && grep -qxF -- "$*" "$(f "$c")";;',
    '  -D) awk -v r="$*" \'!d && $0 == r {d=1; next} {print}\' "$(f "$c")" > "$(f "$c").t"; '
    'mv "$(f "$c").t" "$(f "$c")";;',
    '  -S) [ -e "$(f "$c")" ] || exit 1; echo "-N $c"; sed "s/^/-A $c /" "$(f "$c")";;',
    "esac",
]) + "\n"

#: docker: two bridge networks (ai-network and a compose default); `ls --filter driver=bridge` is all it answers
_DOCKER = "\n".join([
    "#!/bin/bash",
    'echo "docker $*" >> "$LOG"',
    '[ -n "$DOCKER_DOWN" ] && exit 1',
    'case "$1 $2" in',
    '  "network ls") printf "aaa\\nbbb\\n";;',
    '  "network inspect") case "${@: -1}" in aaa) echo "172.18.0.0/16 ";; bbb) echo "172.19.0.0/16 ";; esac;;',
    "esac",
]) + "\n"

TO = "-p tcp -m conntrack --ctstate DNAT --ctdir ORIGINAL --ctorigdstport 8000"
TO_UI = TO.replace("8000", "3000")


@pytest.fixture
def rig(tmp_path):
    b = tmp_path / "bin"
    b.mkdir()
    for name, body in (("iptables", _STATEFUL), ("docker", _DOCKER)):
        (b / name).write_text(body)
        (b / name).chmod(0o755)
    state = tmp_path / "lan"
    state.mkdir()
    env = {**os.environ, "PATH": f"{b}:{os.environ['PATH']}", "LOG": str(tmp_path / "log"),
           "RULES": str(tmp_path / "rules"), "DOCKER_DOWN": ""}
    return tmp_path, env, state


def _run(env, envfile, access=None):
    argv = ["bash", str(GATE), str(envfile)] + ([str(access)] if access else [])
    return subprocess.run(argv, env=env, capture_output=True, text=True)  # noqa: S603, S607 — the repo script under test, fixed argv


def _rules(tmp, chain="SCAFFOLD-LAN"):
    return (tmp / f"rules.{chain}").read_text().splitlines()


def _chains(tmp):
    return sorted(p.name.split(".", 1)[1] for p in tmp.glob("rules.*") if not p.name.endswith(".t"))


def _access(state, **kw):
    doc = {"version": 1, "enabled": True, "home_network": None, "devices": [], "updated_at": "", "updated_by": ""}
    doc.update(kw)
    (state / "access.json").write_text(json.dumps(doc))
    return state / "access.json"


def verdict(rules: list[str], *, src: str, dport: int, dnat: bool = True) -> str:
    """Walk the SCAFFOLD-LAN chain for one packet toward the engine (ORIGINAL direction): RETURN, DROP or (no rule
    matched) RETURN. Each rule is read back from its own text, so this judges the rules the script wrote."""
    for r in rules:
        t = r.split()
        if "--ctstate" in t and t[t.index("--ctstate") + 1] == "DNAT" and not dnat:
            continue
        if int(t[t.index("--ctorigdstport") + 1]) != dport:
            continue
        if "-s" in t and ipaddress.ip_address(src) not in ipaddress.ip_network(t[t.index("-s") + 1]):
            continue
        return t[t.index("-j") + 1]
    return "RETURN"


# ── no address anywhere ───────────────────────────────────────────────────────

def test_the_rules_name_no_host_address_and_match_the_port(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ALLOW=192.168.57.25\n")
    acc = _access(state, devices=[{"address": "192.168.57.25", "label": "panel"},
                                  {"address": "192.168.57.44", "label": "phone"}])
    r = _run(env, f, acc)
    assert r.returncode == 0, r.stderr
    assert _rules(tmp) == [f"{TO} -s 172.18.0.0/16 -j RETURN", f"{TO} -s 172.19.0.0/16 -j RETURN",
                           f"{TO} -s 192.168.57.25 -j RETURN", f"{TO} -s 192.168.57.44 -j RETURN", f"{TO} -j DROP"]
    log = (tmp / "log").read_text()
    assert "--ctorigdst " not in log                                   # the old rule's address match is gone
    assert _rules(tmp, "DOCKER-USER") == ["-j SCAFFOLD-LAN"]


def test_it_bites_an_unlisted_device_is_dropped_and_a_listed_one_is_not(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml\n")
    _run(env, f, _access(state, devices=[{"address": "192.168.57.25"}, {"address": "192.168.57.44"}]))
    rules = _rules(tmp)
    assert verdict(rules, src="192.168.57.25", dport=8000) == "RETURN"
    assert verdict(rules, src="192.168.57.44", dport=8000) == "RETURN"
    assert verdict(rules, src="192.168.57.99", dport=8000) == "DROP"           # an unlisted LAN device
    assert verdict(rules, src="172.18.0.7", dport=8000) == "RETURN"           # a container, through the host address
    assert verdict(rules, src="192.168.57.99", dport=8000, dnat=False) == "RETURN"  # not a published-port connection
    assert verdict(rules, src="192.168.57.99", dport=22) == "RETURN"           # another port is not the gate's


def test_an_address_change_needs_no_rerun(rig):
    """The same run's rules hold whatever address the host has: nothing in them depends on it, so the DHCP move that
    broke .43 → .45 → .42 changes no rule. Two runs with different host-address settings write the same chain."""
    tmp, env, state = rig
    f = tmp / ".env"
    acc = _access(state, devices=[{"address": "192.168.57.25"}])
    f.write_text("SCAFFOLD_LAN_ADDRESS=192.168.57.43\n")
    _run(env, f, acc)
    first = _rules(tmp)
    f.write_text("SCAFFOLD_LAN_ADDRESS=192.168.57.42\n")
    _run(env, f, acc)
    assert _rules(tmp) == first
    assert not [r for r in first if "192.168.57.4" in r]


def test_the_chat_ui_port_is_gated_too_when_published(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml:docker-compose.lan-ui.yml\n")
    _run(env, f, _access(state, devices=[{"address": "192.168.57.25"}]))
    rules = _rules(tmp)
    assert f"{TO_UI} -j DROP" in rules and verdict(rules, src="192.168.57.99", dport=3000) == "DROP"


def test_any_home_device_opens_the_home_network_only(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("")
    _run(env, f, _access(state, home_network="192.168.57.0/24"))
    rules = _rules(tmp)
    assert verdict(rules, src="192.168.57.200", dport=8000) == "RETURN"
    assert verdict(rules, src="10.20.0.5", dport=8000) == "DROP"


def test_access_off_closes_the_port_to_every_device(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("")
    _run(env, f, _access(state, enabled=False, home_network="192.168.57.0/24", devices=[{"address": "192.168.57.25"}]))
    rules = _rules(tmp)
    assert verdict(rules, src="192.168.57.25", dport=8000) == "DROP"
    assert json.loads((state / "gate.json").read_text())["enabled"] is False


# ── the access file: a change re-applies; a bad file never opens anything ─────

def test_a_change_to_the_file_re_applies_and_revokes(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("")
    acc = _access(state, devices=[{"address": "192.168.57.25"}, {"address": "192.168.57.44"}])
    _run(env, f, acc)
    assert verdict(_rules(tmp), src="192.168.57.44", dport=8000) == "RETURN"
    _access(state, devices=[{"address": "192.168.57.25"}])                 # the console removed the phone
    assert _run(env, f, acc).returncode == 0
    assert verdict(_rules(tmp), src="192.168.57.44", dport=8000) == "DROP"
    assert _rules(tmp, "DOCKER-USER") == ["-j SCAFFOLD-LAN"] and _chains(tmp) == ["DOCKER-USER", "SCAFFOLD-LAN"]
    g = json.loads((state / "gate.json").read_text())
    assert g["ok"] is True and g["allowed"] == ["192.168.57.25"] and g["source"] == "access.json" and g["version"] == 2


@pytest.mark.parametrize("bad", [
    '{"version": 1, "enabled": true, "devices": [{"address": "0.0.0.0/0"}]}',        # the whole internet
    '{"version": 1, "enabled": true, "devices": [{"address": "8.8.8.8"}]}',          # not a home address
    '{"version": 1, "enabled": true, "devices": [{"address": "192.168.57.25; reboot"}]}',
    '{"version": 1, "enabled": "yes", "devices": []}',
    '{"version": 1, "enabled": true, "devices": [], "run": "rm -rf /"}',             # unknown key
    'not json at all',
])
def test_a_bad_file_leaves_the_previous_rules_in_place(rig, bad):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("")
    acc = _access(state, devices=[{"address": "192.168.57.25"}])
    assert _run(env, f, acc).returncode == 0
    before = _rules(tmp)
    acc.write_text(bad)
    r = _run(env, f, acc)
    assert r.returncode != 0 and "not a valid access list" in r.stderr
    assert _rules(tmp) == before                                              # nothing opened, nothing touched
    g = json.loads((state / "gate.json").read_text())
    assert g["ok"] is False and "previous rules stay" in g["error"]


@pytest.mark.parametrize("target", ["secret.json", "missing.json"])
def test_a_link_in_place_of_the_file_is_refused_not_followed(rig, target):
    # §17.3164b — the gate reads the list as root from a folder the engine's container can write: a link to a
    # root-only file (or a dangling one) is an invalid list, never read through and never "no list" (the .env fallback)
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ALLOW=192.168.57.99\n")
    acc = _access(state, devices=[{"address": "192.168.57.25"}])
    assert _run(env, f, acc).returncode == 0
    before = _rules(tmp)
    (tmp / "secret.json").write_text('{"version": 1, "enabled": true, "devices": [{"address": "192.168.57.66"}]}')
    acc.unlink()
    acc.symlink_to(tmp / target)
    r = _run(env, f, acc)
    assert r.returncode != 0 and "not a valid access list" in r.stderr
    assert _rules(tmp) == before
    assert verdict(_rules(tmp), src="192.168.57.66", dport=8000) == "DROP"
    assert verdict(_rules(tmp), src="192.168.57.99", dport=8000) == "DROP"


def test_a_bad_file_at_boot_closes_the_gate_and_lets_docker_start(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ALLOW=192.168.57.25\n")
    acc = state / "access.json"
    acc.write_text('{"version": 1, "enabled": true, "devices": [{"address": "0.0.0.0/0"}]}')
    r = _run(env, f, acc)
    assert r.returncode == 0, r.stderr                                        # RequiredBy=docker: do not block it
    rules = _rules(tmp)
    assert verdict(rules, src="192.168.57.25", dport=8000) == "DROP"           # not even the .env client
    assert json.loads((state / "gate.json").read_text())["ok"] is False


# ── the pre-§17.3160 setup keeps working ──────────────────────────────────────

def test_without_an_access_file_the_env_list_still_applies(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text('SCAFFOLD_LAN_ADDRESS=192.168.57.45\nSCAFFOLD_LAN_ALLOW="192.168.57.25, 192.168.57.44"\n')
    r = _run(env, f, state / "access.json")
    assert r.returncode == 0, r.stderr
    rules = _rules(tmp)
    assert verdict(rules, src="192.168.57.44", dport=8000) == "RETURN"
    assert verdict(rules, src="192.168.57.99", dport=8000) == "DROP"
    assert json.loads((state / "gate.json").read_text())["source"] == ".env"


def test_the_old_unit_with_one_argument_finds_the_state_dir_beside_its_owner(rig, tmp_path):
    """An already-installed unit passes only the .env path; the new script still finds access.json via the .env's
    SCAFFOLD_LAN_STATE_DIR (else the owner's ~/.cache/scaffold-ops/lan)."""
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text(f"SCAFFOLD_LAN_STATE_DIR={state}\nSCAFFOLD_LAN_ALLOW=192.168.57.25\n")
    _access(state, devices=[{"address": "192.168.57.44"}])
    assert _run(env, f).returncode == 0
    assert verdict(_rules(tmp), src="192.168.57.44", dport=8000) == "RETURN"      # the file wins over .env
    assert verdict(_rules(tmp), src="192.168.57.25", dport=8000) == "DROP"


def test_overlay_on_and_no_list_is_closed_not_open(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml\n")
    assert _run(env, f, state / "access.json").returncode == 0
    assert verdict(_rules(tmp), src="192.168.57.25", dport=8000) == "DROP"


def test_the_gate_does_nothing_when_the_overlay_is_off(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("SCAFFOLD_API_KEY=x\n")
    r = _run(env, f, state / "access.json")
    assert r.returncode == 0 and "nothing to gate" in r.stdout and not (tmp / "rules.SCAFFOLD-LAN").exists()


def test_docker_down_at_boot_still_returns_the_configured_bridge(rig):
    tmp, env, state = rig
    env["DOCKER_DOWN"] = "1"
    f = tmp / ".env"
    f.write_text("SCAFFOLD_NETWORK_SUBNET=172.30.0.0/16\nSCAFFOLD_LAN_ALLOW=192.168.57.25\n")
    assert _run(env, f, state / "access.json").returncode == 0
    assert _rules(tmp)[0] == f"{TO} -s 172.30.0.0/16 -j RETURN" and len(_rules(tmp)) == 3


def test_the_earlier_address_rules_are_removed_on_upgrade(rig):
    """Every earlier shape -- §17.1418's reply-dropping DROP, §17.1418b's `! -s`, §17.2180b's per-client RETURN + DROP,
    for ANY address (the host has moved since) -- is deleted; another rule in DOCKER-USER is kept."""
    tmp, env, state = rig
    old = "-p tcp -m conntrack --ctdir ORIGINAL --ctorigdst 192.168.57.43 --ctorigdstport 8000"
    (tmp / "rules.DOCKER-USER").write_text(
        "-p tcp -m conntrack --ctorigdst 192.168.57.45 --ctorigdstport 8000 ! -s 192.168.57.25 -j DROP\n"
        f"{old} ! -s 192.168.57.25 -j DROP\n"
        f"{old} -s 192.168.57.99 -j RETURN\n"
        f"{old.replace('8000', '3000')} -j DROP\n"
        "-s 10.9.9.9 -j DROP\n")
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ALLOW=192.168.57.25\n")
    r = _run(env, f, state / "access.json")
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("removed the earlier rule") == 4
    assert _rules(tmp, "DOCKER-USER") == ["-j SCAFFOLD-LAN", "-s 10.9.9.9 -j DROP"]


def test_the_gate_is_never_empty_while_it_is_rebuilt(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ALLOW=192.168.57.25\n")
    assert _run(env, f, state / "access.json").returncode == 0
    (tmp / "log").unlink()
    assert _run(env, f, state / "access.json").returncode == 0
    log = [ln for ln in (tmp / "log").read_text().splitlines() if ln.startswith("iptables")]
    drop = log.index(f"iptables -A SCAFFOLD-LAN-NEXT {TO} -j DROP")
    jump_in = log.index("iptables -I DOCKER-USER 1 -j SCAFFOLD-LAN-NEXT")
    jump_out = log.index("iptables -D DOCKER-USER -j SCAFFOLD-LAN")
    assert drop < jump_in < jump_out


def test_a_value_iptables_cannot_take_fails_before_any_rule_is_touched(rig):
    tmp, env, state = rig
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ALLOW=192.168.57.25,panel.lan\n")
    r = _run(env, f, state / "access.json")
    assert r.returncode != 0 and "panel.lan" in r.stderr
    log = (tmp / "log").read_text() if (tmp / "log").exists() else ""
    assert not [ln for ln in log.splitlines() if ln.startswith("iptables")]


def test_bash_n():
    assert subprocess.run(["bash", "-n", str(GATE)]).returncode == 0  # noqa: S603, S607 — the repo script under test, fixed argv


# ── the units ─────────────────────────────────────────────────────────────────

def test_the_boot_unit_runs_before_docker_and_is_required_by_it():
    u = (ROOT / "scripts/scaffold-lan-gate.service").read_text()
    assert "Before=docker.service" in u and "RequiredBy=docker.service" in u and "Type=oneshot" in u
    assert not [ln for ln in u.splitlines() if ln.startswith("WantedBy=")]


def test_the_path_unit_watches_the_file_the_apply_unit_reads():
    p = (ROOT / "scripts/scaffold-lan-gate.path").read_text()
    a = (ROOT / "scripts/scaffold-lan-gate-apply.service").read_text()
    b = (ROOT / "scripts/scaffold-lan-gate.service").read_text()
    watched = next(ln.split("=", 1)[1] for ln in p.splitlines() if ln.startswith("PathChanged="))
    assert "Unit=scaffold-lan-gate-apply.service" in p
    for unit in (a, b):
        exec_line = next(ln for ln in unit.splitlines() if ln.startswith("ExecStart="))
        assert exec_line.endswith(" " + watched) and "scaffold_lan_gate.sh" in exec_line
    assert not [ln for ln in a.splitlines() if ln.startswith("RemainAfterExit")]   # else a second start does nothing


def test_the_engine_and_the_gate_validate_with_the_same_file():
    src = GATE.read_text()
    assert 'VALIDATOR="$REPO/app/modules/lan_access.py"' in src and 'python3 -I "$VALIDATOR" rules' in src
    from app.modules import lan_access
    assert pathlib.Path(lan_access.__file__).resolve() == (ROOT / "app/modules/lan_access.py").resolve()
