"""§17.2088–2089 — the paper lab's news ingest stores an article once, and only an article about the ticker.

§17.2088: live, a URL the rotation had already stored came back from search, the plain INSERT hit
`uq_ingested_item_source_external_id`, and the ingest logged a traceback at ERROR (8 a day, tickers CMS, CAT, D); with
a shared session the failed INSERT also left it aborted, so every later item failed.

§17.2089: live, 21 of 187 stored "news" items were GitHub repos (a `<user>/Catalyst` README filed under CAT) because
the search ran on the general engine set with "CAT stock news" and kept every hit.

Every URL and title below is invented.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules import paper_news_ingestion as pni
from app.modules.research_extractors import CATEGORY_ENGINES, SEARXNG_FALLBACK_ENGINES

TS = datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc)


def _item(url: str, title: str) -> dict:
    return {"title": title, "url": url, "content": "Body.", "published_ts": TS, "source": "news", "external_id": url}


def _fake_fetch(items: list[dict]):
    async def fetch(query, max_results=None, ticker=None):
        return [dict(i) for i in items]
    return fetch


async def _count(sql: str, **params) -> int:
    async with async_session() as db:
        return int((await db.execute(text(sql), params)).scalar_one())


# ── §17.2088 ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_re_seen_article_is_stored_once_with_one_signal_and_no_error(monkeypatch, caplog) -> None:
    items = [_item("https://wire.invented-news.test/deere-q4", "Deere Q4 results mixed"),
             _item("https://wire.invented-news.test/deere-orders", "Deere early orders strong")]
    monkeypatch.setattr(pni, "fetch_news_items", _fake_fetch(items))

    with caplog.at_level(logging.DEBUG, logger="scaffold"):
        first = await pni.ingest_news_for_ticker("DE")
        second = await pni.ingest_news_for_ticker("DE")

    assert [i["url"] for i in first] == [i["url"] for i in items]
    assert second == []                                   # nothing NEW the second time
    assert await _count("SELECT count(*) FROM ingested_item WHERE source = 'news'") == 2
    assert await _count("SELECT count(*) FROM signal WHERE ticker = 'DE' AND signal_type = 'news_context'") == 2
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], [r.getMessage() for r in caplog.records]
    assert any("already_stored=2" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_an_article_stored_for_one_ticker_gets_one_signal_for_another(monkeypatch) -> None:
    items = [_item("https://wire.invented-news.test/ag-machinery", "Deere and Caterpillar orders"),
             _item("https://wire.invented-news.test/cat-only", "Caterpillar dealer stocks")]
    monkeypatch.setattr(pni, "fetch_news_items", _fake_fetch(items[:1]))
    await pni.ingest_news_for_ticker("DE")
    monkeypatch.setattr(pni, "fetch_news_items", _fake_fetch(items))
    await pni.ingest_news_for_ticker("CAT")
    await pni.ingest_news_for_ticker("CAT")

    assert await _count("SELECT count(*) FROM ingested_item WHERE source = 'news'") == 2
    assert await _count("SELECT count(*) FROM signal WHERE ticker = 'DE'") == 1
    assert await _count("SELECT count(*) FROM signal WHERE ticker = 'CAT'") == 2   # one per item, not per sighting


@pytest.mark.asyncio
async def test_a_shared_session_goes_on_after_one_item_fails(monkeypatch, caplog) -> None:
    # A NUL byte is refused by Postgres itself -- a real database failure on the caller's session.
    items = [_item("https://wire.invented-news.test/d-1", "Dominion Energy rate case"),
             _item("https://wire.invented-news.test/d-\x00-bad", "Dominion Energy bad row"),
             _item("https://wire.invented-news.test/d-3", "Dominion Energy dividend")]
    monkeypatch.setattr(pni, "fetch_news_items", _fake_fetch(items))

    with caplog.at_level(logging.ERROR, logger="scaffold"):
        async with async_session() as db:
            stored = await pni.ingest_news_for_ticker("D", db=db)
            assert (await db.execute(text("SELECT 1"))).scalar_one() == 1   # the session is usable after

    assert [i["url"] for i in stored] == [items[0]["url"], items[2]["url"]]
    assert await _count("SELECT count(*) FROM signal WHERE ticker = 'D'") == 2
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]           # the real failure is still an ERROR


@pytest.mark.asyncio
async def test_store_news_item_returns_the_stored_id_for_a_url_seen_again() -> None:
    kw = dict(source="news", published_ts=TS, payload={"title": "t"})
    a = await pni.store_news_item(external_id="https://wire.invented-news.test/a", **kw)
    b = await pni.store_news_item(external_id="https://wire.invented-news.test/b", **kw)
    assert a != b
    assert await pni.store_news_item(external_id="https://wire.invented-news.test/a", **kw) == a
    assert await _count("SELECT count(*) FROM ingested_item") == 2


# ── §17.2089 ────────────────────────────────────────────────────────────────


def _searxng(*answers: dict) -> MagicMock:
    responses = []
    for body in answers:
        resp = MagicMock(status_code=200)
        resp.json = MagicMock(return_value=body)
        responses.append(resp)
    client = MagicMock()
    client.get = AsyncMock(side_effect=responses)
    return client


PRIMARY = {"results": [
    {"title": "a-made-up-user/Catalyst", "url": "https://github.com/a-made-up-user/Catalyst",
     "content": "Catalyst: stock news sentiment toolkit. Caterpillar dataset included."},
    {"title": "Dominion Energy stock news: hedge funds add shares",
     "url": "https://wire.invented-news.test/dominion-funds", "content": "Dominion Energy (NYSE:D) shares ...",
     "publishedDate": "2026-11-26T15:30:00Z"},
    {"title": "D-Day stock footage news archive", "url": "https://films.invented-archive.test/d-day",
     "content": "Energy of the stock news reels from D-Day."},
    {"title": "Utilities roundup: $D, $DUK hold gains", "url": "https://wire.invented-news.test/utilities",
     "content": "Energy stocks news."},
], "unresponsive_engines": []}


@pytest.mark.asyncio
async def test_only_news_about_the_ticker_is_kept_and_searched_on_the_news_engines() -> None:
    client = _searxng(PRIMARY)
    with patch("app.modules.gt_extractor.get_searxng_client", return_value=client):
        items = await pni.fetch_news_items(pni.news_query("D"), max_results=10, ticker="D")

    assert [i["url"] for i in items] == ["https://wire.invented-news.test/dominion-funds",
                                         "https://wire.invented-news.test/utilities"]
    assert items[0]["published_ts"] == datetime(2026, 11, 26, 15, 30, tzinfo=timezone.utc)
    params = client.get.call_args_list[0].kwargs["params"]
    assert params["q"] == "Dominion Energy stock news"
    assert set(params["engines"].split(",")) <= set(CATEGORY_ENGINES["news"].split(","))
    assert "github" not in params["engines"]


@pytest.mark.asyncio
async def test_nothing_about_the_ticker_falls_back_to_the_wide_net() -> None:
    junk = {"results": [PRIMARY["results"][0], PRIMARY["results"][2]], "unresponsive_engines": []}
    rescue = {"results": [
        {"title": "Caterpillar raises dividend", "url": "https://wire.invented-news.test/cat-dividend",
         "content": "Caterpillar Inc. (NYSE:CAT) ..."},
        {"title": "CAT scan stock news for clinics", "url": "https://clinic.invented-health.test/cat-scan",
         "content": "Imaging news for clinics."},   # shares the query's words, never names Caterpillar
    ]}
    client = _searxng(junk, rescue)
    with patch("app.modules.gt_extractor.get_searxng_client", return_value=client):
        items = await pni.fetch_news_items(pni.news_query("CAT"), max_results=10, ticker="CAT")

    assert [i["url"] for i in items] == ["https://wire.invented-news.test/cat-dividend"]
    assert client.get.call_args_list[1].kwargs["params"]["engines"] == SEARXNG_FALLBACK_ENGINES


@pytest.mark.parametrize("text_,ticker,expected", [
    ("Dominion Energy beats estimates", "D", True),
    ("Shares of $D rose", "D", True),
    ("Visa (NYSE:V) stock jumps", "V", True),
    ("Vanguard Morningstar Mid-Cap ETF (VO)", "VO", True),
    ("Deere & Company (DE) earnings", "DE", True),
    ("Centers for Medicare and Medicaid Services (CMS)", "CMS", False),
    ("CNP: Certified Nurse Practitioner careers", "CNP", False),
    ("Raise your price target on a stock", "TGT", False),
    ("Catalyst: a news toolkit", "CAT", False),
    ("D stock news", "D", False),
])
def test_mentions_ticker(text_: str, ticker: str, expected: bool) -> None:
    assert pni.mentions_ticker(text_, ticker) is expected


def test_a_code_host_page_is_never_news_even_when_it_names_the_company() -> None:
    assert not pni.is_news_about({"url": "https://github.com/a-made-up-user/Dominion-Energy-model",
                                  "title": "Dominion Energy model"}, "D")
    assert not pni.is_news_about({"url": "https://a-made-up-user.github.io/visa", "title": "Visa notes"}, "V")
    assert pni.is_news_about({"url": "https://wire.invented-news.test/v", "title": "Visa results"}, "V")


def test_every_allow_list_ticker_is_searched_by_its_company_name() -> None:
    from app.modules.paper_risk_control_module import ALLOW_LIST

    missing = sorted(t for t in ALLOW_LIST if t not in pni.COMPANY_NAMES)
    assert not missing, f"no company name for {missing}: their news is searched and matched by symbol only"
