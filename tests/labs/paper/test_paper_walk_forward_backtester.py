# tests/test_paper_walk_forward_backtester.py
"""Tests for the walk-forward backtester."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.database import async_session
from app.modules.paper_audit_trail_writer import write_signal
from app.modules.paper_walk_forward_backtester import (
    FEE_RATE,
    INITIAL_EQUITY,
    MAX_PROPOSALS_PER_BATCH,
    SLIPPAGE_RATE,
    TEST_WINDOW_DAYS,
    TRAIN_WINDOW_DAYS,
    _compute_benchmark_curve,
    _compute_max_drawdown,
    _compute_sharpe_ratio,
    _compute_total_return,
    _compute_turnover,
    _default_model_trainer,
    _filter_by_publication_time,
    _mark_to_market,
    run_backtest,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _clean_tables():
    """Truncate all audit trail tables before each test."""
    async with async_session() as db:
        for table in (
            "pnl",
            "fill",
            "broker_order_id",
            "approval",
            "risk_check",
            "proposal",
            "signal",
            "ingested_item",
        ):
            await db.execute(text(f"TRUNCATE {table} CASCADE"))
        await db.commit()
    yield


class FakeAlpacaClient:
    """Fake Alpaca client for tests that need one."""

    def __init__(self):
        self.orders: list = []
        self.positions: dict = {}
        self.submitted: list = []

    async def get_account(self):
        return None

    async def get_clock(self):
        return None

    async def submit_order(self, *, symbol, qty, side, order_type, **kwargs):
        self.submitted.append(
            {
                "symbol": symbol,
                "qty": qty,
                "side": side,
                "order_type": order_type,
                **kwargs,
            }
        )
        return {"id": uuid4().hex, "symbol": symbol}

    async def get_bars(self, symbol, *, timeframe="1Day", start=None, end=None, limit=None):
        return []

    async def list_positions(self):
        return []

    async def close(self):
        pass


def _spy_metrics() -> dict:
    """Return a valid get_spy_benchmark result dict."""
    return {
        "start_date": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "end_date": datetime(2026, 3, 1, tzinfo=timezone.utc),
        "buy_and_hold_return": 0.05,
        "max_drawdown": -0.03,
        "sharpe_ratio": 0.8,
        "turnover": 0.0,
        "num_prices": 60,
    }


async def _insert_ingested_item(
    db,
    *,
    source: str = "sec_edgar",
    published_ts: datetime | None = None,
    payload: dict | None = None,
) -> int:
    """Insert an ingested_item row and return its id."""
    if published_ts is None:
        published_ts = datetime(2026, 1, 15, tzinfo=timezone.utc)
    if payload is None:
        payload = {
            "ticker": "AAPL",
            "score": 0.7,
            "publication_time": published_ts.isoformat(),
        }
    result = await db.execute(
        text(
            """
            INSERT INTO ingested_item (source, external_id, published_ts, payload)
            VALUES (:source, :external_id, :published_ts, CAST(:payload AS json))
            RETURNING id
            """
        ),
        {
            "source": source,
            "external_id": uuid4().hex,
            "published_ts": published_ts,
            "payload": json.dumps(payload),
        },
    )
    await db.commit()
    return result.scalar_one()


async def _insert_signal(
    db,
    *,
    ingested_item_id: int,
    ticker: str = "AAPL",
    signal_type: str = "form4_purchase",
    direction: str = "long",
) -> int:
    """Insert a signal row via write_signal and return its id."""
    return await write_signal(
        ingested_item_id=ingested_item_id,
        ticker=ticker,
        signal_type=signal_type,
        direction=direction,
        rationale="test signal",
    )


def _proposal(
    ticker: str = "AAPL",
    side: str = "buy",
    quantity: str = "10",
    limit_price: str = "150.0",
) -> dict:
    """Build a proposal dict with the keys the backtester reads."""
    return {
        "ticker": ticker,
        "side": side,
        "quantity": Decimal(quantity),
        "limit_price": Decimal(limit_price),
    }


# --- _mark_to_market ---


def test_mark_to_market_returns_cash_when_no_holdings():
    result = _mark_to_market({}, {}, Decimal("1000"))
    assert result == Decimal("1000")


def test_mark_to_market_uses_prices():
    holdings = {"AAPL": Decimal("10")}
    prices = {"AAPL": Decimal("150")}
    result = _mark_to_market(holdings, prices, Decimal("1000"))
    assert result == Decimal("2500")


def test_mark_to_market_ignores_missing_price():
    holdings = {"AAPL": Decimal("10")}
    result = _mark_to_market(holdings, {}, Decimal("1000"))
    assert result == Decimal("1000")


def test_mark_to_market():
    holdings = {"AAPL": Decimal("10"), "MSFT": Decimal("5")}
    prices = {"AAPL": Decimal("100"), "MSFT": Decimal("200")}
    cash = Decimal("1000")
    assert _mark_to_market(holdings, prices, cash) == Decimal("3000")

    holdings = {"AAPL": Decimal("10"), "TSLA": Decimal("1")}
    prices = {"AAPL": Decimal("100")}
    assert _mark_to_market(holdings, prices, Decimal("0")) == Decimal("1000")


# --- _compute_turnover ---


def test_compute_turnover():
    assert _compute_turnover([Decimal("100"), Decimal("-50")], Decimal("1000")) == pytest.approx(0.15)
    assert _compute_turnover([], Decimal("1000")) == 0.0
    assert _compute_turnover([Decimal("100")], Decimal("0")) == 0.0
    assert _compute_turnover([Decimal("100")], Decimal("-5")) == 0.0


def test_compute_turnover_zero_equity():
    result = _compute_turnover([Decimal("100")], Decimal("0"))
    assert result == 0.0


# --- _compute_max_drawdown ---


def test_compute_max_drawdown():
    assert _compute_max_drawdown([]) == 0.0
    assert _compute_max_drawdown([Decimal("100"), Decimal("110"), Decimal("99")]) == pytest.approx(-0.1)
    assert _compute_max_drawdown([Decimal("100"), Decimal("90"), Decimal("95")]) == pytest.approx(-0.1)
    assert _compute_max_drawdown([Decimal("100"), Decimal("110")]) == 0.0


def test_compute_max_drawdown_no_drawdown():
    curve = [Decimal("100"), Decimal("110"), Decimal("120")]
    result = _compute_max_drawdown(curve)
    assert result == 0.0


def test_compute_max_drawdown_empty():
    result = _compute_max_drawdown([])
    assert result == 0.0


# --- _compute_sharpe_ratio ---


def test_compute_sharpe_ratio():
    assert _compute_sharpe_ratio([]) is None          # §17.2687 -- undefined, never a measured 0
    assert _compute_sharpe_ratio([Decimal("100")]) is None
    assert _compute_sharpe_ratio([Decimal("100"), Decimal("100")]) is None
    curve = [Decimal("100"), Decimal("110"), Decimal("105")]
    assert _compute_sharpe_ratio(curve) > 0


def test_compute_sharpe_ratio_constant():
    curve = [Decimal("100"), Decimal("100"), Decimal("100")]
    result = _compute_sharpe_ratio(curve)
    assert result is None


def test_compute_sharpe_ratio_single_point():
    result = _compute_sharpe_ratio([Decimal("100")])
    assert result is None


def test_compute_sharpe_ratio_empty():
    result = _compute_sharpe_ratio([])
    assert result is None


# --- _compute_total_return ---


def test_compute_total_return():
    assert _compute_total_return([Decimal("100"), Decimal("110")]) == pytest.approx(0.1)
    assert _compute_total_return([]) == 0.0
    assert _compute_total_return([Decimal("0"), Decimal("10")]) == 0.0


def test_compute_total_return_zero_start():
    result = _compute_total_return([Decimal("0"), Decimal("10")])
    assert result == 0.0


def test_compute_total_return_empty():
    result = _compute_total_return([])
    assert result == 0.0


# --- _default_model_trainer ---


def test_default_model_trainer():
    trainer = _default_model_trainer([])
    assert trainer({"payload": {"score": 0.9}}) is True
    assert trainer({"payload": {"score": 0.4}}) is False
    assert trainer({"payload": {}}) is False
    assert trainer({}) is False
    assert trainer({"payload": {"score": "not-a-number"}}) is False
    mock_item = MagicMock()
    mock_item.get.return_value = {"score": 0.9}
    assert trainer(mock_item) is True


# --- _filter_by_publication_time ---


def test_filter_by_publication_time():
    as_of = datetime(2026, 1, 10, tzinfo=timezone.utc)
    items = [
        {"publication_time": datetime(2026, 1, 5, tzinfo=timezone.utc), "id": 1},
        {"publication_time": datetime(2026, 1, 15, tzinfo=timezone.utc), "id": 2},
        {"publication_time": "2026-01-08T00:00:00Z", "id": 3},
        {"id": 4},
        {"publication_time": "not-a-date", "id": 5},
    ]
    result = _filter_by_publication_time(items, as_of)
    assert [i["id"] for i in result] == [1, 3]


# --- _compute_benchmark_curve ---


def test_compute_benchmark_curve():
    """§17.2165 — SPY's growth of 1.0 from its real closes (it was a straight line between the two ends)."""
    curve = _compute_benchmark_curve([Decimal("100"), Decimal("90"), Decimal("110")])
    assert curve == [Decimal("1"), Decimal("0.9"), Decimal("1.1")]   # §17.2687 -- one point per day, no duplicate


def test_compute_benchmark_curve_empty_dates():
    assert _compute_benchmark_curve([]) == []


# --- run_backtest ---

DAY0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


def _loader(tables: dict[str, list[tuple[float, float]]]):
    """A daily-bar source: ``{symbol: [(open, close), ...]}`` on consecutive weekdays from DAY0."""
    days = [DAY0 + timedelta(days=i) for i in range(30) if (DAY0 + timedelta(days=i)).weekday() < 5]

    async def _load(symbol, start, end):
        rows = tables.get(symbol, [])
        return [{"t": days[i].strftime("%Y-%m-%dT05:00:00Z"), "o": o, "c": c} for i, (o, c) in enumerate(rows)]
    return _load, days


@pytest.mark.asyncio
async def test_invalid_date_range_raises():
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2023, 12, 31, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="end_date must be after start_date"):
        await run_backtest(start, end)


@pytest.mark.asyncio
async def test_invalid_date_range_raises_async():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = start
    async with async_session() as db:
        with pytest.raises(ValueError, match="end_date must be after start_date"):
            await run_backtest(start, end, db=db)


@pytest.mark.asyncio
async def test_run_backtest_empty_data_is_not_judged():
    load, _ = _loader({"SPY": [(500, 501), (501, 502), (502, 503)]})
    async with async_session() as db:
        result = await run_backtest(DAY0 - timedelta(days=1), DAY0 + timedelta(days=5), db=db, bar_loader=load)
    assert result["trade_count"] == 0 and result["bars"] == 3
    assert result["total_return"] is None and result["not_run_reason"]
    assert result["equity_curve"] == [float(INITIAL_EQUITY)] * 4


@pytest.mark.asyncio
async def test_run_backtest_respects_max_proposals_per_batch():
    """Five tradable signals the same day: the lab's batch cap (3) fills three at the next open."""
    tickers = ["AAPL", "MSFT", "NVDA", "JPM", "KO"]
    load, days = _loader({t: [(100, 101)] * 4 for t in ["SPY", *tickers]})
    async with async_session() as db:
        for t in tickers:
            await _insert_ingested_item(db, source="sec_edgar", published_ts=days[0] + timedelta(hours=22),
                                        payload={"form": "4", "ticker": t, "transaction": {"is_purchase": True, "transaction_code": "P"}})
        result = await run_backtest(DAY0 - timedelta(days=1), DAY0 + timedelta(days=6), db=db, bar_loader=load)
    assert result["trade_count"] == MAX_PROPOSALS_PER_BATCH


@pytest.mark.asyncio
async def test_run_backtest_charges_fee_and_slippage_and_sells_on_flat():
    load, days = _loader({"SPY": [(100, 100)] * 5, "AAPL": [(100, 100), (100, 100), (110, 110), (120, 120),
                                                            (120, 120)]})
    async with async_session() as db:
        await _insert_ingested_item(db, source="congress", published_ts=days[0] + timedelta(hours=20),
                                    payload={"ticker": "AAPL", "transaction_type": "P"})
        await _insert_ingested_item(db, source="congress", published_ts=days[2] + timedelta(hours=20),
                                    payload={"ticker": "AAPL", "transaction_type": "S"})
        result = await run_backtest(DAY0 - timedelta(days=1), DAY0 + timedelta(days=6), db=db, bar_loader=load)
    assert result["trade_count"] == 2
    qty = Decimal("1.000000")                                         # $100 at the day-1 open of $100
    expected = INITIAL_EQUITY - qty * 100 * (1 + FEE_RATE + SLIPPAGE_RATE) + qty * 120 * (1 - FEE_RATE - SLIPPAGE_RATE)
    assert Decimal(str(result["equity_curve"][-1])) == pytest.approx(expected)



def test_the_strategy_spy_and_account_sharpe_use_one_estimator():
    """§17.2687 -- the same daily series gives the same Sharpe in the backtest, the SPY benchmark and the account's
    own calculator (SPY divided by n, the others by n-1: biased toward SPY on a short window)."""
    from app.modules.paper_performance_metrics_calculator import sharpe_ratio
    from app.modules.paper_spy_benchmark_tracker import _sharpe_ratio
    closes = [Decimal("100"), Decimal("101"), Decimal("99.5"), Decimal("102"), Decimal("101.2")]
    strategy = _compute_sharpe_ratio(closes)
    spy = _sharpe_ratio([{"close": float(c)} for c in closes])
    account = sharpe_ratio([(b - a) / a for a, b in zip(closes, closes[1:], strict=False)])[0]
    assert strategy == pytest.approx(spy) and strategy == pytest.approx(float(account))
