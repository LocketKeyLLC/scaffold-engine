"""§17.2149 — cursor moves on one assist session serialize on the session row.

Production code on the real schema, two real connections, the race forced
deterministically: the first caller is held inside its transaction (its
commit is gated) while the second runs.

- two concurrent ``/next``: both passed the in-flight check and SKIP LOCKED
  handed the second caller the NEXT step — two steps presented;
- a goto racing a commit of the same step: the goto's unguarded UPDATE waited
  on the row, then put the COMMITTED step back to 'presented'.
"""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.database import async_session
from app.modules import assist_agent

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def two_ready_steps(insert_job):
    """A job with two independent steps (no deps) and an assist session on it."""
    job_id = await insert_job(status="planning", title="session lock §17.2149",
                              refined_brief={"description": "lock test", "goals": ["g"]})
    async with async_session() as db:
        for nk, order in (("T1", 1), ("T2", 2), ("T3", 3)):
            await db.execute(text("""
                INSERT INTO dag_nodes (job_id, node_key, title, depends_on, execution_order,
                                       prompt_template, tool, domain)
                VALUES (:jid, :nk, :nk, '{}', :ord, 'p', 'LLM', 'eng')
            """), {"jid": job_id, "nk": nk, "ord": order})
        await db.commit()
        out = await assist_agent.start_assist_session(job_id=job_id, replan_policy="disabled", db=db)
    return out["session_id"]


def _gate_commit(db):
    """Hold ``db``'s next commit until released; returns (entered, release)."""
    entered, release = asyncio.Event(), asyncio.Event()
    orig = db.commit

    async def _held():
        db.commit = orig
        entered.set()
        await release.wait()
        await orig()
    db.commit = _held
    return entered, release


async def _statuses(sid):
    async with async_session() as db:
        rows = (await db.execute(text("SELECT node_key, status FROM assist_steps WHERE session_id = :s"),
                                 {"s": sid})).mappings().all()
    return {r["node_key"]: r["status"] for r in rows}


async def test_two_concurrent_next_calls_present_one_step(two_ready_steps):
    sid = two_ready_steps
    async with async_session() as a, async_session() as b:
        entered, release = _gate_commit(a)
        ta = asyncio.create_task(assist_agent.get_next_step(session_id=sid, db=a))
        await asyncio.wait_for(entered.wait(), 10)          # A has claimed T1, not yet committed
        tb = asyncio.create_task(assist_agent.get_next_step(session_id=sid, db=b))
        await asyncio.sleep(0.5)                            # B runs (pre-fix: claims T2 here)
        release.set()
        ra, rb = await asyncio.wait_for(asyncio.gather(ta, tb), 20)
    st = await _statuses(sid)
    assert [k for k, v in st.items() if v == "presented"] == ["T1"], st
    assert ra["node_key"] == rb["node_key"] == "T1"


async def test_a_goto_racing_a_commit_never_un_commits_the_step(two_ready_steps):
    sid = two_ready_steps
    async with async_session() as db:
        assert (await assist_agent.get_next_step(session_id=sid, db=db))["node_key"] == "T1"
    async with async_session() as a, async_session() as b:
        entered, release = _gate_commit(a)
        ta = asyncio.create_task(assist_agent.submit_step(
            session_id=sid, node_key="T1", evidence="it ran: ok", action="submit", db=a))
        await asyncio.wait_for(entered.wait(), 10)          # T1 committed inside A's open transaction
        tb = asyncio.create_task(assist_agent.goto_step(session_id=sid, node_key="T1", db=b))
        await asyncio.sleep(0.5)
        release.set()
        _, rb = await asyncio.wait_for(asyncio.gather(ta, tb), 20)
    st = await _statuses(sid)
    assert st["T1"] == "committed", st
    assert rb["ok"] is False and rb["reason"] == "terminal_step"
    # and the other direction still works: a goto to a live step is not refused
    async with async_session() as db:
        assert (await assist_agent.goto_step(session_id=sid, node_key="T3", db=db))["ok"] is True
    st = await _statuses(sid)
    assert [k for k, v in st.items() if v == "presented"] == ["T3"], st
