"""§17.3600 — work sent back from an approval is given the draft the operator reviewed, to revise it.

Live (job 62bcf026, T6 rounds 1–8, 2026-12-25): a send-back reset T2–T5 (`_reset_keys` sets `output_text = NULL`), so
each rerun saw its brief plus the accumulated notes and wrote the design from scratch. Round 8's note said "keep the 20
questions, keys and placement exactly as they are"; the rerun had never seen them, replaced all 20 and brought back
errors fixed in earlier rounds. The reset keeps the draft as a pre-image (`dag_node_edits`, op `reset`).
"""
from __future__ import annotations

import inspect
import json
import pathlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import decision_pause as dp
from app.modules import execution_agent as ea

T2 = json.loads((pathlib.Path(__file__).parent / "fixtures" / "reviewed_design_step_2026_12_25.json").read_text())
WHEN = "2026-12-25T21:54:11+00:00"


def test_the_live_sent_back_step_is_recognised():
    assert dp.was_sent_back(T2["prompt_template"])


def test_a_redraft_review_or_a_plain_step_is_not_a_send_back():
    assert not dp.was_sent_back(dp.with_review("Write the module.", "rename the class", WHEN))   # a redraft
    assert not dp.was_sent_back("Write Part 1. The operator reviews it at T6 and may send it back.")
    sent = dp.with_review("Write Part 1.", "keep the questions", WHEN, of=dp.SENT_BACK_OF.format("T6"))
    assert dp.was_sent_back(sent)


@pytest.mark.asyncio
async def test_the_reviewed_draft_is_the_newest_reset_pre_image_that_had_an_output():
    db = MagicMock()
    res = MagicMock()
    res.scalar.return_value = "# Part 1 — round 7"
    db.execute = AsyncMock(return_value=res)
    assert await dp.reviewed_draft(db, "62bcf026-0bc2-4ade-817f-f0765c48930a", "T2") == "# Part 1 — round 7"
    sql = " ".join(db.execute.await_args.args[0].text.split())
    # a reset of a step that had no output (live: T2 reset while parked, edit 2461) must not hide the draft
    assert "op = 'reset'" in sql and "COALESCE(before->>'output_text', '') <> ''" in sql
    assert sql.endswith("ORDER BY id DESC LIMIT 1")
    assert db.execute.await_args.args[1] == {"jid": "62bcf026-0bc2-4ade-817f-f0765c48930a", "nk": "T2"}


@pytest.mark.asyncio
async def test_no_draft_reads_as_empty():
    db = MagicMock()
    res = MagicMock()
    res.scalar.return_value = None
    db.execute = AsyncMock(return_value=res)
    assert await dp.reviewed_draft(db, "62bcf026-0bc2-4ade-817f-f0765c48930a", "T2") == ""


def test_the_block_carries_the_whole_draft_and_says_to_revise_it():
    draft = "Q1 — Carnot efficiency. Key: 50%.\n" * 400        # ~14,000 chars, a real design part's size
    block = dp.reviewed_draft_block(draft)
    assert draft in block
    assert "Revise THIS draft" in block and "keep everything else as it is" in block
    assert "continues for" not in block


def test_an_over_long_draft_says_what_was_left_out():
    draft = "x" * (dp.REVIEWED_DRAFT_CHARS + 500)
    block = dp.reviewed_draft_block(draft)
    assert "continues for 500 more characters" in block
    assert len(block) < dp.REVIEWED_DRAFT_CHARS + 1000


def test_the_executor_attaches_the_draft_to_a_sent_back_step_as_grounding():
    src = inspect.getsource(ea)
    i = src.index("_grounding_blocks.extend(filter(None, [await _dp.reviewed_draft_grounding(\n"
                  "            job_id, node_key, _task_prompt, superseded=bool(node_snapshot.get(\"prior_draft\")),")
    # attached before the prompt is assembled, so it survives the optimizer like every grounding block
    assert i < src.index("raw_prompt = _task_prompt + \"\".join(_grounding_blocks)")


def _session_with(scalar):
    res = MagicMock()
    res.scalar.return_value = scalar
    db = MagicMock()
    db.execute = AsyncMock(return_value=res)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=cm), db


@pytest.mark.asyncio
async def test_the_grounding_is_the_block_for_a_sent_back_step_and_nothing_otherwise():
    factory, db = _session_with("# Part 1 — round 7")
    with patch("app.database.async_session", factory), \
         patch.object(dp, "named_version", AsyncMock(return_value="")), \
         patch.object(dp, "cited_outline_grounding", AsyncMock(return_value="")), \
         patch.object(dp, "changed_since_draft", AsyncMock(return_value=([], 0))), \
         patch.object(dp, "review_changed_lines", AsyncMock(return_value=[])):   # §17.3930/§17.3990/§17.4120 — own queries
        block = await dp.reviewed_draft_grounding("62bcf026-0bc2-4ade-817f-f0765c48930a", "T2", T2["prompt_template"])
        plain = await dp.reviewed_draft_grounding("62bcf026-0bc2-4ade-817f-f0765c48930a", "T2", "Write Part 1.")
    assert "# Part 1 — round 7" in block and "Revise THIS draft" in block
    assert plain == "" and db.execute.await_count == 1             # a step never sent back costs no query


@pytest.mark.asyncio
async def test_an_unreadable_draft_lets_the_step_run_on_its_brief():
    factory = MagicMock(side_effect=RuntimeError("pool exhausted"))
    with patch("app.database.async_session", factory):
        assert await dp.reviewed_draft_grounding("62bcf026-0bc2-4ade-817f-f0765c48930a", "T2",
                                                 T2["prompt_template"]) == ""
