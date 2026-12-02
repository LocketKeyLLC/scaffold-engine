# app/modules/paper_news_ingestion.py
"""News ingestion module for the paper trading pipeline.

Fetches news items via SearXNG, stores them in the ingested_item table,
and writes audit trail entries for ticker-relevant news signals.

§17.2088 — an article seen again is not an error. The daily run searches the same tickers on a rotation, so the
same URL comes back; the plain INSERT hit ``uq_ingested_item_source_external_id`` and logged a traceback at ERROR
(8 a day live), and with a shared session the failed INSERT left it aborted, so every later item failed too. Now
the INSERT is insert-if-new, a re-seen item writes no second ``news_context`` signal for the same ticker, and a
real failure is still logged at ERROR and rolls a shared session back.

§17.2089 — stored "news" must be news about the ticker. The search used the GENERAL engine set (which carries
``github``) with "D stock news", so 22 of 187 stored items were GitHub repos filed under CAT, V, VO, ... Now the
search runs on the news engines, queries by company name, and keeps only a result that names the company or the
ticker as a symbol (``$D``, ``NYSE:D``), never a code-hosting page.

§17.2101 — tickers that share a company name share one search. GOOG and GOOGL both search "Alphabet stock news";
live (2026-12-02) the batch ran it twice, and the second run found 9 of its 10 results already stored -- a wasted
call on rate-limited engines. ``ingest_news_batch`` now searches each distinct query once and gives each ticker the
results that are about it (``is_news_about``): an article about Alphabet counts for both share classes.
"""

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional, Sequence
from urllib.parse import urlparse

from sqlalchemy import text

from app.database import async_session
from app.modules.paper_audit_trail_writer import write_signal

logger = logging.getLogger("scaffold")

# Fixed search configuration (module constants, not environment lookups)
NEWS_SOURCES = ("news",)
SEARXNG_NEWS_CATEGORY = "news"
DEFAULT_MAX_RESULTS = 20

#: §17.2089 — the name each allow-list ticker is written as in the news (the first is the one searched). A bare
#: ticker like "D", "V" or "CAT" matches anything ("Catalyst", "CMS" the agency, "CNP" the nurse credential), so a
#: result must name the company -- or carry the ticker as a symbol. Proper nouns, matched case-sensitively:
#: "Target" alone would match every "price target" headline, so TGT is named "Target Corporation".
COMPANY_NAMES: dict[str, tuple[str, ...]] = {
    # Broad US equity ETFs
    "SPY": ("SPDR S&P 500 ETF",),
    "VOO": ("Vanguard S&P 500 ETF",),
    "IVV": ("iShares Core S&P 500 ETF",),
    "VTI": ("Vanguard Total Stock Market ETF", "Vanguard Morningstar Total Stock Market ETF"),
    "ITOT": ("iShares Core S&P Total U.S. Stock Market ETF",),
    "SCHB": ("Schwab U.S. Broad Market ETF",),
    "QQQ": ("Invesco QQQ",),
    "VGT": ("Vanguard Information Technology ETF", "Vanguard Information Technology Index Fund"),
    "XLK": ("Technology Select Sector SPDR",),
    "DIA": ("SPDR Dow Jones Industrial Average ETF",),
    "IWM": ("iShares Russell 2000 ETF",),
    "VB": ("Vanguard Small-Cap ETF", "Vanguard Morningstar Small-Cap ETF"),
    "VO": ("Vanguard Mid-Cap ETF", "Vanguard Morningstar Mid-Cap ETF"),
    "VTV": ("Vanguard Value ETF",),
    "VUG": ("Vanguard Growth ETF",),
    # Large liquid US stocks
    "AAPL": ("Apple",),
    "MSFT": ("Microsoft",),
    "GOOGL": ("Alphabet", "Google"),
    "GOOG": ("Alphabet", "Google"),
    "AMZN": ("Amazon",),
    "NVDA": ("Nvidia", "NVIDIA"),
    "META": ("Meta Platforms", "Meta"),
    "TSLA": ("Tesla",),
    "BRK.B": ("Berkshire Hathaway",),
    "JPM": ("JPMorgan Chase", "JPMorgan"),
    "V": ("Visa",),
    "JNJ": ("Johnson & Johnson",),
    "WMT": ("Walmart",),
    "PG": ("Procter & Gamble",),
    "MA": ("Mastercard",),
    "UNH": ("UnitedHealth",),
    "HD": ("Home Depot",),
    "DIS": ("Walt Disney", "Disney"),
    "BAC": ("Bank of America",),
    "NFLX": ("Netflix",),
    "ADBE": ("Adobe",),
    "CRM": ("Salesforce",),
    "XOM": ("Exxon Mobil", "ExxonMobil", "Exxon"),
    "CVX": ("Chevron",),
    "KO": ("Coca-Cola",),
    "PEP": ("PepsiCo",),
    "TMO": ("Thermo Fisher",),
    "COST": ("Costco",),
    "ABBV": ("AbbVie",),
    "LLY": ("Eli Lilly",),
    "MRK": ("Merck",),
    "PFE": ("Pfizer",),
    "AVGO": ("Broadcom",),
    "ORCL": ("Oracle",),
    "CSCO": ("Cisco",),
    "INTC": ("Intel",),
    "AMD": ("Advanced Micro Devices", "AMD"),
    "QCOM": ("Qualcomm",),
    "TXN": ("Texas Instruments",),
    "MU": ("Micron",),
    "IBM": ("IBM",),
    "ACN": ("Accenture",),
    "T": ("AT&T",),
    "VZ": ("Verizon",),
    "CMCSA": ("Comcast",),
    "NKE": ("Nike",),
    "MCD": ("McDonald's", "McDonald’s"),
    "SBUX": ("Starbucks",),
    "LOW": ("Lowe's", "Lowe’s"),
    "TGT": ("Target Corporation", "Target Corp"),
    "CAT": ("Caterpillar",),
    "DE": ("Deere",),
    "BA": ("Boeing",),
    "GE": ("GE Aerospace", "General Electric"),
    "HON": ("Honeywell",),
    "LMT": ("Lockheed Martin",),
    "RTX": ("RTX Corporation", "RTX Corp", "Raytheon"),
    # Utilities
    "NEE": ("NextEra Energy",),
    "DUK": ("Duke Energy",),
    "SO": ("Southern Company", "Southern Co"),
    "D": ("Dominion Energy",),
    "AEP": ("American Electric Power",),
    "EXC": ("Exelon",),
    "XEL": ("Xcel Energy",),
    "WEC": ("WEC Energy",),
    "ES": ("Eversource",),
    "ED": ("Consolidated Edison", "Con Edison", "ConEd"),
    "PEG": ("Public Service Enterprise Group", "PSEG"),
    "PPL": ("PPL Corporation", "PPL Corp"),
    "FE": ("FirstEnergy",),
    "EIX": ("Edison International",),
    "SRE": ("Sempra",),
    "AEE": ("Ameren",),
    "CMS": ("CMS Energy",),
    "DTE": ("DTE Energy",),
    "ETR": ("Entergy",),
    "CNP": ("CenterPoint Energy", "CenterPoint"),
    "NI": ("NiSource",),
    "LNT": ("Alliant Energy",),
    "PNW": ("Pinnacle West",),
    "OGE": ("OGE Energy",),
}

#: §17.2089 — code hosting / package pages: a repo README is never news, whatever its title says
CODE_HOSTS: frozenset[str] = frozenset({
    "github.com", "github.io", "githubusercontent.com", "gitlab.com", "gitlab.io", "bitbucket.org",
    "codeberg.org", "gitee.com", "sourceforge.net", "huggingface.co", "pypi.org", "npmjs.com", "kaggle.com",
})

#: exchange prefixes a symbol is written with ("NYSE:D", "NASDAQ: CMCSA", "NYSEARCA:VO")
_EXCHANGES = r"(?:NYSE\s*Arca|NYSE\s*American|NYSEARCA|NYSEMKT|NYSE|NASDAQ|Nasdaq|AMEX|BATS|Cboe|CBOE)"


def is_code_host(url: str) -> bool:
    """True for a URL on a code-hosting or package site (``github.com/<user>/<repo>``, ``<user>.github.io``)."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in CODE_HOSTS)


def _symbol_forms(ticker: str) -> list[str]:
    forms = {ticker.upper()}
    if "." in ticker:
        forms |= {ticker.upper().replace(".", "-"), ticker.upper().replace(".", "/")}
    return sorted(forms)


def _boundary(pattern: str) -> str:
    return rf"(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])"


def _name_pattern(name: str) -> str:
    # "Mid-Cap" / "Mid Cap" / "Mid  Cap" all match; everything else literally
    parts = re.split(r"[\s\-]+", name.strip())
    return _boundary(r"[\s\-]+".join(re.escape(p) for p in parts))


def mentions_ticker(text_: str, ticker: str) -> bool:
    """True when ``text_`` names ``ticker``'s company or writes the ticker as a symbol.

    A symbol is a cashtag (``$D``) or exchange-prefixed (``NYSE:D``) -- the forms a bare word cannot take by
    accident. ``(D)`` counts only for a ticker with no known name: "Centers for Medicare and Medicaid Services
    (CMS)" is not CMS Energy, and a real article for a named company names it.
    """
    if not text_ or not ticker:
        return False
    for name in COMPANY_NAMES.get(ticker.upper(), ()):
        if re.search(_name_pattern(name), text_):
            return True
    for sym in _symbol_forms(ticker):
        esc = re.escape(sym)
        if re.search(rf"(?<![A-Za-z0-9])\${esc}(?![A-Za-z0-9])", text_):
            return True
        if re.search(rf"{_EXCHANGES}\s*:\s*{esc}(?![A-Za-z0-9])", text_):
            return True
        if ticker.upper() not in COMPANY_NAMES and re.search(rf"\({esc}\)", text_):
            return True
    return False


def is_news_about(result: dict[str, Any], ticker: str) -> bool:
    """§17.2089 — keep a search result only when it is about ``ticker`` and is not a code-hosting page."""
    if is_code_host(str(result.get("url") or "")):
        return False
    hay = f"{result.get('title') or ''}\n{result.get('content') or ''}"
    return mentions_ticker(hay, ticker)


def news_query(ticker: str) -> str:
    """The search for ``ticker``: its company name when the engine knows it, else the ticker."""
    names = COMPANY_NAMES.get(ticker.upper())
    return f"{names[0]} stock news" if names else f"{ticker} stock news"


async def fetch_news_items(
    query: str,
    *,
    max_results: int = DEFAULT_MAX_RESULTS,
    ticker: Optional[str] = None,
    tickers: Optional[Sequence[str]] = None,
) -> list[dict[str, Any]]:
    """Fetch news items from SearXNG for the given query.

    Args:
        query: Search query string.
        max_results: Maximum number of results to return.
        ticker: Optional ticker symbol; when given, only results about it are kept (``is_news_about``).
        tickers: §17.2101 -- the tickers sharing this query; a result about ANY of them is kept (the caller
            splits them per ticker). Combined with ``ticker`` when both are given.

    Returns:
        List of result dicts with keys: title, url, content, published_ts,
        source, external_id.
    """
    from app.modules.gt_extractor import search_searxng

    about = [t for t in ([ticker] if ticker else []) + list(tickers or []) if t]
    if about:
        def keep(r: dict) -> bool:
            return any(is_news_about(r, t) for t in about)
    else:
        def keep(r: dict) -> bool:
            return not is_code_host(str(r.get("url") or ""))

    results = await search_searxng(query, max_results, category=SEARXNG_NEWS_CATEGORY, keep=keep)

    items: list[dict[str, Any]] = []
    for result in results:
        title = result.get("title", "")
        url = result.get("url", "")
        content = result.get("content", "")
        published_ts = result.get("publishedDate") or result.get("published_ts")

        if not title or not url:
            logger.warning("Skipping news result with missing title/url: %r", result)
            continue

        # Parse publication time; default to now if unavailable
        if published_ts:
            try:
                if isinstance(published_ts, str):
                    # Handle ISO 8601 format
                    parsed_ts = datetime.fromisoformat(
                        published_ts.replace("Z", "+00:00")
                    )
                    if parsed_ts.tzinfo is None:
                        parsed_ts = parsed_ts.replace(tzinfo=timezone.utc)
                elif isinstance(published_ts, datetime):
                    parsed_ts = published_ts
                    if parsed_ts.tzinfo is None:
                        parsed_ts = parsed_ts.replace(tzinfo=timezone.utc)
                else:
                    parsed_ts = datetime.now(timezone.utc)
            except (ValueError, TypeError):
                logger.warning(
                    "Could not parse published_ts %r for %s; using now",
                    published_ts,
                    url,
                )
                parsed_ts = datetime.now(timezone.utc)
        else:
            parsed_ts = datetime.now(timezone.utc)

        items.append(
            {
                "title": title,
                "url": url,
                "content": content,
                "published_ts": parsed_ts,
                "source": "news",
                "external_id": url,
            }
        )

    return items


async def _store_if_new(
    *,
    source: str,
    external_id: str,
    published_ts: datetime,
    payload: dict[str, Any],
    db: Optional[Any] = None,
) -> tuple[int, bool]:
    """§17.2088 — insert the item unless (source, external_id) is already stored. Returns ``(id, created)``.

    A failure rolls a caller's shared session back before re-raising, so one bad item never leaves the session
    aborted for every item after it.
    """
    if source != "news":
        raise ValueError(f"Invalid source: {source!r}; must be 'news'")
    if published_ts.tzinfo is None:
        raise ValueError("published_ts must be timezone-aware")

    own_session = db is None
    session = db if db is not None else async_session()

    try:
        result = await session.execute(
            text(
                """
                INSERT INTO ingested_item (source, external_id, published_ts, payload)
                VALUES (:source, :external_id, :published_ts, CAST(:payload AS json))
                ON CONFLICT ON CONSTRAINT uq_ingested_item_source_external_id DO NOTHING
                RETURNING id
                """
            ),
            {
                "source": source,
                "external_id": external_id,
                "published_ts": published_ts,
                "payload": json.dumps(payload),
            },
        )
        row = result.fetchone()
        created = row is not None
        if not created:
            existing = await session.execute(
                text("SELECT id FROM ingested_item WHERE source = :source AND external_id = :external_id"),
                {"source": source, "external_id": external_id},
            )
            row = existing.fetchone()
            if row is None:
                raise RuntimeError(
                    f"ingested_item ({source}, {external_id!r}) conflicted on insert but is not stored")
        await session.commit()
        return int(row[0]), created
    except BaseException:
        if not own_session:
            await session.rollback()
        raise
    finally:
        if own_session:
            await session.close()


async def store_news_item(
    *,
    source: str,
    external_id: str,
    published_ts: datetime,
    payload: dict[str, Any],
    db: Optional[Any] = None,
) -> int:
    """Store a news item in the ingested_item table (once: a URL already stored returns its existing id).

    Args:
        source: Source identifier (must be 'news' per schema constraint).
        external_id: External identifier (URL).
        published_ts: Publication timestamp.
        payload: JSON payload with item details.
        db: Optional database session; if None, creates one from async_session.

    Returns:
        The row's id -- the new row's, or the already-stored row's.

    Raises:
        ValueError: If source is not 'news' or published_ts lacks timezone.
    """
    item_id, _created = await _store_if_new(
        source=source, external_id=external_id, published_ts=published_ts, payload=payload, db=db)
    return item_id


async def _has_news_signal(ingested_item_id: int, ticker: str, db: Optional[Any]) -> bool:
    """Whether a ``news_context`` signal for this ticker and item is already written."""
    sql = text("SELECT 1 FROM signal WHERE ingested_item_id = :iid AND ticker = :ticker "
               "AND signal_type = 'news_context' LIMIT 1")
    params = {"iid": ingested_item_id, "ticker": ticker}
    if db is None:
        async with async_session() as session:
            return (await session.execute(sql, params)).first() is not None
    try:
        return (await db.execute(sql, params)).first() is not None
    except BaseException:
        await db.rollback()
        raise


async def ingest_news_for_ticker(
    ticker: str,
    *,
    query: Optional[str] = None,
    max_results: int = DEFAULT_MAX_RESULTS,
    write_signals: bool = True,
    db: Optional[Any] = None,
) -> list[dict[str, Any]]:
    """Fetch and store news items for a ticker, optionally writing signals.

    Args:
        ticker: Ticker symbol.
        query: Optional custom query; defaults to ``news_query(ticker)`` (the company name when known).
        max_results: Maximum results to fetch.
        write_signals: Whether to write signal audit entries.
        db: Optional database session.

    Returns:
        List of NEWLY stored item dicts with 'ingested_item_id' key (an item already stored is counted, not
        returned).
    """
    search_query = query or news_query(ticker)
    items = await fetch_news_items(search_query, max_results=max_results, ticker=ticker)
    return await _store_for_ticker(ticker, items, search_query=search_query, write_signals=write_signals, db=db)


async def _store_for_ticker(
    ticker: str,
    items: list[dict[str, Any]],
    *,
    search_query: str,
    write_signals: bool,
    db: Optional[Any],
) -> list[dict[str, Any]]:
    """Store ``items`` (already about ``ticker``) and write its signals; returns the NEWLY stored ones."""
    stored_items: list[dict[str, Any]] = []
    already_stored = 0
    failed = 0
    for item in items:
        try:
            ingested_item_id, created = await _store_if_new(
                source=item["source"],
                external_id=item["external_id"],
                published_ts=item["published_ts"],
                payload={
                    "title": item["title"],
                    "url": item["url"],
                    "content": item["content"],
                    "ticker": ticker,
                },
                db=db,
            )
            item["ingested_item_id"] = ingested_item_id
            if created:
                stored_items.append(item)
            else:
                already_stored += 1

            # §17.2088 — one news_context signal per ticker and item: a re-seen item writes none, unless this
            # ticker never got its signal (another ticker stored the URL first, or a write was cut short).
            if write_signals and (created or not await _has_news_signal(ingested_item_id, ticker, db)):
                await write_signal(
                    ingested_item_id=ingested_item_id,
                    ticker=ticker,
                    signal_type="news_context",
                    direction="flat",
                    rationale=f"News item: {item['title'][:200]}",
                )
        except Exception as exc:
            failed += 1
            logger.error(
                "Failed to store news item for ticker %s: %s",
                ticker,
                exc,
                exc_info=True,
            )
            continue

    logger.info('event="paper_news_ingested" ticker=%s query=%r kept=%d new=%d already_stored=%d failed=%d',
                ticker, search_query[:100], len(items), len(stored_items), already_stored, failed)
    return stored_items


async def ingest_news_batch(
    tickers: list[str],
    *,
    max_results: int = DEFAULT_MAX_RESULTS,
    write_signals: bool = True,
    db: Optional[Any] = None,
) -> dict[str, list[dict[str, Any]]]:
    """Ingest news for multiple tickers.

    Args:
        tickers: List of ticker symbols.
        max_results: Maximum results per ticker.
        write_signals: Whether to write signal audit entries.
        db: Optional database session.

    Returns:
        Dict mapping ticker to list of newly stored items.
    """
    # §17.2101 — one search per distinct query: tickers that share a company name (GOOG, GOOGL) share it.
    by_query: dict[str, list[str]] = {}
    for ticker in dict.fromkeys(tickers):
        by_query.setdefault(news_query(ticker), []).append(ticker)

    results: dict[str, list[dict[str, Any]]] = {}
    for search_query, group in by_query.items():
        try:
            fetched = await fetch_news_items(search_query, max_results=max_results, tickers=group)
        except Exception as exc:
            logger.error("Failed to fetch news for tickers %s: %s", ",".join(group), exc, exc_info=True)
            for ticker in group:
                results[ticker] = []
            continue
        for ticker in group:
            # a lone ticker's results were already kept for it; a shared search's are split per ticker
            mine = [dict(i) for i in fetched if len(group) == 1 or is_news_about(i, ticker)]
            try:
                results[ticker] = await _store_for_ticker(
                    ticker, mine, search_query=search_query, write_signals=write_signals, db=db)
            except Exception as exc:
                logger.error(
                    "Failed to ingest news for ticker %s: %s",
                    ticker,
                    exc,
                    exc_info=True,
                )
                results[ticker] = []
    logger.info('event="paper_news_batch" tickers=%d searches=%d', len(results), len(by_query))
    return results
