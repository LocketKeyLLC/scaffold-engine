"""§17.2675 — a 13F holding is stored with the ticker of its issuer and becomes a ``13f_holding`` signal (weighted as
13F, never as a Form 4); Congress reads the chambers' PTRs (§17.2970) instead of "ok, stored 2"; Reddit's tickers list is
read through the allow-list (§17.2712).

Before: the 13F ingester stored every holding under source ``sec_edgar`` with ``ticker: None`` (the information
table names a CUSIP and an issuer), so none became a signal, and a ticker would have been read as a Form 4 purchase;
the Congress fetch stored the two disclosure landing pages; a Reddit post's ``tickers`` list was never read.
Real ingester and generator on the test database; SEC's documents are the recorded 13F fixture shapes."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules import paper_13f_holdings_ingestion as mod
from app.modules.paper_13f_holdings_ingestion import issuer_tickers, normalize_issuer
from app.modules.paper_signal_generator import TRADABLE_ITEM_SOURCES, generate_signals
from tests.labs.paper.test_paper_13f_holdings_ingestion import CIK, TABLE_XML, FakeClient, FakeResponse, _index

TITLES = {"AAPL": "Apple Inc.", "MSFT": "MICROSOFT CORP", "GOOGL": "Alphabet Inc.", "GOOG": "Alphabet Inc."}


def test_issuer_names_match_sec_titles_and_a_shared_name_matches_nothing():
    assert normalize_issuer("APPLE INC") == normalize_issuer("Apple Inc.") == "APPLE"
    names = issuer_tickers(TITLES)
    assert names["APPLE"] == "AAPL" and names["MICROSOFT"] == "MSFT"
    assert normalize_issuer("ALPHABET INC") not in names            # GOOG or GOOGL: not guessed


@pytest.mark.asyncio
async def test_a_holding_is_stored_with_its_ticker_and_is_a_13f_signal():
    accession = "0000950123-24-001234"
    client = FakeClient({
        mod.SUBMISSIONS_URL_TEMPLATE.format(CIK): FakeResponse(json_data={"filings": {"recent": [
            {"form": "13F-HR", "accessionNumber": accession, "filingDate": "2024-02-14",
             "primaryDocument": "xslForm13F_X02/primary_doc.xml"}], "files": []}}),
        mod._build_index_url(CIK, accession): FakeResponse(json_data=_index("primary_doc.xml", "60471.xml")),
        mod._build_archive_url(CIK, accession, "60471.xml"): FakeResponse(content=TABLE_XML),
    })

    async def _email(db, names):
        return {"SEC_CONTACT_EMAIL": "research@scaffold.invalid"}

    async with async_session() as db:
        with patch("app.modules.paper_13f_holdings_ingestion.values_for", _email):
            assert await mod.ingest_13f_holdings(CIK, db=db, client=client, tickers=issuer_tickers(TITLES)) == 1
    signals = await generate_signals(datetime(2024, 3, 1, tzinfo=timezone.utc), sources=TRADABLE_ITEM_SOURCES)
    assert [(s["source"], s["ticker"], s["signal_type"]) for s in signals] == [("13f", "AAPL", "13f_holding")]


@pytest.mark.asyncio
async def test_a_13f_option_position_and_a_reddit_post_read_as_they_are():
    async with async_session() as db:
        for source, payload in (
            ("sec_edgar", {"form": "13F-HR", "nameOfIssuer": "APPLE INC", "ticker": "AAPL", "putCall": "Put"}),
            ("reddit", {"post_id": "x", "tickers": ["THE", "AAPL", "YOLO", "MSFT", "AAPL"]}),
        ):
            await db.execute(text(
                "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
                "VALUES (:s, :e, '2026-01-02', CAST(:j AS json))"),
                {"s": source, "e": uuid4().hex, "j": json.dumps(payload)})
        await db.commit()
    signals = await generate_signals(datetime(2026, 1, 3, tzinfo=timezone.utc))
    assert [(s["source"], s["ticker"]) for s in signals] == [("reddit", "AAPL"), ("reddit", "MSFT")]


@pytest.mark.asyncio
async def test_congress_reads_the_chambers_reports_not_landing_pages(monkeypatch):
    """§17.2970 (was §17.2675's not_implemented): the daily run reads the PTRs; with no index served and no Senate
    consent stored it reports zero reports read and the Senate's skip with its reason -- never "ok, stored 2"."""
    from app.modules import paper_lab_schedule as pls
    from app.modules import paper_congressional_trade_ingestion as cg
    from unittest.mock import AsyncMock
    monkeypatch.setattr(pls, "_sec_contact_email", AsyncMock(return_value=None))
    monkeypatch.setattr(pls, "ingest_finra_files", AsyncMock(return_value={}))
    monkeypatch.setattr(pls, "ingest_news_batch", AsyncMock(return_value={}))
    monkeypatch.setattr(pls, "ingest_reddit_posts", AsyncMock(return_value=0))

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kw):
            from types import SimpleNamespace
            return SimpleNamespace(status_code=404, content=b"", raise_for_status=lambda: None)
    monkeypatch.setattr(pls.httpx, "AsyncClient", lambda *a, **kw: _Client())
    report = await pls.run_daily_ingestion(now=datetime(2026, 11, 24, 11, tzinfo=timezone.utc))
    assert report["congress"]["status"] == "ok"
    assert report["congress"]["detail"]["house"]["read"] == 0
    assert report["congress"]["detail"]["senate"]["skipped"] == {cg.SKIP_SENATE_AGREEMENT: 1}
