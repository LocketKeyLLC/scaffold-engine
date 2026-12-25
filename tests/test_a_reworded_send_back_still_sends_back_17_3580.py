"""§17.3580 — an answer asking for a send-back sends the work back however the frame worded the option.

Live (job 62bcf026 T6, 2026-12-25, sixth review): the frame, rewritten on every ask, labelled its options "Approve —
start writing the code and harness" and "Send it back for changes" (the five asks before said "Send back for changes").
The answer "Send back for changes" matched no label, so `resolve_decision` recorded it as a free-form answer, T6 went
`done` and the code steps T7/T8 started on the design the operator had refused. The labels are the live ones.
"""
from __future__ import annotations

import json

import pytest

from app.modules import decision_pause as dp
from tests.test_a_send_back_reopens_the_work_17_3570 import NOTE, _send

APPROVE = "Approve — start writing the code and harness"
LIVE = {"node_key": "T6", "depends_on": ["T2", "T3", "T4", "T5"],
        "question": "Do you approve the design document (Part 1 the binary-collapse method, Part 2 the benchmark "
                    "protocol, Part 3 the 20-question task set with answer keys and seed-0 placement, plus the limits "
                    "section) as written, so that implementation of the code and benchmark harness can begin?",
        "options": [{"label": APPROVE, "fit": "", "tradeoff": ""},
                    {"label": "Send it back for changes", "fit": "", "tradeoff": "", "sends_back": True}]}
DESIGN = {"T1", "T2", "T3", "T4", "T5"}


def _done_sql(db) -> bool:
    return any("SET status = 'done'" in c.args[0].text for c in db.execute.await_args_list)


@pytest.mark.asyncio
async def test_the_live_answer_sends_the_design_back():
    out, db, reset, review, _ = await _send("Send back for changes", NOTE, DESIGN, LIVE)
    assert out["outcome"] == "sent_back" and out["reopened"] == ["T2", "T3", "T4", "T5"]
    assert not _done_sql(db)
    assert all(c.args[3] == NOTE for c in review.await_args_list)


@pytest.mark.parametrize("choice", ["send it back", "Send Part 2 back, please", "sent back for changes",
                                    "Send it back for changes — see the note"])
def test_send_back_wordings_name_the_send_back_option(choice):
    assert dp.sends_back_option(choice, LIVE) is LIVE["options"][1]


@pytest.mark.parametrize("choice", [APPROVE, "approve — start writing the code and harness", "Don't send it back",
                                    "do not send it back", "back", ""])
def test_other_answers_do_not_send_back(choice):
    assert dp.sends_back_option(choice, LIVE) is None


@pytest.mark.asyncio
async def test_the_approve_option_still_answers_the_question():
    out, db, reset, *_ = await _send(APPROVE.upper(), "", DESIGN, LIVE)
    assert out["outcome"] == "resolved" and _done_sql(db)
    reset.assert_not_awaited()
    patch_ = json.loads(db.execute.await_args_list[-1].args[1]["patch"])
    assert patch_["decisions"]["T6"]["choice"] == APPROVE             # recorded as the option, not as typed
    out_sql = next(c.args[1]["out"] for c in db.execute.await_args_list if "SET status = 'done'" in c.args[0].text)
    assert out_sql.startswith(f"Decision (operator): {APPROVE}\n")    # the option's own label is what downstream reads


@pytest.mark.parametrize("choice", ["Hold off for now", "Don't send it back, I will think about it", "go ahead"])
@pytest.mark.asyncio
async def test_an_answer_naming_no_option_is_refused_not_recorded(choice):
    out, db, reset, review, tr = await _send(choice, NOTE, DESIGN, LIVE)
    assert out["outcome"] == "bad_choice" and out["choices"] == [APPROVE, "Send it back for changes"]
    assert "anything else goes in the note" in out["detail"]
    assert not _done_sql(db)
    reset.assert_not_awaited()
    tr.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_question_without_a_send_back_option_still_takes_free_answers():
    plain = {**LIVE, "options": [{"label": APPROVE}, {"label": "Hold"}]}
    out, db, *_ = await _send("Something of my own", "", DESIGN, plain)
    assert out["outcome"] == "resolved" and _done_sql(db)
