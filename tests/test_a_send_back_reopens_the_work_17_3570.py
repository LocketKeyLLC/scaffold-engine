"""§17.3570 — sending work back from an approval question reopens that work; it is not an answer to build on.

Live (job 62bcf026, 2026-12-25): T6 "Operator approves design doc" stood on four design steps (T2–T5) and gated every
code step. The operator chose "Send Part 1 back for changes" with three requested changes. `resolve_decision` wrote
that choice as T6's output, marked T6 `done`, and the code steps T7/T8 started on the design just refused. And the
question had been framed from the first 3000 characters of the upstream (~6,400 words): it called Part 1 "cut off"
and parts written below it "not written". The plan graph is the live one.
"""
from __future__ import annotations

import inspect
import json
import pathlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.modules import decision_pause as dp
from app.modules import execution_agent as ea
from tests.conftest import mock_session

PLAN = json.loads((pathlib.Path(__file__).parent / "fixtures" / "approval_gate_plan_2026_12_25.json").read_text())
NOTE = "1. Write the actual questions with their answer key. 2. Say where the scores come from. 3. Fill in the numbers."
GATE = {"node_key": "T6", "depends_on": ["T2", "T3", "T4", "T5"], "question": "Do you approve the design document?",
        "options": [{"label": "Approve Part 1 only (algorithm and rules)", "fit": "", "tradeoff": ""},
                    {"label": "Hold approval until Parts 2–5 are written", "fit": "", "tradeoff": ""},
                    {"label": "Send Part 1 back for changes", "fit": "", "tradeoff": "", "sends_back": True}]}


def _nodes(done: set[str]) -> list[dict]:
    return [{**n, "status": "done" if n["node_key"] in done else "pending"} for n in PLAN]


def _db(waiting: dict):
    db = mock_session()
    res = MagicMock()
    res.mappings.return_value.first.return_value = {"status": "awaiting_decision",
                                                    "metadata": {"awaiting_decision": waiting}}
    res.rowcount = 1
    db.execute = AsyncMock(return_value=res)
    return db


async def _send(choice: str, note: str, done: set[str], waiting: dict = GATE):
    db = _db(waiting)
    with patch("app.modules.node_editor._load_nodes", AsyncMock(return_value=_nodes(done))), \
         patch("app.modules.node_editor._reset_keys", AsyncMock()) as reset, \
         patch("app.modules.decision_pause.add_review", AsyncMock()) as review, \
         patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)) as tr:
        out = await dp.resolve_decision(db, "62bcf026-0bc2-4ade-817f-f0765c48930a", "T6", choice=choice, note=note)
    return out, db, reset, review, tr


@pytest.mark.asyncio
async def test_the_live_send_back_reopens_the_design_and_leaves_the_gate_and_the_code_pending():
    out, db, reset, review, tr = await _send("Send Part 1 back for changes", NOTE, {"T1", "T2", "T3", "T4", "T5"})
    assert out["outcome"] == "sent_back" and out["reopened"] == ["T2", "T3", "T4", "T5"]
    assert reset.await_args.args[2] == ["T2", "T3", "T4", "T5"]                 # T1 (a decision) keeps its answer
    assert sorted(c.args[2] for c in review.await_args_list) == ["T2", "T3", "T4", "T5"]
    assert all(c.args[3] == NOTE for c in review.await_args_list)              # the operator's words, verbatim
    sqls = [c.args[0].text for c in db.execute.await_args_list]
    assert not any("SET status = 'done'" in q for q in sqls)                   # T6 is not answered
    patch_ = json.loads(db.execute.await_args_list[-1].args[1]["patch"])
    assert patch_["decisions"]["T6"]["result"] == "sent_back" and patch_["decisions"]["T6"]["node_status"] == "pending"
    assert tr.await_args.kwargs["to"] == "executing"


@pytest.mark.asyncio
async def test_finished_work_built_on_the_reviewed_steps_is_reopened_too():
    # T9 stands on T5 directly: had it run, it was built on the refused design
    out, *_ , review, _tr = await _send("Send Part 1 back for changes", NOTE, {"T1", "T2", "T3", "T4", "T5", "T9"})
    assert out["reopened"] == ["T2", "T3", "T4", "T5", "T9"]
    assert "T9" not in [c.args[2] for c in review.await_args_list]             # reopened, but not what was reviewed


@pytest.mark.asyncio
async def test_a_send_back_needs_a_note():
    out, db, reset, *_ = await _send("Send Part 1 back for changes", "  ", {"T1", "T2", "T3", "T4", "T5"})
    assert out["outcome"] == "bad_choice" and "needs a note" in out["detail"]
    reset.assert_not_awaited()
    db.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_an_ordinary_choice_still_answers_the_question():
    out, db, reset, *_ = await _send("Approve Part 1 only (algorithm and rules)", "", {"T1", "T2", "T3", "T4", "T5"})
    assert out["outcome"] == "resolved"
    reset.assert_not_awaited()
    assert any("SET status = 'done'" in c.args[0].text for c in db.execute.await_args_list)


@pytest.mark.asyncio
async def test_only_the_flag_sends_back_not_the_label():
    """A frame drawn before §17.3570 carries no flag: its "send back" label answers as before, nothing is inferred
    from the words."""
    old = {**GATE, "options": [{k: v for k, v in o.items() if k != "sends_back"} for o in GATE["options"]]}
    out, _db_, reset, *_ = await _send("Send Part 1 back for changes", NOTE, {"T1", "T2", "T3", "T4", "T5"}, old)
    assert out["outcome"] == "resolved"
    reset.assert_not_awaited()


def test_the_review_lands_before_done_when_and_names_what_was_reviewed():
    text = dp.with_review("Write the limits section.\n\nDone when: it lists every failure mode.", NOTE,
                          "2026-12-25T17:00:00", of="the work T6 asked them to approve")
    head, done = text.split("\n\nDone when")
    assert head.endswith(f"{dp.REVIEW_HEAD} 2026-12-25 of the work T6 asked them to approve: {NOTE}")
    assert done.startswith(":")


@pytest.mark.asyncio
async def test_the_frame_keeps_the_flag_and_sees_the_whole_upstream():
    upstream = "PART ONE " + "x" * 9000 + " PARTS FOUR AND FIVE ARE WRITTEN"
    seen = {}

    async def _call(**kw):
        seen["prompt"] = kw["messages"][1]["content"]
        return MagicMock()

    with patch("app.model_router.tool_call", side_effect=_call), \
         patch("app.utils.tool_call_args.read_tool_args", return_value={
             "question": "Do you approve the design document?",
             "options": [{"label": "Approve", "fit": "a", "tradeoff": "b"},
                         {"label": "Send back for changes", "fit": "c", "tradeoff": "d", "sends_back": True},
                         {"label": "Hold", "fit": "e", "tradeoff": "f", "sends_back": "yes"}]}):
        f = await dp.frame_decision({"node_key": "T6", "title": "Operator approves design doc"}, upstream=upstream)
    assert "PARTS FOUR AND FIVE ARE WRITTEN" in seen["prompt"]                # past the old 3000-char cut
    assert len(upstream) < settings.max_upstream_chars
    assert [o.get("sends_back") for o in f["options"]] == [None, True, None]    # only a real boolean true counts
    props = dp._frame_tool().input_schema["properties"]["options"]["items"]["properties"]
    assert props["sends_back"]["type"] == "boolean"


def test_a_reviewed_step_is_not_rewritten_by_the_optimizer():
    src = inspect.getsource(ea)
    assert "_reviewed = _REVIEW_HEAD in _task_prompt" in src and "and not _reviewed" in src
