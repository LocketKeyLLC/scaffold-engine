"""§17.2556 — a hands-on step reached while the registered runner does not answer ends the run with a warning and the
job blocked on its runner; it never hot-spins (serial) or fails the job (parallel).

Before: `_hand_back_for_approval` put the step back pending and answered `needs_approval` with the job still
running. The serial loop `continue`d, peeked, `_pause_for_decision` answered None (no channel), and it claimed the
same step again -- no sleep, a node_start frame and a WARNING per lap until the host came back. The parallel
terminal mapped `needs_approval` to `error` and the cleanup flipped the job to failed.

These drive the REAL execute_all_nodes loop over real rows; only the runner reading and the restart watcher are
faked.
"""
from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text

from app.modules import execution_agent as ea
from app.modules import supervised_runs as sr

_MAX_FRAMES = 60


async def _seed(jid: str) -> None:
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'executing')"), {"id": jid})
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id, node_key, title, status, tool, execution_order, prompt_template) "
            "VALUES (:j, 'M1', 'Restart the media service on the guest', 'pending', 'Shell', 0, "
            "        'systemctl restart jellyfin on the guest'), "
            "       (:j, 'M2', 'Check the service answers', 'pending', 'Shell', 1, 'curl the service')"),
            {"j": jid})
        await db.execute(text("UPDATE dag_nodes SET depends_on = ARRAY['M1'] WHERE job_id = :j AND node_key = 'M2'"),
                         {"j": jid})
        await db.commit()


async def _frames(jid: str) -> list[str]:
    out: list[str] = []

    async def _drain():
        async for ev in ea.execute_all_nodes(jid):
            if ev.startswith(": keepalive"):
                continue
            out.append(ev)
            if len(out) >= _MAX_FRAMES:
                break
    await asyncio.wait_for(_drain(), timeout=60)
    return out


@pytest.fixture
def down_runner(monkeypatch):
    monkeypatch.setattr(ea.settings, "execution_supervised_runs_enabled", True)
    monkeypatch.setattr(ea.settings, "shell_tool_enabled", False)
    monkeypatch.setattr(ea.settings, "hands_on_assist_gate_enabled", False)
    monkeypatch.setattr(sr, "channel", AsyncMock(return_value=None))
    monkeypatch.setattr(sr, "runner_registered", AsyncMock(return_value=("registered", "pve-runner")))
    resume = MagicMock()
    monkeypatch.setattr(sr, "resume_when_runner_answers", resume)
    return resume


@pytest.mark.integration
@pytest.mark.parametrize("parallel", [False, True])
async def test_the_run_ends_blocked_on_the_runner(down_runner, monkeypatch, parallel):
    from app.database import async_session
    monkeypatch.setattr(ea.settings, "parallel_execution_enabled", parallel)
    jid = str(uuid.uuid4())
    try:
        await _seed(jid)
        frames = await _frames(jid)
        starts = [f for f in frames if f.startswith("event: node_start")]
        assert len(frames) < _MAX_FRAMES, f"the loop spun: {len(starts)} node_start frames"
        assert len(starts) <= 1, starts
        last = frames[-1]
        assert last.startswith("event: warning") and "runner_unreachable" in last, frames[-3:]
        async with async_session() as db:
            st, md = (await db.execute(text("SELECT status, metadata FROM jobs WHERE id = :id"), {"id": jid})).one()
            nodes = dict((await db.execute(text(
                "SELECT node_key, status FROM dag_nodes WHERE job_id = :j"), {"j": jid})).all())
        assert st == "blocked"
        assert "runner_wait_since" in (md or {})
        assert nodes == {"M1": "pending", "M2": "pending"}, "nothing faked done"
        down_runner.assert_called_once_with(jid)
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()
