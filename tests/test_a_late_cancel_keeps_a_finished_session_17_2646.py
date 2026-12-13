"""§17.2646 — a cancelled research run records WHY, and a late cancel cannot overwrite a finished session (rag-13).

Every cancellation was recorded as `client_disconnect` (an operator's cancel and a deploy's shutdown too), and the
cancel / pause-expiry finalize had no status predicate and wrote `summary = NULL` unconditionally, so a late one
could turn a completed row into `cancelled` with its summary gone. Runs against the lane's own test database."""
from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules import research_state as rs


async def _row(sid: str) -> tuple:
    async with async_session() as db:
        r = (await db.execute(text("SELECT status, summary, error_message FROM research_sessions WHERE id = :s"),
                              {"s": sid})).first()
    return tuple(r) if r else ()


async def _insert(status: str, summary: str | None) -> str:
    sid = str(uuid.uuid4())
    async with async_session() as db:
        await db.execute(text("INSERT INTO research_sessions (id, topic, status, summary) VALUES (:i, :t, :s, :m)"),
                         {"i": sid, "t": "widget daemon §17.2646", "s": status, "m": summary})
        await db.commit()
    return sid


async def _drop(*sids: str) -> None:
    async with async_session() as db:
        for sid in sids:
            await db.execute(text("DELETE FROM research_sessions WHERE id = :i"), {"i": sid})
        await db.commit()


@pytest.mark.asyncio
async def test_a_late_cancel_does_not_overwrite_a_completed_row_and_a_live_one_is_cancelled():
    done = await _insert("completed", "The widget daemon reads widget.conf.")
    live = await _insert("running", None)
    try:
        for sid in (done, live):
            await rs._finalize_session(sid, "cancelled", 5, error_message="operator_cancel", only_if_live=True)
        assert await _row(done) == ("completed", "The widget daemon reads widget.conf.", None)
        assert await _row(live) == ("cancelled", None, "operator_cancel")
        # a finalize without a summary never NULLs a stored one
        await rs._finalize_session(done, "completed", 9)
        assert (await _row(done))[1] == "The widget daemon reads widget.conf."
    finally:
        await _drop(done, live)


def test_the_cancel_reason_is_the_cancellers_message():
    assert rs.cancel_reason_of(asyncio.CancelledError("operator_cancel")) == "operator_cancel"
    assert rs.cancel_reason_of(asyncio.CancelledError("shutdown")) == "shutdown"
    assert rs.cancel_reason_of(asyncio.CancelledError()) == "client_disconnect"
    assert rs.cancel_reason_of(GeneratorExit()) == "client_disconnect"


@pytest.mark.asyncio
async def test_a_task_cancelled_with_a_reason_is_finalized_with_it(monkeypatch):
    calls: list[tuple] = []

    async def fin(sid, status, dur, summary=None, error_message=None, *, only_if_live=False):
        calls.append((sid, status, error_message, only_if_live))

    class _RA:
        _finalize_session = staticmethod(fin)
    monkeypatch.setattr(rs, "_ra", lambda: _RA)

    async def inner():
        yield "started"
        await asyncio.sleep(3600)

    async def consume():
        async for _ in rs._run_with_session_lifecycle("sid-x", inner, 0.0, "t"):
            pass
    for reason, expected in (("operator_cancel", "operator_cancel"), (None, "client_disconnect")):
        task = asyncio.create_task(consume())
        await asyncio.sleep(0.01)
        task.cancel(reason) if reason else task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls[-1] == ("sid-x", "cancelled", expected, True)
