"""§17.2679 — the daily batch runs on trading days only.

Before: the 13:00 job had no day_of_week, so each Saturday and Sunday wrote a day-start pnl row with Friday's equity
(two 0.0 daily returns a week in the Sharpe ratio) and proposed on a closed market; a US holiday did the same.
Real test database; Alpaca's account and calendar are stood in for with the shapes Alpaca returns."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from sqlalchemy import text

from app.database import async_session
from app.modules import paper_lab_schedule as pls
from app.modules import paper_wire_engine_entry_module as entry


def _alpaca(trading_days: list[str]):
    class _Client:
        async def get_account(self):
            return SimpleNamespace(equity=Decimal("1000"), cash=Decimal("1000"))

        async def get_calendar(self, *, start: date, end: date):
            return [{"date": d, "open": "09:30", "close": "16:00"} for d in trading_days
                    if start.isoformat() <= d <= end.isoformat()]

        async def close(self):
            return None
    return _Client


async def _pnl_rows() -> int:
    async with async_session() as db:
        return (await db.execute(text("SELECT COUNT(*) FROM pnl"))).scalar_one()


@pytest.mark.asyncio
async def test_weekends_and_holidays_record_nothing_and_a_trading_day_runs(monkeypatch):
    batch = AsyncMock(return_value={"signals": 0, "proposals": 0})
    monkeypatch.setattr(pls, "run_daily_batch", batch)
    monkeypatch.setattr(pls, "strategy_pause", AsyncMock(return_value=None))
    monkeypatch.setattr(pls, "AlpacaPaperClient", _alpaca(["2026-11-25", "2026-11-27"]))   # 11-26: Thanksgiving
    runs = {}
    for day in (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 28), date(2026, 11, 29)):
        runs[day] = await pls.run_scheduled_daily_batch(now=datetime(day.year, day.month, day.day, 13,
                                                                     tzinfo=timezone.utc))
    assert "skipped" not in runs[date(2026, 11, 25)]
    assert runs[date(2026, 11, 26)]["skipped"] == "not a trading day (market holiday)"
    assert runs[date(2026, 11, 28)]["skipped"] == runs[date(2026, 11, 29)]["skipped"] == "not a trading day (weekend)"
    assert batch.await_count == 1 and await _pnl_rows() == 1


def test_the_cron_runs_mon_to_fri():
    scheduler = MagicMock()
    with patch.object(entry, "get_scheduler", return_value=scheduler):
        entry.install(FastAPI())
    calls = {c.kwargs.get("id"): c for c in scheduler.add_job.call_args_list}
    assert calls[entry.DAILY_BATCH_JOB_ID].kwargs.get("day_of_week") == "mon-fri"
