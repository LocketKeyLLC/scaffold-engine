"""§17.2688 — the dashboard draws the account series and its figures, and the orders, fills, proposals and audit
trail the lab recorded.

Before: the route handed `get_spy_benchmark`'s summary DICT to `compute_series`, which coerced it to [] and then
returned empty series and 0.0 for every figure ("net return +0.00%" as if measured); and it read
recent_orders/fills/proposals/audit keys `get_operator_view` never returned, so every table said it was empty.
Its tests stood in for both with shapes the real functions never produce. Here: the real route, view, builder and
template on the test database; only Alpaca's bars endpoint is stood in for, in the shape Alpaca serves."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.authz import get_principal
from app.modules import paper_wire_engine_entry_module as entry

DAYS = [datetime(2026, 11, d, 21, 30, tzinfo=timezone.utc) for d in (23, 24, 25)]
BARS = [{"t": f"2026-11-{d}T05:00:00Z", "o": 600, "h": 601, "l": 599, "c": c, "v": 1}
        for d, c in ((23, 600.0), (24, 606.0), (25, 603.0))]


def _seed() -> None:
    import asyncio

    from app.database import async_session

    async def go():
        async with async_session() as db:
            for i, (day, value) in enumerate(zip(DAYS, ("100000", "100500", "101000"), strict=True)):
                await db.execute(text(
                    "INSERT INTO pnl (as_of_ts, account_value, cash, equity, cumulative_return, max_drawdown, "
                    "sharpe_ratio, turnover) VALUES (:t, :v, :v, :v, :r, 0, NULL, 0.01)"),
                    {"t": day, "v": value, "r": str(i * 0.005)})
            item = (await db.execute(text(
                "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
                "VALUES ('congress', :e, now(), CAST(:j AS json)) RETURNING id"),
                {"e": uuid4().hex, "j": json.dumps({"ticker": "AAPL"})})).scalar_one()
            sig = (await db.execute(text(
                "INSERT INTO signal (ingested_item_id, ticker, signal_type, direction, rationale) "
                "VALUES (:i, 'AAPL', 'congress_trade', 'long', 'r') RETURNING id"), {"i": item})).scalar_one()
            prop = (await db.execute(text(
                "INSERT INTO proposal (signal_id, ticker, side, quantity, order_type, rationale) "
                "VALUES (:s, 'AAPL', 'buy', 2, 'market', 'Congressional disclosure') RETURNING id"),
                {"s": sig})).scalar_one()
            await db.execute(text(
                "INSERT INTO risk_check (proposal_id, check_type, passed, reason) "
                "VALUES (:p, 'batch_deterministic', true, 'ok')"), {"p": prop})
            appr = (await db.execute(text(
                "INSERT INTO approval (proposal_id, operator_id, decision) VALUES (:p, 'operator', 'approved') "
                "RETURNING id"), {"p": prop})).scalar_one()
            boi = (await db.execute(text(
                "INSERT INTO broker_order_id (approval_id, proposal_id, broker_order_id) "
                "VALUES (:a, :p, 'broker-xyz') RETURNING id"), {"a": appr, "p": prop})).scalar_one()
            await db.execute(text(
                "INSERT INTO fill (broker_order_id, fill_id, side, quantity, price, filled_ts) "
                "VALUES (:b, 'f1', 'buy', 2, 201.25, now())"), {"b": boi})
            await db.commit()
    asyncio.run(go())


def _get(bars) -> str:
    app = FastAPI()
    app.include_router(entry._make_router())
    app.dependency_overrides[get_principal] = lambda: MagicMock(identity="op", role="admin", is_admin=True)
    client = MagicMock()
    client.get_bars = AsyncMock(return_value=bars)
    client.close = AsyncMock()
    with patch("app.modules.paper_spy_benchmark_tracker.AlpacaPaperClient", return_value=client), TestClient(app) as c:
        response = c.get("/labs/paper/dashboard")
    assert response.status_code == 200
    return response.text


def _chart(html: str) -> dict:
    return json.loads(re.search(r"var chartData = (\{.*?\});", html).group(1))


def test_the_account_series_figures_and_tables_are_drawn():
    _seed()
    html = _get(BARS)
    chart = _chart(html)
    assert chart["account_values"] == [100000.0, 100500.0, 101000.0]
    assert chart["spy_values"] == [600.0, 606.0, 603.0]
    assert chart["net_return"] == 0.01
    for empty in ("No recent orders.", "No fills recorded.", "No proposals recorded.", "The audit trail is empty.",
                  "No open positions"):
        assert empty not in html, empty
    assert "201.25" in html and "filled" in html and "approval approved" in html and "order sent" in html


def test_no_spy_bars_still_draws_the_account_and_says_spy_is_missing():
    _seed()
    html = _get([])
    chart = _chart(html)
    assert chart["account_values"] == [100000.0, 100500.0, 101000.0] and chart["spy_values"] == []
    assert chart["net_return"] == 0.01
    assert entry.SPY_NO_BARS_NOTE.split(":")[0] in html
