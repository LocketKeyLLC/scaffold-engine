"""§17.4160 — on real rows: an input's lines new since the version the draft read (its newest finished version when
the draft finished), for the writer (`changed_input_lines`) and the reviewer (`changed_inputs_since_version`)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.decision_pause import changed_input_lines, changed_inputs_since_version, changed_since_draft

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]


def _at(hours_ago: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours_ago)


async def _job(jid: str, t12_now: str) -> None:
    async with async_session() as db:
        for key, deps, out, done in (("T12", [], t12_now, 1), ("T13", ["T12"], "", None)):
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool, "
                "prompt_template, output_text, completed_at) VALUES (:j, :k, :k, 'task', :st, :d, 1, 'LLM', 'p', :o, "
                ":c)"), {"j": jid, "k": key, "st": "done" if done else "pending", "d": deps, "o": out or None,
                         "c": _at(done) if done else None})
        await db.commit()


async def _pre_image(jid: str, key: str, output: str, done_hours_ago: float) -> None:
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by) VALUES (:j, :k, 'reset', "
            "CAST(:b AS jsonb), '{\"status\": \"pending\"}', 'operator')"),
            {"j": jid, "k": key, "b": json.dumps({"status": "done", "output_text": output,
                                                  "completed_at": _at(done_hours_ago).isoformat()})})
        await db.commit()


@pytest.mark.asyncio
async def test_the_lines_new_since_the_version_the_draft_read(insert_job):
    jid = await insert_job(status="running")
    await _job(jid, "Run on 2027-01-01\n1. cli ok\n2. report ok\n3. harness ok\nResult: all 3 commands exited 0.")
    await _pre_image(jid, "T12", "Run undated\n1. cli ok\n2. report ok\nResult: both exited 0.", 5)
    await _pre_image(jid, "T12", "an older record", 9)                         # before it: not what the draft read
    await _pre_image(jid, "T13", "draft: smoke test, 2026-12-27", 3)         # the draft, written after the 5h one
    want = ["Run on 2027-01-01", "3. harness ok", "Result: all 3 commands exited 0."]
    async with async_session() as db:
        changed, _ = await changed_since_draft(db, jid, "T13", named=False)
        assert [k for k, _ in changed] == ["T12"]
        assert await changed_input_lines(db, jid, "T13", changed, named=False) == [("T12", "T12", want)]
    assert await changed_inputs_since_version(jid, "T13") == [("T12", "T12", want)]


@pytest.mark.asyncio
async def test_no_earlier_version_or_no_draft_is_nothing(insert_job):
    jid = await insert_job(status="running")
    await _job(jid, "Run on 2027-01-01")
    await _pre_image(jid, "T13", "draft", 3)                                  # T12 never finished before the draft
    assert await changed_inputs_since_version(jid, "T13") == []
    jid2 = await insert_job(status="running")
    await _job(jid2, "Run on 2027-01-01")
    assert await changed_inputs_since_version(jid2, "T13") == []             # no draft at all
