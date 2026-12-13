"""§17.2525 — a pending plan change is applied ONCE, however many 'Apply's arrive.

`apply_pending_replan` read `metadata.pending_replan` with a plain SELECT,
applied it, and cleared the key in a later statement — and /replan/apply runs
outside the one-turn-per-session lock. Two Applies (a double click, an SPA
retry) both read the proposal and both ran `apply_note_replan`: every 'revise'
appended its '[Plan update …]' label twice. Proven here on the real row with
two concurrent connections; a mock cannot show a lock.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.database import async_session

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.timeout(900)]


async def _session_with_pending(tracked_jobs) -> str:
    from app.modules import assist_agent
    jid = str(uuid.uuid4())
    tracked_jobs.append(jid)
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status, input_text, job_type) "
                              "VALUES (:j, '§17.2525 apply once', 'awaiting_assist', 'x', 'legacy')"), {"j": jid})
        for i, k in enumerate(("T1", "T2")):
            await db.execute(text(
                "INSERT INTO dag_nodes (job_id,node_key,title,description,node_type,status,depends_on,"
                "execution_order,tool,prompt_template) VALUES (:j,:k,:k,:k,'task','pending','{}',:o,'LLM',:k)"),
                {"j": jid, "k": k, "o": i})
        await db.commit()
        sess = await assist_agent.start_assist_session(job_id=jid, db=db)
        sid = str(sess.get("session_id") or sess.get("id"))
        pending = {"note_text": "the box has no TPM", "note_kind": "constraint",
                   "proposals": [{"node_key": "T1", "action": "revise", "proposed_change": "use a passphrase"},
                                 {"node_key": "T2", "action": "revise", "proposed_change": "no TPM unlock"}]}
        await db.execute(text("UPDATE assist_sessions SET metadata = COALESCE(metadata,'{}'::jsonb) || CAST(:p AS jsonb) "
                              "WHERE id = :s"), {"s": sid, "p": json.dumps({"pending_replan": pending})})
        await db.commit()
    return sid


async def test_two_concurrent_applies_run_the_replan_once(tracked_jobs):
    from app.modules import assist_notes, assist_replan
    sid = await _session_with_pending(tracked_jobs)
    calls: list[list] = []

    async def slow_apply(**kw):
        calls.append([p["node_key"] for p in kw["proposals"]])
        await asyncio.sleep(0.3)                  # hold the window a read-then-clear left open
        return {"revised": [p["node_key"] for p in kw["proposals"]], "dropped": []}

    async def one():
        async with async_session() as db:
            return await assist_notes.apply_pending_replan(session_id=sid, decision="apply", db=db)

    with patch.object(assist_replan, "apply_note_replan", side_effect=slow_apply):
        a, b = await asyncio.gather(one(), one())
    assert calls == [["T1", "T2"]], calls
    assert sorted([a.get("applied"), b.get("applied")]) == [False, True]
    assert {a.get("reason"), b.get("reason")} >= {"no_pending"}
    async with async_session() as db:
        md = (await db.execute(text("SELECT metadata FROM assist_sessions WHERE id=:s"), {"s": sid})).scalar()
    assert "pending_replan" not in (md or {})


async def test_a_refused_apply_keeps_the_card(tracked_jobs):
    """The claim must not lose a proposal the apply refused (§17.2516's 409): it is put back."""
    from app.modules import assist_notes, assist_replan
    sid = await _session_with_pending(tracked_jobs)
    with patch.object(assist_replan, "apply_note_replan", side_effect=ValueError("unknown proposal action(s)")):
        async with async_session() as db:
            with pytest.raises(ValueError):
                await assist_notes.apply_pending_replan(session_id=sid, decision="apply", db=db)
    async with async_session() as db:
        md = (await db.execute(text("SELECT metadata FROM assist_sessions WHERE id=:s"), {"s": sid})).scalar()
    assert [p["node_key"] for p in md["pending_replan"]["proposals"]] == ["T1", "T2"]
