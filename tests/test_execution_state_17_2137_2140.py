"""§17.2137 / §17.2140 — one executor per job, and one advance chain per job.

* §17.2137 — the parallel frontier stops on a worker's ``error`` (the job stopped being executable under it) instead
  of recording it like a skipped step and claiming more.
* §17.2140 — ``POST /execute`` (one step) is refused 409 while a run owns the job: a detached run in this process, or
  a job whose status says a run owns it. Before, the single step claimed the next node beside the live run.
* §17.2140 — ``start_advance_chain`` reserves the job before its first ``await``: two clicks start one chain, and a
  chain that finds another surface already moved the job (a 409 conflict) records nothing over that owner.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.modules import advance_chain as ac
from app.modules import execution_agent as ea

pytestmark = pytest.mark.asyncio


# ── §17.2137 — the frontier stops on a worker's error ───────────────────────

async def test_frontier_stops_on_a_worker_error_and_claims_nothing_more(monkeypatch):
    claims = [[{"node_key": "T1", "title": "one"}, {"node_key": "T2", "title": "two"}],
              [{"node_key": "T3", "title": "three"}]]
    claim = AsyncMock(side_effect=lambda *a, **k: claims.pop(0) if claims else [])
    monkeypatch.setattr(ea, "_claim_frontier", claim)
    monkeypatch.setattr(ea, "_make_dag_progress_tracker", AsyncMock(return_value=None))
    monkeypatch.setattr(ea.settings, "parallel_execution_max_inflight", 2)

    async def _worker_result(job_id, *, model_overrides=None, preclaimed_node=None, **kw):
        if preclaimed_node is None:            # the loop's own terminal call must not be reached
            raise AssertionError("terminal execute_next_node reached after a worker error")
        return {"status": "error", "message": "Job status is 'cancelled' — not executable",
                "node_key": preclaimed_node["node_key"]}
    monkeypatch.setattr(ea, "execute_next_node", _worker_result)
    monkeypatch.setattr(ea, "_release_claims", AsyncMock(return_value=0))
    # the drained loop's own reads (no DB here): nothing to ask, not all done
    monkeypatch.setattr(ea, "_pause_for_decision", AsyncMock(return_value=None))
    monkeypatch.setattr(ea, "_all_nodes_done", AsyncMock(return_value=False))
    import app.modules.lab_together as lt
    monkeypatch.setattr(lt, "take_reset", lambda job_id: False)

    class _S:
        async def __aenter__(self): return MagicMock()
        async def __aexit__(self, *a): return False
    monkeypatch.setattr(ea, "async_session", lambda: _S())

    frames = [f async for f in ea._run_parallel_frontier("j1", model_overrides=None, t0=0.0, retry_budget=0)]
    events = [f.split("\n", 1)[0] for f in frames if f.startswith("event: ")]
    assert events[-1] == "event: error", events
    assert claim.await_count == 1, "no claim after the error"


# ── §17.2140 — one step is refused while a run owns the job ─────────────────

def _session_for(status):
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=status)))

    class _S:
        async def __aenter__(self): return db
        async def __aexit__(self, *a): return False
    return lambda: _S()


@pytest.mark.parametrize("live,status,refused", [
    (True, "executing", True),       # a detached run in this process
    (False, "running", True),        # a run elsewhere (MCP run_job, crash-resume drain, the advance chain)
    (True, "running", True),
    (False, "executing", False),     # the correct miss: a plan nobody is running
    (False, "blocked", False),
])
async def test_single_step_is_refused_while_a_run_owns_the_job(live, status, refused):
    from app.routers import workflow as wf
    body = SimpleNamespace(job_id="00000000-0000-0000-0000-0000000000a1", skip_optimize=False,
                           skip_verify=False, model_overrides=None)
    step = AsyncMock(return_value={"status": "done"})
    with patch.object(wf, "async_session", _session_for(status)), \
            patch.object(wf, "assert_visible", AsyncMock()), \
            patch.object(wf, "resolve_job_overrides", AsyncMock(return_value=None)), \
            patch.object(wf, "_require_valid_models", AsyncMock()), \
            patch.object(wf, "execute_next_node", step), \
            patch("app.modules.run_broker.is_running", return_value=live):
        if refused:
            with pytest.raises(HTTPException) as exc:
                await wf.execute_next(body, principal=MagicMock())
            assert exc.value.status_code == 409
            step.assert_not_awaited()
        else:
            await wf.execute_next(body, principal=MagicMock())
            step.assert_awaited_once()


# ── §17.2140 — one advance chain per job ─────────────────────────────────────

@pytest.fixture
def chain_env(monkeypatch):
    ac._CHAINS.clear()
    started: list[str] = []
    gate = asyncio.Event()

    async def _slow_state(job_id):
        await asyncio.sleep(0)               # the await that used to sit between the check and the registration
        return {"status": "awaiting_confirmation", "node_count": 0, "has_session": False, "metadata": {}}

    async def _run(job_id, **kw):
        started.append(job_id)
        await gate.wait()

    async def _fresh(job_id):
        return {"job_id": job_id, "chain": "running" if job_id in ac._CHAINS else "idle"}
    monkeypatch.setattr(ac, "_job_state", _slow_state)
    monkeypatch.setattr(ac, "_run_chain", _run)
    monkeypatch.setattr(ac, "_mark", AsyncMock())
    monkeypatch.setattr(ac, "chain_state", _fresh)
    yield started, gate
    gate.set()
    ac._CHAINS.clear()


async def test_two_concurrent_starts_run_one_chain(chain_env):
    started, gate = chain_env
    outs = await asyncio.gather(*(ac.start_advance_chain("j7", execute=True) for _ in range(3)))
    await asyncio.sleep(0)
    assert sorted(o["started"] for o in outs) == [False, False, True], outs
    assert started == ["j7"]
    gate.set()
    await asyncio.sleep(0.01)
    assert "j7" not in ac._CHAINS, "a finished chain is dropped from the registry"


async def test_a_start_with_nothing_to_do_reserves_nothing(chain_env, monkeypatch):
    async def _done(job_id):
        return {"status": "completed", "node_count": 3, "has_session": False, "metadata": {}}
    monkeypatch.setattr(ac, "_job_state", _done)
    out = await ac.start_advance_chain("j8", execute=True)
    assert out["started"] is False and "j8" not in ac._CHAINS


async def test_a_conflict_is_another_owner_not_an_error(monkeypatch):
    """Research claimed by another surface first (409 conflict): the chain stops and records nothing over it."""
    marks: list = []

    async def _mark(job_id, **fields):
        marks.append(fields.get("phase"))

    async def _research(job_id, db, **kw):
        return {"status": "conflict", "error": "Job is 'researching', not 'awaiting_confirmation'",
                "http_status": 409}

    async def _bad(job_id, db, **kw):
        return {"error": "model unavailable", "http_status": 503}

    class _S:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
    monkeypatch.setattr(ac, "async_session", lambda: _S())
    monkeypatch.setattr(ac, "_mark", _mark)
    monkeypatch.setattr(ac, "_job_state", AsyncMock(return_value={
        "status": "awaiting_confirmation", "node_count": 0, "has_session": False, "metadata": {}}))
    import app.modules.ideation_workflow as iw
    monkeypatch.setattr(iw, "research_and_compile", _research)
    await ac._run_chain("j9", feedback=None, model_overrides=None, assist=False, execute=True, push_to_github=False)
    assert "error" not in marks, marks
    marks.clear()
    monkeypatch.setattr(iw, "research_and_compile", _bad)            # the correct miss: a real failure still is one
    await ac._run_chain("j9", feedback=None, model_overrides=None, assist=False, execute=True, push_to_github=False)
    assert marks[-1] == "error", marks
