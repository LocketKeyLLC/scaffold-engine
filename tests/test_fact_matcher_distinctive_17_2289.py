"""§17.2289 — a fact reaches a step when it shares the step's place or machine, or
two DISTINCTIVE words. Generic words ("check", "cannot", "print", "answer") never
count: two of them put 23 home-lab facts into a laptop Docker job (live 2026-12-09)."""
from app.modules.operator_steps import _GENERIC_STEMS, relevant_facts

_HOMELAB = [
    "ENGINE MEASURED: container 205 cannot resolve names (getent hosts printed nothing)",
    "State check at ADD49: NOT true any more — iptables chain FW-IN contains a RETURN rule; check output expected 36",
    "There is no option to uncheck or disable the security-update step in the installer",
    "Inside LXC container 211 (control-panel), /opt/control-panel-backend/server does not exist",
    "VM 210 (ai-vm) status is running (qm status 210 returns 'status: running')",
    "Caddy in CT 220 answers HTTPS only for its site name; test it with curl --resolve",
]


def _step(title, description=""):
    return {"node_key": "T1", "title": title, "description": description, "prompt_template": ""}


def test_generic_words_never_carry_a_fact_into_an_unrelated_step():
    docker = [
        _step("Decide with the operator: how exact do the size numbers need to be?",
              "Answer: print an estimate or check each volume exactly; the output is expected to show cannot-read volumes."),
        _step("Verify output formatting", "Check that the output prints one line per Docker volume as expected."),
        _step("Decide delivery", "Offer the option to install the report or print it; answer what is expected."),
    ]
    for s in docker:
        assert relevant_facts(s, _HOMELAB) == [], s["title"]


def test_a_shared_machine_carries_its_facts_and_ranks_first():
    out = relevant_facts(_step("Attach the Ubuntu ISO to VM 210's ide2 drive"), _HOMELAB)
    assert out[0].startswith("VM 210 (ai-vm) status is running")
    out = relevant_facts(_step("Reload Caddy on CT 220"), _HOMELAB)
    assert out and out[0].startswith("Caddy in CT 220")


def test_two_distinctive_words_still_match_and_a_hyphenated_name_splits():
    out = relevant_facts(_step("Rebuild the control panel backend server"), _HOMELAB)
    assert any("control-panel" in f for f in out)
    out = relevant_facts(_step("Remove the stale iptables chain rule"), _HOMELAB)
    assert any("iptables chain FW-IN" in f for f in out)


def test_the_generic_list_holds_no_machine_or_tool_name():
    for stem in ("docke", "volum", "caddy", "jelly", "proxm", "radar", "sonar", "prowl", "iptab", "panel", "palwo"):
        assert stem not in _GENERIC_STEMS
    for stem in ("check", "canno", "print", "answe", "expec", "insta", "optio"):
        assert stem in _GENERIC_STEMS
