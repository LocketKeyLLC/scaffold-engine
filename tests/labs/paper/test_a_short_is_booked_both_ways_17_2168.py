"""§17.2168 — the P&L calculator books a short: a sell with no long lot opens one, a buy covers it first.

Before: a sell with no lot only lowered the quantity (nothing booked), the covering buy opened a LONG lot at the
cover price, and an open short was valued at 0 (unrealized and market value counted only for quantity > 0). The lab
forbids shorting (§17.2164's screen refuses a sell without shares), but a short can still reach the fill table -- a
sell that fills after the shares were sold elsewhere, a reconciled fill -- and the books must say what it did."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.modules.paper_p_l_calculator import _average_entry_price, _compute_positions


def _f(side: str, qty: str, price: str, n: int) -> dict:
    return {"ticker": "AAPL", "side": side, "quantity": Decimal(qty), "price": Decimal(price),
            "filled_ts": datetime(2026, 1, 5, 15, n, tzinfo=timezone.utc)}


def test_a_short_sold_at_100_and_covered_at_50_made_5000():
    pos = _compute_positions([_f("sell", "100", "100", 0), _f("buy", "100", "50", 1)])["AAPL"]
    assert pos.realized_pnl == Decimal("5000") and pos.quantity == 0 and pos.lots == []


def test_a_sell_past_the_long_closes_it_and_opens_a_short_for_the_rest():
    pos = _compute_positions([_f("buy", "50", "10", 0), _f("sell", "80", "12", 1), _f("buy", "30", "11", 2)])["AAPL"]
    assert pos.realized_pnl == Decimal("130")            # 50 x (12 - 10) + 30 x (12 - 11)
    assert pos.quantity == 0 and pos.lots == []


def test_an_open_short_carries_its_entry_and_a_signed_quantity():
    pos = _compute_positions([_f("buy", "10", "100", 0), _f("sell", "10", "110", 1), _f("sell", "5", "120", 2)])["AAPL"]
    assert pos.realized_pnl == Decimal("100") and pos.quantity == Decimal("-5")
    assert _average_entry_price(pos) == Decimal("120")
    unrealized = pos.quantity * (Decimal("90") - _average_entry_price(pos))   # the calculator's own formula
    assert unrealized == Decimal("150")                   # a short gains when the price falls


@pytest.mark.asyncio
async def test_calculate_pnl_values_an_open_short():
    from sqlalchemy import text

    from app.database import async_session
    from app.modules.paper_p_l_calculator import calculate_pnl
    from tests.labs.paper.test_paper_fill_tracker import _insert_broker_order_id_chain, _insert_fill, _ts

    async with async_session() as db:
        first = await _insert_broker_order_id_chain(db, broker_order_id="short-open")
        await _insert_fill(db, fill_id="s1", broker_order_id=first, side="sell", quantity="10", price="100",
                           filled_ts=_ts("2026-10-23T20:00:00Z"))
        second = await _insert_broker_order_id_chain(db, broker_order_id="short-more")
        await _insert_fill(db, fill_id="s2", broker_order_id=second, side="sell", quantity="1", price="90",
                           filled_ts=_ts("2026-10-23T20:05:00Z"))
        await db.commit()
    records = await calculate_pnl()
    (aapl,) = records
    assert aapl.open_quantity == Decimal("-11") and aapl.last_price == Decimal("90")
    assert aapl.unrealized_pnl == Decimal("100.00")       # -11 x (90 - 99.0909...) = +100
    async with async_session() as db:
        equity = (await db.execute(text("SELECT equity FROM pnl ORDER BY id DESC LIMIT 1"))).scalar_one()
    assert Decimal(str(equity)) == Decimal("-990.00")    # the short's market value, not 0
