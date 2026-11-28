"""§17.2074 — an exemplar leaves with its job: the DB-side wiring on the real schema (the test database).

The unit file proves the flywheel functions against a filter-evaluating fake Milvus. Here the production call sites
run on real Postgres, so the transaction boundaries are real: `DELETE /jobs/{id}` (owner predicate and all), a
retry's guarded retract (`retry_failed_node`), and a retract the caller ROLLS BACK -- the withdraw rides the commit,
so a rollback must withdraw nothing. The Milvus boundary is the fake (no writes to any real corpus). One read-only
check runs the production filter against the real `toon_v2` schema when Milvus is reachable.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import text

import app.modules.rag_pipeline as rp
from app.authz import Principal
from app.config import settings
from app.modules import flywheel
from tests.test_an_exemplar_leaves_with_its_job_17_2074 import FakeMilvus, _row

pytestmark = pytest.mark.asyncio

OTHER_JOB = "66666666-7777-4888-8999-aaaaaaaaaaaa"


@pytest.fixture
def corpus_for(monkeypatch):
    def _make(job_id: str) -> FakeMilvus:
        fake = FakeMilvus([_row(f"exemplar-{job_id[:8]}", job_id), _row("exemplar-other", OTHER_JOB)])
        monkeypatch.setattr(rp, "_get_client", lambda: fake)
        monkeypatch.setattr(settings, "cache_rag_results", False)
        return fake
    return _make


def _left(fake: FakeMilvus) -> list[str]:
    return sorted(r["entry_id"] for r in fake.rows)


async def _seed(db, job_id, nodes):
    for i, (k, st, deps) in enumerate(nodes):
        await db.execute(text("""
            INSERT INTO dag_nodes (job_id, node_key, title, node_type, status, depends_on, execution_order, tool,
                                   prompt_template, output_text, completed_at)
            VALUES (:j, :k, :t, 'task', :s, :d, :o, 'LLM', :p, :out, CASE WHEN :s = 'done' THEN NOW() END)
        """), {"j": job_id, "k": k, "t": f"step {k}", "s": st, "d": list(deps), "o": i, "p": f"do {k}",
               "out": f"output of {k}" if st == "done" else None})
    await db.execute(text("UPDATE jobs SET compiled_output = 'a partial deliverable' WHERE id = :j"), {"j": job_id})
    await db.commit()


async def test_deleting_a_job_withdraws_its_exemplar(db_session, insert_job, corpus_for):
    from app.routers.jobs import delete_job
    job_id = await insert_job(status="completed")
    fake = corpus_for(job_id)
    out = await delete_job(job_id, db=db_session, principal=Principal(identity="admin", role="admin"))
    assert out.deleted is True
    await flywheel.drain_exemplar_withdrawals()
    assert _left(fake) == ["exemplar-other"]
    assert (await db_session.execute(text("SELECT count(*) FROM jobs WHERE id = :j"), {"j": job_id})).scalar() == 0


async def test_a_non_owner_delete_deletes_no_row_and_withdraws_nothing(db_session, insert_job, corpus_for):
    from app.routers.jobs import delete_job
    job_id = await insert_job(status="completed")
    fake = corpus_for(job_id)
    with pytest.raises(HTTPException) as ei:
        await delete_job(job_id, db=db_session, principal=Principal(identity="not-the-owner", role="user"))
    assert ei.value.status_code == 404
    await flywheel.drain_exemplar_withdrawals()
    assert fake.queries == [] and len(fake.rows) == 2
    await db_session.rollback()
    assert (await db_session.execute(text("SELECT count(*) FROM jobs WHERE id = :j"), {"j": job_id})).scalar() == 1


async def test_a_retry_of_a_blocked_job_withdraws_its_exemplar(db_session, insert_job, corpus_for):
    from app.modules.execution_retry import retry_failed_node
    job_id = await insert_job(status="blocked")
    await _seed(db_session, job_id, [("T1", "done", []), ("T2", "failed", ["T1"]), ("T3", "pending", ["T2"])])
    fake = corpus_for(job_id)
    res = await retry_failed_node(job_id, "T2", db_session)
    assert res["status"] == "reset", res
    await flywheel.drain_exemplar_withdrawals()
    assert _left(fake) == ["exemplar-other"]


async def test_a_retry_whose_guard_does_not_match_keeps_the_exemplar(db_session, insert_job, corpus_for):
    """The correct miss: the job is `executing` (a live run's auto-retry) -- the guarded retract matches nothing."""
    from app.modules.execution_retry import retry_failed_node
    job_id = await insert_job(status="executing")
    await _seed(db_session, job_id, [("T1", "done", []), ("T2", "failed", ["T1"]), ("T3", "pending", ["T2"])])
    fake = corpus_for(job_id)
    res = await retry_failed_node(job_id, "T2", db_session)
    assert res["status"] == "reset", res
    await flywheel.drain_exemplar_withdrawals()
    assert len(fake.rows) == 2 and fake.queries == []


async def test_a_retract_rolled_back_withdraws_nothing(db_session, insert_job, corpus_for):
    from app.modules.execution_compile import retract_deliverable
    job_id = await insert_job(status="failed")
    fake = corpus_for(job_id)
    assert await retract_deliverable(db_session, job_id, to="executing", expected_from=("failed", "blocked")) is True
    await db_session.rollback()
    await db_session.execute(text("SELECT 1"))
    await db_session.commit()  # a later commit on the same session must not carry the rolled-back withdraw
    await flywheel.drain_exemplar_withdrawals()
    assert len(fake.rows) == 2 and fake.queries == []
    assert (await db_session.execute(text("SELECT status FROM jobs WHERE id = :j"), {"j": job_id})).scalar() == "failed"


async def test_the_production_filter_reads_the_real_schema():
    """Read-only: the withdraw's query (source_type + source_url + created_at) against the real `toon_v2`, for a job
    id no row can carry -- so it can only read. A filter naming a field the schema lacks raises here (and the
    fail-soft path would return None, which this rejects)."""
    if rp._get_client() is None:
        pytest.skip(f"milvus unreachable at {settings.milvus_uri}")
    assert await flywheel.withdraw_exemplar(str(uuid.uuid4()), reason="schema_check", created_before=0) == 0
    rows = await flywheel.list_exemplars()
    assert all(r["entry_id"] for r in rows)


# ---- §17.2077: a withdrawal belongs to its savepoint (real SAVEPOINTs on Postgres) ----

class _OptionalWorkFailed(Exception):
    pass


async def _status(db, job_id) -> str:
    return (await db.execute(text("SELECT status FROM jobs WHERE id = :j"), {"j": job_id})).scalar()


async def test_a_retract_in_a_rolled_back_savepoint_withdraws_nothing_after_the_outer_commit(
        db_session, insert_job, corpus_for):
    from app.modules.execution_compile import retract_deliverable
    from app.utils.savepoint import savepoint
    job_id = await insert_job(status="failed")
    fake = corpus_for(job_id)
    await db_session.execute(text("SELECT 1"))  # the outer transaction is open
    with pytest.raises(_OptionalWorkFailed):
        async with savepoint(db_session):
            assert await retract_deliverable(db_session, job_id, to="executing",
                                             expected_from=("failed", "blocked")) is True
            raise _OptionalWorkFailed
    await db_session.commit()
    await flywheel.drain_exemplar_withdrawals()
    assert len(fake.rows) == 2 and fake.queries == []
    assert await _status(db_session, job_id) == "failed"  # the retract really rolled back with its savepoint


async def test_a_retract_in_a_released_savepoint_withdraws_at_the_outer_commit(db_session, insert_job, corpus_for):
    from app.modules.execution_compile import retract_deliverable
    from app.utils.savepoint import savepoint
    job_id = await insert_job(status="failed")
    fake = corpus_for(job_id)
    await db_session.execute(text("SELECT 1"))
    async with savepoint(db_session):
        assert await retract_deliverable(db_session, job_id, to="executing",
                                         expected_from=("failed", "blocked")) is True
    await flywheel.drain_exemplar_withdrawals()
    assert len(fake.rows) == 2 and fake.queries == [], "the RELEASE is not the commit"
    await db_session.commit()
    await flywheel.drain_exemplar_withdrawals()
    assert _left(fake) == ["exemplar-other"]
    assert await _status(db_session, job_id) == "executing"


async def test_a_released_savepoint_whose_outer_transaction_rolls_back_withdraws_nothing(
        db_session, insert_job, corpus_for):
    from app.modules.execution_compile import retract_deliverable
    from app.utils.savepoint import savepoint
    job_id = await insert_job(status="failed")
    fake = corpus_for(job_id)
    await db_session.execute(text("SELECT 1"))
    async with savepoint(db_session):
        assert await retract_deliverable(db_session, job_id, to="executing",
                                         expected_from=("failed", "blocked")) is True
    await db_session.rollback()
    await flywheel.drain_exemplar_withdrawals()
    assert len(fake.rows) == 2 and fake.queries == []
    assert await _status(db_session, job_id) == "failed"


async def test_an_unrelated_savepoint_rollback_keeps_the_outer_retracts_withdrawal(
        db_session, insert_job, corpus_for):
    from app.modules.execution_compile import retract_deliverable
    from app.utils.savepoint import savepoint
    job_id = await insert_job(status="failed")
    fake = corpus_for(job_id)
    assert await retract_deliverable(db_session, job_id, to="executing", expected_from=("failed", "blocked")) is True
    with pytest.raises(_OptionalWorkFailed):
        async with savepoint(db_session):  # optional work after it fails (§17.1132)
            await db_session.execute(text("SELECT 1"))
            raise _OptionalWorkFailed
    await db_session.commit()
    await flywheel.drain_exemplar_withdrawals()
    assert _left(fake) == ["exemplar-other"]


# ---- §17.2076: the scheduled sweep against the real jobs table ----

async def test_the_sweep_removes_only_exemplars_whose_job_is_gone(insert_job, monkeypatch):
    live = await insert_job(status="completed")
    failed = await insert_job(status="failed")
    gone = str(uuid.uuid4())  # never inserted
    fake = FakeMilvus([_row("exemplar-live", live), _row("exemplar-failed", failed), _row("exemplar-gone", gone)])
    monkeypatch.setattr(rp, "_get_client", lambda: fake)
    monkeypatch.setattr(settings, "cache_rag_results", False)
    monkeypatch.setattr(settings, "exemplar_orphan_sweep_enabled", True)
    assert await flywheel.sweep_orphan_exemplars(force=True) == {"removed": 1, "exemplars": 3}
    assert _left(fake) == ["exemplar-failed", "exemplar-live"]
