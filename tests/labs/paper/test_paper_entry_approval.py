# tests/test_paper_entry_approval.py
"""Tests for the paper trading lab approval entry point.

§17.2164 — the entry point runs the batch's own path (proposer, risk screen with the live account, audit-trail
writes) and asks the operator once per written proposal. The old tests stood in for `generate_signals`,
`propose_trades` and `evaluate_proposal` with the shapes the code assumed, so its three crashes never showed;
the unmocked run is in test_every_proposal_is_screened_17_2164.py. These cover the orchestration around the batch."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.paper_entry_approval import run_approval_entry_point

BATCH = "app.modules.paper_entry_approval.run_on_demand_batch"
ASK = "app.modules.paper_entry_approval.request_approval"


def _written(pid: int, ticker: str = "SPY") -> dict:
    return {"proposal_id": pid, "ticker": ticker, "side": "buy", "quantity": "0.166667", "limit_price": "600",
            "rationale": "Congressional disclosure", "risk_metrics": {"equity": "100000"}}


def _batch(results=(), rejected=(), **extra) -> dict:
    return {"signals": len(results) + len(rejected), "proposals": len(results) + len(rejected),
            "proposals_written": len(results), "risk_checks_written": len(results),
            "results": list(results), "rejected": list(rejected), **extra}


@pytest.mark.asyncio
async def test_nothing_written_asks_nothing():
    asked = AsyncMock()
    with patch(BATCH, new=AsyncMock(return_value=_batch())), patch(ASK, new=asked):
        result = await run_approval_entry_point()
    assert result == {"signals": 0, "proposals": 0, "approvals_requested": 0, "approvals": 0, "results": []}
    asked.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_question_per_written_proposal_with_what_the_gate_shows():
    asked = AsyncMock(side_effect=[{"job_id": "j1"}, {"job_id": "j2"}])
    rejected = [{"ticker": "GME", "side": "buy", "quantity": "4", "reason": "GME is not on the allow-list"}]
    with patch(BATCH, new=AsyncMock(return_value=_batch([_written(7), _written(8, "AAPL")], rejected))), \
         patch(ASK, new=asked):
        result = await run_approval_entry_point()
    assert asked.await_count == 2
    shown = asked.await_args_list[0].args[0]
    assert shown["proposal_id"] == 7 and shown["symbol"] == "SPY"
    assert shown["quantity"] == Decimal("0.166667") and shown["limit_price"] == Decimal("600")
    assert shown["risk_check"]["allowed"] is True
    assert result["approvals_requested"] == 2 and result["approvals"] == 0
    assert result["results"] == [
        {"proposal_id": 7, "ticker": "SPY", "decision": "pending", "job_id": "j1"},
        {"proposal_id": 8, "ticker": "AAPL", "decision": "pending", "job_id": "j2"},
        {"proposal_id": None, "ticker": "GME", "decision": "rejected", "reason": "GME is not on the allow-list"},
    ]


@pytest.mark.asyncio
async def test_a_batch_that_could_not_read_the_account_says_so():
    with patch(BATCH, new=AsyncMock(return_value=_batch(aborted="the paper account could not be read"))), \
         patch(ASK, new=AsyncMock()):
        result = await run_approval_entry_point()
    assert result["aborted"] == "the paper account could not be read" and result["results"] == []


@pytest.mark.asyncio
async def test_passes_timestamp_and_db_to_the_batch():
    ts = datetime(2026, 1, 5, 14, 0, tzinfo=timezone.utc)
    db = MagicMock()
    db.close = AsyncMock()
    batch = AsyncMock(return_value=_batch())
    with patch(BATCH, new=batch), patch(ASK, new=AsyncMock()):
        await run_approval_entry_point(db=db, timestamp=ts)
    assert batch.await_args.kwargs == {"db": db, "timestamp": ts}
    db.close.assert_not_awaited()                                   # a caller's session is the caller's


@pytest.mark.asyncio
async def test_own_db_session_is_closed():
    session = MagicMock()
    session.close = AsyncMock()
    with patch("app.modules.paper_entry_approval.async_session", return_value=session), \
         patch(BATCH, new=AsyncMock(return_value=_batch())), patch(ASK, new=AsyncMock()):
        await run_approval_entry_point()
    session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_request_approval_exception_propagates():
    with patch(BATCH, new=AsyncMock(return_value=_batch([_written(1)]))), \
         patch(ASK, new=AsyncMock(side_effect=RuntimeError("decision job failed"))):
        with pytest.raises(RuntimeError, match="decision job failed"):
            await run_approval_entry_point()
