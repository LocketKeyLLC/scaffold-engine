# app/modules/paper_congressional_trade_ingestion.py
"""§17.2970 — Congress members' periodic transaction reports (PTRs), read from the chambers' own disclosure data.

Before (§17.2675): the fetch stored the House and Senate disclosure LANDING pages (two HTML bodies holding no trade)
and the daily run said ``not_implemented``. Now each chamber's structured record is read:

  * House: the Clerk's yearly index ``public_disc/financial-pdfs/<YEAR>FD.zip`` holds ``<YEAR>FD.xml``, one
    ``<Member>`` per filing (Last, First, FilingType, StateDst, Year, FilingDate M/D/YYYY, DocID); FilingType ``P``
    is a PTR, served at ``public_disc/ptr-pdfs/<YEAR>/<DocID>.pdf``. An e-filed PTR is a text PDF with one row per
    transaction: ``[owner] <asset> [(TICKER)] [<asset type>] <P|S|S (partial)|E> <date> <notified> <amount>`` (rows
    wrap; small-caps headings extract with NUL bytes). A paper filing is scanned images with no text layer: it is
    a counted skip with that reason, never a guess.
  * Senate: eFD's search asks the reader to accept its prohibition agreement (5 U.S.C. app. § 105(c)) before any
    search. The engine does not accept a legal agreement on the operator's behalf: the Senate is read only once
    the operator stores ``SENATE_EFD_AGREEMENT_ACCEPTED`` (Machines page -> Secrets; its presence is the consent,
    the value is never read), and until then it is a counted skip naming that. An electronic PTR
    (``/search/view/ptr/<id>/``) is an HTML table (#, Transaction Date, Owner, Ticker, Asset Name, Asset Type,
    Type, Amount, Comment); a paper one (``/search/view/paper/<id>/``) is scanned images -- a counted skip.

Each transaction is one ``ingested_item`` row (source ``congress``, external id ``<chamber>:<doc>:<n>``) carrying the
fields `paper_signal_generator.normalize_congressional_raw_dict` reads. Its ticker goes through the same allow-list
as 13F (`resolve_ticker`): a reported ticker counts only when allow-listed; an asset with no ticker is matched by its
issuer name through `paper_13f_holdings_ingestion.issuer_tickers` (a name two tickers share is not guessed); an
option, bond or property gets no ticker. Each report read also writes one ``<chamber>:<doc>:report`` row (what was
read and why anything was skipped) so it is not fetched again. Paper lab only: nothing here trades.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Optional
from zoneinfo import ZoneInfo

import defusedxml.ElementTree as DET  # untrusted XML (XXE / entity expansion)
from sqlalchemy import text

from app.modules.paper_13f_holdings_ingestion import normalize_issuer
from app.modules.paper_risk_control_module import ALLOW_LIST

logger = logging.getLogger("scaffold")

HOUSE_BASE_URL: str = "https://disclosures-clerk.house.gov"
SENATE_BASE_URL: str = "https://efdsearch.senate.gov"
HOUSE_INDEX_URL = HOUSE_BASE_URL + "/public_disc/financial-pdfs/{year}FD.zip"
HOUSE_PTR_URL = HOUSE_BASE_URL + "/public_disc/ptr-pdfs/{year}/{doc_id}.pdf"
SENATE_HOME_URL = SENATE_BASE_URL + "/search/home/"
SENATE_SEARCH_PAGE_URL = SENATE_BASE_URL + "/search/"
SENATE_REPORTS_URL = SENATE_BASE_URL + "/search/report/data/"

CONGRESS_SOURCE: str = "congress"

#: the operator's consent to eFD's prohibition agreement; stored by name only (its value is never read)
SENATE_CONSENT_NAME = "SENATE_EFD_AGREEMENT_ACCEPTED"
SENATE_LEGAL_NOTICE: str = (
    "Use of Senate eFD search data is restricted by 5 U.S.C. app. § 105(c): "
    "no commercial use, no credit rating, no solicitation, $10,000 penalty."
)

#: reports filed this far back are read (a PTR is due 30-45 days after the trade; the batch reads a week of items)
LOOKBACK = timedelta(days=7)
#: reports fetched per chamber per run; the rest wait for the next run (counted)
MAX_REPORTS_PER_RUN = 40
#: the House index zip and one member's XML are a few MB at most; anything larger is refused, never inflated
MAX_INDEX_BYTES = 64 * 1024 * 1024
SENATE_PAGE_LENGTH = 100

#: asset types whose reported ticker is the stock itself (House codes ST/EF; the Senate's words)
_EQUITY_TYPES = frozenset({"ST", "EF", "STOCK", "COMMON STOCK", "EXCHANGE TRADED FUND", "ETF"})
#: transaction codes as both chambers say them
_SENATE_TYPES = {"PURCHASE": "P", "SALE (FULL)": "S", "SALE": "S", "SALE (PARTIAL)": "S (partial)",
                 "EXCHANGE": "E"}
_OWNER_CODES = frozenset({"SP", "JT", "DC"})
_ET = ZoneInfo("America/New_York")

# skip reasons, counted in the run's report
SKIP_SCANNED = "scanned PDF (no text layer): not read"
SKIP_PAPER = "paper filing (scanned images): not read"
SKIP_NO_ROWS = "no transaction rows found in the report"
SKIP_DEFERRED = "over the per-run cap: read by the next run"
SKIP_SENATE_AGREEMENT = (f"the Senate eFD search asks the reader to accept its prohibition agreement (5 U.S.C. app. "
                         f"§ 105(c)); the engine does not accept it for the operator -- store {SENATE_CONSENT_NAME} "
                         "(Machines page -> Secrets) to let the lab read Senate PTRs")


@dataclass(frozen=True)
class PtrFiling:
    """One PTR as a chamber's index lists it."""

    chamber: str
    doc_id: str
    member_name: str
    filing_date: date
    url: str


def available_from(filing_date: date) -> datetime:
    """When a report filed on ``filing_date`` is known: the next midnight in Washington (the index gives the day,
    not the hour, so a backtest never reads a report before the day it was filed has ended)."""
    return datetime.combine(filing_date + timedelta(days=1), time(0), tzinfo=_ET).astimezone(timezone.utc)


def _us_date(value: str) -> Optional[date]:
    try:
        return datetime.strptime(value.strip(), "%m/%d/%Y").date()
    except (ValueError, AttributeError):
        return None


# ── ticker: the 13F allow-list rule ─────────────────────────────────────────────────────────────────────────────

_ASSET_NOISE = re.compile(r"\b(COMMON|STOCK|SHARES|ORDINARY|CLASS [A-C])\b", re.I)


def resolve_ticker(reported: Optional[str], asset_name: str, asset_type: str,
                   names: dict[str, str]) -> tuple[Optional[str], Optional[str]]:
    """``(ticker, None)`` or ``(None, why not)``. A reported ticker counts only when allow-listed (BRK-B and BRK.B
    are one); an asset without one is matched by issuer name through ``names`` (`issuer_tickers`: allow-list names
    only, a shared name left out). An option, bond or property is not the stock: no ticker."""
    kind = (asset_type or "").strip().upper()
    if kind and kind not in _EQUITY_TYPES:
        return None, f"asset type {kind} is not a stock"
    ticker = (reported or "").strip().upper()
    if ticker in ("", "--", "N/A"):
        by_name = names.get(normalize_issuer(_ASSET_NOISE.sub(" ", asset_name or "")))
        return (by_name, None) if by_name else (None, "no ticker reported and the name matches no allow-list issuer")
    for spelling in (ticker, ticker.replace("-", "."), ticker.replace(".", "-")):
        if spelling in ALLOW_LIST:
            return spelling, None
    return None, f"{ticker} is not on the allow-list"


# ── House ───────────────────────────────────────────────────────────────────────────────────────────────────────

def parse_house_index(zip_bytes: bytes, *, since: date) -> list[PtrFiling]:
    """The PTRs (FilingType P) the Clerk's yearly zip lists as filed on or after ``since``, newest first."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        members = [i for i in archive.infolist() if i.filename.upper().endswith("FD.XML")]
        if not members:
            raise ValueError("the House index zip holds no <YEAR>FD.xml")
        if members[0].file_size > MAX_INDEX_BYTES:
            raise ValueError(f"the House index XML is {members[0].file_size} bytes; refused")
        root = DET.fromstring(archive.read(members[0]))
    out: list[PtrFiling] = []
    for member in root.iter("Member"):
        def field(name: str, member: Any = member) -> str:
            return (member.findtext(name) or "").strip()
        if field("FilingType") != "P":
            continue
        filed, doc_id, year = _us_date(field("FilingDate")), field("DocID"), field("Year")
        if filed is None or not doc_id.isdigit() or not year.isdigit() or filed < since:
            continue
        name = " ".join(p for p in (field("Prefix"), field("First"), field("Last"), field("Suffix")) if p)
        out.append(PtrFiling("house", doc_id, name, filed, HOUSE_PTR_URL.format(year=year, doc_id=doc_id)))
    out.sort(key=lambda f: (f.filing_date, f.doc_id), reverse=True)
    return out


def house_ptr_text(pdf_bytes: bytes) -> str:
    """The PDF's text, NUL bytes (the small-caps headings) dropped. Blocking: call it in a thread."""
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join((page.extract_text() or "") for page in reader.pages).replace("\x00", "")


_HOUSE_ROW = re.compile(
    r"\[(?P<atype>[A-Z0-9]{2})\]\s*(?P<tx>S \(partial\)|P|S|E)\s+(?P<date>\d{2}/\d{2}/\d{4})\s+"
    r"(?P<notified>\d{2}/\d{2}/\d{4})\s+(?P<amount>\$[\d,]+\s*-\s*\$[\d,]+|Over \$[\d,]+|\$[\d,]+)")
_HOUSE_TICKER = re.compile(r"\((?P<ticker>[A-Z][A-Z0-9.\-]{0,9})\)\s*$")
#: a row's detail lines (filing status, sub-owner, location, description, comment) end the row before the next
_HOUSE_DETAIL = re.compile(r"^\s*(F S|S O|L|D|C)\s*:")


def parse_house_ptr_text(body: str) -> list[dict[str, Any]]:
    """The transaction rows of an e-filed House PTR's text: owner, asset name, reported ticker, asset type,
    transaction code, dates and amount range. Empty when the text holds no row (a scanned report has no text)."""
    body = body.replace("\x00", "")
    start = body.find("$200?")
    end = body.find("* For the complete list")
    region = body[start + 5 if start >= 0 else 0: end if end >= 0 else len(body)]
    rows: list[dict[str, Any]] = []
    cursor = 0
    for match in _HOUSE_ROW.finditer(region):
        lines = [ln for ln in region[cursor:match.start()].split("\n") if ln.strip()]
        detail = [i for i, ln in enumerate(lines) if _HOUSE_DETAIL.match(ln)]
        asset = " ".join(lines[detail[-1] + 1:] if detail else lines).strip()
        cursor = match.end()
        owner = ""
        first = asset.split(" ", 1)
        if len(first) == 2 and first[0] in _OWNER_CODES:
            owner, asset = first[0], first[1]
        ticker_match = _HOUSE_TICKER.search(asset)
        reported = ticker_match.group("ticker") if ticker_match else None
        name = asset[:ticker_match.start()].strip() if ticker_match else asset
        rows.append({
            "owner": owner, "asset_name": " ".join(name.split()), "reported_ticker": reported,
            "asset_type": match.group("atype"), "transaction_type": match.group("tx"),
            "transaction_date": match.group("date"), "notification_date": match.group("notified"),
            "amount": " ".join(match.group("amount").split()),
        })
    return rows


# ── Senate ──────────────────────────────────────────────────────────────────────────────────────────────────────

class _Tables(HTMLParser):
    """Every ``<tr>``'s cell texts (``td`` only, so a header row is no row); a link inside a cell is kept."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self.hidden: dict[str, str] = {}
        self._row: Optional[list[str]] = None
        self._cell: Optional[list[str]] = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "input" and a.get("type") == "hidden" and a.get("name"):
            self.hidden[a["name"]] = a.get("value", "")
        elif tag == "tr":
            self._row = []
        elif tag == "td" and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._row is not None and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def _tables(html: str) -> _Tables:
    parser = _Tables()
    parser.feed(html)
    parser.close()
    return parser


_SENATE_LINK = re.compile(r'href="(?P<path>/search/view/(?P<kind>ptr|paper)/(?P<id>[0-9a-fA-F-]+)/)"')


def parse_senate_search(data: dict[str, Any]) -> list[tuple[PtrFiling, str]]:
    """``(filing, kind)`` for each row of eFD's report search JSON (``data``: [first, last, office, link, date]);
    ``kind`` is ``ptr`` (an HTML table) or ``paper`` (scanned)."""
    out: list[tuple[PtrFiling, str]] = []
    for row in data.get("data") or []:
        if not isinstance(row, list) or len(row) < 5:
            continue
        link = _SENATE_LINK.search(str(row[3]))
        filed = _us_date(str(row[4]))
        if link is None or filed is None:
            continue
        name = " ".join(str(p).strip() for p in (row[0], row[1]) if str(p).strip())
        out.append((PtrFiling("senate", link.group("id"), name, filed, SENATE_BASE_URL + link.group("path")),
                    link.group("kind")))
    return out


def parse_senate_ptr_html(html: str) -> list[dict[str, Any]]:
    """The rows of an electronic Senate PTR's transaction table: #, Transaction Date, Owner, Ticker, Asset Name,
    Asset Type, Type, Amount, Comment."""
    rows: list[dict[str, Any]] = []
    for cells in _tables(html).rows:
        if len(cells) < 8 or not cells[0].strip().isdigit() or _us_date(cells[1]) is None:
            continue
        kind = cells[6].strip().upper()
        rows.append({
            "owner": cells[2], "asset_name": cells[4], "reported_ticker": cells[3],
            "asset_type": cells[5], "transaction_type": _SENATE_TYPES.get(kind, cells[6]),
            "transaction_date": cells[1], "notification_date": "", "amount": cells[7],
            "comment": cells[8] if len(cells) > 8 and cells[8] != "--" else "",
        })
    return rows


# ── store ───────────────────────────────────────────────────────────────────────────────────────────────────────

async def _read_docs(db: Any, chamber: str) -> set[str]:
    """The reports of ``chamber`` already read (their ``:report`` row)."""
    rows = (await db.execute(text(
        "SELECT external_id FROM ingested_item WHERE source = :s AND external_id LIKE :p"),
        {"s": CONGRESS_SOURCE, "p": f"{chamber}:%:report"})).all()
    return {str(r[0]).split(":")[1] for r in rows}


async def _insert(db: Any, external_id: str, published_ts: datetime, payload: dict[str, Any]) -> bool:
    row = (await db.execute(text(
        "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
        "VALUES (:source, :external_id, :published_ts, CAST(:payload AS json)) "
        "ON CONFLICT (source, external_id) DO NOTHING RETURNING id"),
        {"source": CONGRESS_SOURCE, "external_id": external_id, "published_ts": published_ts,
         "payload": json.dumps(payload)})).first()
    return row is not None


async def store_report(db: Any, filing: PtrFiling, rows: list[dict[str, Any]], names: dict[str, str],
                       skip_reason: Optional[str] = None) -> dict[str, int]:
    """One ``ingested_item`` per transaction (its ticker resolved by `resolve_ticker`) and the report's own row."""
    published = available_from(filing.filing_date)
    written = with_ticker = 0
    for n, row in enumerate(rows):
        ticker, why = resolve_ticker(row.get("reported_ticker"), row.get("asset_name") or "",
                                     row.get("asset_type") or "", names)
        payload = {"chamber": filing.chamber, "doc_id": filing.doc_id, "member_name": filing.member_name,
                   "filing_date": filing.filing_date.isoformat(), "url": filing.url, **row,
                   "ticker": ticker, "no_ticker_reason": why}
        if filing.chamber == "senate":
            payload["legal_notice"] = SENATE_LEGAL_NOTICE
        if await _insert(db, f"{filing.chamber}:{filing.doc_id}:{n}", published, payload):
            written += 1
            with_ticker += ticker is not None
    await _insert(db, f"{filing.chamber}:{filing.doc_id}:report", published, {
        "chamber": filing.chamber, "doc_id": filing.doc_id, "member_name": filing.member_name,
        "filing_date": filing.filing_date.isoformat(), "url": filing.url, "kind": "report",
        "transactions": len(rows), "skip_reason": skip_reason})
    return {"written": written, "with_ticker": with_ticker}


# ── the run ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _new_report(chamber: str) -> dict[str, Any]:
    return {"chamber": chamber, "listed": 0, "read": 0, "transactions": 0, "written": 0, "with_ticker": 0,
            "skipped": {}}


def _skip(report: dict[str, Any], reason: str, count: int = 1) -> None:
    report["skipped"][reason] = report["skipped"].get(reason, 0) + count


async def _read_reports(client: Any, db: Any, report: dict[str, Any], filings: list[tuple[PtrFiling, str]],
                        names: dict[str, str], max_reports: int) -> None:
    done = await _read_docs(db, report["chamber"])
    todo = [(f, kind) for f, kind in filings if f.doc_id not in done]
    report["listed"] = len(filings)
    if len(todo) > max_reports:
        _skip(report, SKIP_DEFERRED, len(todo) - max_reports)
        todo = todo[:max_reports]
    for filing, kind in todo:
        if kind == "paper":
            await store_report(db, filing, [], names, SKIP_PAPER)
            _skip(report, SKIP_PAPER)
            continue
        response = await client.get(filing.url)
        response.raise_for_status()
        if filing.chamber == "house":
            body = await asyncio.to_thread(house_ptr_text, response.content)
            rows = parse_house_ptr_text(body)
            reason = SKIP_SCANNED if not body.strip() else (SKIP_NO_ROWS if not rows else None)
        else:
            rows = parse_senate_ptr_html(response.text)
            reason = None if rows else SKIP_NO_ROWS
        stored = await store_report(db, filing, rows, names, reason)
        report["read"] += 1
        report["transactions"] += len(rows)
        report["written"] += stored["written"]
        report["with_ticker"] += stored["with_ticker"]
        if reason:
            _skip(report, reason)
        await db.commit()


async def ingest_house_ptrs(client: Any, db: Any, *, now: datetime, names: dict[str, str],
                            max_reports: int = MAX_REPORTS_PER_RUN) -> dict[str, Any]:
    """The House PTRs filed in the lookback window: the Clerk's yearly index, then each report not read before."""
    report = _new_report("house")
    since = (now - LOOKBACK).date()
    filings: list[PtrFiling] = []
    for year in sorted({since.year, now.year}, reverse=True):
        response = await client.get(HOUSE_INDEX_URL.format(year=year))
        if response.status_code == 404:
            continue        # a new year's index before its first filing
        response.raise_for_status()
        if len(response.content) > MAX_INDEX_BYTES:
            raise ValueError(f"the House {year} index is {len(response.content)} bytes; refused")
        filings += parse_house_index(response.content, since=since)
    await _read_reports(client, db, report, [(f, "ptr") for f in filings], names, max_reports)
    await db.commit()
    return report


async def ingest_senate_ptrs(client: Any, db: Any, *, now: datetime, names: dict[str, str], agreed: bool,
                             max_reports: int = MAX_REPORTS_PER_RUN) -> dict[str, Any]:
    """The Senate PTRs filed in the lookback window -- only once the operator has stored their consent to eFD's
    prohibition agreement (``agreed``); otherwise a counted skip naming it, and nothing is fetched."""
    report = _new_report("senate")
    if not agreed:
        _skip(report, SKIP_SENATE_AGREEMENT)
        return report
    home = await client.get(SENATE_HOME_URL)
    home.raise_for_status()
    form = _tables(home.text).hidden.get("csrfmiddlewaretoken")
    if not form:
        raise ValueError("the eFD home page carries no csrfmiddlewaretoken")
    agreed_page = await client.post(SENATE_HOME_URL, data={"csrfmiddlewaretoken": form, "prohibition_agreement": "1"},
                                    headers={"Referer": SENATE_HOME_URL})
    agreed_page.raise_for_status()
    token = str((getattr(client, "cookies", None) or {}).get("csrftoken") or form)
    since = (now - LOOKBACK).date()
    filings: list[tuple[PtrFiling, str]] = []
    start = 0
    while True:
        page = await client.post(SENATE_REPORTS_URL, headers={"Referer": SENATE_SEARCH_PAGE_URL}, data={
            "start": str(start), "length": str(SENATE_PAGE_LENGTH), "report_types": "[11]", "filer_types": "[]",
            "submitted_start_date": since.strftime("%m/%d/%Y 00:00:00"), "submitted_end_date": "",
            "candidate_state": "", "senator_state": "", "office_id": "", "first_name": "", "last_name": "",
            "csrfmiddlewaretoken": token})
        page.raise_for_status()
        body = page.json() or {}
        got = parse_senate_search(body)
        filings += got
        start += SENATE_PAGE_LENGTH
        if len(body.get("data") or []) < SENATE_PAGE_LENGTH or start >= int(body.get("recordsTotal") or 0):
            break
    filings.sort(key=lambda fk: (fk[0].filing_date, fk[0].doc_id), reverse=True)
    await _read_reports(client, db, report, filings, names, max_reports)
    await db.commit()
    return report


async def ingest_congress_ptrs(client: Any, db: Any, *, now: datetime, names: dict[str, str],
                               senate_agreed: bool) -> dict[str, Any]:
    """Both chambers; one failing never stops the other (its error is in its report). Returns per-chamber counts
    and every skip with its reason."""
    out: dict[str, Any] = {}
    for chamber, run in (("house", lambda: ingest_house_ptrs(client, db, now=now, names=names)),
                         ("senate", lambda: ingest_senate_ptrs(client, db, now=now, names=names,
                                                               agreed=senate_agreed))):
        try:
            out[chamber] = await run()
        except Exception as exc:  # noqa: BLE001 - one chamber never stops the other
            await db.rollback()
            logger.warning('event="paper_congress_chamber_failed" chamber=%s error=%r', chamber, exc)
            out[chamber] = {**_new_report(chamber), "error": repr(exc)}
    return out


__all__ = [
    "CONGRESS_SOURCE",
    "SENATE_CONSENT_NAME",
    "available_from",
    "house_ptr_text",
    "ingest_congress_ptrs",
    "parse_house_index",
    "parse_house_ptr_text",
    "parse_senate_ptr_html",
    "parse_senate_search",
    "resolve_ticker",
]
