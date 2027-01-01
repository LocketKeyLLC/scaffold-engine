"""§17.4120 — what of a step's text is new since its previous version is shown to the step and to its reviewer.

Live (job 62bcf026 T9, 2027-01-01 11:31): the operator reworded item 2 of the 12-28 review, which the draft already
carried out the old way ("the cut-off that removes nothing (τ = 0)" -> "from the rules alone"). Told "make the changes
the Operator review above asks for, keep everything else as it is", the step returned the draft byte for byte and the
reviewer passed it. The texts are the live ones (tests/fixtures/t9_review_reworded_2027_01_01.json, edit 2767).
"""
from __future__ import annotations

import json
from pathlib import Path

from app.modules import decision_pause as dp
from app.modules.execution_verify import _verify_codegen_output, _verify_output

F = json.loads((Path(__file__).parent / "fixtures" / "t9_review_reworded_2027_01_01.json").read_text())


def test_the_live_rewording_is_the_one_new_line():
    fresh = dp.new_review_lines(F["before"], F["after"])
    assert len(fresh) == 1
    assert fresh[0].startswith("2. T5 defines the expected `forced` from the rules alone")
    assert "the cut-off that removes nothing (τ = 0), so compare it at cut-off 0 only" not in fresh[0]


def test_nothing_new_or_unknown_is_nothing():
    assert dp.new_review_lines(F["after"], F["after"]) == []
    assert dp.new_review_lines(F["after"], F["after"].replace("\n", "\n  ") + "\n") == []    # whitespace aside
    assert dp.new_review_lines("", F["after"]) == [] and dp.new_review_lines(F["before"], "") == []
    assert dp.review_changed_block([]) == "" and dp.review_changed_check([]) == ""


def test_the_writer_and_the_reviewer_are_told_the_line():
    fresh = dp.new_review_lines(F["before"], F["after"])
    block, check = dp.review_changed_block(fresh), dp.review_changed_check(fresh)
    assert "does not do them yet" in block and f"> {fresh[0]}" in block
    assert "has not done it" in check and f"- {fresh[0]}" in check


def _capture(monkeypatch):
    seen = {}

    async def fake(messages, **kw):
        seen["user"] = messages[-1]["content"]
        return "pass", "ok", 1.0
    monkeypatch.setattr("app.modules.execution_verify._run_verification", fake)
    return seen


async def test_both_reviewers_read_it_and_are_unchanged_without_it(monkeypatch):
    seen = _capture(monkeypatch)
    check = dp.review_changed_check(dp.new_review_lines(F["before"], F["after"]))
    await _verify_codegen_output("Implement benchmark harness", "code", step_text=F["after"], changed=check)
    assert check in seen["user"]
    await _verify_codegen_output("Implement benchmark harness", "code", step_text=F["after"])
    assert "CHANGED SINCE" not in seen["user"]
    await _verify_output("Write limits section", "text", changed=check)
    assert check in seen["user"]
    await _verify_output("Write limits section", "text")
    assert seen["user"] == "TASK: Write limits section\n\nOUTPUT:\ntext"                # byte-identical as before
