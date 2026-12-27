"""§17.3930 — a step run again while the steps built on it are kept keeps the headings they cite; it never reads them.

Live (job 62bcf026, 2026-12-27 20:58): T13 (the test record) was reset with T14, T15 and T16 kept. As a report step it
read every settled step (§17.1653) -- T14, T15 and T16 too, all built on it, T16 quoting T13 itself -- so when T15 had
changed, T13's input fingerprint differed and its reviewed draft was dropped (§17.3750, "reviewed_draft_on_other_inputs
… was=5aeb5c11… now=52dc9207…"). Written again from its brief, the record kept every number but came back under new
headings ("## Smoke test record (appended)" for "## Part 3 — Test Record …", no §3.1 or §3.2), while the kept steps
cite "T13 §3.2" five times.

Real texts (T13 before and after the rerun) and the live timings; only the session is the test database's.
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

FIX = pathlib.Path(__file__).parent / "fixtures"
CITED = (FIX / "doc_t13_2026_12_27.txt").read_text()                     # the version T14–T16 read
RERUN = (FIX / "t13_rerun_new_headings_2026_12_27.txt").read_text()      # the rerun's, new headings
UTC = timezone.utc


async def _seed(jid: str, *, downstream_done: bool = True) -> None:
    from app.database import async_session
    plan = [("T2", [], "done", datetime(2026, 12, 25, 3, 0, tzinfo=UTC)),
            ("T12", ["T2"], "skipped", None),
            ("T13", ["T12"], "pending", None),
            ("T14", ["T13"], "done" if downstream_done else "pending", datetime(2026, 12, 27, 15, 10, 59, tzinfo=UTC)),
            ("T15", ["T14"], "done" if downstream_done else "pending", datetime(2026, 12, 27, 20, 21, 22, tzinfo=UTC)),
            ("T16", ["T15"], "done" if downstream_done else "pending", datetime(2026, 12, 27, 17, 25, 20, tzinfo=UTC))]
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
        for i, (k, deps, st, done_at) in enumerate(plan):
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, status, tool, execution_order, depends_on, "
                "output_text, completed_at) VALUES (:j, :k, :k, :s, 'LLM', :o, :d, :out, :c)"),
                {"j": jid, "k": k, "s": st, "o": i, "d": deps, "out": f"output of {k}", "c": done_at})
        # the reset before the rerun saved CITED (with its output-less twin row); the reset after it saved RERUN
        for when, before in ((datetime(2026, 12, 27, 20, 58, 57, tzinfo=UTC), {"status": "done", "output_text": CITED}),
                             (datetime(2026, 12, 27, 20, 58, 57, tzinfo=UTC), {"status": "done"}),
                             (datetime(2026, 12, 27, 21, 30, 0, tzinfo=UTC), {"status": "done", "output_text": RERUN})):
            await db.execute(text(
                "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by, created_at) "
                "VALUES (:j, 'T13', 'reset', CAST(:b AS JSONB), '{}'::jsonb, 'admin', :t)"),
                {"j": jid, "b": json.dumps(before), "t": when})
        await db.commit()


async def _drop(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM dag_node_edits WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


@pytest.mark.integration
async def test_the_rerun_is_given_the_headings_its_kept_steps_read():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        block = await dp.cited_outline_grounding(jid, "T13")
        assert "## Part 3 — Test Record: Smoke Test and Measured Run" in block
        assert block.index("### 3.1 Smoke test, 2026-12-27") < block.index("### 3.2 Measured run, 2026-12-27")
        assert "Smoke test record (appended)" not in block                  # not the rerun's own headings
        assert "Use exactly these headings" in block
    finally:
        await _drop(jid)


@pytest.mark.integration
async def test_no_block_when_nothing_finished_is_built_on_the_step():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid, downstream_done=False)
        assert await dp.cited_outline_grounding(jid, "T13") == ""
    finally:
        await _drop(jid)


@pytest.mark.integration
async def test_a_report_step_does_not_read_the_steps_built_on_it():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        from app.database import async_session
        async with async_session() as db:
            assert await ea._settled_keys(db, jid, "T13") == ["T2", "T12"]
            assert await ea._settled_keys(db, jid, "T16") == ["T2", "T12", "T14", "T15"]   # a last step reads all
    finally:
        await _drop(jid)


def test_the_executor_attaches_the_headings_before_the_prompt_is_assembled():
    # through the one draft-grounding call the executor already makes, before the prompt is assembled
    assert "await cited_outline_grounding(job_id, node_key)" in inspect.getsource(dp.reviewed_draft_grounding)
    src = inspect.getsource(ea)
    assert src.index("await _dp.reviewed_draft_grounding(") < src.index(
        "raw_prompt = _task_prompt + \"\".join(_grounding_blocks)")


@pytest.mark.integration
async def test_the_draft_call_carries_the_headings():
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        block = await dp.reviewed_draft_grounding(jid, "T13", "Append the smoke test record. Text only.", tool="llm")
        assert "THIS STEP'S HEADINGS" in block and "### 3.2 Measured run, 2026-12-27" in block
    finally:
        await _drop(jid)
