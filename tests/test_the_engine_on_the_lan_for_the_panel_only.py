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
import pathlib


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
    monkeypatch.setenv("SCAFFOLD_LAN_URL", "http://192.168.50.43:8000")
    monkeypatch.setenv("SCAFFOLD_LAN_ALLOW", "192.168.50.25")
    doc = dv.engine_doc(ADD124)
    assert "http://192.168.50.43:8000/health" in doc and "192.168.50.25" in doc and "Never 127.0.0.1" in doc


def test_a_step_not_about_the_engine_is_told_nothing(monkeypatch):
    monkeypatch.setenv("SCAFFOLD_LAN_URL", "http://192.168.50.43:8000")
    assert dv.engine_doc(ADD122) == ""


def test_the_loop_puts_it_in_the_facts():
    assert "develop.engine_doc(run_node, _truth, _plan_rows)" in inspect.getsource(execution_agent._pause_for_decision)


