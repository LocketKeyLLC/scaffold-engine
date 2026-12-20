# app/modules/paper_signal_generator.py
"""Generate signals from point-in-time data, ordered by source weights.

Aligns ingestion payloads and signal/proposal consumers on one data
contract: every returned signal dict carries the keys downstream
consumers read — ``source``, ``ticker``, ``signal_type``, ``direction``,
``rationale``, ``published_ts``, and ``signal_id`` — regardless of which
ingestion module produced the underlying ``ingested_item`` row.

The payloads written by ``paper_edgar_form_4_ingestion`` (keys: form,
accessionNumber, filingDate, ticker, transaction, ...),
``paper_13f_holdings_ingestion`` (source ``sec_edgar``, form ``13F-HR``),
``paper_congressional_trade_ingestion`` (one PTR transaction, §17.2970) and
``paper_reddit_ingestion`` (a ``tickers`` list) do not share one shape.
This module normalizes those payloads into the shared contract before
returning them; an item that is not a signal (a Form 4 that is not an
open-market purchase) normalizes to nothing.

Each returned signal is persisted to the ``signal`` table via
``paper_audit_trail_writer.write_signal``. This module is the one writer of
signal rows (§17.2674: the Form 4 ingester wrote its own as well). The write
is idempotent: an existing ``signal`` row for the same ``ingested_item_id``
and ticker is reused and its ``id`` is returned as ``signal_id``; no second
row is written.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from sqlalchemy import bindparam, text

from app.database import async_session
from app.modules.paper_audit_trail_writer import write_signal
from app.modules.paper_risk_control_module import ALLOW_LIST

logger = logging.getLogger("scaffold")

# Source weights: higher weight = earlier in output order.
SOURCE_WEIGHTS: dict[str, int] = {
    "sec_edgar": 6,
    "13f": 5,
    "congress": 4,
    "finra": 3,
    "news": 2,
    "reddit": 1,
}

# Signal types accepted by the signal table's CHECK constraint.
VALID_SIGNAL_TYPES = frozenset(
    {
        "form4_purchase",
        "13f_holding",
        "congress_trade",
        "finra_context",
        "news_context",
        "reddit_context",
    }
)

#: §17.2706 — the ``ingested_item.source`` values whose signals can be traded (score >= ACCEPT_SCORE): Form 4 and
#: 13F (both stored as ``sec_edgar``) and Congress. FINRA, news and Reddit are context (score 0); the daily batch and
#: the backtest read only these sources, so the ~12k FINRA rows a day are never loaded to be thrown away.
TRADABLE_ITEM_SOURCES: tuple[str, ...] = ("sec_edgar", "congress")

#: §17.2170 — how far back a batch reads: an item published earlier than this before the run is stale news, not a
#: signal (a weekend plus a holiday is 4 days; a week leaves room for a missed run)
SIGNAL_MAX_AGE = timedelta(days=7)

#: §17.2165 — a signal is traded when its score is at least this
ACCEPT_SCORE = 0.5


def signal_score(signal: dict[str, Any]) -> float:
    """§17.2165 — the signal's own score: its source's weight over the heaviest source's (Form 4 = 1.0); a context
    signal (FINRA, news, Reddit: signal_type ``*_context``) scores 0 -- the lab's design reads those as context,
    not as trades. The daily batch and the backtest both trade only what scores at least ACCEPT_SCORE, so the
    backtest judges the strategy the batch runs."""
    if str(signal.get("signal_type") or "").endswith("_context"):
        return 0.0
    heaviest = max(SOURCE_WEIGHTS.values())
    return SOURCE_WEIGHTS.get(str(signal.get("source") or "").lower(), 0) / heaviest


def tradable(signal: dict[str, Any]) -> bool:
    """True when the signal scores at least ACCEPT_SCORE."""
    return signal_score(signal) >= ACCEPT_SCORE


# Directions accepted by the signal table's CHECK constraint.
VALID_DIRECTIONS = frozenset({"long", "flat"})


def _form_of(payload: dict[str, Any]) -> str:
    return str(payload.get("form") or "").strip().upper()


def is_13f_payload(payload: dict[str, Any]) -> bool:
    """§17.2675 — a 13F holding row (``paper_13f_holdings_ingestion`` stores it under source ``sec_edgar`` with
    ``form`` ``13F-HR``/``13F-HR/A``): never a Form 4; read by its own normalizer and weighted as ``13f``."""
    return _form_of(payload).startswith("13F")


def _source_of(item: dict[str, Any]) -> str:
    """Return the signal source for an ingested item.

    The source is the ``source`` column of the ``ingested_item`` row.
    When the row itself lacks a ``source`` key (older payloads), the
    payload's own ``source`` key is consulted as a fallback. §17.2675: a 13F
    holding stored under ``sec_edgar`` is source ``13f``.
    """
    payload = item.get("payload") or {}
    source = str(item.get("source") or payload.get("source") or "").lower()
    if source == "sec_edgar" and is_13f_payload(payload):
        return "13f"
    return source


def _extract_ticker(payload: dict[str, Any], source: str) -> str:
    """Extract a ticker from an ingestion payload.

    Each ingestion module writes a different payload shape.  This
    function knows the shapes written by the modules in this job and
    returns the ticker they carry, uppercased and stripped.  Returns an
    empty string when no ticker can be determined.
    """
    if source == "congress":
        # paper_congressional_trade_ingestion writes the raw record
        # dict as payload.  Its DisclosureRow normalization puts the
        # ticker under asset_ticker or ticker.
        ticker = payload.get("asset_ticker") or payload.get("ticker")
        return str(ticker or "").strip().upper()
    # Form 4, 13F and the generic fallback: many payloads carry ticker or symbol.
    ticker = payload.get("ticker") or payload.get("symbol")
    return str(ticker or "").strip().upper()


def _tickers_of(payload: dict[str, Any], source: str) -> list[str]:
    """§17.2712 — every ticker an item names. One for most payloads; a Reddit post stores a ``tickers`` list (any
    1-5 capital word: THE, AND, FOR...), of which only the allow-listed ones are tickers."""
    one = _extract_ticker(payload, source)
    if one:
        return [one]
    many = payload.get("tickers")
    if isinstance(many, list):
        seen: dict[str, None] = {}
        for value in many:
            ticker = str(value or "").strip().upper() if isinstance(value, str) else ""
            if ticker in ALLOW_LIST:
                seen.setdefault(ticker, None)
        return list(seen)
    return []


def _signal_type_for(source: str) -> str:
    """Map an ingested_item source to a signal_type.

    The signal table's CHECK constraint allows only:
    form4_purchase, 13f_holding, congress_trade, finra_context,
    news_context, reddit_context.
    """
    mapping = {
        "sec_edgar": "form4_purchase",
        "13f": "13f_holding",
        "congress": "congress_trade",
        "finra": "finra_context",
        "news": "news_context",
        "reddit": "reddit_context",
    }
    return mapping.get(source, "news_context")


def _direction_for(source: str, payload: dict[str, Any]) -> str:
    """Determine the signal direction for a payload.

    Congressional sales are ``flat`` (paper-only; no shorting); all
    other sources default to ``long``.
    """
    if source == "congress":
        transaction_type = str(
            payload.get("transaction_type") or payload.get("tx_type") or ""
        ).strip().upper()
        if transaction_type.startswith("S"):
            return "flat"
    return "long"


def _rationale_for(source: str, payload: dict[str, Any], ticker: str) -> str:
    """Build a rationale string for the signal.

    Kept deterministic and free of model calls so the signal generator
    can run in a sandbox with no network or secrets.
    """
    if source == "congress":
        member = payload.get("member_name") or payload.get("filer_name") or ""
        asset = ticker or payload.get("asset_name") or "unknown asset"
        said = " ".join(str(payload.get(k) or "") for k in ("transaction_type", "transaction_date", "amount")).strip()
        return f"Congressional disclosure: {member} {asset} {said}".strip()
    return f"{source} signal for {ticker or 'unknown ticker'}".strip()


def form4_purchase(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """§17.2674 — the open-market purchase a Form 4 payload reports, or None when it reports none.

    ``paper_edgar_form_4_ingestion`` stores every Form 4 (sales, awards, tax withholding, gifts...) with the parse of
    its XML under ``payload["transaction"]``: ``is_purchase`` is True and ``transaction_code`` is ``"P"`` only for an
    open-market purchase (``_parse_form4_xml``). Anything else -- code S/F/A/M/G, no transaction, an unparsed filing,
    a 13F row -- is not an insider purchase and is no signal (live 2026-12-12: 552 non-purchase Form 4s with a
    ticker, ~305 of them already written as ``form4_purchase``/long signals, because this read only the ticker)."""
    if is_13f_payload(payload):
        return None
    transaction = payload.get("transaction")
    if not isinstance(transaction, dict):
        return None
    if transaction.get("is_purchase") is not True or str(transaction.get("transaction_code") or "") != "P":
        return None
    return transaction


def normalize_edgar_payload(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Normalize an SEC EDGAR Form 4 payload into the shared contract, or None when it is not a purchase.

    ``paper_edgar_form_4_ingestion`` writes payloads with keys form, accessionNumber, filingDate, reportDate,
    primaryDocument, document, primaryDocDescription, items, ticker and transaction (the parsed XML). §17.2674 --
    only a code-P purchase (`form4_purchase`) is a ``form4_purchase``/long signal; its rationale carries the shares
    and price.
    """
    transaction = form4_purchase(payload)
    if transaction is None:
        return None
    accession = payload.get("accessionNumber") or payload.get("accession_number") or ""
    shares, price = transaction.get("shares"), transaction.get("price")
    detail = f": {shares} shares at ${price}" if shares and price else ""
    return {
        "source": "sec_edgar",
        "ticker": _extract_ticker(payload, "sec_edgar"),
        "signal_type": "form4_purchase",
        "direction": "long",
        "rationale": f"SEC Form 4 open-market purchase (code P) {accession}{detail}".strip(),
        "published_ts": payload.get("filingDate") or payload.get("filing_date") or "",
    }


def normalize_13f_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """§17.2675 — a 13F holding in the shared contract: ``13f_holding``/long, source ``13f``. Its ticker is the
    payload's own; the 13F information table names a CUSIP and an issuer, not a ticker, so until the ingester maps
    them the ticker is empty and the holding is skipped -- never read as a Form 4 purchase."""
    issuer = payload.get("nameOfIssuer") or payload.get("cusip") or "unknown issuer"
    return {
        "source": "13f",
        # an option position (putCall) is not a holding of the stock
        "ticker": "" if payload.get("putCall") else _extract_ticker(payload, "13f"),
        "signal_type": "13f_holding",
        "direction": "long",
        "rationale": f"13F holding of {issuer} {payload.get('accessionNumber') or ''}".strip(),
        "published_ts": payload.get("filingDate") or "",
    }


def normalize_congressional_raw_dict(raw: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Normalize a congressional PTR transaction into the contract, or None when it is not a trade signal.

    ``paper_congressional_trade_ingestion`` writes one payload per transaction (§17.2970): the ticker it resolved
    through the allow-list, ``transaction_type`` P / S / S (partial) / E, the member and the amount range. The
    signal is ``congress_trade``: a purchase is long, a sale flat. An exchange (E) is neither a buy nor a sale and a
    report's own row (``kind: report``) is no transaction: neither is a signal.
    """
    if raw.get("kind") == "report":
        return None
    if str(raw.get("transaction_type") or raw.get("tx_type") or "").strip().upper() == "E":
        return None
    ticker = _extract_ticker(raw, "congress")
    return {
        "source": "congress",
        "ticker": ticker,
        "signal_type": "congress_trade",
        "direction": _direction_for("congress", raw),
        "rationale": _rationale_for("congress", raw, ticker),
        "published_ts": raw.get("published_ts")
        or raw.get("published_at")
        or raw.get("filing_date")
        or "",
    }


def _normalize_payload(payload: dict[str, Any], source: str, ticker: str) -> dict[str, Any]:
    """Normalize an arbitrary payload into the shared signal contract for one of its tickers."""
    return {
        "source": source,
        "ticker": ticker,
        "signal_type": _signal_type_for(source),
        "direction": _direction_for(source, payload),
        "rationale": _rationale_for(source, payload, ticker),
        "published_ts": payload.get("published_ts")
        or payload.get("published_at")
        or payload.get("filing_date")
        or "",
    }


def _normalize_item(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize one ingested_item row into the shared signal contract: one dict per ticker it names, none when the
    item is not a signal (§17.2674: a Form 4 that is not an open-market purchase)."""
    source = _source_of(item)
    payload = item.get("payload") or {}

    if source == "sec_edgar":
        edgar = normalize_edgar_payload(payload)
        return [edgar] if edgar is not None else []
    if source == "13f":
        return [normalize_13f_payload(payload)]
    if source == "congress":
        congress = normalize_congressional_raw_dict(payload)
        return [congress] if congress is not None else []

    out = []
    for ticker in _tickers_of(payload, source):
        normalized = _normalize_payload(payload, source, ticker)
        # Preserve the row's published_ts when the payload lacks one.
        if not normalized["published_ts"]:
            normalized["published_ts"] = item.get("published_ts") or ""
        out.append(normalized)
    return out


async def _known_signals(db: Any, item_ids: list[int]) -> dict[tuple[int, str], tuple[int, bool]]:
    """§17.2706 — one set query for every item's existing signal rows: (item id, ticker) -> (the first signal id,
    whether any proposal references a signal of that item and ticker). Replaces one unindexed lookup per item."""
    if not item_ids:
        return {}
    rows = (await db.execute(
        text(
            "SELECT s.ingested_item_id, upper(s.ticker) AS ticker, MIN(s.id) AS signal_id, "
            "bool_or(p.id IS NOT NULL) AS proposed "
            "FROM signal s LEFT JOIN proposal p ON p.signal_id = s.id "
            "WHERE s.ingested_item_id IN :ids "
            "GROUP BY s.ingested_item_id, upper(s.ticker)"
        ).bindparams(bindparam("ids", expanding=True)),
        {"ids": item_ids},
    )).mappings().all()
    return {(int(r["ingested_item_id"]), str(r["ticker"])): (int(r["signal_id"]), bool(r["proposed"]))
            for r in rows}


async def generate_signals(
    timestamp: datetime,
    *,
    db: Optional[Any] = None,
    since: Optional[datetime] = None,
    new_only: bool = False,
    persist: bool = True,
    sources: Optional[Iterable[str]] = None,
) -> list[dict[str, Any]]:
    """Return signals from point-in-time data, ordered by source weights.

    Every ingested_item whose ``published_ts`` is at or before
    ``timestamp`` and whose normalized ticker is non-empty is included.
    Each included signal is persisted to the ``signal`` table via
    ``paper_audit_trail_writer.write_signal`` (idempotently) and the
    returned dict carries the saved row's id as ``signal_id``.

    Items are ordered by source weight (descending): SEC EDGAR first,
    then 13F, then Congressional trades, then FINRA, then news, then
    Reddit.  Items from the same source keep their insertion order.

    Each returned dict carries the keys downstream consumers read:
    ``source``, ``ticker``, ``signal_type``, ``direction``,
    ``rationale``, ``published_ts``, and ``signal_id``; ``published_at`` is
    the ``ingested_item`` row's own ``published_ts`` (a datetime).

    §17.2170 -- ``since``: only items published after it. ``new_only``: skip a signal a proposal was already written
    from (§17.2674/§17.2684: it skipped any item with a ``signal`` row, so the Form 4 purchases the ingester had
    written a row for were never proposed, and a signal the risk screen turned down -- batch limit, no price -- was
    consumed and never screened again; it is screened again by the next batch while within SIGNAL_MAX_AGE).
    ``persist=False`` (the backtest): nothing is written and ``signal_id`` is None. ``sources``: only items whose
    ``ingested_item.source`` is one of these (§17.2706: the batch and the backtest pass TRADABLE_ITEM_SOURCES).
    """
    own_db = db is None
    if own_db:
        db = async_session()
    try:
        where = ["published_ts <= :ts"]
        params: dict[str, Any] = {"ts": timestamp}
        if since is not None:
            where.append("published_ts > :since")
            params["since"] = since
        stmt_sources: Optional[list[str]] = sorted({str(s) for s in sources}) if sources is not None else None
        if stmt_sources is not None:
            if not stmt_sources:
                return []
            where.append("source IN :sources")
            params["sources"] = stmt_sources
        stmt = text(
            "SELECT id, source, payload, published_ts FROM ingested_item WHERE "  # noqa: S608 — literal clauses, values bound
            + " AND ".join(where) + " ORDER BY id"
        )
        if stmt_sources is not None:
            stmt = stmt.bindparams(bindparam("sources", expanding=True))
        result = await db.execute(stmt, params)
        items = [dict(row) for row in result.mappings().all()]

        candidates: list[tuple[int, int, dict[str, Any], dict[str, Any]]] = []
        for index, item in enumerate(items):
            weight = SOURCE_WEIGHTS.get(_source_of(item), 0)
            for normalized in _normalize_item(item):
                # The signal table requires a non-empty ticker; an item without one cannot be saved and is skipped.
                if not normalized["ticker"]:
                    logger.debug("Skipping signal for ingested_item %s: empty ticker", item.get("id"))
                    continue
                normalized["published_at"] = item.get("published_ts")
                candidates.append((weight, index, item, normalized))

        known = await _known_signals(db, sorted({int(c[2]["id"]) for c in candidates})) if persist else {}

        # End the read transaction before writing signals via a separate
        # session (write_signal opens its own session).
        await db.commit()

        weighted: list[tuple[int, int, dict[str, Any]]] = []
        for weight, index, item, normalized in candidates:
            if not persist:
                normalized["signal_id"] = None
                weighted.append((weight, index, normalized))
                continue
            existing = known.get((int(item["id"]), normalized["ticker"]))
            if existing is not None and new_only and existing[1]:
                continue        # a proposal was written from it: proposed from before
            if existing is not None:
                signal_id = existing[0]
            else:
                signal_id = await write_signal(
                    ingested_item_id=item["id"],
                    ticker=normalized["ticker"],
                    signal_type=normalized["signal_type"],
                    direction=normalized["direction"],
                    rationale=normalized["rationale"],
                )
            normalized["signal_id"] = signal_id
            weighted.append((weight, index, normalized))

        weighted.sort(key=lambda entry: (-entry[0], entry[1]))
        return [entry[2] for entry in weighted]
    finally:
        if own_db:
            await db.close()
