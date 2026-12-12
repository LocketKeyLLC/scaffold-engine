"""§17.2706 — the daily batch and the backtest read only the sources whose signals can be traded, in one set query,
and the scheduled FINRA run stores only the allow-list.

Live (2026-12-12): FINRA stored every symbol of the daily file (~12.4k a day, 124k rows); the batch looked each 7-day
item up in ``signal`` one by one with no index (~50k sequential scans, ~20 min) and wrote a ``finra_context`` signal
for each, only for `tradable()` to drop all of them. Real test database; the FINRA file is the recorded sample."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.paper_daily_signal_proposal_batch_data import load_batch_signals
from app.modules.paper_finra_data_ingestion import ingest_finra_file

TS = datetime(2026, 1, 6, 13, 0, tzinfo=timezone.utc)
SAMPLE = Path(__file__).resolve().parents[2] / "fixtures" / "paper_lab" / "finra_CNMSshvol20261125_sample.txt"


async def _item(source: str, payload: dict) -> None:
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
            "VALUES (:s, :e, :p, CAST(:j AS json))"),
            {"s": source, "e": uuid4().hex, "p": TS - timedelta(hours=20), "j": json.dumps(payload)})
        await db.commit()


@pytest.mark.asyncio
async def test_context_rows_are_never_read_or_written_as_signals_by_the_batch() -> None:
    for symbol in ("AAPL", "MSFT", "NVDA"):
        await _item("finra", {"symbol": symbol, "short_volume": "10"})
    await _item("news", {"ticker": "SPY", "title": "t"})
    await _item("reddit", {"tickers": ["AAPL", "THE"]})
    await _item("congress", {"ticker": "JPM", "transaction_type": "P"})
    signals = await load_batch_signals(timestamp=TS)
    assert [(s["source"], s["ticker"]) for s in signals] == [("congress", "JPM")]
    async with async_session() as db:
        written = (await db.execute(text("SELECT signal_type FROM signal"))).scalars().all()
    assert written == ["congress_trade"]


class _Response:
    def __init__(self, body: str) -> None:
        self.text = body

    def raise_for_status(self) -> None:
        return None


async def _get(url: str) -> _Response:
    return _Response(SAMPLE.read_text())


@pytest.mark.asyncio
async def test_the_finra_file_stores_only_the_symbols_asked_for() -> None:
    counts = await ingest_finra_file(source="short_interest", release_date=date(2026, 11, 25), version=1,
                                     http_get=_get, symbols={"AAPL", "spy", "QQQ"})
    assert counts == {"ingested_items": 2, "signals": 2}
    async with async_session() as db:
        stored = sorted((await db.execute(text(
            "SELECT payload->>'symbol' FROM ingested_item WHERE source = 'finra'"))).scalars().all())
    assert stored == ["AAPL", "SPY"]


def test_the_migration_indexes_the_lookup_columns() -> None:
    src = (Path(__file__).resolve().parents[3] / "alembic/versions/0015_fh_signal_ingested_item_idx.py").read_text()
    assert "CREATE INDEX IF NOT EXISTS ix_signal_ingested_item_id ON signal (ingested_item_id)" in src
    assert "CREATE INDEX IF NOT EXISTS ix_ingested_item_published_ts ON ingested_item (published_ts)" in src
