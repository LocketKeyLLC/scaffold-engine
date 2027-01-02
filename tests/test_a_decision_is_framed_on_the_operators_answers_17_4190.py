"""§17.4190 — a decision step's options are framed on the operator's answers and constraints, not the description alone.

Live (job c937f020 T3, 2027-01-01 23:10): "Which rules get how many of the 20 question slots" was framed from the
brief's description cut to 1,200 characters. None of its options honoured answer 4a ("all 20 new"): all three were
built on job 62bcf026's old set (the format reference T2 had read), called "the frozen, operator-approved 20-question
set". The brief is the live one (tests/fixtures/c937f020_t3_brief_2027_01_01.json).
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from app.modules import decision_pause as dp
from app.modules.execution_agent import _brief_text

F = json.loads((Path(__file__).parent / "fixtures" / "c937f020_t3_brief_2027_01_01.json").read_text())


def test_the_framing_brief_carries_the_operators_answers_and_constraints():
    b = _brief_text({"refined_brief": F["refined_brief"]})
    assert "Operator answers (already decided" in b
    assert "all 20 new; none drawn from job 62bcf026's set" in b
    assert "Constraints (honor these)" in b
    assert len(b) <= dp.FRAME_BRIEF_CHARS, len(b)                       # nothing of it falls off the prompt


def test_a_brief_without_answers_is_as_before():
    rb = {"description": "Build a thing."}
    assert _brief_text({"refined_brief": rb}) == "Build a thing."
    assert _brief_text({"input_text": "raw idea"}) == "raw idea"


async def test_the_framer_is_told_the_answers_bound_the_options(monkeypatch):
    seen = {}

    async def fake(messages, **kw):
        seen["system"], seen["user"] = messages[0]["content"], messages[1]["content"]
        return SimpleNamespace(tool_calls=[])
    monkeypatch.setattr("app.model_router.tool_call", fake)
    brief = _brief_text({"refined_brief": F["refined_brief"]})
    await dp.frame_decision(F["t3"], brief=brief, upstream="T2: read job 62bcf026's task_set.jsonl (20 records)")
    assert "all 20 new; none drawn from job 62bcf026's set" in seen["user"]
    assert "an option that contradicts one is not offered" in seen["system"]
    assert "a reference, not this job's work" in seen["system"]


def test_the_framing_brief_carries_the_goals_too_17_4191():
    """Live (T3 rerun, 2027-01-02 00:09): two of three options added 9 'no-rule' questions against the goal that every
    question carries one tempting rule-breaker -- a goal, which the framer was not told binds the options."""
    b = _brief_text({"refined_brief": F["refined_brief"]})
    assert "Goals (what the job must achieve — bind every option)" in b
    assert "exactly one wrong option per question is the tempting rule-breaker" in b
    assert len(b) <= dp.FRAME_BRIEF_CHARS, len(b)
    assert "'Goals', 'Operator answers' and 'Constraints' are already decided" in dp._FRAME_SYSTEM
