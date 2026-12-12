# app/modules/paper_walk_forward_backtester.py
"""Walk-forward backtester for the paper trading engine.

Replays the lab's own signals day by day over a date range, trades them the way the lab would, and computes
performance metrics including a SPY benchmark comparison.

§17.2165 -- what it did before, and why every figure it produced was wrong:

- the "model" accepted an item whose ``payload["score"] >= 0.5``, but the signals it was handed carry no payload,
  so it accepted nothing: 0 trades in every window, total_return 0.0, and the weekly re-evaluation called the
  strategy LOSING ("would lose money (0.0000%)") and paused it on a backtest that never traded;
- its equity curve had one point per ~20-day window, annualised as if daily (Sharpe ~4.5x high), and did not
  start at INITIAL_EQUITY (the first window's return was lost);
- a position held without a proposal that window was marked at $0;
- signals were taken as of the window's END and filled at the model's own limit price (look-ahead, made-up fills).

Now:

- the rule scores the signal itself (`signal_score`: its source's weight; the context sources -- FINRA, news,
  Reddit -- score 0) and takes a signal scoring at least ACCEPT_SCORE. The rule has no fitted parameters, so every
  day of the range is out of sample; TRAIN/TEST_WINDOW_DAYS stay as the lab's walk-forward settings for importers;
- a signal published on day D fills at the OPEN of the first trading day after D (never on information from the
  future), at about FALLBACK_NOTIONAL per buy (the operator's "about $100"), a flat signal selling what is held;
  fee and slippage are charged on every fill; every order passes the lab's own risk screen (`screen_proposals`);
- the equity curve starts at INITIAL_EQUITY and has one point per trading day, marked at that day's real CLOSE
  (a held name without a bar that day keeps its last close), so the Sharpe ratio is annualised over real days;
- daily bars come from the lab's Alpaca market-data client (SPY's bars are the trading calendar and the benchmark);
- `why_not_run` is asked before any figure: no bars, or no trades, and the metrics are None with
  ``not_run_reason`` -- a run that did not trade is not judged.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Optional

from app.modules.paper_alpaca_paper_client import AlpacaPaperClient
from app.modules.paper_risk_control_module import screen_proposals
from app.modules.paper_run_evidence import why_not_run
from app.modules.paper_signal_generator import ACCEPT_SCORE, TRADABLE_ITEM_SOURCES, generate_signals, signal_score
from app.modules.paper_spy_benchmark_tracker import (
    _buy_and_hold_return,
    _max_drawdown,
    _sharpe_ratio,
)
from app.modules.paper_trade_proposer import (
    FALLBACK_NOTIONAL,
    MAX_PROPOSALS_PER_BATCH,
)

logger = logging.getLogger("scaffold")

# Walk-forward configuration
TRAIN_WINDOW_DAYS = 60
TEST_WINDOW_DAYS = 20

# Fee and slippage (as fractions of notional)
FEE_RATE = Decimal("0.0001")
SLIPPAGE_RATE = Decimal("0.0002")

# Starting equity for the backtest
INITIAL_EQUITY = Decimal("100000.0")

TRADING_DAYS_PER_YEAR = 252
BENCHMARK_SYMBOL = "SPY"
#: Alpaca's SIP feed refuses the most recent 15 minutes on a free plan: bars are read up to a little before now
RECENT_DATA_GUARD = timedelta(minutes=16)

#: ``(symbol, start, end) -> [{"t", "o", "c", ...}]`` -- the daily-bar source (Alpaca's, unless a caller gives one)
BarLoader = Callable[[str, datetime, datetime], Awaitable[list[dict[str, Any]]]]


def _default_model_trainer(_train_items: list[dict[str, Any]]) -> Callable[[dict[str, Any]], bool]:
    """The backtest's rule: accept a signal whose `signal_score` is at least ACCEPT_SCORE.

    A legacy item that carries ``payload["score"]`` is read by that score. The rule has no fitted parameters, so
    ``_train_items`` does not change it.
    """
    def _apply(item: dict[str, Any]) -> bool:
        payload = item.get("payload")
        if isinstance(payload, dict) and payload.get("score") is not None:
            try:
                return float(payload["score"]) >= ACCEPT_SCORE
            except (TypeError, ValueError):
                return False
        return signal_score(item) >= ACCEPT_SCORE

    return _apply


def _filter_by_publication_time(
    items: list[dict[str, Any]],
    as_of_date: datetime,
) -> list[dict[str, Any]]:
    """Filter items strictly on publication_time <= as_of_date.

    Items missing publication_time are skipped.
    """
    filtered: list[dict[str, Any]] = []
    for item in items:
        pub_time = item.get("publication_time")
        if pub_time is None:
            continue
        try:
            if isinstance(pub_time, str):
                pub_time = datetime.fromisoformat(pub_time.replace("Z", "+00:00"))
            if pub_time.tzinfo is None:
                pub_time = pub_time.replace(tzinfo=timezone.utc)
            if pub_time <= as_of_date:
                filtered.append(item)
        except (TypeError, ValueError, AttributeError):
            continue
    return filtered


def _mark_to_market(
    holdings: dict[str, Decimal],
    prices: dict[str, Decimal],
    cash: Decimal,
) -> Decimal:
    """Compute equity by marking holdings to market using last available price."""
    equity = cash
    for symbol, quantity in holdings.items():
        price = prices.get(symbol)
        if price is not None:
            equity += quantity * price
    return equity


def _compute_turnover(
    trade_notionals: list[Decimal],
    average_equity: Decimal,
) -> float:
    """Compute turnover as sum(abs(trade_notional)) / average_equity."""
    if average_equity <= 0:
        return 0.0
    total_notional = sum(abs(n) for n in trade_notionals)
    return float(total_notional / average_equity)


def _compute_total_return(equity_curve: list[Decimal]) -> float:
    """Compute total return from the equity curve."""
    if not equity_curve or equity_curve[0] == 0:
        return 0.0
    return float((equity_curve[-1] - equity_curve[0]) / equity_curve[0])


def _compute_max_drawdown(equity_curve: list[Decimal]) -> float:
    """Compute maximum drawdown as a negative fraction."""
    if not equity_curve:
        return 0.0
    peak = equity_curve[0]
    max_dd = Decimal("0.0")
    for equity in equity_curve:
        if equity > peak:
            peak = equity
        if peak > 0:
            dd = (equity - peak) / peak
            if dd < max_dd:
                max_dd = dd
    return float(max_dd)


def _compute_sharpe_ratio(equity_curve: list[Decimal], periods_per_year: float = TRADING_DAYS_PER_YEAR) -> float:
    """Annualised Sharpe ratio of the curve's period returns. ``periods_per_year``: how many of the curve's periods
    make a year (252 for a daily curve -- §17.2165: a curve of ~20-day windows was annualised as if daily)."""
    if len(equity_curve) < 2:
        return 0.0
    returns: list[float] = []
    for i in range(1, len(equity_curve)):
        if equity_curve[i - 1] == 0:
            continue
        returns.append(float((equity_curve[i] - equity_curve[i - 1]) / equity_curve[i - 1]))
    if not returns:
        return 0.0
    mean_return = sum(returns) / len(returns)
    if len(returns) < 2:
        return 0.0
    variance = sum((r - mean_return) ** 2 for r in returns) / (len(returns) - 1)
    std_dev = variance ** 0.5
    if std_dev == 0:
        return 0.0
    return (mean_return / std_dev) * (periods_per_year ** 0.5)


def _compute_benchmark_curve(spy_closes: list[Decimal]) -> list[Decimal]:
    """SPY's growth of 1.0 over the backtest's days, from its real closes (it was a straight line between the
    period's two ends)."""
    if not spy_closes or spy_closes[0] <= 0:
        return []
    first = spy_closes[0]
    return [Decimal("1.0")] + [close / first for close in spy_closes]


def _bar_day(bar: dict[str, Any]) -> date:
    raw = str(bar["t"])
    ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return ts.date()


async def _alpaca_bars(symbol: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    client = AlpacaPaperClient()
    try:
        return await client.get_bars(symbol, timeframe="1Day", start=start, end=end)
    finally:
        await client.close()


def _daily(bars: list[dict[str, Any]]) -> dict[date, tuple[Decimal, Decimal]]:
    """``{day: (open, close)}`` from Alpaca daily bars; a bar without a positive open and close is skipped."""
    out: dict[date, tuple[Decimal, Decimal]] = {}
    for bar in bars:
        try:
            o, c = Decimal(str(bar["o"])), Decimal(str(bar["c"]))
            day = _bar_day(bar)
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
        if o > 0 and c > 0:
            out[day] = (o, c)
    return out


def _published_day(signal: dict[str, Any]) -> Optional[date]:
    value = signal.get("published_at") or signal.get("published_ts")
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).date()
    return None


def _not_run(reason: str, *, bars: int, trade_count: int, equity_curve: list[Decimal],
             spy_closes: list[Decimal]) -> dict[str, Any]:
    logger.info('event="paper_backtest_not_judged" reason="%s"', reason)
    return {
        "total_return": None,
        "max_drawdown": None,
        "sharpe_ratio": None,
        "turnover": None,
        "spy_total_return": None,
        "spy_max_drawdown": None,
        "spy_sharpe_ratio": None,
        "spy_turnover": None,
        "trade_count": trade_count,
        "bars": bars,
        "not_run_reason": reason,
        "equity_curve": [float(e) for e in equity_curve],
        "benchmark_curve": [float(b) for b in _compute_benchmark_curve(spy_closes)],
    }


async def run_backtest(
    start_date: datetime,
    end_date: datetime,
    *,
    db: Optional[Any] = None,
    bar_loader: Optional[BarLoader] = None,
) -> dict[str, Any]:
    """Run a backtest of the lab's rule over the given date range (see the module docstring).

    Returns a dict with performance metrics for the strategy and the SPY benchmark, ``trade_count`` and ``bars``
    (trading days), and ``not_run_reason`` (metrics None) when the run cannot be judged.
    """
    if start_date.tzinfo is None:
        start_date = start_date.replace(tzinfo=timezone.utc)
    if end_date.tzinfo is None:
        end_date = end_date.replace(tzinfo=timezone.utc)
    if end_date <= start_date:
        raise ValueError("end_date must be after start_date")

    load = bar_loader or _alpaca_bars
    bars_end = min(end_date, datetime.now(timezone.utc) - RECENT_DATA_GUARD)

    spy = _daily(await load(BENCHMARK_SYMBOL, start_date, bars_end))
    calendar = sorted(spy)
    spy_closes = [spy[d][1] for d in calendar]
    missing = why_not_run(bars=len(calendar))
    if missing is not None:
        return _not_run(missing, bars=0, trade_count=0, equity_curve=[INITIAL_EQUITY], spy_closes=[])

    # The lab's signals published in the range -- read, never written (the backtest leaves the audit trail alone)
    # §17.2706 -- tradable sources only: a 2-year window held ~6M FINRA context rows the model would drop
    signals = await generate_signals(end_date, db=db, since=start_date, persist=False,
                                     sources=TRADABLE_ITEM_SOURCES)
    model = _default_model_trainer([])
    due: dict[date, list[dict[str, Any]]] = {}
    for signal in signals:
        if not model(signal):
            continue
        published = _published_day(signal)
        if published is None:
            continue
        # fills at the open of the first trading day AFTER the day it was published
        fill_day = next((d for d in calendar if d > published), None)
        if fill_day is not None:
            due.setdefault(fill_day, []).append(signal)

    tickers = sorted({str(s.get("ticker") or "").upper() for day in due.values() for s in day} - {""})
    prices: dict[str, dict[date, tuple[Decimal, Decimal]]] = {BENCHMARK_SYMBOL: spy}
    for ticker in tickers:
        if ticker not in prices:
            prices[ticker] = _daily(await load(ticker, start_date, bars_end))

    cash = INITIAL_EQUITY
    holdings: dict[str, Decimal] = {}
    last_close: dict[str, Decimal] = {}
    equity_curve: list[Decimal] = [INITIAL_EQUITY]
    trade_notionals: list[Decimal] = []
    trade_count = 0

    for day in calendar:
        prev_equity = equity_curve[-1]
        opens = {t: bars[day][0] for t, bars in prices.items() if day in bars}
        proposals: list[dict[str, Any]] = []
        seen: set[str] = set()
        for signal in due.get(day, []):
            ticker = str(signal.get("ticker") or "").upper()
            if ticker in seen or ticker not in opens:
                continue
            seen.add(ticker)
            if signal.get("direction") == "flat":
                if holdings.get(ticker, Decimal("0")) <= 0:
                    continue
                proposals.append({"ticker": ticker, "side": "sell", "quantity": holdings[ticker],
                                  "order_type": "market"})
            else:
                proposals.append({"ticker": ticker, "side": "buy", "order_type": "market",
                                  "quantity": (FALLBACK_NOTIONAL / opens[ticker]).quantize(Decimal("0.000001"))})
        screened = screen_proposals(
            proposals, equity=prev_equity, day_start_equity=prev_equity, orders_today=0,
            positions=holdings, position_values={t: q * last_close.get(t, opens.get(t, Decimal("0")))
                                                 for t, q in holdings.items()},
            max_per_batch=MAX_PROPOSALS_PER_BATCH, prices=opens)
        for item in screened:
            if not item.decision.allowed:
                continue
            ticker, side = item.proposal["ticker"], item.proposal["side"]
            quantity = Decimal(str(item.proposal["quantity"]))
            notional = quantity * opens[ticker]
            costs = notional * (FEE_RATE + SLIPPAGE_RATE)
            if side == "buy":
                if notional + costs > cash:
                    continue
                cash -= notional + costs
                holdings[ticker] = holdings.get(ticker, Decimal("0")) + quantity
            else:
                cash += notional - costs
                holdings[ticker] -= quantity
                if holdings[ticker] <= 0:
                    del holdings[ticker]
            trade_notionals.append(notional)
            trade_count += 1
        for ticker, bars in prices.items():
            if day in bars:
                last_close[ticker] = bars[day][1]
        equity_curve.append(_mark_to_market(holdings, last_close, cash))

    missing = why_not_run(trade_count=trade_count, bars=len(calendar))
    if missing is not None:
        return _not_run(missing, bars=len(calendar), trade_count=trade_count, equity_curve=equity_curve,
                        spy_closes=spy_closes)

    average_equity = sum(equity_curve) / len(equity_curve)
    spy_prices = [{"close": float(c)} for c in spy_closes]
    return {
        "total_return": _compute_total_return(equity_curve),
        "max_drawdown": _compute_max_drawdown(equity_curve),
        "sharpe_ratio": _compute_sharpe_ratio(equity_curve),
        "turnover": _compute_turnover(trade_notionals, average_equity),
        "spy_total_return": _buy_and_hold_return(spy_prices),
        "spy_max_drawdown": _max_drawdown(spy_prices),
        "spy_sharpe_ratio": _sharpe_ratio(spy_prices),
        "spy_turnover": 0.0,
        "trade_count": trade_count,
        "bars": len(calendar),
        "equity_curve": [float(e) for e in equity_curve],
        "benchmark_curve": [float(b) for b in _compute_benchmark_curve(spy_closes)],
    }


__all__ = [
    "ACCEPT_SCORE",
    "MAX_PROPOSALS_PER_BATCH",
    "FEE_RATE",
    "SLIPPAGE_RATE",
    "INITIAL_EQUITY",
    "TRAIN_WINDOW_DAYS",
    "TEST_WINDOW_DAYS",
    "run_backtest",
    "signal_score",
    "_default_model_trainer",
    "_filter_by_publication_time",
    "_mark_to_market",
    "_compute_turnover",
    "_compute_total_return",
    "_compute_max_drawdown",
    "_compute_sharpe_ratio",
    "_compute_benchmark_curve",
]
