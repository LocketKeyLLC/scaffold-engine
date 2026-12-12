"""§17.2602 — the engine's Postgres connections carry statement / idle-in-transaction limits, and migrations a
bounded lock wait.

Live before: `show statement_timeout` and `show idle_in_transaction_session_timeout` were both 0, so a handler that
left a transaction open across a stream held its connection and locks forever, and an ALTER TABLE queued behind it.
Real Postgres (the worktree's test DB): the values are read back with SHOW on a connection the production engine
opened, and a session left idle in a transaction is actually terminated.
"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text

from app.config import settings
from app.database import async_session, server_settings
from app.migrations import migration_session_settings

pytestmark = pytest.mark.asyncio


async def _show(db, name: str) -> str:
    return str((await db.execute(text(f"SHOW {name}"))).scalar())


async def test_every_engine_connection_carries_the_limits():
    async with async_session() as db:
        assert await _show(db, "statement_timeout") == f"{settings.db_statement_timeout_ms // 60_000}min"
        assert await _show(db, "idle_in_transaction_session_timeout") == \
            f"{settings.db_idle_in_transaction_timeout_ms // 60_000}min"
        assert await _show(db, "lock_timeout") == "0"            # app row locks wait for each other by design


def test_the_settings_map_and_zero_means_unset(monkeypatch):
    monkeypatch.setattr(settings, "db_statement_timeout_ms", 1234)
    monkeypatch.setattr(settings, "db_idle_in_transaction_timeout_ms", 0)
    monkeypatch.setattr(settings, "db_lock_timeout_ms", 50)
    assert server_settings() == {"statement_timeout": "1234", "lock_timeout": "50"}


async def test_a_runaway_statement_is_cancelled():
    async with async_session() as db:
        await db.execute(text("SET LOCAL statement_timeout = 200"))   # the same GUC, scaled down for the test
        with pytest.raises(Exception) as e:
            await db.execute(text("SELECT pg_sleep(5)"))
        assert "statement timeout" in str(e.value).lower()
        await db.rollback()


async def test_a_session_left_idle_in_a_transaction_is_ended():
    async with async_session() as db:
        # the same GUC, scaled down; set inside the open transaction (a commit would hand the connection back)
        await db.execute(text("SET idle_in_transaction_session_timeout = 300"))
        await db.execute(text("SELECT 1"))                            # then sit idle in the transaction
        await asyncio.sleep(1.0)
        with pytest.raises(Exception) as e:
            await db.execute(text("SELECT 1"))
        msg = str(e.value).lower()
        assert "idle-in-transaction" in msg or "connection" in msg or "closed" in msg


async def test_a_migration_runs_with_a_bounded_lock_wait_and_no_statement_limit():
    async with async_session() as db:
        async with db.begin():
            for stmt in migration_session_settings():
                await db.execute(text(stmt))
            assert await _show(db, "statement_timeout") == "0"
            lt = settings.db_migration_lock_timeout_ms
            assert await _show(db, "lock_timeout") == (f"{lt // 1000}s" if lt % 60_000 else f"{lt // 60_000}min")
