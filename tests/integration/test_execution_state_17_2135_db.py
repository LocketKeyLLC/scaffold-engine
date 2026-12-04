"""§17.2135–§17.2139 — against real Postgres: a `running` step belongs to the executor that claimed it.

* §17.2135 — the reaper resets a running step by its last heartbeat, not by when it started: a step whose executor
  still beats is left alone however long it runs (this host: NODE_TIMEOUT_SECONDS=86400), one whose executor died is
  reset as before. ``execute_next_node`` beats while it works.
* §17.2136 — ``execute_all_nodes`` starts only a job whose plan is ready to run (``executing`` / ``blocked``): a brief
  awaiting confirmation, an umbrella aggregating, an assist-driven job, a failed or cancelled job is refused 409 and
  left where it is.
* §17.2137 — a worker refused at Phase 1 gives its pre-claimed step back; the frontier's claim takes nothing from a
  job that is not ``running``.
* §17.2138 — a cancel that lands before the run's cleanup still settles the run's running steps.
* §17.2139 — the node editor does not reset a step a live executor holds.

Every check here runs the production statement on the real schema, with a hit and a correct miss.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.config import settings
from app.database import async_session
from app.modules import cleanup
from app.modules import execution_agent as ea
from app.modules import node_editor

pytestmark = pytest.mark.asyncio


async def _job(status: str, tracked: list) -> str:
    async with async_session() as db:
        jid = str((await db.execute(text(
            "INSERT INTO jobs (title, input_text, status, refined_brief) "
            "VALUES ('exec-state test', 'x', :s, CAST(:b AS jsonb)) RETURNING id"),
            {"s": status, "b": json.dumps({"description": "x", "goals": ["g"]})})).scalar_one())
        await db.commit()
    tracked.append(jid)
    return jid


async def _node(job_id: str, key: str, status: str, *, order: int = 0, deps: list[str] | None = None,
                started_ago_s: float | None = None, beat_ago_s: float | None = None) -> None:
    """Insert a step in its state. Timestamps are set at INSERT: the BEFORE UPDATE trigger stamps updated_at on any
    later write, so a backdated heartbeat can only be written this way."""
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, status, execution_order, depends_on, "
            "                       started_at, updated_at) "
            "VALUES (:j, :k, :k, :s, :o, :d, "
            "        CASE WHEN CAST(:sa AS float) IS NULL THEN NULL "
            "             ELSE NOW() - make_interval(secs => CAST(:sa AS float)) END, "
            "        NOW() - make_interval(secs => COALESCE(CAST(:ba AS float), 0)))"),
            {"j": job_id, "k": key, "s": status, "o": order, "d": deps or [],
             "sa": started_ago_s, "ba": beat_ago_s})
        await db.commit()


async def _status(job_id: str, key: str | None = None) -> str:
    async with async_session() as db:
        if key is None:
            return (await db.execute(text("SELECT status FROM jobs WHERE id = :j"), {"j": job_id})).scalar()
        return (await db.execute(text(
            "SELECT status FROM dag_nodes WHERE job_id = :j AND node_key = :k"), {"j": job_id, "k": key})).scalar()


# ── §17.2135 — the reaper reads the heartbeat ────────────────────────────────

async def test_reaper_leaves_a_beating_step_and_resets_a_dead_one(tracked_jobs, monkeypatch):
    monkeypatch.setattr(settings, "node_orphan_threshold_minutes", 30)
    live = await _job("running", tracked_jobs)
    dead = await _job("running", tracked_jobs)
    # both started two hours ago; only `live`'s executor has beaten since
    await _node(live, "L1", "running", started_ago_s=7200, beat_ago_s=20)
    await _node(live, "L2", "running", order=1, started_ago_s=7200, beat_ago_s=90)
    await _node(dead, "D1", "running", started_ago_s=7200, beat_ago_s=7200)
    await _node(dead, "D2", "running", order=1, started_ago_s=3600, beat_ago_s=3600)
    async with async_session() as db:
        await cleanup.reap_stale_jobs(db)
    assert [await _status(live, k) for k in ("L1", "L2")] == ["running", "running"]
    assert [await _status(dead, k) for k in ("D1", "D2")] == ["pending", "pending"]


async def test_execute_next_node_beats_while_it_works(tracked_jobs, monkeypatch):
    from app.modules import node_liveness
    monkeypatch.setattr(node_liveness, "NODE_HEARTBEAT_SECONDS", 0.05)
    jid = await _job("running", tracked_jobs)
    await _node(jid, "B1", "running", started_ago_s=7200, beat_ago_s=7200)
    await _node(jid, "B2", "running", order=1, started_ago_s=7200, beat_ago_s=7200)
    other = await _job("running", tracked_jobs)
    await _node(other, "O1", "running", started_ago_s=7200, beat_ago_s=7200)

    async def _slow_read(db, job_id):          # the step's work, stood in for by a slow first read
        await asyncio.sleep(0.4)
        return None

    with patch.object(ea, "_get_job", _slow_read):
        out = await ea.execute_next_node(jid)
    assert out["status"] == "error"
    assert node_liveness.beating_jobs() == []
    async with async_session() as db:
        ages = dict((await db.execute(text(
            "SELECT node_key, EXTRACT(EPOCH FROM NOW() - updated_at) FROM dag_nodes WHERE job_id IN (:a, :b)"),
            {"a": jid, "b": other})).all())
    assert ages["B1"] < 60 and ages["B2"] < 60, ages        # the worked job's running steps beat
    assert ages["O1"] > 3600, ages                          # another job's do not


# ── §17.2136 — only a plan ready to run is started ───────────────────────────

REFUSED = ("awaiting_confirmation", "refining", "researching", "planning", "aggregating", "awaiting_assist",
           "assisted_executing", "assisted_running", "assisted_paused", "awaiting_decision", "failed", "cancelled")


async def _this_loops_cleanups() -> None:
    """The run's detached cleanup, awaited (only this loop's: a task another test's loop left is not ours to wait)."""
    loop = asyncio.get_running_loop()
    mine = [t for t in list(ea._CLEANUP_TASKS) if t.get_loop() is loop]
    if mine:
        await asyncio.gather(*mine, return_exceptions=True)


async def _drain(gen) -> list[tuple[str, dict]]:
    out = []
    async for chunk in gen:
        ev = data = None
        for ln in chunk.splitlines():
            if ln.startswith("event: "):
                ev = ln[7:]
            elif ln.startswith("data: "):
                data = json.loads(ln[6:])
        if ev:
            out.append((ev, data or {}))
    return out


async def test_execute_all_refuses_a_job_that_is_not_ready_to_run(tracked_jobs, monkeypatch):
    monkeypatch.setattr(settings, "hands_on_assist_gate_enabled", False)
    monkeypatch.setattr(settings, "parallel_execution_enabled", True)
    ran: list[str] = []

    async def _frontier(job_id, **kw):
        ran.append(job_id)
        if False:
            yield ""

    gen_dag = AsyncMock(return_value={"error": "must not plan"})
    jobs = {}
    for st in (*REFUSED, "executing", "blocked"):
        jobs[st] = await _job(st, tracked_jobs)
        if st != "awaiting_confirmation":
            await _node(jobs[st], "T1", "pending")
    with patch.object(ea, "_run_parallel_frontier", _frontier), \
            patch("app.modules.dag_generator.generate_dag", gen_dag):
        for st, jid in jobs.items():
            events = await _drain(ea.execute_all_nodes(jid))
            await _this_loops_cleanups()
            if st in REFUSED:
                assert events and events[-1][0] == "error", (st, events)
                assert events[-1][1].get("http_status") == 409, (st, events)
                assert await _status(jid) == st, st
    gen_dag.assert_not_awaited()
    assert sorted(ran) == sorted([jobs["executing"], jobs["blocked"]])


# ── §17.2137 — a refused worker gives its step back; the claim needs a running job ──

async def test_frontier_claim_takes_nothing_from_a_job_that_is_not_running(tracked_jobs):
    running = await _job("running", tracked_jobs)
    gone = [await _job(st, tracked_jobs) for st in ("cancelled", "failed", "executing")]
    for jid in (running, *gone):
        await _node(jid, "T1", "pending")
        await _node(jid, "T2", "pending", order=1)
    async with async_session() as db:
        got = await ea._claim_ready_nodes_sql(db, running, 5)
        assert sorted(n["node_key"] for n in got) == ["T1", "T2"]
        for jid in gone:
            assert await ea._claim_ready_nodes_sql(db, jid, 5) == [], jid
    for jid in gone:
        assert [await _status(jid, k) for k in ("T1", "T2")] == ["pending", "pending"]


async def test_a_worker_refused_at_phase_one_gives_its_step_back(tracked_jobs, monkeypatch):
    cancelled = await _job("cancelled", tracked_jobs)
    over_budget = await _job("running", tracked_jobs)
    for jid in (cancelled, over_budget):
        await _node(jid, "T1", "running", started_ago_s=1)
        await _node(jid, "T2", "running", order=1, started_ago_s=1)

    async def _node_row(jid, key):
        async with async_session() as db:
            return dict((await db.execute(text(
                "SELECT id, node_key, title, node_type, depends_on, description, assigned_model, prompt_template, "
                "execution_order, tool, domain, tool_config, retry_count, last_verification_reason "
                "FROM dag_nodes WHERE job_id = :j AND node_key = :k"), {"j": jid, "k": key})).mappings().first())

    res = await ea.execute_next_node(cancelled, preclaimed_node=await _node_row(cancelled, "T1"))
    assert res["status"] == "error"
    stop = {"status": "budget_exhausted", "job_id": over_budget}
    with patch.object(ea, "enforce_job_budget", AsyncMock(return_value=stop)):
        res = await ea.execute_next_node(over_budget, preclaimed_node=await _node_row(over_budget, "T1"))
    assert res["status"] == "budget_exhausted"
    # the step each worker held is pending again; the step nobody was refused on is untouched
    assert [await _status(cancelled, k) for k in ("T1", "T2")] == ["pending", "running"]
    assert [await _status(over_budget, k) for k in ("T1", "T2")] == ["pending", "running"]


# ── §17.2138 — cancel first, cleanup second: the running steps are still settled ──

async def test_cleanup_after_a_cancel_settles_the_running_steps(tracked_jobs):
    from uuid import UUID
    from app.modules.execution_handler import cancel_active_job
    jid = await _job("running", tracked_jobs)
    await _node(jid, "T1", "done")
    await _node(jid, "T2", "running", order=1, started_ago_s=5)
    await _node(jid, "T3", "running", order=2, started_ago_s=5)
    async with async_session() as db:
        out = await cancel_active_job(UUID(jid), db)
    assert out["outcome"] == "cancelled"
    await ea._cleanup_stuck_running_job(jid, "cancelled")
    assert await _status(jid) == "cancelled"
    assert [await _status(jid, k) for k in ("T1", "T2", "T3")] == ["done", "failed", "failed"]


async def test_cleanup_leaves_a_parked_jobs_steps_alone(tracked_jobs):
    jid = await _job("awaiting_decision", tracked_jobs)
    await _node(jid, "T1", "done")
    await _node(jid, "T2", "running", order=1, started_ago_s=5)
    await ea._cleanup_stuck_running_job(jid, None)
    assert [await _status(jid, k) for k in ("T1", "T2")] == ["done", "running"]


# ── §17.2139 — the editor does not reset a step a live executor holds ────────

async def test_reset_refuses_a_step_a_live_run_holds_and_resets_an_abandoned_one(tracked_jobs):
    live = await _job("running", tracked_jobs)
    await _node(live, "T1", "done")
    await _node(live, "T2", "running", order=1, deps=["T1"], started_ago_s=5)
    abandoned = await _job("cancelled", tracked_jobs)
    await _node(abandoned, "T1", "done")
    await _node(abandoned, "T2", "running", order=1, deps=["T1"], started_ago_s=7200, beat_ago_s=7200)
    async with async_session() as db:
        out = await node_editor.reset_node(live, "T2", db=db)
        assert out.get("http_status") == 409, out
        out = await node_editor.reset_node(live, "T1", db=db, cascade=True)   # the cascade would reach T2
        assert out.get("http_status") == 409, out
    assert [await _status(live, k) for k in ("T1", "T2")] == ["done", "running"]
    async with async_session() as db:
        out = await node_editor.reset_node(abandoned, "T2", db=db)
    assert out.get("status") == "ok", out
    assert await _status(abandoned, "T2") == "pending"


async def test_edit_and_delete_refuse_to_reset_a_held_step(tracked_jobs):
    jid = await _job("executing", tracked_jobs)       # a single-step /execute holds T2: job not `running`, beat fresh
    await _node(jid, "T1", "done")
    await _node(jid, "T2", "running", order=1, deps=["T1"], started_ago_s=5, beat_ago_s=5)
    await _node(jid, "T3", "pending", order=2, deps=["T2"])
    async with async_session() as db:
        out = await node_editor.edit_node(jid, "T2", {"prompt_template": "new"}, db=db)
        assert out.get("http_status") == 409, out
        out = await node_editor.edit_node(jid, "T1", {"prompt_template": "new"}, db=db, cascade=True)
        assert out.get("http_status") == 409, out
        out = await node_editor.delete_node(jid, "T1", db=db)                # rewires + resets T2
        assert out.get("http_status") == 409, out
    assert [await _status(jid, k) for k in ("T1", "T2", "T3")] == ["done", "running", "pending"]
    async with async_session() as db:
        tmpl = (await db.execute(text(
            "SELECT prompt_template FROM dag_nodes WHERE job_id = :j AND node_key = 'T2'"), {"j": jid})).scalar()
    assert tmpl != "new"
    async with async_session() as db:                  # a metadata edit resets nothing and still lands
        out = await node_editor.edit_node(jid, "T2", {"title": "renamed"}, db=db)
    assert out.get("status") == "ok", out
