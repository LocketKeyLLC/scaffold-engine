# tests/test_paper_entry_approval.py
"""Tests for the paper trading lab approval entry point (POST /labs/paper/approval).

§17.2677 -- every batch asks the operator about each proposal it writes; this entry point no longer re-runs the
batch: it asks about today's proposals that are still waiting (no approval row, no open question), and nothing
while the strategy is paused (§17.2683). Real test database; the decision-job opener is stood in for."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.paper_audit_trail_writer import write_approval, write_proposal, write_signal
from app.modules.paper_entry_approval import run_approval_entry_point

ASK = "app.modules.paper_entry_approval.request_approval"


async def _proposal(ticker: str, *, days_ago: int = 0) -> int:
    async with async_session() as db:
        item = (await db.execute(text(
            "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
            "VALUES ('congress', :e, now(), CAST(:j AS json)) RETURNING id"),
            {"e": uuid4().hex, "j": json.dumps({"ticker": ticker})})).scalar_one()
        await db.commit()
    sid = await write_signal(ingested_item_id=item, ticker=ticker, signal_type="congress_trade", direction="long",
                             rationale="t")
    if not days_ago:
        return await write_proposal(signal_id=sid, ticker=ticker, side="buy", quantity="0.5", order_type="limit",
                                    limit_price="600", rationale="Congressional disclosure")
    async with async_session() as db:
        pid = (await db.execute(text(
            "INSERT INTO proposal (signal_id, ticker, side, quantity, order_type, rationale, data_ts, model_ts) "
            "VALUES (:s, :t, 'buy', 1, 'market', 'old', :ts, :ts) RETURNING id"),
            {"s": sid, "t": ticker, "ts": datetime.now(timezone.utc) - timedelta(days=days_ago)})).scalar_one()
        await db.commit()
    return pid


@pytest.mark.asyncio
async def test_asks_only_todays_proposals_with_no_answer():
    waiting = await _proposal("SPY")
    answered = await _proposal("AAPL")
    await write_approval(proposal_id=answered, operator_id="operator", decision="rejected", reason="no")
    await _proposal("MSFT", days_ago=2)                         # expired: not asked about
    asked = AsyncMock(return_value={"job_id": "j1"})
    with patch(ASK, new=asked):
        result = await run_approval_entry_point()
    assert asked.await_count == 1
    shown = asked.await_args.args[0]
    assert shown["proposal_id"] == waiting and shown["symbol"] == "SPY"
    assert shown["quantity"] == Decimal("0.5") and shown["limit_price"] == Decimal("600")
    assert shown["risk_check"]["allowed"] is True
    assert result == {"approvals_requested": 1, "approvals": 0,
                      "results": [{"proposal_id": waiting, "ticker": "SPY", "decision": "pending", "job_id": "j1"}]}


@pytest.mark.asyncio
async def test_a_proposal_with_an_open_question_is_not_asked_twice():
    pid = await _proposal("SPY")
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO jobs (title, input_text, status, owner, metadata) VALUES (:t, :t, 'awaiting_decision', "
            "'operator', CAST(:m AS jsonb))"),
            {"t": f"Paper proposal {pid}",
             "m": json.dumps({"on_answer": "app.modules.paper_operator_approval_gate:handle_approval_answer"})})
        await db.commit()
    asked = AsyncMock()
    with patch(ASK, new=asked):
        result = await run_approval_entry_point()
    asked.assert_not_awaited()
    assert result["approvals_requested"] == 0


@pytest.mark.asyncio
async def test_a_paused_strategy_asks_nothing():
    await _proposal("SPY")
    asked = AsyncMock()
    with patch("app.modules.paper_lab_schedule.strategy_pause",
               new=AsyncMock(return_value={"job_id": None, "reason": "the operator chose to keep it paused"})), \
         patch(ASK, new=asked):
        result = await run_approval_entry_point()
    asked.assert_not_awaited()
    assert result["paused"] is True and result["reason"] == "the operator chose to keep it paused"


@pytest.mark.asyncio
async def test_own_db_session_is_closed():
    session = MagicMock()
    session.close = AsyncMock()
    with patch("app.modules.paper_entry_approval.async_session", return_value=session), \
         patch("app.modules.paper_lab_schedule.strategy_pause", new=AsyncMock(return_value={"reason": "x"})):
        await run_approval_entry_point()
    session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_request_approval_exception_propagates():
    await _proposal("SPY")
    with patch(ASK, new=AsyncMock(side_effect=RuntimeError("decision job failed"))):
        with pytest.raises(RuntimeError, match="decision job failed"):
            await run_approval_entry_point()
