"""§17.2071 — a withdrawn deliverable takes its artifacts with it.

`persist_job_artifacts` writes a job's deliverable as `artifacts` rows (one job-level row from `compiled_output`, one
`code` row per finished CodeGen step, with `dag_nodes.output_artifact_id` pointing at it) -- but only when a
deliverable compiles. §17.2069 gave every path that WITHDRAWS a deliverable one column set (`DELIVERABLE_RETRACT_SET`):
a retry, a node edit's reopen, a skip that readies the job, a completion with nothing to compile, a block whose
finished work now compiles to nothing. None of them touched `artifacts`, so `GET /jobs/{id}/artifacts` kept serving the
partial the job no longer had while `compiled_output` was NULL.

Production code on the real schema (the test database); every plan has several steps. Each withdraw path is checked
with its correct miss: a guarded retract that did not match, a skip that leaves the job blocked, a completion or a
block that compiles (its artifacts are its own, not the partial's).
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.config import settings
from app.modules import execution_agent as ea
from app.modules.artifacts import persist_job_artifacts

pytestmark = pytest.mark.asyncio

STALE = "Partial deliverable: alpha findings only (cached while the job was blocked)"
CODE = "def mount_share():\n    return 'mounted'\n"


@pytest.fixture(autouse=True)
def _deterministic_compile(monkeypatch):
    """The compile is real (strategy 3 over the finished steps); its optional model passes stay off."""
    monkeypatch.setattr(settings, "compile_synthesis_enabled", False)
    monkeypatch.setattr(settings, "hands_on_assist_gate_enabled", False)
    monkeypatch.setattr(settings, "execution_supervised_runs_enabled", False)


async def _seed(db, job_id, nodes):
    """nodes: (key, status, depends_on, output, tool)"""
    for i, (k, st, deps, out, tool) in enumerate(nodes):
        await db.execute(text("""
            INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool,
                                   prompt_template, output_text, completed_at)
            VALUES (:j, :k, :t, 'task', :s, :d, :o, :tool, :p, :out,
                    CASE WHEN :s IN ('done', 'skipped') THEN NOW() END)
        """), {"j": job_id, "k": k, "t": f"step {k}", "s": st, "d": list(deps), "o": i, "tool": tool,
               "p": f"do {k}", "out": out})
    await db.commit()


async def _cache_partial_with_artifacts(db, job_id, compiled=STALE):
    """A cached deliverable and the artifact rows its compile persisted (the production writer)."""
    await db.execute(text("""
        UPDATE jobs SET compiled_output = :co, compiled_output_synthesized = TRUE, deliverable_kind = 'executed',
                        metadata = COALESCE(metadata, '{}'::jsonb) || '{"grounding": {"score": 0.4}}'::jsonb
         WHERE id = :j
    """), {"j": job_id, "co": compiled})
    n = await persist_job_artifacts(job_id, db, deliverable_kind="executed")
    await db.commit()
    assert n >= 1
    return n


async def _artifacts(db, job_id) -> list[dict]:
    db.expunge_all()
    rows = (await db.execute(text(
        "SELECT artifact_type, content FROM artifacts WHERE job_id = :j ORDER BY node_id NULLS FIRST, title"),
        {"j": job_id})).mappings().all()
    return [dict(r) for r in rows]


async def _pointers(db, job_id) -> list:
    return [r[0] for r in (await db.execute(text(
        "SELECT output_artifact_id FROM dag_nodes WHERE job_id = :j AND output_artifact_id IS NOT NULL"),
        {"j": job_id})).fetchall()]


async def _job(db, job_id) -> dict:
    db.expunge_all()
    return dict((await db.execute(text(
        "SELECT status, compiled_output FROM jobs WHERE id = :j"), {"j": job_id})).mappings().first())


async def _assert_withdrawn(db, job_id):
    job = await _job(db, job_id)
    assert job["compiled_output"] is None, job
    arts = await _artifacts(db, job_id)
    assert arts == [], arts                                   # the router would still serve these
    assert await _pointers(db, job_id) == []                  # no step points at a deleted artifact
    return job


# ── retry ─────────────────────────────────────────────────────────────────────────────────────────────────────────

async def test_a_retry_of_a_blocked_job_withdraws_its_artifacts(db_session, insert_job):
    from app.modules.execution_retry import retry_failed_node
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [
        ("T1", "done", [], CODE, "CodeGen"),
        ("T2", "failed", ["T1"], None, "LLM"),
        ("T3", "pending", ["T2"], None, "LLM"),
    ])
    assert await _cache_partial_with_artifacts(db_session, job_id) == 2       # job-level + T1's code row
    assert len(await _pointers(db_session, job_id)) == 1
    res = await retry_failed_node(job_id, "T2", db_session)
    assert res["status"] == "reset", res
    job = await _assert_withdrawn(db_session, job_id)
    assert job["status"] == "executing"


async def test_a_retry_whose_job_guard_does_not_match_keeps_the_artifacts(db_session, insert_job):
    """The correct miss: the job is `executing` (a live run's auto-retry), so the guarded retract matches nothing --
    the deliverable stays, and so do its artifacts."""
    from app.modules.execution_retry import retry_failed_node
    job_id = await insert_job(status="executing")
    await _seed(db_session, job_id, [
        ("T1", "done", [], CODE, "CodeGen"),
        ("T2", "failed", ["T1"], None, "LLM"),
        ("T3", "pending", ["T2"], None, "LLM"),
    ])
    await _cache_partial_with_artifacts(db_session, job_id)
    res = await retry_failed_node(job_id, "T2", db_session)
    assert res["status"] == "reset", res
    assert (await _job(db_session, job_id))["compiled_output"] == STALE
    assert len(await _artifacts(db_session, job_id)) == 2
    assert len(await _pointers(db_session, job_id)) == 1


# ── node edit's reopen ────────────────────────────────────────────────────────────────────────────────────────────

async def test_reopening_a_finished_job_withdraws_its_artifacts(db_session, insert_job):
    from app.modules import node_editor as ne
    job_id = await insert_job(status="completed")
    await _seed(db_session, job_id, [
        ("T1", "done", [], CODE, "CodeGen"),
        ("T2", "done", ["T1"], "beta findings", "LLM"),
    ])
    await _cache_partial_with_artifacts(db_session, job_id, compiled="the final deliverable")
    await ne._reopen_job(db_session, job_id)
    await db_session.commit()
    job = await _assert_withdrawn(db_session, job_id)
    assert job["status"] == "executing"


async def test_adding_a_step_to_a_completed_job_reopens_it_and_withdraws_its_artifacts(db_session, insert_job, caplog):
    """The operator's path (every redeploy adds its step to the completed job): `insert_node` -> `_reopen_job` ->
    `retract_deliverable` -> `job_state.transition`, on the real schema."""
    from app.modules import node_editor as ne
    job_id = await insert_job(status="completed")
    await _seed(db_session, job_id, [
        ("T1", "done", [], CODE, "CodeGen"),
        ("T2", "done", ["T1"], "beta findings", "LLM"),
    ])
    await _cache_partial_with_artifacts(db_session, job_id, compiled="the final deliverable")
    with caplog.at_level(logging.INFO):
        out = await ne.insert_node(job_id, {"node_key": "T3", "title": "redeploy", "depends_on": ["T2"]},
                                   db=db_session)
    assert out.get("status") == "ok", out
    job = await _assert_withdrawn(db_session, job_id)
    assert job["status"] == "executing"
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and "transition" in r.getMessage()]


async def test_an_edit_to_a_blocked_job_does_not_reopen_it_or_drop_its_artifacts(db_session, insert_job):
    """The correct miss (§17.1211): `blocked` is not terminal; `_reopen_job` matches nothing and retracts nothing."""
    from app.modules import node_editor as ne
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings", "LLM"),
        ("T2", "failed", ["T1"], None, "LLM"),
    ])
    await _cache_partial_with_artifacts(db_session, job_id)
    await ne._reopen_job(db_session, job_id)
    await db_session.commit()
    job = await _job(db_session, job_id)
    assert job["status"] == "blocked" and job["compiled_output"] == STALE
    assert [a["content"] for a in await _artifacts(db_session, job_id)] == [STALE]


# ── a skip that readies the job / leaves it blocked ───────────────────────────────────────────────────────────────

async def test_a_skip_that_readies_a_blocked_job_withdraws_its_artifacts(db_session, insert_job):
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [
        ("T1", "done", [], CODE, "CodeGen"),
        ("T2", "failed", ["T1"], None, "LLM"),
        ("T3", "pending", ["T2"], None, "LLM"),
        ("T4", "pending", [], None, "LLM"),
    ])
    await _cache_partial_with_artifacts(db_session, job_id)
    await ea.skip_node(job_id, "T2", db_session, reason="done by hand", by="tester")
    job = await _assert_withdrawn(db_session, job_id)
    assert job["status"] == "executing"


async def test_a_skip_that_leaves_the_job_blocked_keeps_its_artifacts(db_session, insert_job):
    """The correct miss: another failed step still holds the job -- the partial and its artifacts stay."""
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings", "LLM"),
        ("T2", "failed", ["T1"], None, "LLM"),
        ("T3", "failed", ["T1"], None, "LLM"),
    ])
    await _cache_partial_with_artifacts(db_session, job_id)
    await ea.skip_node(job_id, "T2", db_session, reason="x", by="tester")
    job = await _job(db_session, job_id)
    assert job["status"] == "blocked" and job["compiled_output"] == STALE
    assert [a["content"] for a in await _artifacts(db_session, job_id)] == [STALE]


# ── a completion with nothing to compile / one that compiles ──────────────────────────────────────────────────────

async def test_a_completion_with_nothing_to_compile_withdraws_the_partials_artifacts(db_session, insert_job):
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [
        ("T1", "skipped", [], None, "LLM"),
        ("T2", "failed", ["T1"], None, "LLM"),
        ("T3", "skipped", ["T2"], None, "LLM"),
    ])
    await _cache_partial_with_artifacts(db_session, job_id)
    res = await ea.skip_node(job_id, "T2", db_session, reason="done by hand", by="tester")
    assert "completed" in res["message"], res
    job = await _assert_withdrawn(db_session, job_id)
    assert job["status"] == "completed"


async def test_a_completion_that_compiles_replaces_the_partials_artifacts(db_session, insert_job):
    """The correct miss: a completion that compiles stores its own deliverable -- its artifacts are the new text and
    the finished CodeGen step's code, not the partial."""
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings", "LLM"),
        ("T2", "done", ["T1"], CODE, "CodeGen"),
        ("T3", "failed", ["T2"], None, "LLM"),
    ])
    await _cache_partial_with_artifacts(db_session, job_id)
    with patch("app.modules.flywheel.maybe_ingest_exemplar", AsyncMock(return_value=False)):
        await ea.skip_node(job_id, "T3", db_session, reason="not needed", by="tester")
    job = await _job(db_session, job_id)
    assert job["status"] == "completed" and "mount_share" in job["compiled_output"]
    arts = await _artifacts(db_session, job_id)
    assert [a["artifact_type"] for a in arts] == ["report", "code"], arts
    assert arts[0]["content"] == job["compiled_output"] and STALE not in arts[0]["content"]
    assert arts[1]["content"] == CODE
    assert len(await _pointers(db_session, job_id)) == 1


# ── a block whose finished work now compiles to nothing ───────────────────────────────────────────────────────────

async def _block(db, job_id, caplog):
    """The job is made runnable (as Run / an approval does) and `execute_next_node` finds nothing claimable."""
    await db.execute(text("UPDATE jobs SET status = 'executing' WHERE id = :j"), {"j": job_id})
    await db.commit()
    with caplog.at_level(logging.INFO, logger=ea.logger.name):
        res = await ea.execute_next_node(job_id, skip_optimize=True)
    assert (await _job(db, job_id))["status"] == "blocked", res


async def test_a_block_that_drops_a_stale_partial_drops_its_artifacts(db_session, insert_job, caplog):
    job_id = await insert_job(status="executing")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings", "LLM"),
        ("T2", "failed", ["T1"], None, "LLM"),
        ("T3", "pending", ["T2"], None, "LLM"),
    ])
    await _block(db_session, job_id, caplog)               # the first block compiles the partial and persists it
    arts = await _artifacts(db_session, job_id)
    assert len(arts) == 1 and "alpha findings" in arts[0]["content"], arts
    await db_session.execute(text("UPDATE dag_nodes SET status = 'failed', output_text = NULL "
                                  "WHERE job_id = :j AND node_key = 'T1'"), {"j": job_id})
    await db_session.commit()
    await _block(db_session, job_id, caplog)
    await _assert_withdrawn(db_session, job_id)


async def test_a_block_that_recompiles_replaces_the_partials_artifacts(db_session, insert_job, caplog):
    """The correct miss: a later block whose finished work still compiles stores the new partial's artifacts."""
    job_id = await insert_job(status="executing")
    await _seed(db_session, job_id, [
        ("T1", "done", [], "alpha findings", "LLM"),
        ("T2", "failed", ["T1"], None, "LLM"),
        ("T3", "pending", ["T2"], None, "LLM"),
        ("T4", "failed", [], None, "LLM"),
    ])
    await _block(db_session, job_id, caplog)
    await db_session.execute(text("UPDATE dag_nodes SET status = 'done', output_text = 'delta findings' "
                                  "WHERE job_id = :j AND node_key = 'T4'"), {"j": job_id})
    await db_session.commit()
    await _block(db_session, job_id, caplog)
    job = await _job(db_session, job_id)
    arts = await _artifacts(db_session, job_id)
    assert [a["content"] for a in arts] == [job["compiled_output"]], arts
    assert "delta findings" in arts[0]["content"]


# ── the gate: no writer retracts a deliverable except through the one helper ─────────────────────────────────────

async def test_the_retract_fragment_is_used_only_by_the_helper():
    """A new withdraw site that interpolated the column set directly would retract the text and leave the artifacts:
    every withdraw goes through `execution_compile.retract_deliverable`. Code references only (NAME tokens): a comment
    that names the fragment is not a use."""
    import io
    import pathlib
    import tokenize
    root = pathlib.Path(__file__).resolve().parents[2] / "app"

    def _uses(p):
        toks = tokenize.generate_tokens(io.StringIO(p.read_text(encoding="utf-8")).readline)
        return any(t.type == tokenize.NAME and t.string == "DELIVERABLE_RETRACT_SET" for t in toks)

    users = sorted(str(p.relative_to(root)) for p in root.rglob("*.py") if _uses(p))
    assert users == ["modules/execution_compile.py"], users
