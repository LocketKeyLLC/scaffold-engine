"""§17.3590 — an operator review added to a step is what the operator said about the work, not a part for them to do.

Live (job 62bcf026 T2, 2026-12-25): after the sixth send-back of the design approval, T2 "Write algorithm design
section" (an LLM step) carried six "Operator review" paragraphs. One said "the 'seconds' condition is the operator's
5-second budget"; `operators_part` read "is the operator's" as the operator's part, and the step the engine writes was
parked as "Your turn" with a walkthrough telling the operator to type the design into a notes app. The fixture is that
step as stored.
"""
from __future__ import annotations

import json
import pathlib

from app.modules import decision_pause as dp
from app.modules import operator_steps as ops

T2 = json.loads((pathlib.Path(__file__).parent / "fixtures" / "reviewed_design_step_2026_12_25.json").read_text())
WHEN = "2026-12-25T21:02:28+00:00"


def test_the_live_reviewed_design_step_is_the_engines():
    assert T2["prompt_template"].count(f"{dp.REVIEW_HEAD} 2026-12-25 of ") == 6
    assert ops.operators_part(T2) == ""
    assert not ops.is_wholly_operators(T2)


def test_the_live_step_without_this_fix_named_the_review_sentence():
    # what the classifier reads once the reviews are counted as the step's own words
    assert "is the operator's 5-second budget" not in ops.own_text(T2["prompt_template"])
    hits = [s for s in ops._SENTENCE_RE.findall(T2["prompt_template"]) if ops._OPERATORS_RE.search(s)]
    assert any("is the operator's 5-second budget" in s for s in hits)


def test_a_step_whose_own_text_hands_work_to_the_operator_still_does_after_a_review():
    step = "Approve the advertised route in the Tailscale admin console. Approving it is the operator's.\n\nDone when " \
           "`tailscale status` lists the route."
    reviewed = dp.with_review(step, "The engine's check read 0 routes; is the operator's console the right one?", WHEN)
    node = {"tool": "LLM", "prompt_template": reviewed}
    assert "admin console" in ops.operators_part(node)
    assert "check read 0" not in ops.operators_part(node)
    assert ops.own_text(reviewed) == step


def test_reviews_before_done_when_and_at_the_end_are_both_left_out():
    step = "Write Part 1 of the design."
    twice = dp.with_review(dp.with_review(step + "\n\nDone when Part 1 is written.", "a is the operator's", WHEN),
                           "b is the operator's\n\nsecond paragraph is the operator's", WHEN)
    assert ops.own_text(twice) == step + "\n\nDone when Part 1 is written."
    at_end = dp.with_review(step, "c is the operator's", WHEN)
    assert ops.own_text(at_end) == step
    assert ops.operators_part({"tool": "LLM", "prompt_template": at_end}) == ""


def test_text_that_only_mentions_a_review_is_kept():
    body = "Read the Operator review notes in the wiki.\n\nOperator reviews are kept for a year."
    assert ops.own_text(body) == body
