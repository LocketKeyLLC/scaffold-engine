# tests/test_paper_order_executor.py
"""Tests for app.modules.paper_order_executor.

§17.2680 -- the send path (advisory lock, client_order_id lookup before any send, the send-time pause/expiry/risk
screen) is tested end to end in test_one_send_chokepoint_17_2680.py; these cover `execute_order`'s argument checks."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.paper_audit_trail_writer import (
    write_approval,
    write_proposal,
    write_signal,
)
from app.modules.paper_order_executor import client_order_id_for, execute_order


async def _create_signal_proposal_approval(decision: str = "approved") -> tuple[int, int]:
    """Create a proposal with an approval row and return (approval_id, proposal_id)."""
    async with async_session() as db:
        ingested_id = (await db.execute(text(
            "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
            "VALUES ('congress', :e, :p, CAST(:j AS json)) RETURNING id"),
            {"e": uuid4().hex, "p": datetime.now(timezone.utc), "j": json.dumps({"ticker": "AAPL"})})).scalar_one()
        await db.commit()
    signal_id = await write_signal(ingested_item_id=ingested_id, ticker="AAPL", signal_type="congress_trade",
                                   direction="long", rationale="test signal")
    proposal_id = await write_proposal(signal_id=signal_id, ticker="AAPL", side="buy", quantity="1",
                                       order_type="market", limit_price=None, rationale="test proposal")
    approval_id = await write_approval(proposal_id=proposal_id, operator_id="test_operator", decision=decision,
                                       reason=None)
    return approval_id, proposal_id


@pytest.mark.asyncio
async def test_execute_order_missing_keys():
    with pytest.raises(KeyError):
        await execute_order({"id": 1, "decision": "approved"})  # missing proposal_id


@pytest.mark.asyncio
async def test_execute_order_approval_not_found():
    with pytest.raises(ValueError):
        await execute_order({"id": 999, "proposal_id": 999, "decision": "approved"})


@pytest.mark.asyncio
async def test_execute_order_rejected_decision_sends_nothing():
    approval_id, proposal_id = await _create_signal_proposal_approval()
    with patch("app.modules.paper_order_executor.AlpacaPaperClient") as client_cls:
        result = await execute_order({"id": approval_id, "proposal_id": proposal_id, "decision": "rejected"})
    assert result["status"] == "rejected" and result["broker_order_id"] is None
    client_cls.assert_not_called()


@pytest.mark.asyncio
async def test_a_rejected_approval_row_is_never_sent_whatever_the_caller_says():
    approval_id, proposal_id = await _create_signal_proposal_approval(decision="rejected")
    with patch("app.modules.paper_order_executor.AlpacaPaperClient") as client_cls:
        result = await execute_order({"id": approval_id, "proposal_id": proposal_id, "decision": "approved"})
    assert result["status"] == "rejected"
    client_cls.assert_not_called()


def test_the_client_order_id_is_the_approvals_own():
    assert client_order_id_for(7) == "scaffold-approval-7" == client_order_id_for("7")
    assert client_order_id_for(7) != client_order_id_for(8)
