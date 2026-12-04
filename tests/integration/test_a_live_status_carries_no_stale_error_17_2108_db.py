"""§17.2108 — a job that leaves failed/blocked/cancelled for a live status carries no stale error_summary.

Production code on the real schema (the test database): ``job_state.transition`` and two of the raw status writes
the ratchet still allows (``resume_cancelled_job``, ``_flip_job_completed``). Several jobs per case; each clear is
checked with its correct miss (a move into a failure status keeps the text, a caller's own summary wins).
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.modules.job_state import transition

pytestmark = pytest.mark.asyncio

STALE = "[role=model_general provider=ollama] the model account's usage limit is reached (m:cloud): HTTP 429"


async def _with_error(db, insert_job, status, err=STALE):
    jid = await insert_job(status=status)
    await db.execute(text("UPDATE jobs SET error_summary = :e WHERE id = :j"), {"e": err, "j": jid})
    await db.commit()
    return jid


async def _row(db, jid):
    db.expunge_all()
    return dict((await db.execute(text("SELECT status, error_summary FROM jobs WHERE id = :j"),
                                  {"j": jid})).mappings().first())


async def test_leaving_a_failure_for_a_live_status_clears_the_error(db_session, insert_job):
    cases = [("blocked", "awaiting_decision"), ("blocked", "executing"), ("failed", "assisted_executing"),
             ("cancelled", "planning"), ("blocked", "completed")]
    jids = [await _with_error(db_session, insert_job, frm) for frm, _ in cases]
    for jid, (frm, to) in zip(jids, cases, strict=True):
        assert await transition(db_session, jid, to=to, allow_terminal=True, reason="t") == frm
    await db_session.commit()
    for jid, (_, to) in zip(jids, cases, strict=True):
        assert await _row(db_session, jid) == {"status": to, "error_summary": None}


async def test_a_move_into_a_failure_status_keeps_the_text_and_a_callers_summary_wins(db_session, insert_job):
    keep_a = await _with_error(db_session, insert_job, "executing", "an earlier failure")
    keep_b = await _with_error(db_session, insert_job, "blocked")
    given = await _with_error(db_session, insert_job, "blocked")
    revise = await _with_error(db_session, insert_job, "failed")
    assert await transition(db_session, keep_a, to="blocked") == "executing"
    assert await transition(db_session, keep_b, to="failed") == "blocked"
    assert await transition(db_session, given, to="awaiting_decision",
                            set_columns={"error_summary": "waiting on the operator's keys"}) == "blocked"
    assert await transition(db_session, revise, to="refining", allow_terminal=True,
                            set_columns={"error_summary": None}) == "failed"
    await db_session.commit()
    assert await _row(db_session, keep_a) == {"status": "blocked", "error_summary": "an earlier failure"}
    assert await _row(db_session, keep_b) == {"status": "failed", "error_summary": STALE}
    assert await _row(db_session, given) == {"status": "awaiting_decision",
                                             "error_summary": "waiting on the operator's keys"}
    assert await _row(db_session, revise) == {"status": "refining", "error_summary": None}


async def test_the_raw_live_writes_clear_it_too(db_session, insert_job):
    from uuid import UUID

    from app.modules.execution_agent import _flip_job_completed
    from app.modules.execution_handler import resume_cancelled_job

    resumed = await _with_error(db_session, insert_job, "cancelled", "Assist session abandoned")
    finished = await _with_error(db_session, insert_job, "blocked")
    untouched = await _with_error(db_session, insert_job, "failed")      # the miss: both guards refuse it
    assert (await resume_cancelled_job(UUID(resumed), db_session))["outcome"] == "resumed"
    assert await _flip_job_completed(db_session, finished) is True
    await db_session.commit()                    # the caller owns the commit; the refused resume below rolls back
    assert (await resume_cancelled_job(UUID(untouched), db_session))["outcome"] == "wrong_status"
    assert await _flip_job_completed(db_session, untouched) is False
    await db_session.commit()
    assert await _row(db_session, resumed) == {"status": "executing", "error_summary": None}
    assert await _row(db_session, finished) == {"status": "completed", "error_summary": None}
    assert await _row(db_session, untouched) == {"status": "failed", "error_summary": STALE}


async def test_an_umbrella_rollup_clears_only_when_it_does_not_fail(db_session, insert_job):
    """decomposition's raw finalize binds the target status (`:s`): completed clears, failed keeps."""
    from app.modules.decomposition import _rollup_umbrella

    async def _umbrella(child_statuses):
        u = await _with_error(db_session, insert_job, "aggregating", "a component timed out earlier")
        for st in child_statuses:
            c = await insert_job(status=st)
            await db_session.execute(text("UPDATE jobs SET parent_job_id = :u WHERE id = :c"), {"u": u, "c": c})
        await db_session.commit()
        return u

    done = await _umbrella(["completed", "failed", "completed"])
    lost = await _umbrella(["failed", "cancelled"])
    for u in (done, lost):
        await _rollup_umbrella(db_session, u)
        await db_session.commit()
    assert await _row(db_session, done) == {"status": "completed", "error_summary": None}
    assert await _row(db_session, lost) == {"status": "failed", "error_summary": "a component timed out earlier"}
