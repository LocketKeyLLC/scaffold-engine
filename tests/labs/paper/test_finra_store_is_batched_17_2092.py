"""§17.2092 — the FINRA store writes a file in chunks, not one statement per row.

The daily short-volume file lists every symbol: 12,522 rows on 2026-11-30. Stored row by row (one INSERT for the item,
one for its signal) that was 25,044 statements, and with OTel on each statement is an asyncpg span — the burst filled
the exporter's queue and Phoenix's (503 ten times, spans dropped). These tests count the spans the real asyncpg
instrumentation makes while the store runs against the test DB, and check the rows it writes are the rows the
row-by-row store wrote: one item + one signal per key, the first record of a repeated key, nothing twice on a rerun.
"""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules import paper_finra_data_ingestion as finra
from app.modules.paper_finra_data_ingestion import FinraRecord, _store_records

RELEASE = date(2026, 11, 27)


def _records(n: int) -> list[FinraRecord]:
    """``n`` made-up symbols; every third one has zero volume (a ``flat`` signal)."""
    out = []
    for i in range(n):
        volume = "0" if i % 3 == 0 else str(1000 + i)
        out.append(FinraRecord("short_interest", RELEASE, 1, f"ZQ{i:05d}",
                               short_volume=volume, short_exempt_volume="0", total_volume=volume))
    return out


@pytest.fixture
def asyncpg_spans():
    """The spans the production asyncpg instrumentation records, into memory; uninstrumented afterwards."""
    from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrumentor = AsyncPGInstrumentor()
    instrumentor.instrument(tracer_provider=provider)
    try:
        yield exporter
    finally:
        instrumentor.uninstrument()


def _insert_spans(exporter) -> list:
    return [s for s in exporter.get_finished_spans()
            if "INSERT" in str((s.attributes or {}).get("db.statement", "") or
                               (s.attributes or {}).get("db.query.text", "") or s.name).upper()]


@pytest.mark.asyncio
async def test_a_file_of_2500_rows_is_six_insert_statements_not_5000(asyncpg_spans) -> None:
    # A real file's shape at a test's size: 2,500 rows is three chunks of STORE_CHUNK_ROWS (1000, 1000, 500).
    counts = await _store_records(_records(2500))

    assert counts == {"ingested_items": 2500, "signals": 2500}
    spans = asyncpg_spans.get_finished_spans()
    inserts = _insert_spans(asyncpg_spans)
    assert len(inserts) == 6, [s.name for s in spans][:20]
    # Everything else the store ran (a new pool connection's setup queries, BEGIN, COMMIT) does not grow with the rows.
    assert len(spans) - len(inserts) <= 10, [s.name for s in spans][:20]


@pytest.mark.asyncio
async def test_the_rows_written_are_one_item_and_one_signal_per_key() -> None:
    records = _records(1203)  # two chunks, the second short
    counts = await _store_records(records)
    assert counts == {"ingested_items": 1203, "signals": 1203}

    async with async_session() as db:
        rows = (await db.execute(text(
            "SELECT i.external_id, i.payload->>'symbol', s.ticker, s.direction, s.rationale "
            "FROM ingested_item i JOIN signal s ON s.ingested_item_id = i.id WHERE i.source = 'finra'"
        ))).all()
    assert len(rows) == 1203
    by_symbol = {r[2]: r for r in rows}
    first, second = by_symbol["ZQ00000"], by_symbol["ZQ00001"]
    assert first[0] == "2026-11-27:ZQ00000:short_interest:1" and first[1] == "ZQ00000"
    assert first[3] == "flat" and second[3] == "long"
    assert first[4] == "FINRA short_interest for 2026-11-27"
    # each signal points at its own item
    assert all(r[1] == r[2] for r in rows)


@pytest.mark.asyncio
async def test_a_rerun_writes_nothing_and_a_repeated_key_is_stored_once_from_its_first_record() -> None:
    first = FinraRecord("short_interest", RELEASE, 1, "ZQDUP", short_volume="0", short_exempt_volume="0",
                        total_volume="0")
    again = FinraRecord("short_interest", RELEASE, 1, "ZQDUP", short_volume="7", short_exempt_volume="0",
                        total_volume="9")
    assert await _store_records([first, again, *_records(4)]) == {"ingested_items": 5, "signals": 5}
    assert await _store_records([first, *_records(4)]) == {"ingested_items": 0, "signals": 0}

    async with async_session() as db:
        dup = (await db.execute(text(
            "SELECT s.direction, i.payload->>'total_volume' FROM ingested_item i "
            "JOIN signal s ON s.ingested_item_id = i.id WHERE s.ticker = 'ZQDUP'"))).all()
    assert dup == [("flat", "0")]


@pytest.mark.asyncio
async def test_a_partly_stored_file_stores_only_the_new_keys(monkeypatch) -> None:
    monkeypatch.setattr(finra, "STORE_CHUNK_ROWS", 3)
    records = _records(7)
    assert await _store_records(records[:4]) == {"ingested_items": 4, "signals": 4}
    assert await _store_records(records) == {"ingested_items": 3, "signals": 3}
    async with async_session() as db:
        n = (await db.execute(text("SELECT count(*) FROM signal WHERE signal_type = 'finra_context'"))).scalar_one()
    assert n == 7


@pytest.mark.asyncio
async def test_no_records_touch_no_table(asyncpg_spans) -> None:
    assert await _store_records([]) == {"ingested_items": 0, "signals": 0}
    assert asyncpg_spans.get_finished_spans() == ()
