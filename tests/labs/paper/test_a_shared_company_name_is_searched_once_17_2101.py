"""§17.2101 — tickers that share a company name share one news search.

Live 2026-12-02: GOOG searched "Alphabet stock news" (kept=10 new=10), then GOOGL ran the same search (kept=10 new=1
already_stored=9) -- a wasted call on rate-limited engines. The batch now searches each distinct query once and gives
every ticker the results about it, with one ``news_context`` signal per ticker and item.

Every URL and title below is invented.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules import paper_news_ingestion as pni

TS = datetime(2026, 12, 2, 11, 0, tzinfo=timezone.utc)


def _item(url: str, title: str) -> dict:
    return {"title": title, "url": url, "content": "Body.", "published_ts": TS, "source": "news", "external_id": url}


ALPHABET = [_item("https://wire.invented-news.test/alphabet-cloud", "Alphabet cloud revenue climbs"),
            _item("https://wire.invented-news.test/google-search", "Google search share holds")]
APPLE = [_item("https://wire.invented-news.test/apple-iphone", "Apple iPhone orders rise")]


class CountingSearch:
    """A fake ``fetch_news_items`` that records every search it is asked to run."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def __call__(self, query, max_results=None, ticker=None, tickers=None):
        self.queries.append(query)
        return [dict(i) for i in (ALPHABET if query.startswith("Alphabet") else APPLE)]


async def _count(sql: str, **params) -> int:
    async with async_session() as db:
        return int((await db.execute(text(sql), params)).scalar_one())


@pytest.mark.asyncio
async def test_goog_and_googl_run_one_search_and_both_get_their_items_and_signals(monkeypatch) -> None:
    search = CountingSearch()
    monkeypatch.setattr(pni, "fetch_news_items", search)

    got = await pni.ingest_news_batch(["AAPL", "GOOG", "GOOGL"])

    assert search.queries.count("Alphabet stock news") == 1, search.queries
    assert len(search.queries) == 2, search.queries
    assert [i["url"] for i in got["GOOG"]] == [i["url"] for i in ALPHABET]
    assert got["GOOGL"] == []                      # the same URLs: already stored, so nothing NEW for GOOGL
    assert [i["url"] for i in got["AAPL"]] == [i["url"] for i in APPLE]
    assert await _count("SELECT count(*) FROM ingested_item WHERE source = 'news'") == 3
    for ticker in ("GOOG", "GOOGL"):
        assert await _count("SELECT count(*) FROM signal WHERE ticker = :t AND signal_type = 'news_context'",
                            t=ticker) == 2, ticker
    assert await _count("SELECT count(*) FROM signal WHERE ticker = 'AAPL'") == 1

    # a second batch sees every item again and writes no second signal for either share class
    await pni.ingest_news_batch(["GOOG", "GOOGL"])
    assert search.queries.count("Alphabet stock news") == 2
    assert await _count("SELECT count(*) FROM signal WHERE signal_type = 'news_context'") == 5


@pytest.mark.asyncio
async def test_a_shared_search_gives_each_ticker_only_the_results_about_it(monkeypatch) -> None:
    # Two made-up tickers share a query but not every name: a result naming only one goes only to that one.
    monkeypatch.setitem(pni.COMPANY_NAMES, "ZZA", ("Zorblax Holdings", "Zorblax Class A"))
    monkeypatch.setitem(pni.COMPANY_NAMES, "ZZB", ("Zorblax Holdings", "Zorblax Class B"))
    rows = [_item("https://wire.invented-news.test/zorblax", "Zorblax Holdings beats"),
            _item("https://wire.invented-news.test/zorblax-a", "Zorblax Class A votes"),
            _item("https://wire.invented-news.test/zorblax-b", "Zorblax Class B dividend")]
    seen: list[tuple] = []

    async def fetch(query, max_results=None, ticker=None, tickers=None):
        seen.append((query, tuple(tickers or ())))
        return [dict(r) for r in rows]

    monkeypatch.setattr(pni, "fetch_news_items", fetch)
    await pni.ingest_news_batch(["ZZA", "ZZB"])

    assert seen == [("Zorblax Holdings stock news", ("ZZA", "ZZB"))]
    async with async_session() as db:
        pairs = sorted(tuple(r) for r in (await db.execute(text(
            "SELECT s.ticker, i.external_id FROM signal s JOIN ingested_item i ON i.id = s.ingested_item_id"))).all())
    assert pairs == [("ZZA", "https://wire.invented-news.test/zorblax"),
                     ("ZZA", "https://wire.invented-news.test/zorblax-a"),
                     ("ZZB", "https://wire.invented-news.test/zorblax"),
                     ("ZZB", "https://wire.invented-news.test/zorblax-b")]


@pytest.mark.asyncio
async def test_the_shared_search_keeps_a_result_about_any_of_its_tickers() -> None:
    from unittest.mock import AsyncMock, MagicMock, patch

    resp = MagicMock(status_code=200)
    resp.json = MagicMock(return_value={"results": [
        {"title": "Alphabet stock news: Google cloud deal", "url": "https://wire.invented-news.test/goog-deal",
         "content": "Alphabet shares rose."},
        {"title": "alphabet soup stock news recipe", "url": "https://food.invented-site.test/soup",
         "content": "a stock for soup"},
    ], "unresponsive_engines": []})
    client = MagicMock()
    client.get = AsyncMock(return_value=resp)
    with patch("app.modules.gt_extractor.get_searxng_client", return_value=client):
        items = await pni.fetch_news_items("Alphabet stock news", max_results=10, tickers=["GOOG", "GOOGL"])
    assert [i["url"] for i in items] == ["https://wire.invented-news.test/goog-deal"]
