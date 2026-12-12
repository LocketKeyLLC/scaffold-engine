"""§17.2310 — a small job is planned small: a step budget for a `low` brief that targets no machine, and its
open questions asked in one decision step.

Live 2026-12-11: a one-file bash script for the operator's laptop was planned at 13 steps (seven
"Decide with the operator" questions + six work steps), and three earlier drafts at 17-20. The same `low`
rating also covered per-container jobs ("Disable IPv6 on seven LXC containers", 24 steps, completed),
which are planned one step per machine on purpose and must keep their budget. The briefs below are
made up in the shapes the live ones had (the live text names the operator's LAN and family).
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.modules import dag_generator as dg
from app.modules.unanswered import combine_decisions

pytestmark = pytest.mark.smoke

SCRIPT = {"title": "Bash script: report disk use per Docker volume", "complexity": "low",
          "description": "A small single-file bash script for the operator's own laptop that walks every Docker "
                         "volume (and the containers using it), measures its size and flags any over a threshold.",
          "goals": ["One runnable script file", "Read-only: changes nothing"]}
PER_CONTAINER = {"title": "Turn off IPv6 on five LXC containers", "complexity": "low",
                 "description": "On the existing Proxmox host, disable IPv6 on eth0 for five containers whose "
                            "IPv6 egress is dead.", "goals": ["Each of the five reports no global IPv6 address"]}
USERS_IN_A_CT = {"title": "Add two users to the media server", "complexity": "low",
                 "description": "Create two ordinary users on the existing media server running in CT 101.",
                 "goals": ["Both can sign in"]}
BIG = {**SCRIPT, "complexity": "high"}


@pytest.mark.parametrize("brief,small", [
    (SCRIPT, True), (PER_CONTAINER, False), (USERS_IN_A_CT, False), (BIG, False),
    ({**SCRIPT, "prescribed": True}, False), ("not a dict", False),
])
def test_only_a_low_brief_that_targets_no_machine_is_small(brief, small):
    assert dg.is_small_job(brief) is small


def test_the_budget_follows_the_rule_and_the_switch():
    assert dg.max_nodes_for(SCRIPT) == dg.settings.dag_small_max_nodes == 4
    assert dg.max_nodes_for(PER_CONTAINER) == dg.settings.dag_max_nodes
    with patch.object(dg.settings, "dag_small_job_enabled", False):
        assert dg.max_nodes_for(SCRIPT) == dg.settings.dag_max_nodes


def test_the_small_budget_never_goes_below_the_planners_floor():
    from app.config import Settings
    assert Settings.model_fields["dag_small_max_nodes"].metadata[0].ge >= 3


def _ask(i, q, waiters=()):
    return {"id": f"ASK{i}", "name": f"Decide with the operator: {q}", "type": "decision", "inputs": [],
            "outputs": ["the operator's choice, in their own words"], "depends_on": [], "tool": "LLM",
            "notes": "…", "_waiters": list(waiters)}


def test_seven_questions_become_one_step_with_every_question_kept():
    qs = ["What kind of laptop is this?", "What does '10 GB' mean to you?", "Every volume, or only in use?",
          "A plain list or a table?", "How far should it go for a flagged volume?", "Fixed limit or per run?",
          "How will you run it?"]
    asks = [_ask(i, q, waiters=["T3"] if i in (2, 6) else ["T1"] if i == 1 else []) for i, q in enumerate(qs, 1)]
    [one] = combine_decisions(asks)
    assert one["id"] == "ASK1" and one["name"] == "Decide with the operator: 7 quick questions about this job"
    for q in qs:
        assert q in one["notes"]
    assert "Do NOT pick for them" in one["notes"]
    assert one["_waiters"] == ["T1", "T3"]


def test_one_or_no_question_is_left_alone():
    a = [_ask(1, "Which disk?")]
    assert combine_decisions(a) == a and combine_decisions([]) == []


def test_the_planner_is_told_the_small_budget_and_held_to_it():
    import inspect
    src = inspect.getsource(dg)
    assert "max_nodes=_max_nodes," in src and "_max_nodes = max_nodes_for(brief_data)" in src
    assert "_enforce_node_count(tasks, max_count=max_nodes_for(brief_data))" in src
    assert "if is_small_job(brief_data):" in src and "_asks = combine_decisions(_asks)" in src
