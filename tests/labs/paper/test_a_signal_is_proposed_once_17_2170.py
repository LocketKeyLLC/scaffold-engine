"""§17.2170 — the daily batch reads only signals it has not proposed from before, published within SIGNAL_MAX_AGE.

Before: `generate_signals` had no lower time bound, so every stored item -- last quarter's 13F holdings, last
month's Form 4 -- came back as a signal in every batch and was proposed again each day. Real test database."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.paper_audit_trail_writer import write_proposal
from app.modules.paper_daily_signal_proposal_batch_data import load_batch_signals

DAY1 = datetime(2026, 1, 5, 13, 0, tzinfo=timezone.utc)
DAY2 = DAY1 + timedelta(days=1)


async def _item(ticker: str, published: datetime) -> None:
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
            "VALUES ('congress', :e, :p, CAST(:j AS json))"),
            {"e": uuid4().hex, "p": published, "j": json.dumps({"ticker": ticker, "transaction_type": "P"})})
        await db.commit()


@pytest.mark.asyncio
async def test_each_item_is_a_batch_signal_once_and_stale_items_never():
    await _item("MSFT", DAY1 - timedelta(days=40))       # stale when first seen
    await _item("AAPL", DAY1 - timedelta(hours=18))
    first = await load_batch_signals(timestamp=DAY1)
    assert [s["ticker"] for s in first] == ["AAPL"]

    await write_proposal(signal_id=first[0]["signal_id"], ticker="AAPL", side="buy", quantity="1",
                         order_type="market", limit_price=None, rationale="test")   # yesterday's batch proposed it
    await _item("NVDA", DAY2 - timedelta(hours=18))
    second = await load_batch_signals(timestamp=DAY2)
    assert [s["ticker"] for s in second] == ["NVDA"]      # AAPL was proposed from yesterday's batch
    await write_proposal(signal_id=second[0]["signal_id"], ticker="NVDA", side="buy", quantity="1",
                         order_type="market", limit_price=None, rationale="test")
    assert await load_batch_signals(timestamp=DAY2) == []
    async with async_session() as db:                     # one signal row per item seen, never a second
        assert (await db.execute(text("SELECT COUNT(*) FROM signal"))).scalar_one() == 2
