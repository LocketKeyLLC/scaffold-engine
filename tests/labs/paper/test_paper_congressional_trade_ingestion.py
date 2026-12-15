"""§17.2970 — Congress members' periodic transaction reports become ``congress_trade`` signals (was §17.2675's
``not_implemented``: the fetch stored the two disclosure landing pages, which hold no trade).

The fixtures have the shapes of the real documents (read 2026-12-15 from the House Clerk's 2026FD.zip, three e-filed
PTR PDFs and a scanned one, and the Senate eFD home page's agreement form); every member name, asset and amount in
them is made up. The PDFs are built here with a text layer (and one without), and read by the module's own pypdf
path. No test reaches the network. Real ingester and signal generator on the test database."""
from __future__ import annotations

import io
import zipfile
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules import paper_congressional_trade_ingestion as cg
from app.modules.paper_13f_holdings_ingestion import issuer_tickers
from app.modules.paper_signal_generator import TRADABLE_ITEM_SOURCES, generate_signals

NOW = datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc)

# the Clerk's index: a BOM, then one <Member> per filing (FilingType P = PTR; C/W/X are other reports)
INDEX_XML = """﻿<?xml version="1.0" encoding="utf-8"?>
<FinancialDisclosure>
  <Member><Prefix>Hon.</Prefix><Last>Quillfeather</Last><First>Marta</First><Suffix /><FilingType>P</FilingType>
    <StateDst>ZZ01</StateDst><Year>2026</Year><FilingDate>12/10/2026</FilingDate><DocID>20039901</DocID></Member>
  <Member><Prefix /><Last>Brambleton</Last><First>Otis</First><Suffix /><FilingType>P</FilingType>
    <StateDst>ZZ02</StateDst><Year>2026</Year><FilingDate>12/11/2026</FilingDate><DocID>9119901</DocID></Member>
  <Member><Prefix /><Last>Brambleton</Last><First>Otis</First><Suffix /><FilingType>C</FilingType>
    <StateDst>ZZ02</StateDst><Year>2026</Year><FilingDate>12/12/2026</FilingDate><DocID>10079901</DocID></Member>
  <Member><Prefix>Hon.</Prefix><Last>Quillfeather</Last><First>Marta</First><Suffix /><FilingType>P</FilingType>
    <StateDst>ZZ01</StateDst><Year>2026</Year><FilingDate>11/02/2026</FilingDate><DocID>20039800</DocID></Member>
</FinancialDisclosure>
"""

# an e-filed PTR's text as pypdf gives it: small-caps headings come out with NUL bytes, rows wrap, each row is
# followed by its detail lines (F S / S O / L / D), the same trade can appear once per sub-account
PTR_LINES = [
    "P\x00\x00\x00 T\x00\x00\x00 R\x00\x00\x00",
    "Clerk of the House of Representatives - Legislative Resource Center - B81 Cannon Building - Washington, DC 20515",
    "F\x00\x00\x00 I\x00\x00\x00",
    "Name: Hon. Marta Quillfeather",
    "Status: Member",
    "State/District: ZZ01",
    "T\x00\x00\x00",
    "ID Owner Asset Transaction",
    "Type",
    "Date Notification",
    "Date",
    "Amount Cap.",
    "Gains >",
    "$200?",
    "Apple Inc. (AAPL) [ST] S 12/01/2026 12/02/2026 $1,001 - $15,000",
    "F S: New",
    "S O: Quillfeather Family Trust > Brokerage #1 (Joint)",
    "Apple Inc. (AAPL) [ST] S (partial) 12/01/2026 12/02/2026 $1,001 - $15,000",
    "F S: New",
    "S O: Quillfeather Family Trust > Retirement 401(k)",
    "SP JP Morgan Chase & Co. Common",
    "Stock (JPM) [ST]",
    "P 12/03/2026 12/04/2026 $15,001 -",
    "$50,000",
    "F S: New",
    "D: Purchase in a managed account.",
    "Microsoft Corporation - Common Stock [ST] P 12/03/2026 12/04/2026 $1,001 - $15,000",
    "F S: New",
    "JT Tiny Widget Holdings Corp. (TWDG) [ST] P 12/04/2026 12/05/2026 $1,001 - $15,000",
    "F S: New",
    "NVIDIA Corporation (NVDA) [OP] P 12/04/2026 12/05/2026 $15,001 - $50,000",
    "F S: New",
    "D: Purchased 10 call options, strike $100.",
    "48 Pinecone Lane [OT] E 12/05/2026 12/06/2026 Over $1,000,000",
    "F S: New",
    "L: Springfield, ZZ, US",
    "* For the complete list of asset type abbreviations, please visit https://fd.house.gov/reference/asset-type-codes.aspx.",
    " I CERTIFY that the statements I have made on the attached Periodic Transaction Report are true, complete, and",
    "Digitally Signed: Hon. Marta Quillfeather , 12/10/2026",
    "Filing ID #20039901",
]

NAMES = issuer_tickers({"AAPL": "Apple Inc.", "MSFT": "MICROSOFT CORP", "JPM": "JPMORGAN CHASE & CO",
                        "GOOGL": "Alphabet Inc.", "GOOG": "Alphabet Inc."})


def _pdf(lines: list[str]) -> bytes:
    """A one-page PDF whose text layer is ``lines`` (no lines: a page with no text, as a scanned report)."""
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    ops = "BT /F1 8 Tf 10 TL 20 780 Td " + " ".join(f"({esc(ln)}) Tj T*" for ln in lines) + " ET" if lines else ""
    stream = ops.encode("latin-1")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for n, body in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % n + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref))
    return out.getvalue()


def _zip(xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("2026FD.xml", xml.encode("utf-8"))
        z.writestr("2026FD.txt", "Prefix\tLast\tFirst\n")
    return buf.getvalue()


class FakeResponse:
    def __init__(self, *, content: bytes = b"", body: str = "", json_body=None, status: int = 200):
        self.content = content or body.encode()
        self.text = body
        self._json = json_body
        self.status_code = status

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeClient:
    def __init__(self, gets: dict, posts: dict | None = None):
        self.gets, self.posts = gets, posts or {}
        self.calls: list[tuple[str, str, dict]] = []
        self.cookies: dict[str, str] = {}

    async def get(self, url, **kw):
        self.calls.append(("GET", url, {}))
        return self.gets.get(url) or FakeResponse(status=404)

    async def post(self, url, *, data=None, headers=None):
        self.calls.append(("POST", url, dict(data or {})))
        if url == cg.SENATE_HOME_URL:
            self.cookies["csrftoken"] = "cookie-token-1"
        return self.posts.get(url) or FakeResponse(status=404)


def _house_client() -> FakeClient:
    return FakeClient({
        cg.HOUSE_INDEX_URL.format(year=2026): FakeResponse(content=_zip(INDEX_XML)),
        cg.HOUSE_PTR_URL.format(year=2026, doc_id="20039901"): FakeResponse(content=_pdf(PTR_LINES)),
        cg.HOUSE_PTR_URL.format(year=2026, doc_id="9119901"): FakeResponse(content=_pdf([])),
    })


def test_a_house_ptrs_text_reads_row_by_row():
    rows = cg.parse_house_ptr_text("\n".join(PTR_LINES))
    assert [(r["owner"], r["asset_name"], r["reported_ticker"], r["asset_type"], r["transaction_type"], r["amount"])
            for r in rows] == [
        ("", "Apple Inc.", "AAPL", "ST", "S", "$1,001 - $15,000"),
        ("", "Apple Inc.", "AAPL", "ST", "S (partial)", "$1,001 - $15,000"),
        ("SP", "JP Morgan Chase & Co. Common Stock", "JPM", "ST", "P", "$15,001 - $50,000"),
        ("", "Microsoft Corporation - Common Stock", None, "ST", "P", "$1,001 - $15,000"),
        ("JT", "Tiny Widget Holdings Corp.", "TWDG", "ST", "P", "$1,001 - $15,000"),
        ("", "NVIDIA Corporation", "NVDA", "OP", "P", "$15,001 - $50,000"),
        ("", "48 Pinecone Lane", None, "OT", "E", "Over $1,000,000"),
    ]
    assert rows[2]["transaction_date"] == "12/03/2026" and rows[2]["notification_date"] == "12/04/2026"


def test_the_pdf_text_layer_is_read_and_a_scan_has_none():
    assert len(cg.parse_house_ptr_text(cg.house_ptr_text(_pdf(PTR_LINES)))) == 7
    assert cg.house_ptr_text(_pdf([])).strip() == ""


def test_a_ticker_is_the_allow_lists_and_a_name_is_never_guessed():
    assert cg.resolve_ticker("AAPL", "Apple Inc.", "ST", NAMES) == ("AAPL", None)
    assert cg.resolve_ticker("TWDG", "Tiny Widget", "ST", NAMES) == (None, "TWDG is not on the allow-list")
    assert cg.resolve_ticker(None, "Microsoft Corporation - Common Stock", "ST", NAMES) == ("MSFT", None)
    assert cg.resolve_ticker(None, "Alphabet Inc. - Class A Common Stock", "ST", NAMES)[0] is None  # GOOG or GOOGL
    assert cg.resolve_ticker("NVDA", "NVIDIA Corporation", "OP", NAMES) == (None, "asset type OP is not a stock")
    assert cg.resolve_ticker("--", "Apple Inc.", "Stock", NAMES) == ("AAPL", None)        # the Senate's words


def test_the_index_lists_only_ptrs_filed_in_the_window():
    filings = cg.parse_house_index(_zip(INDEX_XML), since=date(2026, 12, 8))
    assert [(f.doc_id, f.member_name, f.filing_date.isoformat()) for f in filings] == [
        ("9119901", "Otis Brambleton", "2026-12-11"), ("20039901", "Hon. Marta Quillfeather", "2026-12-10")]
    assert filings[1].url == "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/20039901.pdf"


async def _congress_items() -> list[dict]:
    async with async_session() as db:
        rows = (await db.execute(text(
            "SELECT external_id, published_ts, payload FROM ingested_item WHERE source = 'congress' ORDER BY id"
        ))).mappings().all()
    return [dict(r) for r in rows]


@pytest.mark.asyncio
async def test_house_ptrs_become_congress_signals_and_a_scan_is_a_counted_skip():
    client = _house_client()
    async with async_session() as db:
        report = await cg.ingest_congress_ptrs(client, db, now=NOW, names=NAMES, senate_agreed=False)

    house = report["house"]
    assert (house["listed"], house["read"], house["transactions"], house["written"], house["with_ticker"]) \
        == (2, 2, 7, 7, 4)
    assert house["skipped"] == {cg.SKIP_SCANNED: 1}
    assert report["senate"]["skipped"] == {cg.SKIP_SENATE_AGREEMENT: 1}
    assert not [c for c in client.calls if cg.SENATE_BASE_URL in c[1]]    # nothing asked of eFD without consent

    items = await _congress_items()
    assert {i["external_id"] for i in items} >= {"house:20039901:0", "house:20039901:report", "house:9119901:report"}
    scanned = next(i for i in items if i["external_id"] == "house:9119901:report")
    assert scanned["payload"]["skip_reason"] == cg.SKIP_SCANNED
    # known the day after it was filed, never before (point in time)
    first = next(i for i in items if i["external_id"] == "house:20039901:0")
    assert first["published_ts"] == datetime(2026, 12, 11, 5, 0, tzinfo=timezone.utc)   # filed 12/10

    signals = await generate_signals(datetime(2026, 12, 15, tzinfo=timezone.utc), sources=TRADABLE_ITEM_SOURCES)
    assert [(s["source"], s["ticker"], s["signal_type"], s["direction"]) for s in signals] == [
        ("congress", "AAPL", "congress_trade", "flat"),
        ("congress", "AAPL", "congress_trade", "flat"),
        ("congress", "JPM", "congress_trade", "long"),
        ("congress", "MSFT", "congress_trade", "long"),
    ]
    assert "Hon. Marta Quillfeather" in signals[2]["rationale"] and "$15,001 - $50,000" in signals[2]["rationale"]
    # before the filing day ended, nothing
    assert await generate_signals(datetime(2026, 12, 10, 23, tzinfo=timezone.utc), persist=False,
                                  sources=TRADABLE_ITEM_SOURCES) == []

    # a report read once is not fetched again
    again = _house_client()
    async with async_session() as db:
        second = await cg.ingest_congress_ptrs(again, db, now=NOW, names=NAMES, senate_agreed=False)
    assert second["house"]["read"] == 0 and [c[1] for c in again.calls] == [cg.HOUSE_INDEX_URL.format(year=2026)]


@pytest.mark.asyncio
async def test_the_per_run_cap_defers_the_rest_and_says_how_many():
    async with async_session() as db:
        report = await cg.ingest_house_ptrs(_house_client(), db, now=NOW, names=NAMES, max_reports=1)
    # newest first: the scanned report (filed 12/11) is read, the e-filed one (12/10) waits for the next run
    assert report["read"] == 1 and report["skipped"] == {cg.SKIP_SCANNED: 1, cg.SKIP_DEFERRED: 1}


SENATE_HOME = """<html><body><form action="" method="POST" id="agreement_form">
<input type="checkbox" id="agree_statement" value="1" name="prohibition_agreement" /> I understand the prohibitions
<input type="hidden" name="csrfmiddlewaretoken" value="form-token-1"></form></body></html>"""
SENATE_SEARCH = {"draw": 1, "recordsTotal": 2, "recordsFiltered": 2, "result": "ok", "data": [
    ["Della", "Fernwhistle", "Fernwhistle, Della (Senator)",
     '<a href="/search/view/ptr/1a2b3c4d-0000-4000-8000-00000000abcd/" target="_blank">Periodic Transaction '
     'Report for 12/09/2026</a>', "12/11/2026"],
    ["Rufus", "Okonkwo-Hale", "Okonkwo-Hale, Rufus (Senator)",
     '<a href="/search/view/paper/9f8e7d6c-0000-4000-8000-00000000dcba/" target="_blank">Periodic Transaction '
     'Report (paper)</a>', "12/12/2026"],
]}
SENATE_PTR = """<html><body><section class="card"><table class="table table-striped">
<thead><tr class="header"><th>#</th><th>Transaction Date</th><th>Owner</th><th>Ticker</th><th>Asset Name</th>
<th>Asset Type</th><th>Type</th><th>Amount</th><th>Comment</th></tr></thead>
<tbody>
<tr><td>1</td><td>12/02/2026</td><td>Spouse</td><td><a href="https://finance.yahoo.com/quote/MSFT" target="_blank">MSFT</a></td>
<td>Microsoft Corporation</td><td>Stock</td><td>Purchase</td><td>$1,001 - $15,000</td><td>--</td></tr>
<tr><td>2</td><td>12/03/2026</td><td>Self</td><td>--</td><td>Apple Inc. - Common Stock</td><td>Stock</td>
<td>Sale (Full)</td><td>$15,001 - $50,000</td><td>--</td></tr>
<tr><td>3</td><td>12/03/2026</td><td>Self</td><td>AAPL</td><td>Apple Inc.</td><td>Stock</td><td>Exchange</td>
<td>$1,001 - $15,000</td><td>--</td></tr>
<tr><td>4</td><td>12/04/2026</td><td>Joint</td><td>--</td><td>US Treasury Bill</td><td>Government Security</td>
<td>Purchase</td><td>$50,001 - $100,000</td><td>--</td></tr>
</tbody></table></section></body></html>"""


@pytest.mark.asyncio
async def test_senate_ptrs_are_read_after_consent_and_a_paper_filing_is_a_counted_skip():
    ptr_url = cg.SENATE_BASE_URL + "/search/view/ptr/1a2b3c4d-0000-4000-8000-00000000abcd/"
    client = FakeClient({cg.SENATE_HOME_URL: FakeResponse(body=SENATE_HOME), ptr_url: FakeResponse(body=SENATE_PTR)},
                        {cg.SENATE_HOME_URL: FakeResponse(body="<html>search</html>"),
                         cg.SENATE_REPORTS_URL: FakeResponse(json_body=SENATE_SEARCH)})
    async with async_session() as db:
        report = await cg.ingest_senate_ptrs(client, db, now=NOW, names=NAMES, agreed=True)

    assert (report["listed"], report["read"], report["transactions"], report["with_ticker"]) == (2, 1, 4, 3)
    assert report["skipped"] == {cg.SKIP_PAPER: 1}
    agreement = next(c for c in client.calls if c[0] == "POST" and c[1] == cg.SENATE_HOME_URL)[2]
    assert agreement == {"csrfmiddlewaretoken": "form-token-1", "prohibition_agreement": "1"}
    search = next(c for c in client.calls if c[1] == cg.SENATE_REPORTS_URL)[2]
    assert search["csrfmiddlewaretoken"] == "cookie-token-1" and search["report_types"] == "[11]"
    assert search["submitted_start_date"] == "12/08/2026 00:00:00"

    items = {i["external_id"]: i["payload"] for i in await _congress_items()}
    assert "5 U.S.C. app. § 105(c)" in items["senate:1a2b3c4d-0000-4000-8000-00000000abcd:0"]["legal_notice"]
    assert items["senate:9f8e7d6c-0000-4000-8000-00000000dcba:report"]["skip_reason"] == cg.SKIP_PAPER
    signals = await generate_signals(datetime(2026, 12, 15, tzinfo=timezone.utc), persist=False,
                                     sources=TRADABLE_ITEM_SOURCES)
    # the exchange is neither a buy nor a sale; the treasury bill is not a stock
    assert [(s["ticker"], s["direction"]) for s in signals] == [("MSFT", "long"), ("AAPL", "flat")]


@pytest.mark.asyncio
async def test_one_chamber_failing_never_stops_the_other():
    client = FakeClient({cg.HOUSE_INDEX_URL.format(year=2026): FakeResponse(status=503)})
    async with async_session() as db:
        report = await cg.ingest_congress_ptrs(client, db, now=NOW, names=NAMES, senate_agreed=False)
    assert "HTTP 503" in report["house"]["error"]
    assert report["senate"]["skipped"] == {cg.SKIP_SENATE_AGREEMENT: 1}
