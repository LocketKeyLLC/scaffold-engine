"""§17.2167 — EDGAR's Archives paths take the CIK without its leading zeros; the submissions API takes it padded.

Live (every Saturday's run since §17.2041): the lab's filer list holds Berkshire's CIK as "0001067983" (right for
``data.sec.gov/submissions/CIK0001067983.json``) and the 13F ingester reused it in the Archives URLs; SEC answers the
padded path with a 301, the lab's httpx client does not follow redirects, and the 13F part failed -- 0 rows ever.
These assert the URLs as literals (the module's own builders were what the old tests compared against), with a fake
SEC that answers a padded Archives path the way SEC does."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.database import async_session
from app.modules import paper_13f_holdings_ingestion as mod
from app.modules.paper_lab_schedule import THIRTEEN_F_FILERS
from tests.labs.paper.test_paper_13f_holdings_ingestion import TABLE_XML, FakeResponse, _index

ACCESSION = "0000950123-24-002518"
SUBMISSIONS = "https://data.sec.gov/submissions/CIK0001067983.json"
INDEX = "https://www.sec.gov/Archives/edgar/data/1067983/000095012324002518/index.json"
TABLE = "https://www.sec.gov/Archives/edgar/data/1067983/000095012324002518/60471.xml"


class _Sec:
    """Answers the three real URLs; any other Archives path (a padded CIK) gets SEC's 301."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.routes = {
            SUBMISSIONS: FakeResponse(json_data={"filings": {"recent": [
                {"form": "13F-HR", "accessionNumber": ACCESSION, "filingDate": "2024-02-14",
                 "primaryDocument": "xslForm13F_X02/primary_doc.xml"}], "files": []}}),
            INDEX: FakeResponse(json_data=_index("primary_doc.xml", "60471.xml")),
            TABLE: FakeResponse(content=TABLE_XML),
        }

    async def get(self, url: str, *, headers=None, params=None):
        self.calls.append(url)
        return self.routes.get(url) or FakeResponse(status_code=301)


def test_the_urls_spell_the_cik_as_each_sec_endpoint_does():
    assert mod._build_index_url("0001067983", ACCESSION) == INDEX
    assert mod._build_archive_url("0001067983", ACCESSION, "60471.xml") == TABLE
    assert mod._build_archive_url("1067983", ACCESSION, "60471.xml") == TABLE


@pytest.mark.asyncio
@pytest.mark.parametrize("cik", [THIRTEEN_F_FILERS["Berkshire Hathaway"], "1067983"])
async def test_the_weekly_filer_is_ingested(monkeypatch, cik):
    monkeypatch.setattr(mod, "RATE_LIMIT_SECONDS", 0.0)
    sec = _Sec()

    async def _email(db, names):
        return {"SEC_CONTACT_EMAIL": "research@scaffold.invalid"}

    async with async_session() as db:
        with patch("app.modules.paper_13f_holdings_ingestion.values_for", _email):
            written = await mod.ingest_13f_holdings(cik, db=db, client=sec)
    assert written == 1
    assert sec.calls == [SUBMISSIONS, INDEX, TABLE]
