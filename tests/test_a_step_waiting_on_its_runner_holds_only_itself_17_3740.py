"""§17.3740 — a step waiting on an unreachable runner holds only itself: every step that does not need the runner still
runs, and the job is blocked on the runner once nothing else is left.

Live (job 62bcf026, 2026-12-26 17:44 UTC): T12 "Smoke-test in sandbox", a Shell step on pve-runner, became ready beside
T7 "Implement core inference engine". The runner was down; T12's worker blocked the job and the frontier stopped
claiming. T7's first attempt failed after that (a reviewer-named defect), its retry went back to pending, the run
ended -- and nothing ran T7 again: claims need a running job, and the restart watcher waits for a runner T7 does not
use. The job sat at `executing` with nothing running.

Drives the REAL execute_all_nodes parallel loop over real rows. The runner reading and the watcher are faked, and the
two non-runner steps are finished by a stand-in for their model work (A1 takes a second, so it is in flight when M1
finds the runner down; A2 becomes ready only after that -- as T7's retry did).
"""
from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text

from app.modules import execution_agent as ea
from app.modules import supervised_runs as sr


async def _seed(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'executing')"), {"id": jid})
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, status, tool, execution_order, prompt_template) "
            "VALUES (:j, 'M1', 'Smoke-test in sandbox', 'pending', 'Shell', 0, 'run the program on the runner'), "
            "       (:j, 'A1', 'Implement core inference engine', 'pending', 'LLM', 1, 'write the engine'), "
            "       (:j, 'A2', 'Implement benchmark harness', 'pending', 'LLM', 2, 'write the harness')"),
            {"j": jid})
        await db.execute(text("UPDATE dag_nodes SET depends_on = ARRAY['A1'] WHERE job_id = :j AND node_key = 'A2'"),
                         {"j": jid})
        await db.commit()


@pytest.fixture
def down_runner(monkeypatch):
    monkeypatch.setattr(ea.settings, "execution_supervised_runs_enabled", True)
    monkeypatch.setattr(ea.settings, "shell_tool_enabled", False)
    monkeypatch.setattr(ea.settings, "hands_on_assist_gate_enabled", False)
    monkeypatch.setattr(ea.settings, "parallel_execution_enabled", True)
    monkeypatch.setattr(ea.settings, "parallel_execution_max_inflight", 2)
    monkeypatch.setattr(sr, "channel", AsyncMock(return_value=None))
    monkeypatch.setattr(sr, "runner_registered", AsyncMock(return_value=("registered", "pve-runner")))
    resume = MagicMock()
    monkeypatch.setattr(sr, "resume_when_runner_answers", resume)
    real = ea.execute_next_node

    async def _next(job_id, model_overrides=None, preclaimed_node=None, **kw):
        if preclaimed_node is None or preclaimed_node.get("tool") != "LLM":
            return await real(job_id, model_overrides=model_overrides, preclaimed_node=preclaimed_node, **kw)
        from app.database import async_session
        if preclaimed_node["node_key"] == "A1":
            await asyncio.sleep(1.0)                          # still in flight when M1 finds the runner down
        async with async_session() as db:
            await db.execute(text("UPDATE dag_nodes SET status = 'done', output_text = 'ok', completed_at = NOW() "
                                  "WHERE id = :id"), {"id": str(preclaimed_node["id"])})
            await db.commit()
        return {"status": "done", "node_key": preclaimed_node["node_key"], "title": preclaimed_node["title"],
                "tool": "LLM", "output": "ok"}

    monkeypatch.setattr(ea, "execute_next_node", _next)
    return resume


@pytest.mark.integration
async def test_the_steps_that_do_not_need_the_runner_still_run(down_runner):
    from app.database import async_session
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        frames: list[str] = []

        async def _drain():
            async for ev in ea.execute_all_nodes(jid):
                if not ev.startswith(": keepalive"):
                    frames.append(ev)
        await asyncio.wait_for(_drain(), timeout=60)
        async with async_session() as db:
            st, md = (await db.execute(text("SELECT status, metadata FROM jobs WHERE id = :id"), {"id": jid})).one()
            nodes = dict((await db.execute(text(
                "SELECT node_key, status FROM dag_nodes WHERE job_id = :j"), {"j": jid})).all())
        assert nodes == {"M1": "pending", "A1": "done", "A2": "done"}, nodes   # A2 was claimed after the hold
        assert frames[-1].startswith("event: warning") and "runner_unreachable" in frames[-1], frames[-3:]
        assert st == "blocked" and "runner_wait_since" in (md or {})         # blocked once nothing else was left
        down_runner.assert_called_once_with(jid)
        assert sum(f.startswith("event: node_start") and '"M1"' in f for f in frames) == 1   # held, never re-claimed
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()


async def test_the_parallel_worker_defers_the_block_and_the_loop_owns_it():
    import inspect
    src = inspect.getsource(ea._run_parallel_frontier)
    assert "_RUNNER_BLOCK_DEFERRED.set(True)" in src
    assert "await _block_job_now(_rw_db, job_id)" in src
    assert "if free > 0 and runner_wait is None" not in src
    assert ea._RUNNER_BLOCK_DEFERRED.get() is False                        # outside a worker the block is immediate
