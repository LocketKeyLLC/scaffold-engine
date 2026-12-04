# app/modules/paper_run_evidence.py
"""§17.2165 — did it actually run? The one precondition every judgement in the paper lab passes first.

Live class (§17.2080, §17.2107, and the weekly backtest before §17.2165): a run that saw no data still produced a
verdict. A backtest whose signals never reached its model made 0 trades in every window, its equity curve stayed
flat, `total_return` came back 0.0 and the weekly re-evaluation called the strategy LOSING ("would lose money
(0.0000%)") and paused it. A SPY benchmark over an empty bar list read as a 0.0 return. Nothing had run.

`why_not_run` names what is missing -- no price bars, no trades -- or returns None when the run produced the
evidence a judgement needs. A verdict path asks it first and reports "not judged" with that reason instead of a
figure. A count that does not apply is passed as None.
"""
from __future__ import annotations

from typing import Any, Optional

__all__ = ["why_not_run", "why_backtest_not_run"]


def why_not_run(*, trade_count: Optional[int] = None, bars: Optional[int] = None) -> Optional[str]:
    """The reason a run cannot be judged, or None when it can. ``bars`` is checked first: without prices no trade
    could have been valued."""
    if bars is not None and int(bars) <= 0:
        return "no price bars were available for the period, so nothing could be valued"
    if trade_count is not None and int(trade_count) <= 0:
        return "the backtest made no trades, so it says nothing about the strategy"
    return None


def why_backtest_not_run(result: dict[str, Any]) -> Optional[str]:
    """`why_not_run` over a backtest result's own counts. A result that does not carry ``trade_count`` cannot show
    it traded, so it is read as 0; ``bars`` is checked only when the result reports it."""
    return why_not_run(trade_count=result.get("trade_count") or 0, bars=result.get("bars"))
