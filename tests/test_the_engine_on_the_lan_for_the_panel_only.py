"""§17.1418 — the engine on the LAN for one client; a developed step is told the engine's real address
and needs a check of its own.

Live, 2026-10-07, ADD124 ("reach the engine's own surface"): the developed route pointed at
`127.0.0.1:3000` -- the container itself, on an invented port -- and the step's only check was the
panel unit's `is-active`, which the delivery makes true. Measured: the engine publishes 8000 on its
host's loopback only, so CT 111 could not have reached it at any address. Operator decision: publish
on the LAN address for the panel ONLY (a DOCKER-USER allow-list, installed before Docker starts).
"""
from __future__ import annotations

import inspect
import json
import os
import pathlib
import subprocess

import pytest

from app.modules import develop as dv
from app.modules import execution_agent

ROOT = pathlib.Path(__file__).parents[1]
FIX = pathlib.Path(__file__).parent / "fixtures"
ADD122 = json.loads((FIX / "add122_node_2026_10_07.json").read_text())
ADD123 = json.loads((FIX / "add123_node_2026_10_07.json").read_text())
ADD124 = json.loads((FIX / "add124_node_2026_10_07.json").read_text())
HOST = dv.Host(guest="111", vm=False, workdir="/opt/control-panel-backend", unit="control-panel.service")


# ── no check of its own, no run ─────────────────────────────────────────────

def test_a_step_whose_only_check_is_is_active_is_refused():
    refs = dv.own_check_refusal(ADD124, HOST)
    assert len(refs) == 1 and dv.NO_OWN_CHECK in refs[0]["why"]
    assert "pct exec 111 -- curl -s http://127.0.0.1:<port>/api/<route>" in refs[0]["why"]


def test_steps_with_their_own_check_are_not():
    assert dv.own_check_refusal(ADD122, HOST) == []          # a GET read check
    assert dv.own_check_refusal(ADD123, HOST) == []          # a POST acceptance check


def test_the_loop_refuses_before_spending_a_round():
    src = inspect.getsource(execution_agent._pause_for_decision)
    # §17.1582 — the workspace (a machine read) is read first so a check can be DERIVED from the service's routes;
    # the refusal still comes before any model round (the kit, the prompt, `propose`)
    i, j = src.index("develop.own_check_refusal(run_node, host, _derived)"), src.index("develop.kit_for(host, workspace)")
    assert i < j and src.index("await develop.read_workspace(spec, host)") < i


# ── the engine's own address ────────────────────────────────────────────────

def test_an_engine_step_is_told_the_engine_is_unreachable_when_it_is(monkeypatch):
    monkeypatch.delenv("SCAFFOLD_LAN_URL", raising=False)
    assert "is NOT reachable" in dv.engine_doc(ADD124)


def test_an_engine_step_is_told_the_lan_address(monkeypatch):
    monkeypatch.setenv("SCAFFOLD_LAN_URL", "http://192.168.1.43:8000")
    monkeypatch.setenv("SCAFFOLD_LAN_ALLOW", "192.168.1.25")
    doc = dv.engine_doc(ADD124)
    assert "http://192.168.1.43:8000/health" in doc and "192.168.1.25" in doc and "Never 127.0.0.1" in doc


def test_a_step_not_about_the_engine_is_told_nothing(monkeypatch):
    monkeypatch.setenv("SCAFFOLD_LAN_URL", "http://192.168.1.43:8000")
    assert dv.engine_doc(ADD122) == ""


def test_the_loop_puts_it_in_the_facts():
    assert "develop.engine_doc(run_node)" in inspect.getsource(execution_agent._pause_for_decision)


# ── the gate, at bash level ─────────────────────────────────────────────────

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
    '  -S) echo "-N $c"; sed "s/^/-A $c /" "$(f "$c")";;',
    "esac",
]) + "\n"
TO = "-p tcp -m conntrack --ctdir ORIGINAL --ctorigdst 192.168.1.43 --ctorigdstport 8000"


@pytest.fixture
def stub(tmp_path):
    b = tmp_path / "bin"
    b.mkdir()
    (b / "iptables").write_text(_STATEFUL)
    (b / "iptables").chmod(0o755)
    env = {**os.environ, "PATH": f"{b}:{os.environ['PATH']}", "LOG": str(tmp_path / "log"),
           "RULES": str(tmp_path / "rules")}
    return tmp_path, env


def _run(env, envfile):
    return subprocess.run(["bash", str(ROOT / "scripts/scaffold_lan_gate.sh"), str(envfile)],
                          env=env, capture_output=True, text=True)


def _rules(tmp, chain="SCAFFOLD-LAN"):
    return (tmp / f"rules.{chain}").read_text().splitlines()


def _chains(tmp):
    return sorted(p.name.split(".", 1)[1] for p in tmp.glob("rules.*") if not p.name.endswith(".t"))


def test_the_gate_installs_once_and_only_lets_the_allowed_client_in(stub):
    tmp, env = stub
    f = tmp / ".env"
    f.write_text('SCAFFOLD_API_KEY=x\nSCAFFOLD_LAN_ADDRESS=192.168.1.43\nSCAFFOLD_LAN_ALLOW="192.168.1.25"\n')
    assert _run(env, f).returncode == 0 and _run(env, f).returncode == 0
    assert _rules(tmp) == [f"{TO} -s 192.168.1.25 -j RETURN", f"{TO} -j DROP"]
    assert _rules(tmp, "DOCKER-USER") == ["-j SCAFFOLD-LAN"]          # exactly one jump, however often it runs
    assert _chains(tmp) == ["DOCKER-USER", "SCAFFOLD-LAN"]


def test_several_allowed_clients_each_get_through_and_everyone_else_is_dropped(stub):
    """§17.2180b — `SCAFFOLD_LAN_ALLOW=a,b` became `! -s a,b`, which iptables refuses: the gate failed at boot and
    (WantedBy=) Docker started anyway with the port open. One RETURN per client above one DROP."""
    tmp, env = stub
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ADDRESS=192.168.1.43\nSCAFFOLD_LAN_ALLOW=192.168.1.25,192.168.1.44\n")
    r = _run(env, f)
    assert r.returncode == 0, r.stderr
    assert _rules(tmp) == [f"{TO} -s 192.168.1.25 -j RETURN", f"{TO} -s 192.168.1.44 -j RETURN", f"{TO} -j DROP"]
    assert not [ln for ln in (tmp / "log").read_text().splitlines() if "! -s" in ln]
    # a client added later lands ABOVE the drop
    f.write_text("SCAFFOLD_LAN_ADDRESS=192.168.1.43\nSCAFFOLD_LAN_ALLOW=192.168.1.25 192.168.1.44 192.168.1.50\n")
    assert _run(env, f).returncode == 0
    rules = _rules(tmp)
    assert rules[-1] == f"{TO} -j DROP" and len(rules) == 4 and f"{TO} -s 192.168.1.50 -j RETURN" in rules


def test_a_client_removed_from_the_list_is_revoked(stub):
    """§17.2847 — the finding: a run deleted only the RETURNs of addresses still listed, so a dropped client kept
    its RETURN above the DROP. The chain is rebuilt whole now."""
    tmp, env = stub
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ADDRESS=192.168.1.43\nSCAFFOLD_LAN_ALLOW=192.168.1.25,192.168.1.44,192.168.1.50\n")
    assert _run(env, f).returncode == 0
    f.write_text("SCAFFOLD_LAN_ADDRESS=192.168.1.43\nSCAFFOLD_LAN_ALLOW=192.168.1.25\n")
    r = _run(env, f)
    assert r.returncode == 0, r.stderr
    assert _rules(tmp) == [f"{TO} -s 192.168.1.25 -j RETURN", f"{TO} -j DROP"]
    assert _rules(tmp, "DOCKER-USER") == ["-j SCAFFOLD-LAN"]


def test_the_gate_is_never_empty_while_it_is_rebuilt(stub):
    """The new chain is complete before its jump goes in, and the old jump leaves only after."""
    tmp, env = stub
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ADDRESS=192.168.1.43\nSCAFFOLD_LAN_ALLOW=192.168.1.25\n")
    assert _run(env, f).returncode == 0
    (tmp / "log").unlink()
    assert _run(env, f).returncode == 0
    log = (tmp / "log").read_text().splitlines()
    drop = log.index(f"iptables -A SCAFFOLD-LAN-NEXT {TO} -j DROP")
    jump_in = log.index("iptables -I DOCKER-USER 1 -j SCAFFOLD-LAN-NEXT")
    jump_out = log.index("iptables -D DOCKER-USER -j SCAFFOLD-LAN")
    assert drop < jump_in < jump_out
    assert not [ln for ln in log if ln.startswith("iptables -F SCAFFOLD-LAN") and "NEXT" not in ln
                and log.index(ln) < jump_out]


def test_a_value_iptables_cannot_take_fails_before_any_rule_is_touched(stub):
    tmp, env = stub
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ADDRESS=192.168.1.43\nSCAFFOLD_LAN_ALLOW=192.168.1.25,panel.lan\n")
    r = _run(env, f)
    assert r.returncode != 0 and "panel.lan" in r.stderr and not (tmp / "log").exists()


def test_the_rule_judges_only_packets_toward_the_engine():
    """§17.1418b — measured: without `--ctdir ORIGINAL` the engine's REPLIES (source 172.18.x) matched
    `! -s ALLOW` on the shared original tuple, and the allowed client timed out too."""
    src = (ROOT / "scripts/scaffold_lan_gate.sh").read_text()
    rule = next(ln for ln in src.splitlines() if ln.strip().startswith("TO=("))
    assert "--ctdir ORIGINAL" in rule


def test_the_earlier_rules_are_removed_on_upgrade(stub):
    """The rules already on an operator's host sit straight in DOCKER-USER (every earlier shape: §17.1418's
    reply-dropping DROP, §17.1418b's `! -s`, §17.2180b's per-client RETURN + DROP, also for a client no longer
    listed): rerunning the gate deletes them all, leaving only the jump. Another rule in DOCKER-USER is kept."""
    tmp, env = stub
    (tmp / "rules.DOCKER-USER").write_text(
        "-p tcp -m conntrack --ctorigdst 192.168.1.43 --ctorigdstport 8000 ! -s 192.168.1.25 -j DROP\n"
        f"{TO} ! -s 192.168.1.25 -j DROP\n"
        f"{TO} -s 192.168.1.99 -j RETURN\n"
        f"{TO} -s 192.168.1.25 -j RETURN\n"
        f"{TO} -j DROP\n"
        "-s 10.9.9.9 -j DROP\n")
    f = tmp / ".env"
    f.write_text("SCAFFOLD_LAN_ADDRESS=192.168.1.43\nSCAFFOLD_LAN_ALLOW=192.168.1.25\n")
    r = _run(env, f)
    assert r.returncode == 0, r.stderr
    assert "removed the earlier rule" in r.stdout
    assert _rules(tmp, "DOCKER-USER") == ["-j SCAFFOLD-LAN", "-s 10.9.9.9 -j DROP"]
    assert _rules(tmp) == [f"{TO} -s 192.168.1.25 -j RETURN", f"{TO} -j DROP"]


def test_the_gate_does_nothing_when_the_overlay_is_off(stub):
    tmp, env = stub
    f = tmp / ".env"
    f.write_text("SCAFFOLD_API_KEY=x\n")
    r = _run(env, f)
    assert r.returncode == 0 and "nothing to gate" in r.stdout and not (tmp / "log").exists()


def test_bash_n():
    assert subprocess.run(["bash", "-n", str(ROOT / "scripts/scaffold_lan_gate.sh")]).returncode == 0


# ── the overlay and the unit ────────────────────────────────────────────────

def test_the_overlay_is_off_unless_named_and_binds_one_address():
    y = (ROOT / "docker-compose.lan.yml").read_text()
    assert '"${SCAFFOLD_LAN_ADDRESS:?set SCAFFOLD_LAN_ADDRESS in .env}:8000:8000"' in y
    assert "SCAFFOLD_LAN_URL: http://${SCAFFOLD_LAN_ADDRESS}:8000" in y
    base = (ROOT / "docker-compose.yml").read_text()
    assert '- "127.0.0.1:8000:8000"' in base and "SCAFFOLD_LAN_ADDRESS" not in base


def test_the_unit_runs_before_docker():
    u = (ROOT / "scripts/scaffold-lan-gate.service").read_text()
    # §17.2180b — REQUIRED by docker, so a gate that failed keeps Docker (and the port) down rather than open
    assert "Before=docker.service" in u and "RequiredBy=docker.service" in u and "Type=oneshot" in u
    assert not [ln for ln in u.splitlines() if ln.startswith("WantedBy=")]
