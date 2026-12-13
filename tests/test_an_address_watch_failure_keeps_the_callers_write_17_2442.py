r"""§17.2442 — a DB error inside the address watch rolls back only the watch's own work.

`supervised_runs.resolve_run` writes the node's `done` (uncommitted) and then calls `address_watch.after_run` on the
same session; `carry` ran its SELECTs / set_environment / insert_node there inside `except Exception: log`, with no
savepoint. An error before carry's commit left the transaction aborted, the caller's next statement raised
InFailedSqlTransaction, and the `done` write was lost. A real session against this lane's own test database.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.modules import address_watch as aw


@pytest.fixture
def moved(monkeypatch):
    async def _measure(spec, guests):
        return {"101": "10.9.0.5"}
    monkeypatch.setattr(aw, "measure", _measure)
    monkeypatch.setattr(aw, "moves", lambda before, after: [{"id": "101", "old": "10.9.0.4", "new": "10.9.0.5"}])


async def _caller_write(db, v: str):
    """The caller's own uncommitted write (resolve_run's `status='done'`), on a scratch table of this lane's test DB."""
    await db.execute(text("CREATE TABLE IF NOT EXISTS aw_probe_2442 (v text)"))
    await db.commit()
    await db.execute(text("INSERT INTO aw_probe_2442 VALUES (:v)"), {"v": v})


async def _rows(db, v: str) -> list:
    return (await db.execute(text("SELECT v FROM aw_probe_2442 WHERE v = :v"), {"v": v})).scalars().all()


async def _drop():
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DROP TABLE IF EXISTS aw_probe_2442"))
        await db.commit()


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_a_failure_before_the_watch_commits_leaves_the_callers_write_standing(moved, monkeypatch):
    from app.database import async_session

    async def _carry(db, *a, **k):
        await db.execute(text("SELECT 1 / 0"))                 # any SQL error inside the watch
    monkeypatch.setattr(aw, "carry", _carry)
    try:
        async with async_session() as db:
            await _caller_write(db, "before")
            assert await aw.after_run(db, None, "j", "T1", {"101": False}, {"101": "10.9.0.4"}) is None
            # the caller's session is usable and its uncommitted write is still there
            assert await _rows(db, "before") == ["before"]
            await db.rollback()
    finally:
        await _drop()


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_a_failure_after_the_watch_committed_leaves_the_session_usable(moved, monkeypatch):
    from app.database import async_session

    async def _carry(db, *a, **k):
        await db.commit()                                      # carry commits (insert_node does too) ...
        await db.execute(text("SELECT 1 / 0"))                 # ... and then fails
    monkeypatch.setattr(aw, "carry", _carry)
    try:
        async with async_session() as db:
            await _caller_write(db, "after")
            assert await aw.after_run(db, None, "j", "T1", {"101": False}, {"101": "10.9.0.4"}) is None
            assert await _rows(db, "after") == ["after"]          # went out with the watch's commit; session usable
    finally:
        await _drop()


@pytest.mark.integration
@pytest.mark.timeout(900)
async def test_a_watch_that_succeeds_returns_its_result(moved, monkeypatch):
    from app.database import async_session

    async def _carry(db, *a, **k):
        await db.execute(text("SELECT 1"))
        await db.commit()
        return {"moved": ["x"]}
    monkeypatch.setattr(aw, "carry", _carry)
    async with async_session() as db:
        assert await aw.after_run(db, None, "j", "T1", {"101": False}, {"101": "10.9.0.4"}) == {"moved": ["x"]}
