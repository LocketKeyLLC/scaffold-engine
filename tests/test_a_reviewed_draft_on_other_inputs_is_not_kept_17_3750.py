"""§17.3750 — a reviewed draft written on other inputs than the step reads now is not handed back to "keep".

Live (job 62bcf026 T9 "Implement benchmark harness", 2026-12-26 18:48 UTC): T9 was reset to rebuild on the whole task
set (§17.3730) and T7's fixed engine. Its prompt carried all 20 approved questions AND the reviewed draft ("Revise THIS
draft … keep everything else as it is"), written at 15:05 when T5 reached it cut in the middle -- and the new harness
kept the draft's twelve invented questions word for word (Q13's key letter still pointing at 15 Ω). The draft's run
read inputs 9379df10…, the new run ee66fda8…: the engine had the fact and attached the draft anyway.

Real rows (the live fingerprints and the live draft); only the session is the test database's.
"""
from __future__ import annotations

import inspect
import json
import pathlib
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from app.modules import decision_pause as dp
from app.modules import execution_agent as ea

DRAFT = (pathlib.Path(__file__).parent / "fixtures" / "t9_harness_invented_questions_2026_12_26.txt").read_text()
STEP = ("Runs new method and baseline over the identical fixed task set.\n\nOperator review 2026-12-26 of the code: "
        "fix these in the harness, keep everything else:\n1. Scores must come from qwen3:4b …")
WAS, NOW = "9379df105921d03f10769119859bd691", "ee66fda8a45ef9c8e24ff213e9c24f8d"


async def _seed(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
        nid = (await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, status, tool, execution_order, prompt_template) "
            "VALUES (:j, 'T9', 'Implement benchmark harness', 'running', 'CodeGen', 0, :p) RETURNING id"),
            {"j": jid, "p": STEP})).scalar()
        for when, sig in ((datetime(2026, 12, 26, 2, 13, 4, tzinfo=timezone.utc), "2c6ed4072073139dc21118b99d7fa242"),
                          (datetime(2026, 12, 26, 15, 5, 25, tzinfo=timezone.utc), WAS)):
            await db.execute(text(
                "INSERT INTO execution_logs (job_id, node_id, log_level, message, details, created_at) "
                "VALUES (:j, :n, 'info', 'Node ''Implement benchmark harness'' -> done', CAST(:d AS JSONB), :t)"), {"j": jid, "n": nid, "d": json.dumps({"inputs": sig}), "t": when})
        await db.execute(text(
            "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by, created_at) "
            "VALUES (:j, 'T9', 'reset', CAST(:b AS JSONB), '{}'::jsonb, 'admin', :t)"),
            {"j": jid, "b": json.dumps({"status": "done", "output_text": DRAFT}),
             "t": datetime(2026, 12, 26, 18, 44, 26, tzinfo=timezone.utc)})
        await db.commit()


async def _drop(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


@pytest.mark.integration
async def test_a_draft_written_on_other_inputs_is_not_attached():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        assert await dp.reviewed_draft_grounding(jid, "T9", STEP, inputs=NOW) == ""
    finally:
        await _drop(jid)


@pytest.mark.integration
async def test_a_draft_written_on_the_same_inputs_is_still_revised():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        block = await dp.reviewed_draft_grounding(jid, "T9", STEP, inputs=WAS)
        assert "Revise THIS draft" in block and "# harness.py" in block
        from app.database import async_session
        async with async_session() as db:
            assert await dp.reviewed_draft_inputs(db, jid, "T9") == WAS        # the run before the reset, not 02:13
    finally:
        await _drop(jid)


def test_the_executor_passes_the_steps_fingerprint():
    src = inspect.getsource(ea)
    i = src.index('inputs=str(node_snapshot.get("inputs_sig") or ""), tool=tool_lower)]))')   # §17.3810 — and its tool
    assert src.index("await _mark_inputs(job_id, str(node_id), node_key, node_snapshot, upstream_outputs)") < i
