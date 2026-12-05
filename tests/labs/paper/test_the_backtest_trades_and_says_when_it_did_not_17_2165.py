"""§17.2165 — the weekly backtest trades the lab's own signals at real prices, day by day, and a run that did not trade
is not judged.

Before: the backtest's model accepted ``item["payload"]["score"] >= 0.5`` but the signals it got carry no payload --
0 trades in every window, total_return 0.0, and the weekly re-evaluation called the strategy LOSING ("would lose
money (0.0000%)") and paused it. Its curve had one point per ~20-day window annualised as daily, did not start at
INITIAL_EQUITY, marked a held name without a proposal at $0, and filled at the window's end at the model's own price.

The production `run_backtest` reads real `ingested_item` rows from the test database; only the daily-bar source is
given (no Alpaca call)."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import async_session

DAYS = [date(2025, 3, 3) + timedelta(days=i) for i in range(14)]
DAYS = [d for d in DAYS if d.weekday() < 5]                                   # 10 trading days
SPY = {d: (Decimal(500 + i), Decimal(501 + i)) for i, d in enumerate(DAYS)}
AAPL = {d: (Decimal(200 + 2 * i), Decimal(201 + 2 * i)) for i, d in enumerate(DAYS)}
START = datetime(2025, 3, 1, tzinfo=timezone.utc)
END = datetime(2025, 3, 16, tzinfo=timezone.utc)


def _bars(table: dict) -> list[dict]:
    return [{"t": f"{d.isoformat()}T05:00:00Z", "o": float(o), "c": float(c)} for d, (o, c) in table.items()]


async def _loader(symbol: str, start: datetime, end: datetime) -> list[dict]:
    return {"SPY": _bars(SPY), "AAPL": _bars(AAPL)}.get(symbol, [])


async def _item(source: str, ticker: str, published: datetime, tx: str = "P") -> None:
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
            "VALUES (:s, :e, :p, CAST(:j AS json))"),
            {"s": source, "e": uuid4().hex, "p": published,
             "j": json.dumps({"ticker": ticker, "transaction_type": tx})})
        await db.commit()


@pytest.mark.asyncio
async def test_a_signal_fills_at_the_next_open_and_the_curve_is_daily_from_initial_equity():
    from app.modules.paper_walk_forward_backtester import (
        FEE_RATE, INITIAL_EQUITY, SLIPPAGE_RATE, _compute_sharpe_ratio, run_backtest)
    published = datetime.combine(DAYS[2], datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=15)
    await _item("congress", "AAPL", published)                                 # traded: Congress scores 0.67
    await _item("news", "MSFT", published)                                    # context: scores 0, never traded
    await _item("congress", "AAPL", datetime.combine(DAYS[-1], datetime.min.time(), tzinfo=timezone.utc)
                + timedelta(hours=20))                                         # no trading day after it: no fill

    out = await run_backtest(START, END, bar_loader=_loader)

    assert out["trade_count"] == 1 and out["bars"] == len(DAYS)
    curve = [Decimal(str(e)) for e in out["equity_curve"]]
    assert len(curve) == len(DAYS) + 1 and curve[0] == INITIAL_EQUITY            # starts at the initial equity
    fill_open = AAPL[DAYS[3]][0]                                               # the open of the day AFTER publication
    qty = (Decimal("100") / fill_open).quantize(Decimal("0.000001"))
    cash = INITIAL_EQUITY - qty * fill_open * (1 + FEE_RATE + SLIPPAGE_RATE)
    assert curve[3] == INITIAL_EQUITY                                          # nothing held before the fill day
    for i, day in enumerate(DAYS[3:], start=4):                                # held: marked at each real close
        assert curve[i] == pytest.approx(cash + qty * AAPL[day][1])
    assert out["total_return"] == pytest.approx(float((curve[-1] - INITIAL_EQUITY) / INITIAL_EQUITY))
    assert out["sharpe_ratio"] == pytest.approx(_compute_sharpe_ratio(curve))   # daily returns, sqrt(252)
    assert out["spy_total_return"] == pytest.approx(float(SPY[DAYS[-1]][1] / SPY[DAYS[0]][1]) - 1 - 0.0002)
    async with async_session() as db:                                         # the backtest writes no audit rows
        assert (await db.execute(text("SELECT COUNT(*) FROM signal"))).scalar_one() == 0


@pytest.mark.asyncio
async def test_a_backtest_that_made_no_trades_has_no_figures():
    from app.modules.paper_walk_forward_backtester import run_backtest
    await _item("news", "AAPL", datetime.combine(DAYS[1], datetime.min.time(), tzinfo=timezone.utc))
    out = await run_backtest(START, END, bar_loader=_loader)
    assert out["trade_count"] == 0 and out["total_return"] is None and out["sharpe_ratio"] is None
    assert out["not_run_reason"] == "the backtest made no trades, so it says nothing about the strategy"


@pytest.mark.asyncio
async def test_no_bars_is_no_figure():
    from app.modules.paper_walk_forward_backtester import run_backtest

    async def _none(symbol, start, end):
        return []
    out = await run_backtest(START, END, bar_loader=_none)
    assert out["bars"] == 0 and out["total_return"] is None
    assert "no price bars" in out["not_run_reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    {"total_return": 0.0, "trade_count": 0, "bars": 250, "equity_curve": [100000.0] * 13},
    {"total_return": 0.0, "trade_count": 0, "bars": 0},
    {"total_return": -0.01},                                                   # cannot show it traded
])
async def test_the_weekly_verdict_on_a_backtest_that_did_not_trade_is_not_losing(result):
    import app.modules.paper_weekly_strategy_re_evaluation as rev
    with patch.object(rev, "run_backtest", new=AsyncMock(return_value=result)):
        verdict = await rev.re_evaluate_strategy()
    assert verdict["cause"] == rev.NO_METRICS and verdict["total_return"] is None
    assert "lose money" not in verdict["reason"]


@pytest.mark.asyncio
async def test_a_backtest_that_traded_is_still_judged():
    import app.modules.paper_weekly_strategy_re_evaluation as rev
    with patch.object(rev, "run_backtest", new=AsyncMock(return_value={"total_return": -0.02, "trade_count": 4,
                                                                         "bars": 250})):
        verdict = await rev.re_evaluate_strategy()
    assert verdict["cause"] == rev.LOSING and verdict["total_return"] == pytest.approx(-0.02)


def test_the_question_on_a_backtest_that_did_not_trade_says_so():
    from app.modules.paper_lab_schedule import _question
    q, options = _question("no_metrics", {"not_run_reason": "the backtest made no trades, so it says nothing "
                                                             "about the strategy"})
    assert "made no trades" in q and "loses money" not in q and options[0] == "Keep paused"
