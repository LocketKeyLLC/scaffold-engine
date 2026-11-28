"""§17.2076–2077 — the engine sweeps orphan exemplars on a schedule; a withdrawal rolled back with its savepoint is
dropped.

§17.2076: a withdrawal still in flight when the engine stops is lost (a background task), and one that fails while
Milvus is down is only logged -- §17.2074 left those rows retrievable until someone ran the orphan script. The
cleanup cycle (in-process loop and the queue worker's ``scaffold.cleanup_sweep``) now deletes ``job_missing``
exemplars at most once per interval, and the lifespan's shutdown waits (bounded) for in-flight withdrawals.

§17.2077: the pending withdrawals were session-wide and rode ``after_commit`` / ``after_rollback`` -- which SQLAlchemy
fires for a SAVEPOINT's release / rollback too. A release scheduled every withdrawal before the outer COMMIT (an
outer rollback could no longer stop it); an unrelated savepoint's rollback dropped the outer transaction's
withdrawals. A withdrawal now belongs to the transaction (or savepoint) that registered it.

Production functions throughout; the stubs are the Milvus client boundary (§17.2074's filter-evaluating fake) and,
for the sweep, the session factory (an in-memory ``jobs`` answer). The savepoint cases run a REAL ``AsyncSession``
(unbound: its transactions, savepoints and session events are SQLAlchemy's own; no statement reaches a database).
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.database as database
import app.modules.rag_pipeline as rp
from app.config import settings
from app.modules import cleanup, flywheel
from app.utils.savepoint import savepoint
from tests.conftest import make_mock_db
from tests.test_an_exemplar_leaves_with_its_job_17_2074 import (
    JOB_A, JOB_B, JOB_FAILED, JOB_GONE, FakeMilvus, _row,
)

pytestmark = pytest.mark.asyncio

JOB_GONE_2 = "c0c0c0c0-d1d1-4e2e-8f3f-a4a4a4a4a4a4"


def _ids(fake: FakeMilvus) -> list[str]:
    return sorted(r["entry_id"] for r in fake.rows)


@pytest.fixture
def mixed_corpus(monkeypatch):
    """A live job's exemplar, a failed job's, two gone jobs', one naming no job, and a research row."""
    fake = FakeMilvus([
        _row("exemplar-a", JOB_A), _row("exemplar-failed", JOB_FAILED),
        _row("exemplar-gone-1", JOB_GONE), _row("exemplar-gone-2", JOB_GONE), _row("exemplar-gone-3", JOB_GONE_2),
        {"entry_id": "exemplar-nojob", "source_type": "exemplar", "source_url": "job:not-a-uuid", "domain": "eng",
         "created_at": 1_000},
        {"entry_id": "scaffold-nfs-mounts", "source_type": "research", "source_url": "https://docs.invalid/nfs",
         "domain": "eng", "created_at": 1_000},
    ])
    monkeypatch.setattr(rp, "_get_client", lambda: fake)
    monkeypatch.setattr(settings, "cache_rag_results", False)
    monkeypatch.setattr(settings, "exemplar_orphan_sweep_enabled", True)
    monkeypatch.setitem(flywheel._orphan_sweep_state, "next_at", None)
    return fake


def _jobs_table(monkeypatch, rows: list[dict]):
    """``async_session()`` answering the jobs lookup with ``rows``."""
    db = make_mock_db(rows)

    class _Session:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    return db


LIVE_JOBS = [{"id": JOB_A, "status": "completed"}, {"id": JOB_FAILED, "status": "failed"}]


# ---- §17.2076: the scheduled sweep ----

async def test_the_sweep_removes_only_rows_whose_job_is_gone(mixed_corpus, monkeypatch, caplog):
    _jobs_table(monkeypatch, LIVE_JOBS)
    with caplog.at_level(logging.INFO, logger="scaffold.flywheel"):
        out = await flywheel.sweep_orphan_exemplars(force=True)
    assert out == {"removed": 3, "exemplars": 6}
    # the failed job's exemplar (--include-not-completed) and the no-job row stay the operator's call
    assert _ids(mixed_corpus) == ["exemplar-a", "exemplar-failed", "exemplar-nojob", "scaffold-nfs-mounts"]
    info = [r for r in caplog.records if "exemplar_orphan_sweep:" in r.getMessage()]
    assert len(info) == 1 and info[0].levelno == logging.INFO
    assert "removed=3" in info[0].getMessage() and JOB_GONE in info[0].getMessage()
    # a second sweep finds nothing and still reports its count
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="scaffold.flywheel"):
        assert await flywheel.sweep_orphan_exemplars(force=True) == {"removed": 0, "exemplars": 3}
    assert any("removed=0" in r.getMessage() for r in caplog.records)


async def test_the_sweep_is_a_no_op_when_disabled(mixed_corpus, monkeypatch):
    _jobs_table(monkeypatch, LIVE_JOBS)
    monkeypatch.setattr(settings, "exemplar_orphan_sweep_enabled", False)
    assert (await flywheel.sweep_orphan_exemplars(force=True))["skipped"]
    monkeypatch.setitem(flywheel._orphan_sweep_state, "next_at", 0.0)
    assert (await flywheel.sweep_orphan_exemplars())["skipped"]
    assert mixed_corpus.queries == [] and mixed_corpus.deletes == [] and len(mixed_corpus.rows) == 7


async def test_a_milvus_failure_is_logged_never_raised(monkeypatch, caplog):
    fake = FakeMilvus([_row("exemplar-gone-1", JOB_GONE)], fail=ConnectionError("milvus unreachable"))
    monkeypatch.setattr(rp, "_get_client", lambda: fake)
    monkeypatch.setattr(settings, "exemplar_orphan_sweep_enabled", True)
    _jobs_table(monkeypatch, LIVE_JOBS)
    with caplog.at_level(logging.WARNING, logger="scaffold.flywheel"):
        assert await flywheel.sweep_orphan_exemplars(force=True) is None
    warn = [r for r in caplog.records if "exemplar_orphan_sweep_failed" in r.getMessage()]
    assert warn and warn[0].levelno == logging.WARNING and "milvus unreachable" in warn[0].getMessage()
    # the delete failing (not the read) is fail-soft too
    fake2 = FakeMilvus([_row("exemplar-a", JOB_A), _row("exemplar-gone-1", JOB_GONE)])
    fake2.delete = lambda **kw: (_ for _ in ()).throw(TimeoutError("deadline exceeded"))
    monkeypatch.setattr(rp, "_get_client", lambda: fake2)
    assert await flywheel.sweep_orphan_exemplars(force=True) is None


async def test_a_database_holding_none_of_the_corpus_jobs_deletes_nothing(mixed_corpus, monkeypatch, caplog):
    """A test database pointed at the live Milvus (or a restore in progress): every exemplar reads as an orphan.
    The sweep refuses rather than empty the corpus."""
    _jobs_table(monkeypatch, [])
    with caplog.at_level(logging.WARNING, logger="scaffold.flywheel"):
        out = await flywheel.sweep_orphan_exemplars(force=True)
    assert out and out.get("refused")
    assert mixed_corpus.deletes == [] and len(mixed_corpus.rows) == 7
    assert any("exemplar_orphan_sweep_refused" in r.getMessage() for r in caplog.records
               if r.levelno == logging.WARNING)


async def test_the_sweep_runs_once_per_interval_and_not_on_the_first_cycle(mixed_corpus, monkeypatch):
    _jobs_table(monkeypatch, LIVE_JOBS)
    monkeypatch.setattr(settings, "exemplar_orphan_sweep_interval_seconds", 3600)
    assert (await flywheel.sweep_orphan_exemplars())["skipped"] == "armed"
    assert (await flywheel.sweep_orphan_exemplars())["skipped"] == "throttled"
    assert mixed_corpus.queries == []
    monkeypatch.setitem(flywheel._orphan_sweep_state, "next_at", 0.0)  # the interval has passed
    assert (await flywheel.sweep_orphan_exemplars())["removed"] == 3
    assert (await flywheel.sweep_orphan_exemplars())["skipped"] == "throttled"


def _quiet_cleanup_siblings(monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def no_db():
        yield None

    import app.modules.cloud_role_tags as crt
    monkeypatch.setattr(cleanup, "async_session", no_db)
    monkeypatch.setattr(cleanup, "reap_stale_jobs", AsyncMock(return_value={}))
    monkeypatch.setattr(cleanup, "sweep_llm_traces", AsyncMock(return_value=0))
    monkeypatch.setattr(cleanup, "sweep_expired", AsyncMock(return_value={}))
    check = AsyncMock()
    monkeypatch.setattr(crt, "check_cloud_role_tags", check)
    return check


async def test_the_cleanup_cycle_runs_the_sweep(mixed_corpus, monkeypatch):
    _jobs_table(monkeypatch, LIVE_JOBS)
    check = _quiet_cleanup_siblings(monkeypatch)
    monkeypatch.setitem(flywheel._orphan_sweep_state, "next_at", 0.0)
    await cleanup._run_once()
    assert _ids(mixed_corpus) == ["exemplar-a", "exemplar-failed", "exemplar-nojob", "scaffold-nfs-mounts"]
    check.assert_awaited_once()
    # disabled: the cycle runs, the corpus is not touched
    mixed_corpus.rows.append(_row("exemplar-gone-4", JOB_GONE))
    monkeypatch.setattr(settings, "exemplar_orphan_sweep_enabled", False)
    monkeypatch.setitem(flywheel._orphan_sweep_state, "next_at", 0.0)
    n = len(mixed_corpus.queries)
    await cleanup._run_once()
    assert len(mixed_corpus.queries) == n and "exemplar-gone-4" in _ids(mixed_corpus)


async def test_a_failing_sweep_never_breaks_the_cleanup_cycle(monkeypatch):
    fake = FakeMilvus([_row("exemplar-gone-1", JOB_GONE)], fail=ConnectionError("milvus unreachable"))
    monkeypatch.setattr(rp, "_get_client", lambda: fake)
    monkeypatch.setattr(settings, "exemplar_orphan_sweep_enabled", True)
    monkeypatch.setitem(flywheel._orphan_sweep_state, "next_at", 0.0)
    _jobs_table(monkeypatch, LIVE_JOBS)
    check = _quiet_cleanup_siblings(monkeypatch)
    await cleanup._run_once()
    check.assert_awaited_once()  # the pass after it still ran


async def test_the_queue_workers_cleanup_task_runs_the_sweep(mixed_corpus, monkeypatch):
    pytest.importorskip("procrastinate")
    from app.queue import cleanup_sweep
    _jobs_table(monkeypatch, LIVE_JOBS)
    monkeypatch.setattr(cleanup, "reap_stale_jobs", AsyncMock(return_value={}))
    monkeypatch.setattr(cleanup, "sweep_expired", AsyncMock(return_value={}))
    monkeypatch.setitem(flywheel._orphan_sweep_state, "next_at", 0.0)
    out = await cleanup_sweep(timestamp=0)
    assert out["exemplar_orphans"] == {"removed": 3, "exemplars": 6}
    assert "exemplar-gone-1" not in _ids(mixed_corpus)


# ---- §17.2076: shutdown drains in-flight withdrawals ----

async def test_shutdown_waits_for_an_in_flight_withdrawal(monkeypatch):
    done: list[str] = []

    async def slow_withdraw(job_id, **kw):
        await asyncio.sleep(0.05)
        done.append(job_id)
        return 1

    monkeypatch.setattr(flywheel, "withdraw_exemplar", slow_withdraw)
    assert flywheel.schedule_exemplar_withdrawal(JOB_A, reason="job_deleted") is not None
    assert done == []
    assert await flywheel.drain_exemplar_withdrawals_at_shutdown(timeout=5.0) == 0
    assert done == [JOB_A]


async def test_shutdown_drain_is_bounded_and_cancels_nothing(monkeypatch, caplog):
    gate = asyncio.Event()

    async def stuck_withdraw(job_id, **kw):
        await gate.wait()
        return 1

    monkeypatch.setattr(flywheel, "withdraw_exemplar", stuck_withdraw)
    task = flywheel.schedule_exemplar_withdrawal(JOB_A, reason="retract")
    with caplog.at_level(logging.WARNING, logger="scaffold.flywheel"):
        assert await flywheel.drain_exemplar_withdrawals_at_shutdown(timeout=0.05) == 1
    assert any("exemplar_withdraw_drain_timeout" in r.getMessage() for r in caplog.records)
    assert task is not None and not task.done()
    gate.set()
    await flywheel.drain_exemplar_withdrawals()
    assert task.done() and task.result() == 1


async def test_the_lifespan_drains_withdrawals_before_milvus_closes():
    """The lifespan cannot run in a unit test (it boots every service), so its source is read: the drain sits in the
    shutdown half (after ``yield``) and before the Milvus client closes."""
    import app.main as main
    src = inspect.getsource(main.lifespan)
    shutdown = src[src.index("\n    yield\n"):]
    assert "drain_exemplar_withdrawals_at_shutdown()" in shutdown
    assert shutdown.index("drain_exemplar_withdrawals_at_shutdown()") < shutdown.index("close_milvus_client")
    assert shutdown.index("shutdown_all()") < shutdown.index("drain_exemplar_withdrawals_at_shutdown()")


# ---- §17.2077: a withdrawal belongs to its transaction / savepoint ----

@pytest.fixture
def two_jobs(monkeypatch):
    fake = FakeMilvus([_row("exemplar-a", JOB_A), _row("exemplar-b", JOB_B)])
    monkeypatch.setattr(rp, "_get_client", lambda: fake)
    monkeypatch.setattr(settings, "cache_rag_results", False)
    return fake


async def _settle(fake: FakeMilvus) -> list[str]:
    await flywheel.drain_exemplar_withdrawals()
    return _ids(fake)


class _Boom(Exception):
    pass


async def test_a_retract_in_a_rolled_back_savepoint_withdraws_nothing(two_jobs):
    db = AsyncSession()
    with pytest.raises(_Boom):
        async with db.begin_nested():
            assert flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="t") is True
            raise _Boom
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-a", "exemplar-b"] and two_jobs.queries == []


async def test_a_retract_in_a_released_savepoint_waits_for_the_outer_commit(two_jobs):
    db = AsyncSession()
    async with db.begin_nested():
        flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="t")
    assert await _settle(two_jobs) == ["exemplar-a", "exemplar-b"], "a RELEASE is not the commit"
    assert two_jobs.queries == []
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-b"]


async def test_a_released_savepoint_then_an_outer_rollback_withdraws_nothing(two_jobs):
    db = AsyncSession()
    async with db.begin_nested():
        flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="t")
    await db.rollback()
    await db.commit()  # a later commit on the same session carries nothing
    assert await _settle(two_jobs) == ["exemplar-a", "exemplar-b"] and two_jobs.queries == []


async def test_an_unrelated_savepoint_rollback_keeps_the_outer_withdrawal(two_jobs):
    db = AsyncSession()
    flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="t")
    with pytest.raises(_Boom):
        async with db.begin_nested():  # optional work that failed (§17.1132)
            raise _Boom
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-b"]


async def test_nested_twice(two_jobs):
    # inner released into the middle, the middle rolled back: both dropped; the outer's own survives
    db = AsyncSession()
    flywheel.withdraw_exemplar_after_commit(db, JOB_B, reason="outer")
    with pytest.raises(_Boom):
        async with db.begin_nested():
            async with db.begin_nested():
                flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="inner")
            raise _Boom
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-a"]

    # inner rolled back, the middle (with its own) released: only the middle's
    two_jobs.rows = [_row("exemplar-a", JOB_A), _row("exemplar-b", JOB_B)]
    db = AsyncSession()
    async with db.begin_nested():
        flywheel.withdraw_exemplar_after_commit(db, JOB_B, reason="middle")
        with pytest.raises(_Boom):
            async with db.begin_nested():
                flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="inner")
                raise _Boom
    assert await _settle(two_jobs) == ["exemplar-a", "exemplar-b"]
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-a"]

    # both released: withdrawn at the outer commit, not before
    two_jobs.rows = [_row("exemplar-a", JOB_A), _row("exemplar-b", JOB_B)]
    db = AsyncSession()
    async with db.begin_nested():
        async with db.begin_nested():
            flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="inner")
    assert await _settle(two_jobs) == ["exemplar-a", "exemplar-b"]
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-b"]


async def test_the_engines_savepoint_helper_path(two_jobs):
    """`async with savepoint(db)` (§17.1132) is `begin_nested()` on a real session -- the same rules hold."""
    db = AsyncSession()
    try:
        async with savepoint(db):
            flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="t")
            raise _Boom
    except _Boom:
        pass
    async with savepoint(db):
        flywheel.withdraw_exemplar_after_commit(db, JOB_B, reason="t")
    assert await _settle(two_jobs) == ["exemplar-a", "exemplar-b"]
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-a"]


async def test_plain_commit_and_rollback_are_unchanged(two_jobs):
    """The §17.2074 cases, each inside an open transaction (as every caller is: its UPDATE already ran)."""
    db = AsyncSession()
    await db.begin()
    flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="t")
    await db.rollback()
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-a", "exemplar-b"]
    await db.begin()
    flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="t")
    assert await _settle(two_jobs) == ["exemplar-a", "exemplar-b"], "nothing before the commit"
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-b"]
    n = len(two_jobs.queries)
    await db.commit()  # once only
    assert await _settle(two_jobs) == ["exemplar-b"] and len(two_jobs.queries) == n
    # a session closed without committing withdraws nothing
    db2 = AsyncSession()
    await db2.begin()
    flywheel.withdraw_exemplar_after_commit(db2, JOB_B, reason="t")
    await db2.close()
    assert await _settle(two_jobs) == ["exemplar-b"]


async def test_a_withdrawal_asked_before_any_statement_belongs_to_the_transaction_it_begins(two_jobs):
    """No transaction open yet: registering begins the one the caller's next statement would have, so a rollback
    drops it (before, a no-op rollback left it for the session's NEXT commit)."""
    db = AsyncSession()
    flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="t")
    await db.rollback()
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-a", "exemplar-b"] and two_jobs.queries == []
    flywheel.withdraw_exemplar_after_commit(db, JOB_A, reason="t")
    await db.commit()
    assert await _settle(two_jobs) == ["exemplar-b"]
