"""§17.3670 — a step carrying an operator review of its finished work is given that work to revise, whatever wrote
the review; and the work given back is a finished output, never a refused attempt.

Live (job 62bcf026 T7, 2026-12-26): a review of T7's code asked for one rule (R9) to change and "keep everything else
as it is". T7 had not been sent back from an approval, so §17.3600 did not give it its code: it wrote the module from
nothing (rules returning strings, `check_consistency` gone) and failed its own tests three times. Its newest reset
pre-image with an output was by then the third refused draft, not the approved module (edit 2521).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import decision_pause as dp
from app.modules import operator_steps

WHEN = "2026-12-26T11:18:33Z"
T7_BRIEF = ("One self-contained program, CPU-only, no network, no GPU, no quantum hardware. Implements the algorithm "
            "exactly as the design doc states. Exports a callable inference API the harness imports.")
CODE_REVIEW = ("Operator review 2026-12-26 of the code: fix these in the engine module, keep everything else:\n"
               "1. R10 treats any negative temperature as impossible, so it removes Q4's correct answer.")


def test_a_review_of_the_code_written_on_the_step_is_a_review():
    assert dp.was_reviewed(T7_BRIEF + "\n\n" + CODE_REVIEW)
    assert dp.was_reviewed(T7_BRIEF + "\n\nOperator review 2026-12-26 of the code (second review): R9 compares "
                           "dimensions, not unit strings.")
    sent = dp.with_review("Write Part 1.", "keep Q1", WHEN, of=dp.SENT_BACK_OF.format("T6"))
    assert dp.was_reviewed(sent) and dp.was_sent_back(sent)          # a send-back is one too


def test_a_redraft_of_a_drafted_block_or_a_plain_step_is_not():
    assert not dp.was_reviewed(dp.with_review("Write the module.", "rename the class", WHEN))
    assert not dp.was_reviewed(T7_BRIEF)
    assert not dp.was_reviewed("The operator review happens at T6 of the plan: they may send it back.")


def test_the_review_is_still_the_operators_and_not_the_steps_own_text():
    # §17.3590 strips the same paragraphs from the step's own text: the two readings agree on what a review is
    assert CODE_REVIEW not in operator_steps.own_text(T7_BRIEF + "\n\n" + CODE_REVIEW)


@pytest.mark.asyncio
async def test_the_work_given_back_is_a_finished_output_only():
    db = MagicMock()
    res = MagicMock()
    res.scalar.return_value = "# engine.py\nRULES = [R1]"
    db.execute = AsyncMock(return_value=res)
    await dp.reviewed_draft(db, "62bcf026-0bc2-4ade-817f-f0765c48930a", "T7")
    sql = " ".join(db.execute.await_args.args[0].text.split())
    assert "before->>'status' = 'done'" in sql and "op = 'reset'" in sql


@pytest.mark.asyncio
async def test_the_step_with_a_code_review_gets_its_code_and_is_told_to_keep_its_interface():
    with patch("app.database.async_session") as sess, \
         patch.object(dp, "named_version", AsyncMock(return_value="")), \
         patch.object(dp, "reviewed_draft", AsyncMock(return_value="# engine.py\ndef check_consistency(qs): ...")):
        sess.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
        sess.return_value.__aexit__ = AsyncMock(return_value=False)
        block = await dp.reviewed_draft_grounding("62bcf026-0bc2-4ade-817f-f0765c48930a", "T7",
                                                  T7_BRIEF + "\n\n" + CODE_REVIEW)
        plain = await dp.reviewed_draft_grounding("62bcf026-0bc2-4ade-817f-f0765c48930a", "T7", T7_BRIEF)
    assert "def check_consistency(qs)" in block and "Revise THIS draft" in block
    assert "same names, signatures, return values and tests" in block
    assert "sent back from an approval" not in block
    assert plain == ""
