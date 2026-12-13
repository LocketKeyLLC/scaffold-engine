"""§17.2711 — a FINRA record's point-in-time stamp is when FINRA published it, never before.

Before: published_ts was the record's own date at midnight UTC -- a daily short-volume row ~22 hours before FINRA
posts the file (the evening of the trade date), a weekly ATS row ~3 weeks before FINRA publishes the week. Real test
database; the daily file is the recorded sample, the ATS rows are in the Query API's shape (made-up figures)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.paper_finra_data_ingestion import FinraRecord, _parse_ats_weekly, ingest_finra_file

SAMPLE = Path(__file__).resolve().parents[2] / "fixtures" / "paper_lab" / "finra_CNMSshvol20261125_sample.txt"
LATER = datetime(2026, 12, 30, tzinfo=timezone.utc)


def test_each_kind_is_stamped_when_finra_published_it():
    daily = FinraRecord("short_interest", date(2026, 11, 25), 1, "AAPL", trade_date="20261125")
    assert daily.available_ts(LATER) == datetime(2026, 11, 25, 23, 0, tzinfo=timezone.utc)   # 18:00 EST
    summer = FinraRecord("short_interest", date(2026, 7, 1), 1, "AAPL")
    assert summer.available_ts(LATER) == datetime(2026, 7, 1, 22, 0, tzinfo=timezone.utc)    # 18:00 EDT
    weekly = _parse_ats_weekly({"weekStartDate": "2026-11-02", "issueSymbolIdentifier": "AAPL",
                                "totalWeeklyShareQuantity": 10, "totalWeeklyTradeCount": 2,
                                "lastUpdateDate": "2026-11-23"}, 1)
    assert weekly.available_ts(LATER).date() == date(2026, 11, 23)                           # not the week's start
    unsaid = _parse_ats_weekly({"weekStartDate": "2026-11-02", "issueSymbolIdentifier": "AAPL"}, 1)
    assert unsaid.available_ts(LATER) == LATER                                                # the fetch time
    assert daily.available_ts(datetime(2026, 11, 25, 20, tzinfo=timezone.utc)) == datetime(
        2026, 11, 25, 20, tzinfo=timezone.utc)                                                # never after the fetch


class _Response:
    text = SAMPLE.read_text()

    def raise_for_status(self) -> None:
        return None


async def _get(url: str) -> _Response:
    return _Response()


@pytest.mark.asyncio
async def test_the_stored_daily_rows_are_stamped_the_evening_of_the_trade_date():
    await ingest_finra_file(source="short_interest", release_date=date(2026, 11, 25), version=1, http_get=_get)
    async with async_session() as db:
        stamps = set((await db.execute(text("SELECT published_ts FROM ingested_item WHERE source = 'finra'")))
                     .scalars().all())
    assert stamps == {datetime(2026, 11, 25, 23, 0, tzinfo=timezone.utc)}
