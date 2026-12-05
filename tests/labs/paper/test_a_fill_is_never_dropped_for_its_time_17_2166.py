"""§17.2166 — a fill that cannot be written yet stays pending and is retried; nothing is dropped for its time; what
filled while the stream was away is reconciled over REST once per connection, never written twice.

Live class (2026-12-04 audit): `write_order` runs after `submit_order` returns, so the stream can deliver a fill before
its order row is committed. That fill failed to write and stayed buffered; a later fill for another order advanced
``last_flushed_ts``, and on the next flush the first was dropped as "late" -- forever. Real test database; the Alpaca
REST client is a stand-in (no network)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.paper_fill_tracker import ParsedFill, _flush_buffered, reconcile_fills
from tests.labs.paper.test_paper_fill_tracker import _insert_broker_order_id_chain, _insert_fill, _ts


def _fill(execution_id: str, order_id: str, ts: str, qty: str = "0.5", order_filled: str | None = None) -> ParsedFill:
    return ParsedFill(execution_id=execution_id, order_id=order_id, side="buy", symbol="AAPL", qty=Decimal(qty),
                      price=Decimal("150"), timestamp=_ts(ts), filled_at=_ts(ts),
                      order_filled_qty=Decimal(order_filled) if order_filled else None)


async def _fill_ids() -> list[str]:
    async with async_session() as db:
        return [r[0] for r in (await db.execute(text("SELECT fill_id FROM fill ORDER BY id"))).fetchall()]


@pytest.mark.asyncio
async def test_a_fill_that_beat_its_order_row_is_written_once_the_row_lands():
    async with async_session() as db:
        await _insert_broker_order_id_chain(db, broker_order_id="order-later")
        await db.commit()
    early = _fill("exec-early", "order-first", "2026-10-23T20:29:00Z")    # its order row is not committed yet
    later = _fill("exec-later", "order-later", "2026-10-23T20:30:00Z")
    async with async_session() as db:
        pending, seen, mark = await _flush_buffered(db, [early, later], set(), None)
    assert [f.execution_id for f in pending] == ["exec-early"] and mark == _ts("2026-10-23T20:30:00Z")

    async with async_session() as db:                                  # write_order commits the row now
        await _insert_broker_order_id_chain(db, broker_order_id="order-first")
        await db.commit()
    async with async_session() as db:
        pending, seen, mark = await _flush_buffered(db, pending, seen, mark)
    assert pending == []
    assert sorted(await _fill_ids()) == ["exec-early", "exec-later"]   # earlier than the watermark, still written


@pytest.mark.asyncio
async def test_a_fill_already_written_is_skipped_by_its_id_not_its_time():
    async with async_session() as db:
        row = await _insert_broker_order_id_chain(db, broker_order_id="order-x")
        await _insert_fill(db, fill_id="exec-1", broker_order_id=row)
        await db.commit()
    async with async_session() as db:
        pending, seen, _ = await _flush_buffered(
            db, [_fill("exec-1", "order-x", "2026-10-23T20:31:00Z"),
                 _fill("exec-2", "order-x", "2026-10-23T20:00:00Z")], set(), _ts("2026-10-23T20:30:00Z"))
    assert pending == [] and seen == {"exec-1", "exec-2"}
    assert await _fill_ids() == ["exec-1", "exec-2"]


@dataclass
class _Order:
    filled_qty: Decimal
    filled_avg_price: Decimal | None
    side: str = "buy"
    filled_at: datetime | None = None


class _Client:
    def __init__(self, orders: dict[str, _Order]) -> None:
        self.orders = orders
        self.asked: list[str] = []

    async def get_order(self, order_id: str) -> _Order:
        self.asked.append(order_id)
        return self.orders[order_id]


@pytest.mark.asyncio
async def test_a_reconnect_records_what_filled_while_away_once_and_the_stream_does_not_repeat_it():
    async with async_session() as db:
        row = await _insert_broker_order_id_chain(db, broker_order_id="order-r")
        await _insert_fill(db, fill_id="exec-seen", broker_order_id=row, quantity="0.5", price="149")
        await _insert_broker_order_id_chain(db, broker_order_id="order-none")
        await db.commit()
    client = _Client({"order-r": _Order(Decimal("2"), Decimal("150"), filled_at=_ts("2026-10-23T20:40:00Z")),
                      "order-none": _Order(Decimal("0"), None)})
    assert await reconcile_fills(client) == 1
    assert await reconcile_fills(client) == 0                          # idempotent
    async with async_session() as db:
        rows = (await db.execute(text("SELECT fill_id, quantity, price FROM fill WHERE broker_order_id = :r "
                                      "ORDER BY id"), {"r": row})).fetchall()
    assert [(r.fill_id, Decimal(str(r.quantity))) for r in rows] == [("exec-seen", Decimal("0.5")),
                                                                      ("rest:order-r:2", Decimal("1.5"))]
    total = sum(Decimal(str(r.quantity)) * Decimal(str(r.price)) for r in rows)
    assert total == pytest.approx(Decimal("300"), abs=Decimal("0.001"))  # the order's average is Alpaca's 150

    # the stream later delivers an execution the reconciliation already covered: not written twice
    async with async_session() as db:
        pending, seen, _ = await _flush_buffered(
            db, [_fill("exec-gap", "order-r", "2026-10-23T20:35:00Z", qty="1.5", order_filled="2")], set(), None)
    assert pending == [] and "exec-gap" in seen
    assert "exec-gap" not in await _fill_ids()
