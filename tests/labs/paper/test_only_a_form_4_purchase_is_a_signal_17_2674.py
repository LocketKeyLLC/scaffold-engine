"""§17.2674 / §17.2684 — only a Form 4 open-market purchase (transaction code P) is a signal, and a signal is "new"
until a proposal is written from it.

Before: the ingester recorded every Form 4 and wrote a signal row only for a purchase; the generator turned every
``sec_edgar`` item into ``form4_purchase``/long without reading ``payload["transaction"]`` and, with ``new_only``,
skipped any item that already had a signal row. So the sales/tax-withholding filings were proposed as BUYs and the
real purchase (whose row the ingester had written) never was (live 2026-12-12: ~305 non-purchase Form 4s written as
long signals). A signal the risk screen turned down (batch limit, no price) also had a row, so it was never screened
again.

The filings go through the real ingester (its XML parse writes the payload shape the generator reads); the batch runs
the production proposer, screen and writers; only the SEC fetch, the model call and the Alpaca reads are stood in
for. The XML bodies carry the Form 4 schema's element names; made-up issuer and accession numbers."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules import paper_edgar_form_4_ingestion as ingester
from app.modules.paper_daily_signal_proposal_batch import run_daily_batch
from app.modules.paper_daily_signal_proposal_batch_data import load_batch_signals
from app.modules.paper_day_start_equity_recording import record_day_start_equity

CIK = 4242
TS = datetime(2026, 1, 6, 13, 0, tzinfo=timezone.utc)
FILINGS = [("0000004242-26-000001", "P"), ("0000004242-26-000002", "S"), ("0000004242-26-000003", "F"),
           ("0000004242-26-000004", "A")]
BATCH = "app.modules.paper_daily_signal_proposal_batch"


def _xml(code: str) -> bytes:
    return f"""<?xml version="1.0"?>
<ownershipDocument>
  <documentType>4</documentType>
  <issuer><issuerCik>0000004242</issuerCik><issuerName>Made Up Corp</issuerName>
    <issuerTradingSymbol>AAPL</issuerTradingSymbol></issuer>
  <nonDerivativeTable><nonDerivativeTransaction>
    <transactionCoding><transactionFormType>4</transactionFormType><transactionCode>{code}</transactionCode>
    </transactionCoding>
    <transactionAmounts><transactionShares><value>500</value></transactionShares>
      <transactionPricePerShare><value>199.5</value></transactionPricePerShare></transactionAmounts>
  </nonDerivativeTransaction></nonDerivativeTable>
</ownershipDocument>""".encode()


SUBMISSIONS = {"cik": "0000004242", "tickers": ["AAPL"], "filings": {"recent": {
    "accessionNumber": [a for a, _ in FILINGS], "form": ["4"] * len(FILINGS),
    "filingDate": ["2026-01-05"] * len(FILINGS), "reportDate": ["2026-01-02"] * len(FILINGS),
    "primaryDocument": ["xslF345X05/form4.xml"] * len(FILINGS), "primaryDocDescription": ["FORM 4"] * len(FILINGS),
    "items": [""] * len(FILINGS)}, "files": []}}


class _Response:
    def __init__(self, body: bytes | None = None, json_data=None) -> None:
        self.content, self._json = body or b"", json_data

    def json(self):
        return self._json

    def raise_for_status(self) -> None:
        if not self.content and self._json is None:
            raise RuntimeError("HTTP 404")


class _Client:
    async def get(self, url: str, headers: dict) -> _Response:
        if url == ingester.SEC_SUBMISSIONS_URL_TEMPLATE.format(cik=CIK):
            return _Response(json_data=SUBMISSIONS)
        for accession, code in FILINGS:
            if url.endswith(f"/{accession.replace('-', '')}/form4.xml"):
                return _Response(_xml(code))
        return _Response()


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(ingester, "SEC_MIN_REQUEST_INTERVAL_SECONDS", 0)


async def _ingest() -> None:
    async with async_session() as db:
        assert await ingester.ingest_form_4_filings(db, CIK, client=_Client(), contact_email="ops@lab.invalid",
                                                    max_filings=10) == len(FILINGS)
        await db.commit()


@pytest.mark.asyncio
async def test_of_four_form_4s_only_the_code_p_purchase_is_a_long_signal() -> None:
    await _ingest()
    signals = await load_batch_signals(timestamp=TS)
    assert [(s["ticker"], s["signal_type"], s["direction"]) for s in signals] == [("AAPL", "form4_purchase", "long")]
    assert FILINGS[0][0] in signals[0]["rationale"] and "500 shares at $199.5" in signals[0]["rationale"]
    async with async_session() as db:
        rows = (await db.execute(text(
            "SELECT i.external_id FROM signal s JOIN ingested_item i ON i.id = s.ingested_item_id"))).scalars().all()
    assert rows == [FILINGS[0][0]]                  # no signal row for the S, F and A filings


async def _batch(prices: dict) -> dict:
    account = {"equity": Decimal("100000"), "positions": {}, "position_values": {}, "prices": prices}
    context = AsyncMock(return_value={"day_start_equity": Decimal("100000"), "orders_today": 0})
    with patch("app.modules.paper_trade_proposer.generate_json", new=AsyncMock(side_effect=RuntimeError("down"))), \
         patch(f"{BATCH}.load_account_state", new=AsyncMock(return_value=account)), \
         patch(f"{BATCH}.load_batch_context", new=context), \
         patch("app.modules.paper_operator_approval_gate.open_decision_job", new=AsyncMock(return_value="job-x")):
        return await run_daily_batch(timestamp=TS)


@pytest.mark.asyncio
async def test_a_purchase_turned_down_for_no_price_is_screened_again_and_proposed_once() -> None:
    await _ingest()
    async with async_session() as db:
        await record_day_start_equity(db=db, equity=Decimal("100000"),
                                      as_of_ts=datetime.combine(TS.date(), time(13, 0), tzinfo=timezone.utc))
    first = await _batch({})                         # the price feed is down: no price to size the order
    assert first["proposals_written"] == 0 and [r["ticker"] for r in first["rejected"]] == ["AAPL"]
    second = await _batch({"AAPL": Decimal("200")})  # the next batch screens it again
    assert [r["ticker"] for r in second["results"]] == ["AAPL"]
    assert second["results"][0]["side"] == "buy"
    third = await _batch({"AAPL": Decimal("200")})   # proposed from before: never a second time
    assert third["proposals_written"] == 0 and third["signals"] == 0
    assert await load_batch_signals(timestamp=TS + timedelta(hours=1)) == []
