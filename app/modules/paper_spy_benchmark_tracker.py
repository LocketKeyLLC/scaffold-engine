# app/modules/paper_spy_benchmark_tracker.py
"""SPY benchmark tracker for the paper trading audit trail.

Fetches SPY historical bars via the Alpaca paper client's market-data
endpoint, computes buy-and-hold return after costs, max drawdown, Sharpe
ratio, and turnover, and returns benchmark metrics for comparison against
paper strategy PnL.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.modules.paper_alpaca_paper_client import AlpacaPaperClient
from app.modules.paper_metrics_computation_module import annualized_sharpe
from app.modules.paper_run_evidence import why_not_run

logger = logging.getLogger("scaffold")

SPY_PRICE_URL = "https://data.alpaca.markets/v2/stocks/bars"
SPY_SECRET_NAME = "SPY_PRICE_API_KEY"  # noqa: S105 — the NAME of a secret, not its value
TRADING_DAYS_PER_YEAR = 252
RISK_FREE_RATE = 0.0
COST_PER_TRADE = 0.0001  # 1 bp per trade, applied to buy and sell


async def _fetch_spy_prices(
    start_date: datetime,
    end_date: datetime,
    *,
    db: Optional[Any] = None,
) -> list[dict[str, Any]]:
    """Fetch SPY daily bars from the Alpaca paper client.

    Returns a list of dicts with keys 'timestamp' (datetime) and 'close'
    (float), sorted ascending by timestamp.
    """
    client = AlpacaPaperClient()
    try:
        bars = await client.get_bars(
            "SPY",
            timeframe="1Day",
            start=start_date,
            end=end_date,
        )
    finally:
        await client.close()

    prices: list[dict[str, Any]] = []
    for bar in bars:
        ts = datetime.fromisoformat(bar["t"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        prices.append(
            {
                "timestamp": ts,
                "close": float(bar["c"]),
            }
        )

    prices.sort(key=lambda p: p["timestamp"])
    return prices


def _buy_and_hold_return(prices: list[dict[str, Any]]) -> float:
    """Compute buy-and-hold return after costs.

    Cost is applied as a round-trip cost on the initial buy and final sell.
    """
    if not prices:
        return 0.0
    first_close = float(prices[0]["close"])
    last_close = float(prices[-1]["close"])
    if first_close <= 0:
        raise ValueError("SPY price must be positive")
    gross_return = (last_close / first_close) - 1.0
    net_return = gross_return - (2 * COST_PER_TRADE)
    return net_return


def _max_drawdown(prices: list[dict[str, Any]]) -> float:
    """Compute maximum drawdown as a negative fraction (e.g., -0.15 = 15% drawdown)."""
    if not prices:
        return 0.0
    peak = float(prices[0]["close"])
    max_dd = 0.0
    for p in prices:
        close = float(p["close"])
        if close > peak:
            peak = close
        dd = (close - peak) / peak if peak > 0 else 0.0
        if dd < max_dd:
            max_dd = dd
    return max_dd


def _sharpe_ratio(prices: list[dict[str, Any]]) -> Optional[float]:
    """Annualized Sharpe ratio of SPY's daily returns (§17.2687: the lab's one estimator, sample SD; None when
    undefined)."""
    daily_returns: list[float] = []
    for i in range(1, len(prices)):
        prev = float(prices[i - 1]["close"])
        curr = float(prices[i]["close"])
        if prev <= 0:
            continue
        daily_returns.append((curr / prev) - 1.0)
    return annualized_sharpe(daily_returns, TRADING_DAYS_PER_YEAR)


def _turnover(prices: list[dict[str, Any]]) -> float:
    """Compute turnover. Buy-and-hold has zero turnover."""
    return 0.0


async def get_spy_series(
    start_date: datetime,
    end_date: datetime,
    *,
    db: Optional[Any] = None,
) -> list[tuple[datetime, float]]:
    """§17.2688 — SPY's daily closes as ``(timestamp, close)``, oldest first: the series the dashboard draws beside
    the account (it was handed `get_spy_benchmark`'s summary dict, coerced it to [] and drew nothing)."""
    return [(p["timestamp"], float(p["close"])) for p in await _fetch_spy_prices(start_date, end_date, db=db)]


async def get_spy_benchmark(
    start_date: datetime,
    end_date: datetime,
    *,
    db: Optional[Any] = None,
) -> dict[str, Any]:
    """Return SPY benchmark metrics for the given date range.

    Returns a dict with keys:
        start_date, end_date, buy_and_hold_return, max_drawdown,
        sharpe_ratio, turnover, num_prices

    §17.2169 -- an empty bar list is no benchmark: the figures are None and
    ``no_data`` says why (it read as a 0.0 return, a flat SPY).
    """
    prices = await _fetch_spy_prices(start_date, end_date, db=db)
    missing = why_not_run(bars=len(prices))
    if missing is not None:
        return {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "buy_and_hold_return": None,
            "max_drawdown": None,
            "sharpe_ratio": None,
            "turnover": None,
            "num_prices": 0,
            "no_data": f"SPY: {missing}",
        }

    return {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "buy_and_hold_return": _buy_and_hold_return(prices),
        "max_drawdown": _max_drawdown(prices),
        "sharpe_ratio": _sharpe_ratio(prices),
        "turnover": _turnover(prices),
        "num_prices": len(prices),
    }
