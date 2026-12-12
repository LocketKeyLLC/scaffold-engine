# tests/test_paper_execution_entry_point.py
"""Tests for app.modules.paper_execution_entry_point.

§17.2676/§17.2680 -- POST /execution picks the approvals still to send (approved, no broker order row, not refused
at send time -- whoever approved them) and sends each through `paper_order_executor.submit_approved`, the one send
chokepoint (tested end to end in test_one_send_chokepoint_17_2680.py). Here `submit_approved` is stood in for, to
read which approvals the entry point hands it and how it reports each outcome."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.paper_audit_trail_writer import write_approval, write_proposal, write_risk_check, write_signal
from app.modules.paper_execution_entry_point import PAPER_BASE_URL, run_execution_entry_point

SUBMIT = "app.modules.paper_execution_entry_point.submit_approved"


async def _approval(ticker: str, *, operator_id: str = "operator", decision: str = "approved") -> tuple[int, int]:
    async with async_session() as db:
        item = (await db.execute(text(
            "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
            "VALUES ('congress', :e, :p, CAST(:j AS json)) RETURNING id"),
            {"e": uuid4().hex, "p": datetime.now(timezone.utc), "j": json.dumps({"ticker": ticker})})).scalar_one()
        await db.commit()
    sid = await write_signal(ingested_item_id=item, ticker=ticker, signal_type="congress_trade", direction="long",
                             rationale="t")
    pid = await write_proposal(signal_id=sid, ticker=ticker, side="buy", quantity="1", order_type="market",
                               limit_price=None, rationale="t")
    aid = await write_approval(proposal_id=pid, operator_id=operator_id, decision=decision, reason=None)
    return aid, pid


def test_paper_base_url_is_fixed():
    assert PAPER_BASE_URL == "https://paper-api.alpaca.markets"


@pytest.mark.asyncio
async def test_only_unsent_unrefused_approvals_are_sent_whoever_approved_them():
    sent_aid, sent_pid = await _approval("SPY")
    async with async_session() as db:
        await db.execute(text("INSERT INTO broker_order_id (approval_id, proposal_id, broker_order_id) "
                              "VALUES (:a, :p, 'already-sent')"), {"a": sent_aid, "p": sent_pid})
        await db.commit()
    refused_aid, refused_pid = await _approval("MSFT")
    await write_risk_check(proposal_id=refused_pid, check_type="pre_send", passed=False, reason="expired",
                           metrics={})
    await _approval("NVDA", decision="rejected")
    labelled, _ = await _approval("AAPL", operator_id="Approve")   # recorded before §17.2676: still the lab's
    other, _ = await _approval("JPM", operator_id="someone-else")
    submit = AsyncMock(side_effect=[
        {"status": "submitted", "order": SimpleNamespace(id="broker-1")},
        RuntimeError("alpaca down"),
    ])
    with patch(SUBMIT, new=submit):
        async with async_session() as db:
            result = await run_execution_entry_point(db=db, timestamp=datetime.now(timezone.utc))
    assert [c.args[0] for c in submit.await_args_list] == [labelled, other]
    assert result["orders"] == 1 and result["proposals"] == 2
    assert [(r["approval_id"], r["status"]) for r in result["results"]] == [(labelled, "sent"), (other, "error")]
    assert result["results"][0]["broker_order_id"] == "broker-1"


@pytest.mark.asyncio
async def test_a_refusal_at_send_time_is_reported_with_its_reason():
    aid, _ = await _approval("SPY")
    submit = AsyncMock(return_value={"status": "refused", "reason": "risk screen at send time: daily loss",
                                     "order": None})
    with patch(SUBMIT, new=submit):
        async with async_session() as db:
            result = await run_execution_entry_point(db=db, timestamp=datetime.now(timezone.utc))
    assert result["orders"] == 0
    assert result["results"] == [{"approval_id": aid, "proposal_id": result["results"][0]["proposal_id"],
                                  "status": "refused", "reason": "risk screen at send time: daily loss"}]
