"""§17.2069 / §17.2069b — one completion for every finished job; a job never serves a stale partial deliverable.

§17.2069: `execute_next_node`'s per-step autocomplete (the step that verified was the last one) kept its own copy of
the completion after §17.2065/§17.2066 gave the engine one finisher: it never ran the flywheel hook and logged no
`job_finished` with a reason. The run cleanup's backstop flipped `completed` and compiled nothing.

§17.2069b: a blocked job caches a PARTIAL deliverable in `jobs.compiled_output`, and the next block served the cache
without asking whether steps had finished since. A retry and a node edit cleared it; a skip that readied the job did
not, and a completion with nothing to compile kept the cached partial as the job's FINAL deliverable.

Production code on the real schema (the test database). Only the model calls are patched at their edges: the node's
generation and verifier, and, where the test needs a known deliverable, the compile. Every plan has several steps.
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.config import settings
from app.modules import execution_agent as ea
from app.modules import execution_compile as ec

pytestmark = pytest.mark.asyncio

STALE = "Partial deliverable: alpha findings only (cached before the later steps finished)"


@pytest.fixture(autouse=True)
def _deterministic_compile(monkeypatch):
    """The compile is real (strategy 3 over the finished steps); its optional model passes stay off."""
    monkeypatch.setattr(settings, "compile_synthesis_enabled", False)
    monkeypatch.setattr(settings, "hands_on_assist_gate_enabled", False)
    monkeypatch.setattr(settings, "execution_supervised_runs_enabled", False)


async def _seed(db, job_id, nodes):
    """nodes: (key, status, depends_on, output)"""
    for i, (k, st, deps, out) in enumerate(nodes):
        await db.execute(text("""
            INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool,
                                   prompt_template, output_text, completed_at)
            VALUES (:j, :k, :t, 'task', :s, :d, :o, 'LLM', :p, :out,
                    CASE WHEN :s IN ('done', 'skipped') THEN NOW() END)
        """), {"j": job_id, "k": k, "t": f"step {k}", "s": st, "d": list(deps), "o": i, "p": f"do {k}", "out": out})
    await db.commit()


async def _cache_partial(db, job_id, compiled=STALE, extra_md=None):
    """A partial deliverable as a block wrote it before §17.2069b (no record of what it was compiled from)."""
    await db.execute(text("""
        UPDATE jobs SET compiled_output = :co, compiled_output_synthesized = TRUE, deliverable_kind = 'executed',
                        metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:md AS jsonb)
         WHERE id = :j
    """), {"j": job_id, "co": compiled,
           "md": json.dumps({"grounding": {"score": 0.4}, "keep": "me", **(extra_md or {})})})
    await db.commit()


async def _job(db, job_id) -> dict:
    db.expunge_all()
    row = (await db.execute(text(
        "SELECT status, compiled_output, compiled_output_synthesized, deliverable_kind, metadata FROM jobs "
        "WHERE id = :j"), {"j": job_id})).mappings().first()
    out = dict(row)
    md = out["metadata"]
    out["metadata"] = json.loads(md) if isinstance(md, str) else (md or {})
    return out


async def _set(db, job_id, sql, **params):
    await db.execute(text(sql), {"j": job_id, **params})
    await db.commit()


def _msgs(caplog):
    return [(r.levelno, r.getMessage()) for r in caplog.records]


# ── §17.2069 — the per-step autocomplete is the one completion ────────────────────────────────────────────────────

async def _run_last_step(job_id, compiled):
    """`execute_next_node` claims T3 (the last open step), generates, verifies -- every step finished."""
    flywheel = AsyncMock(return_value=None)
    with patch.object(ea.model_router, "chat",
                      AsyncMock(return_value=SimpleNamespace(text="gamma findings: the share is mounted",
                                                             success=True, error=None, model="m",
                                                             usage=None, tool_calls=None))), \
         patch.object(ea, "_verify_output", AsyncMock(return_value=("pass", "complete", 0.9))), \
         patch.object(ea, "_fetch_rag_context", AsyncMock(return_value="")), \
         patch.object(ea, "_compile_output", AsyncMock(return_value=(compiled, False))), \
         patch("app.modules.flywheel.maybe_ingest_exemplar", flywheel):
        res = await ea.execute_next_node(job_id, skip_optimize=True)
    return res, flywheel


async def test_the_last_verified_step_completes_through_the_one_finisher(db_session, insert_job, caplog):
    job_id = await insert_job(status="executing")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings"),
        ("T2", "done", ["T1"], "beta findings"),
        ("T3", "pending", ["T2"], None),
    ])
    with caplog.at_level(logging.INFO, logger=ea.logger.name):
        res, flywheel = await _run_last_step(job_id, "## T1\nalpha\n## T2\nbeta\n## T3\ngamma")
    assert res["status"] == "done" and res["job_complete"] is True, res
    job = await _job(db_session, job_id)
    assert job["status"] == "completed"
    assert job["compiled_output"] == "## T1\nalpha\n## T2\nbeta\n## T3\ngamma"
    msgs = _msgs(caplog)
    assert (logging.INFO, f"job_finished: job={job_id} reason=last_step_verified") in msgs, msgs
    assert (logging.INFO, f"job_autocompleted: job={job_id}") in msgs, msgs
    flywheel.assert_awaited_once()                                         # the copy never ran the flywheel hook
    assert flywheel.await_args.kwargs["compiled_output"].endswith("gamma")


async def test_a_step_that_is_not_the_last_does_not_complete(db_session, insert_job, caplog):
    """The correct miss: T3 verifies, T4 is still open -- no completion, no finisher, no flywheel."""
    job_id = await insert_job(status="executing")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings"),
        ("T3", "pending", ["T1"], None),
        ("T4", "pending", ["T3"], None),
    ])
    with caplog.at_level(logging.INFO, logger=ea.logger.name):
        res, flywheel = await _run_last_step(job_id, "anything")
    assert res["status"] == "done" and res["job_complete"] is False, res
    assert (await _job(db_session, job_id))["status"] == "executing"
    flywheel.assert_not_awaited()
    assert not [m for _, m in _msgs(caplog) if m.startswith("job_finished:")]


# ── §17.2069b — a completion with nothing to compile stores no deliverable ────────────────────────────────────────

async def test_a_completion_with_nothing_to_compile_does_not_keep_the_cached_partial(db_session, insert_job):
    """Every step ends skipped: nothing compiles, and the partial cached while the job was blocked is not promoted to
    the job's final deliverable."""
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [
        ("T1", "skipped", [], None),
        ("T2", "failed", ["T1"], None),
    ])
    await _cache_partial(db_session, job_id)
    res = await ea.skip_node(job_id, "T2", db_session, reason="done by hand", by="tester")
    assert "completed" in res["message"], res
    job = await _job(db_session, job_id)
    assert job["status"] == "completed"
    assert job["compiled_output"] is None, job["compiled_output"]
    assert job["deliverable_kind"] is None and job["compiled_output_synthesized"] is False
    assert "grounding" not in job["metadata"] and job["metadata"].get("keep") == "me"


async def test_a_completion_that_compiles_replaces_the_cached_partial(db_session, insert_job):
    """The correct miss of the rule: a completion that compiles stores its own deliverable, not the cache."""
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings"),
        ("T2", "done", ["T1"], "beta findings"),
        ("T3", "failed", ["T2"], None),
    ])
    await _cache_partial(db_session, job_id)
    await ea.skip_node(job_id, "T3", db_session, reason="not needed", by="tester")
    job = await _job(db_session, job_id)
    assert job["status"] == "completed"
    assert "alpha findings" in job["compiled_output"] and "beta findings" in job["compiled_output"]
    assert STALE not in job["compiled_output"]


# ── §17.2069b — a skip that readies the job withdraws its partial ─────────────────────────────────────────────────

async def test_a_skip_that_readies_a_blocked_job_withdraws_its_partial(db_session, insert_job):
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings"),
        ("T2", "failed", ["T1"], None),
        ("T3", "pending", ["T2"], None),
        ("T4", "pending", [], None),
    ])
    await _cache_partial(db_session, job_id)
    await ea.skip_node(job_id, "T2", db_session, reason="done by hand", by="tester")
    job = await _job(db_session, job_id)
    assert job["status"] == "executing"
    assert job["compiled_output"] is None and job["deliverable_kind"] is None             # what a retry clears
    assert job["compiled_output_synthesized"] is False and "grounding" not in job["metadata"]
    assert job["metadata"].get("keep") == "me"


async def test_a_skip_that_leaves_the_job_blocked_leaves_the_partial(db_session, insert_job):
    """The correct miss: another failed step still holds the job -- no status moved, the partial stays (the next
    block re-reads it against the finished steps)."""
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings"),
        ("T2", "failed", ["T1"], None),
        ("T3", "failed", ["T1"], None),
    ])
    await _cache_partial(db_session, job_id)
    await ea.skip_node(job_id, "T2", db_session, reason="x", by="tester")
    job = await _job(db_session, job_id)
    assert job["status"] == "blocked" and job["compiled_output"] == STALE


# ── §17.2069b — a later block recompiles instead of serving a stale partial ───────────────────────────────────────

async def _block(db, job_id, caplog):
    """The job is made runnable (as Run / an approval does) and `execute_next_node` finds nothing claimable."""
    await _set(db, job_id, "UPDATE jobs SET status = 'executing' WHERE id = :j")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ea.logger.name):
        res = await ea.execute_next_node(job_id, skip_optimize=True)
    assert (await _job(db, job_id))["status"] == "blocked", res
    return res


async def test_a_later_block_recompiles_once_a_step_finished(db_session, insert_job, caplog):
    job_id = await insert_job(status="executing")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings"),
        ("T2", "failed", ["T1"], None),
        ("T3", "pending", ["T2"], None),
        ("T4", "failed", [], None),
    ])
    await _block(db_session, job_id, caplog)                       # the first block compiles and caches the partial
    first = (await _job(db_session, job_id))["compiled_output"]
    assert "alpha findings" in first and "delta findings" not in first
    # T4 finishes after the partial was cached (an approval's resolve_run settles it `done`)
    await _set(db_session, job_id, "UPDATE dag_nodes SET status = 'done', output_text = 'delta findings' "
                                   "WHERE job_id = :j AND node_key = 'T4'")
    await _block(db_session, job_id, caplog)
    msgs = [m for _, m in _msgs(caplog)]
    assert not [m for m in msgs if m.startswith("partial_compiled_cache_hit")], msgs
    second = (await _job(db_session, job_id))["compiled_output"]
    assert "delta findings" in second and "alpha findings" in second, second


async def test_a_pre_fix_cached_partial_is_recompiled(db_session, insert_job, caplog):
    """A partial cached with no record of what it was compiled from (the shape every cached partial had before
    §17.2069b) is not served: the block recompiles from the finished steps."""
    job_id = await insert_job(status="executing")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings"),
        ("T2", "done", ["T1"], "beta findings"),
        ("T3", "failed", ["T2"], None),
        ("T4", "pending", ["T3"], None),
    ])
    await _cache_partial(db_session, job_id)
    await _block(db_session, job_id, caplog)
    out = (await _job(db_session, job_id))["compiled_output"]
    assert out != STALE and "beta findings" in out, out


async def test_a_block_with_no_progress_is_served_from_the_cache(db_session, insert_job, caplog):
    """The correct miss: nothing finished between two blocks -- the cached partial is served, not recompiled."""
    job_id = await insert_job(status="executing")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings"),
        ("T2", "failed", ["T1"], None),
        ("T3", "pending", ["T2"], None),
    ])
    await _block(db_session, job_id, caplog)
    first = (await _job(db_session, job_id))["compiled_output"]
    compile_spy = AsyncMock(wraps=ec._compile_output)
    with patch.object(ea, "_compile_output", compile_spy):
        await _block(db_session, job_id, caplog)
    compile_spy.assert_not_awaited()
    assert any(m.startswith(f"partial_compiled_cache_hit: job={job_id}") for _, m in _msgs(caplog))
    assert (await _job(db_session, job_id))["compiled_output"] == first


async def test_a_block_whose_finished_work_compiles_to_nothing_drops_the_stale_partial(db_session, insert_job,
                                                                                      caplog):
    """The finished step behind the cached partial was reset since: nothing compiles, and the old partial goes."""
    job_id = await insert_job(status="executing")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings"),
        ("T2", "failed", ["T1"], None),
        ("T3", "pending", ["T2"], None),
    ])
    await _block(db_session, job_id, caplog)
    assert "alpha findings" in (await _job(db_session, job_id))["compiled_output"]
    await _set(db_session, job_id, "UPDATE dag_nodes SET status = 'failed', output_text = NULL "
                                   "WHERE job_id = :j AND node_key = 'T1'")
    await _block(db_session, job_id, caplog)
    assert (await _job(db_session, job_id))["compiled_output"] is None


# ── the shared retraction: a node edit's reopen retracts the deliverable whole ────────────────────────────────────

async def test_reopening_a_finished_job_retracts_its_deliverable_whole(db_session, insert_job):
    from app.modules import node_editor as ne
    job_id = await insert_job(status="completed")
    await _seed(db_session, job_id, [("T1", "done", [], "alpha"), ("T2", "done", ["T1"], "beta")])
    await _cache_partial(db_session, job_id, compiled="the final deliverable")
    await ne._reopen_job(db_session, job_id)
    await db_session.commit()
    job = await _job(db_session, job_id)
    assert job["status"] == "executing" and job["compiled_output"] is None
    assert job["deliverable_kind"] is None and "grounding" not in job["metadata"]
    assert job["metadata"].get("keep") == "me"
