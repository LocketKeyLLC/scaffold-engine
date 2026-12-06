"""§17.2206–2208 — every job and node status change is a `job_events` row carrying its reason.

Production code on the real schema (the test database, alembic head): `job_state.transition`, the operator cancel
(`cancel_active_job`), a raw writer the ratchet still allows (`resume_cancelled_job`, the reaper's planning cancel),
`skip_node`, the assist replan drop (`apply_note_replan`) and a raw node skip that gives no reason. Several jobs and
several nodes per case; each scoping rule is shown with its miss (a reason never leaks onto a later change).
"""
from __future__ import annotations

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.database import async_session
from app.modules.job_state import UNRECORDED_SKIP_REASON, transition

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _drop_skip_edits(tracked_jobs):
    """`dag_node_edits` has no foreign key to `jobs`; job_events cascades with the job."""
    yield
    if tracked_jobs:
        async with async_session() as s:
            await s.execute(text("DELETE FROM dag_node_edits WHERE job_id = ANY(CAST(:ids AS uuid[]))"),
                            {"ids": list(tracked_jobs)})
            await s.commit()


async def _events(db, jid, node_key=None):
    db.expunge_all()
    rows = (await db.execute(text(
        "SELECT node_key, from_status, to_status, reason, superseded_by FROM job_events "
        "WHERE job_id = :j AND node_key IS NOT DISTINCT FROM :k ORDER BY id"), {"j": jid, "k": node_key})).all()
    return [tuple(r) for r in rows]


async def _seed(db, jid, keys, status="pending"):
    for i, k in enumerate(keys):
        await db.execute(text("""
            INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool,
                                   prompt_template)
            VALUES (:j, :k, :t, 'task', :s, '{}', :o, 'LLM', :p)"""),
            {"j": jid, "k": k, "t": f"step {k}", "s": status, "o": i, "p": f"do {k}"})
    await db.commit()


async def test_transitions_are_recorded_with_their_reasons_and_a_reason_never_outlives_its_change(
        db_session, insert_job):
    a = await insert_job(status="planning")
    b = await insert_job(status="planning")
    assert await transition(db_session, a, to="executing", reason="dag_generated") == "planning"
    assert await transition(db_session, a, to="running", reason="execute_all") == "executing"
    assert await transition(db_session, b, to="failed", reason="",
                            set_columns={"error_summary": "DAG persistence failed: boom"}) == "planning"
    await db_session.commit()
    # a raw writer that gives no reason: the change is recorded, with NO reason (not "execute_all")
    await db_session.execute(text("UPDATE jobs SET status = 'executing' WHERE id = :j"), {"j": a})
    await db_session.commit()
    assert await _events(db_session, a) == [
        (None, None, "planning", "created", None),
        (None, "planning", "executing", "dag_generated", None),
        (None, "executing", "running", "execute_all", None),
        (None, "running", "executing", None, None),
    ]
    # a failure with no reason given takes its error_summary (§17.2108: for failed it IS the reason)
    assert (await _events(db_session, b))[-1] == (None, "planning", "failed", "DAG persistence failed: boom", None)
    st = (await db_session.execute(text("SELECT status_reason FROM jobs WHERE id = :j"), {"j": a})).scalar()
    assert st is None


async def test_a_cancel_records_why_and_what_replaced_it(db_session, insert_job):
    from app.modules.execution_handler import OPERATOR_CANCEL_REASON, cancel_active_job, resume_cancelled_job

    old, plain, done = (await insert_job(status="executing"), await insert_job(status="blocked"),
                        await insert_job(status="completed"))
    new = str(uuid4())
    out = await cancel_active_job(UUID(old), db_session, reason="re-planned as a new job", superseded_by=new)
    assert out["outcome"] == "cancelled"
    assert (await cancel_active_job(UUID(plain), db_session))["outcome"] == "cancelled"
    assert (await cancel_active_job(UUID(done), db_session))["outcome"] == "wrong_status"   # the miss
    assert (await _events(db_session, old))[-1] == (None, "executing", "cancelled", "re-planned as a new job", new)
    assert (await _events(db_session, plain))[-1] == (None, "blocked", "cancelled", OPERATOR_CANCEL_REASON, None)
    assert [e[2] for e in await _events(db_session, done)] == ["completed"]
    row = (await db_session.execute(text("SELECT status_reason, superseded_by FROM jobs WHERE id = :j"),
                                    {"j": old})).one()
    assert tuple(row) == ("re-planned as a new job", new)
    # resumed: the cancel's reason and replacement belong to the cancel, not to the job's next status
    assert (await resume_cancelled_job(UUID(old), db_session))["outcome"] == "resumed"
    row = (await db_session.execute(text("SELECT status, status_reason, superseded_by FROM jobs WHERE id = :j"),
                                    {"j": old})).one()
    assert tuple(row) == ("executing", None, None)
    assert (await _events(db_session, old))[-1] == (None, "cancelled", "executing", None, None)


async def test_the_reapers_raw_cancel_carries_its_error_summary(db_session, insert_job):
    from app.modules.cleanup import _REAP_PLANNING_SQL

    stale, other = await insert_job(status="planning"), await insert_job(status="executing")
    # threshold 0: a planning job inserted before this transaction is stale; the executing one is the miss. The
    # production statement, narrowed to this test's two jobs so no other test's planning job is reaped.
    assert _REAP_PLANNING_SQL.rstrip().endswith("RETURNING id")
    narrowed = _REAP_PLANNING_SQL.rstrip().removesuffix("RETURNING id") + " AND id IN (:a, :b) RETURNING id"
    await db_session.execute(text(narrowed), {"threshold_min": 0, "a": stale, "b": other})
    await db_session.commit()
    ev = await _events(db_session, stale)
    assert ev[-1][1:4] == ("planning", "cancelled", "Stale planning state — exceeded planning_stale_minutes")
    assert [e[2] for e in await _events(db_session, other)] == ["executing"]


async def test_every_node_skip_carries_a_reason_and_a_reasonless_one_is_labelled(db_session, insert_job):
    from app.modules import execution_agent as ea
    from app.modules.assist_replan import apply_note_replan

    jid = await insert_job(status="executing")
    await _seed(db_session, jid, ["T1", "T2", "T3", "T4", "T5"])
    res = await ea.skip_node(jid, "T1", db_session, reason="the unit is already installed", by="tester")
    assert res["status"] == "skipped", res
    out = await apply_note_replan(db=db_session, session_id=str(uuid4()), job_id=jid, proposals=[
        {"node_key": "T2", "action": "drop", "proposed_change": "Duplicate of T5 (same work) — drop the redundant step",
         "superseded_by": "T5"},
        {"node_key": "T3", "action": "drop", "proposed_change": "The operator removed the GPU, so nothing to map"},
    ])
    assert sorted(out["dropped"]) == ["T2", "T3"]
    await db_session.commit()
    # a raw writer that names no reason: the row says so instead of staying silent
    await db_session.execute(text("UPDATE dag_nodes SET status = 'skipped' WHERE job_id = :j AND node_key = 'T4'"),
                             {"j": jid})
    # a node that only starts running: no reason invented, and none carried from an earlier change
    await db_session.execute(text("UPDATE dag_nodes SET status = 'running' WHERE job_id = :j AND node_key = 'T5'"),
                             {"j": jid})
    await db_session.commit()
    assert (await _events(db_session, jid, "T1"))[-1] == (
        "T1", "pending", "skipped", "skipped by tester: the unit is already installed", None)
    assert (await _events(db_session, jid, "T2"))[-1] == (
        "T2", "pending", "skipped", "dropped from the plan: Duplicate of T5 (same work) — drop the redundant step",
        "T5")
    assert (await _events(db_session, jid, "T3"))[-1] == (
        "T3", "pending", "skipped", "dropped from the plan: The operator removed the GPU, so nothing to map", None)
    assert (await _events(db_session, jid, "T4"))[-1] == ("T4", "pending", "skipped", UNRECORDED_SKIP_REASON, None)
    assert (await _events(db_session, jid, "T5")) == [("T5", "pending", "running", None, None)]
