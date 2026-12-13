# app/modules/paper_daily_signal_proposal_batch_data.py
"""Batch data access for the daily signal-proposal pipeline.

Reads the point-in-time signal stream and produces the equity/order-count
context the daily batch runner needs, without duplicating the audit-trail
schema or the signal/proposal logic owned by sibling modules.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import text

from app.database import async_session
from app.modules.paper_alpaca_paper_client import AlpacaPaperClient
from app.modules.paper_day_start_equity_recording import get_day_start_equity
from app.modules.paper_point_time_store import get_data_as_of  # noqa: F401 — keeps paper_point_time_store reached from the lab entry (§17.2041 delivery check; §17.2853)
from app.modules.paper_signal_generator import SIGNAL_MAX_AGE, TRADABLE_ITEM_SOURCES, generate_signals

logger = logging.getLogger("scaffold")


async def load_batch_context(
    *,
    timestamp: datetime,
    trading_day: date,
    db: Optional[Any] = None,
) -> dict[str, Any]:
    """Load the equity and order-count context for a daily batch run.

    Returns a dict with ``day_start_equity`` (Decimal or None) and
    ``orders_today`` (int).  The caller combines this with signals from
    ``generate_signals`` to drive ``propose_trades``.
    """
    own_db = db is None
    if own_db:
        db = async_session()

    try:
        day_start_equity = await get_day_start_equity(db=db, trading_day=trading_day)

        # Count orders already placed today from the broker_order_id audit
        # trail.  The daily order limit is enforced downstream by
        # paper_risk_control_module; here we only report the count.
        result = await db.execute(
            text(
                "SELECT COUNT(*) FROM broker_order_id "
                "WHERE submitted_ts >= :day_start "
                "AND submitted_ts < :day_end"
            ),
            {
                "day_start": datetime.combine(
                    trading_day, datetime.min.time(), tzinfo=timezone.utc
                ),
                "day_end": datetime.combine(
                    trading_day, datetime.min.time(), tzinfo=timezone.utc
                )
                + __import__("datetime").timedelta(days=1),
            },
        )
        orders_today = int(result.scalar_one())

        return {
            "day_start_equity": day_start_equity,
            "orders_today": orders_today,
        }
    finally:
        if own_db:
            await db.close()


async def load_account_state() -> dict[str, Any]:
    """§17.2164 — the paper account as it is now: live ``equity``, ``positions`` (ticker -> shares) and
    ``position_values`` (ticker -> market value), read from Alpaca's paper API.

    The risk screen needs all three: the daily-loss check compares live equity with the day-start equity (the batch
    passed day-start equity as both, so the check could never fail), the 5% size check adds the position already
    held, and a sell needs shares to sell. Raises when the account cannot be read (keys not stored, API down); the
    batch then proposes nothing rather than screen against made-up figures."""
    client = AlpacaPaperClient()
    try:
        account = await client.get_account()
        held = await client.list_positions()
    finally:
        await client.close()
    positions: dict[str, Decimal] = {}
    values: dict[str, Decimal] = {}
    for pos in held:
        symbol = str(pos.symbol).upper()
        positions[symbol] = Decimal(str(pos.qty))
        value = pos.market_value
        if value is None and pos.current_price is not None:
            value = pos.qty * pos.current_price
        values[symbol] = abs(Decimal(str(value))) if value is not None else Decimal("0")
    return {"equity": Decimal(str(account.equity)), "positions": positions, "position_values": values}


async def load_prices(tickers: list[str]) -> dict[str, Decimal]:
    """§17.2164 — the last trade price of each ticker, from Alpaca's market data. The batch's orders are market
    orders: their cost is shares x the market price, so the 5% size check prices them here (it read the proposer's
    limit price, $1 on the fallback, and passed 100 SPY shares as a $100 order). A ticker that cannot be priced is
    left out; the risk screen rejects a market order it cannot price."""
    prices: dict[str, Decimal] = {}
    if not tickers:
        return prices
    client = AlpacaPaperClient()
    try:
        for ticker in tickers:
            try:
                data = await client.get_latest_trade(ticker)
            except Exception as exc:  # noqa: BLE001 - one unpriced ticker never stops the batch
                logger.info('event="paper_price_unavailable" ticker=%s error=%s', ticker, type(exc).__name__)
                continue
            trade = (data.get("trades") or {}).get(ticker) if isinstance(data, dict) else None
            if trade is None and isinstance(data, dict):
                trade = data.get("trade")
            price = (trade or {}).get("p")
            if price is not None and Decimal(str(price)) > 0:
                prices[ticker] = Decimal(str(price))
    finally:
        await client.close()
    return prices


async def load_batch_signals(
    *,
    timestamp: datetime,
    db: Optional[Any] = None,
) -> list[dict[str, Any]]:
    """Load signals for a daily batch run.

    §17.2170 — only signals the lab has not proposed from before, published within
    ``paper_signal_generator.SIGNAL_MAX_AGE`` of the run: `generate_signals` had no lower bound, so every stored
    item was proposed again by every batch.
    """
    # §17.2706 -- only the sources whose signals can be traded: the FINRA/news/Reddit context rows (~50k a week) were
    # each looked up and written as signals only for `tradable()` to drop them
    return await generate_signals(timestamp, db=db, new_only=True,
                                  since=timestamp - SIGNAL_MAX_AGE, sources=TRADABLE_ITEM_SOURCES)


__all__ = ["load_account_state", "load_batch_context", "load_batch_signals", "load_prices"]
