"""§17.2870–2875 — fail-open DB work on the CALLER's session keeps the caller's transaction.

Review 2026-12-12 exec-18 left nine sites on ``_CALLER_SESSION_DEBT`` (tests/test_session_reuse_after_error.py): each
ran a statement on a session its caller passed in, swallowed the error and returned a fail-open value. Postgres had
already aborted the transaction, so the caller's next statement raised "current transaction is aborted" and its
earlier writes were lost at commit. Each optional statement now runs inside ``savepoint(db)`` (or the handler rolls
back where the body commits), and the debt list is empty.

Proof, against the REAL test Postgres: the caller writes a row, the optional statement is made to fail on the
server (``SELECT 1/0`` in place of the function's own SQL), the function returns its fail-open value, and the caller
then writes again and commits. A fresh session must read the caller's LAST write. Without the savepoint the second
write raises and nothing commits.
"""
from __future__ import annotations

import os
import uuid
from contextlib import contextmanager

import pytest

# Bound at collection (see test_session_reuse_after_error.py): a later test stubs `sqlalchemy` in sys.modules.
try:
    import sqlalchemy as _sa
    from sqlalchemy import text as _real_text
    from app.database import async_session as _async_session
    from app.modules import assist_state_check, runbook_inputs, supervised_runs
    from app.observability import alerts, calibration_watchdog
    from app.utils import cost_tracking, embedder_drift
    _IMPORT_ERROR = None
except Exception as _exc:  # noqa: BLE001
    _IMPORT_ERROR = repr(_exc)

pytestmark = pytest.mark.asyncio

JOB = "5e5e5e5e-1a1a-4b2b-8c3c-0d0d0d0d0d0d"
SID = "6f6f6f6f-2b2b-4c3c-9d4d-1e1e1e1e1e1e"


def _need_db():
    if "_test" not in (os.environ.get("DATABASE_URL") or ""):
        pytest.skip("needs the test database (container lane)")
    if _IMPORT_ERROR:
        pytest.skip(f"app modules not importable at collection (a sys.modules stub landed first): {_IMPORT_ERROR}")


@contextmanager
def _poisoned(monkeypatch, module):
    """Every ``text(...)`` the module builds (module-level or a function-local ``from sqlalchemy import text``)
    becomes a statement the SERVER rejects, so the transaction is really aborted."""
    def bad(_sql, *a, **k):
        return _real_text("SELECT 1/0")
    with monkeypatch.context() as m:
        if hasattr(module, "text"):
            m.setattr(module, "text", bad)
        m.setattr(_sa, "text", bad)
        yield


async def _caller_keeps_its_transaction(monkeypatch, module, call):
    _need_db()
    key = f"t17_2870_{uuid.uuid4().hex[:10]}"
    try:
        async with _async_session() as db:
            await db.execute(_real_text("INSERT INTO cache_metadata (key, value) VALUES (:k, 'earlier')"), {"k": key})
            with _poisoned(monkeypatch, module):
                result = await call(db)
            await db.execute(_real_text("UPDATE cache_metadata SET value = 'later' WHERE key = :k"), {"k": key})
            await db.commit()
        async with _async_session() as db:
            value = (await db.execute(_real_text("SELECT value FROM cache_metadata WHERE key = :k"), {"k": key})).scalar()
        assert value == "later", value
        return result
    finally:
        async with _async_session() as db:
            await db.execute(_real_text("DELETE FROM cache_metadata WHERE key = :k"), {"k": key})
            await db.commit()


# ── assist family (§17.2870–2872) ─────────────────────────────────────────────

async def test_pending_state_check_read_failure_keeps_the_callers_work(monkeypatch):
    out = await _caller_keeps_its_transaction(
        monkeypatch, assist_state_check, lambda db: assist_state_check.get_pending_state_check(db=db, session_id=SID))
    assert out is None


async def test_state_check_done_read_failure_keeps_the_callers_work(monkeypatch):
    out = await _caller_keeps_its_transaction(
        monkeypatch, assist_state_check,
        lambda db: assist_state_check.state_check_done_on_step(db=db, session_id=SID, node_key="T1"))
    assert out is False


async def test_job_environment_ledger_read_failure_keeps_the_callers_work(monkeypatch):
    out = await _caller_keeps_its_transaction(
        monkeypatch, runbook_inputs, lambda db: runbook_inputs._job_environment_ledger(db, JOB))
    assert out == {}


async def test_referenced_step_lookup_failure_keeps_the_callers_work(monkeypatch):
    node = {"node_key": "T5", "description": "Writes the sysctl config file. Same contents as T2."}
    out = await _caller_keeps_its_transaction(
        monkeypatch, supervised_runs, lambda db: supervised_runs.inherit_referenced_step_text(db, JOB, node))
    assert out == node


async def test_prior_attempt_read_failure_keeps_the_callers_work(monkeypatch):
    node = {"node_key": "T3", "output_text": "", "last_verification_reason": ""}
    out = await _caller_keeps_its_transaction(
        monkeypatch, supervised_runs, lambda db: supervised_runs.recover_prior_attempt(db, JOB, node))
    assert out == node


# ── observability family (§17.2873) ───────────────────────────────────────────

async def test_alert_cooldown_read_failure_keeps_the_callers_work(monkeypatch):
    out = await _caller_keeps_its_transaction(
        monkeypatch, alerts, lambda db: alerts._is_in_cooldown(db, "kind:t17_2873", 600))
    assert out is False


async def test_calibration_probe_failure_keeps_the_callers_work(monkeypatch):
    from datetime import date
    out = await _caller_keeps_its_transaction(
        monkeypatch, calibration_watchdog,
        lambda db: calibration_watchdog._saw_calibration_today(db, date(2026, 12, 14)))
    assert out is True


# ── utils family (§17.2874–2875) ──────────────────────────────────────────────

async def test_model_rate_lookup_failure_keeps_the_callers_work(monkeypatch):
    out = await _caller_keeps_its_transaction(
        monkeypatch, cost_tracking, lambda db: cost_tracking._lookup_rate_exact(db, "openai", "t17-2874-model"))
    assert out is None


async def test_embedder_drift_read_failure_keeps_the_callers_work(monkeypatch):
    out = await _caller_keeps_its_transaction(
        monkeypatch, embedder_drift, lambda db: embedder_drift.check_embedder_drift(db))
    assert out["outcome"] == "skipped" and out["reason"] == "db_read_failed", out


async def test_embedder_drift_failed_write_leaves_the_session_usable(monkeypatch):
    """The write blocks COMMIT inside the try, so a savepoint there would be committed with the outer transaction:
    the handler rolls back instead, and the caller's session answers its next statement."""
    _need_db()
    monkeypatch.setattr(embedder_drift, "_METADATA_KEY", f"t17_2875_{uuid.uuid4().hex[:10]}")  # stored is None

    def insert_fails(sql, *a, **k):
        return _real_text("SELECT 1/0") if "INSERT" in sql else _real_text(sql)
    monkeypatch.setattr(embedder_drift, "text", insert_fails)
    async with _async_session() as db:
        out = await embedder_drift.check_embedder_drift(db)
        assert out["outcome"] == "skipped" and out["reason"] == "db_write_failed", out
        assert (await db.execute(_real_text("SELECT 41 + 1"))).scalar() == 42
