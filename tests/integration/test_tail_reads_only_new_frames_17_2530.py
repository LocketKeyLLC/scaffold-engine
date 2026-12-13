"""§17.2530 — the tail reads only the frames it has not sent, sliced by the database.

Proven on the real row: the JSONB slice (`jsonb_array_elements … WITH ORDINALITY
… WHERE i > :sent`) must return exactly the unsent frames, in order, across
polls while the run is still appending."""
from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import text

from app.database import async_session

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.timeout(900)]


async def test_a_tail_replays_then_follows_without_repeats(tracked_jobs):
    from app.modules import assist_agent, assist_turn
    jid = str(uuid.uuid4())
    tracked_jobs.append(jid)
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status, input_text, job_type) "
                              "VALUES (:j, '§17.2530 tail', 'awaiting_assist', 'x', 'legacy')"), {"j": jid})
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id,node_key,title,description,node_type,status,depends_on,"
            "execution_order,tool,prompt_template) VALUES (:j,'T1','T1','T1','task','pending','{}',0,'LLM','T1')"),
            {"j": jid})
        await db.commit()
        sess = await assist_agent.start_assist_session(job_id=jid, db=db)
        sid = str(sess.get("session_id") or sess.get("id"))
        first = [{"e": "assist_turn_status", "d": {"text": f"s{i}"}} for i in range(3)]
        rid = str((await db.execute(text(
            "INSERT INTO assist_turn_runs (session_id, frames) VALUES (:s, CAST(:f AS jsonb)) RETURNING id"),
            {"s": sid, "f": json.dumps(first)})).scalar())
        await db.commit()

    async def append_then_finish():
        await asyncio.sleep(1.0)
        async with async_session() as db:
            more = [{"e": "assist_turn_status", "d": {"text": "s3"}}, {"e": "assist_turn_done", "d": {"handled": "x"}}]
            await db.execute(text("UPDATE assist_turn_runs SET frames = frames || CAST(:f AS jsonb), "
                                  "status = 'done' WHERE id = :r"), {"r": rid, "f": json.dumps(more)})
            await db.commit()

    writer = asyncio.create_task(append_then_finish())
    out = [ev async for ev in assist_turn.tail_turn_run(rid, session_id=sid)]
    await writer
    texts = [d.get("text") for n, d in out if n == "assist_turn_status"]
    assert texts == ["s0", "s1", "s2", "s3"], texts
    assert [n for n, _ in out][-1] == "assist_turn_done"
