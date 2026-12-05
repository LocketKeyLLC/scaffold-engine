# app/modules/paper_weekly_strategy_re_evaluation.py
"""Weekly strategy re-evaluation for the paper trading engine.

Runs a walk-forward backtest over the last 1-2 years of data and decides
whether the strategy should continue trading or be paused pending operator
approval.

§17.2080 — the verdict says WHY it pauses, in ``cause``, not only in the
``reason`` prose. Live (job 4bde9ae0, 2026-11-28): a backtest that could not
run (the Alpaca keys were not stored) came back ``paused`` like a losing one,
and the weekly question told the operator the strategy "loses money" when no
backtest had run. Causes:

  - ``positive``        -- the backtest returned more than PAUSE_THRESHOLD;
  - ``losing``          -- it returned PAUSE_THRESHOLD or less (``total_return``
                           holds the figure);
  - ``secrets_missing`` -- it could not run: the operator has not stored the
                           Alpaca keys (``missing_secrets`` names them);
  - ``backtest_failed`` -- it could not run for another reason (``error``,
                           secrets redacted);
  - ``no_metrics``      -- it ran but its result carries no return figure, or (§17.2165) it saw no price bars
                           or made no trades (``not_run_reason`` says which) -- a backtest that never traded
                           returned 0.0 and was called LOSING ("would lose money (0.0000%)").

Only ``positive`` and ``losing`` judge the strategy.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from app.modules.paper_alpaca_paper_client import (
    ALPACA_API_KEY_SECRET_NAME,
    ALPACA_SECRET_KEY_SECRET_NAME,
    AlpacaSecretsMissingError,
)
from app.modules.paper_run_evidence import why_backtest_not_run
from app.modules.paper_walk_forward_backtester import INITIAL_EQUITY, run_backtest

logger = logging.getLogger("scaffold")

DEFAULT_LOOKBACK_YEARS = 2
PAUSE_THRESHOLD = Decimal("0")

#: the verdict's ``cause`` (§17.2080)
POSITIVE, LOSING = "positive", "losing"
SECRETS_MISSING, BACKTEST_FAILED, NO_METRICS = "secrets_missing", "backtest_failed", "no_metrics"

__all__ = ["re_evaluate_strategy", "POSITIVE", "LOSING", "SECRETS_MISSING", "BACKTEST_FAILED", "NO_METRICS"]


def _secrets_missing(exc: BaseException) -> AlpacaSecretsMissingError | None:
    """The Alpaca missing-keys error, if ``exc`` is one or was raised from one (a wrapper keeps it as its cause)."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, AlpacaSecretsMissingError):
            return cur
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return None


def _error_text(exc: BaseException) -> str:
    """The failure in one line, with any credential value masked (the text lands in a question the UI shows)."""
    from app.modules.redaction import redact_secrets

    raw = str(exc).strip() or type(exc).__name__
    try:
        raw = redact_secrets(raw)[0]
    except Exception:  # noqa: BLE001 - redaction never stops the verdict
        logger.debug("re-evaluation error text not redacted", exc_info=True)
    return " ".join(raw.split())[:500]


def _extract_return_fraction(backtest_result: dict[str, Any]) -> Decimal | None:
    """Return the strategy's total return fraction from a backtest result.

    Prefers an explicit ``total_return`` key, then falls back to the equity
    curve or final equity value.
    """
    total_return = backtest_result.get("total_return")
    if total_return is not None:
        return Decimal(str(total_return))

    equity_curve = backtest_result.get("equity_curve")
    if equity_curve and len(equity_curve) >= 2:
        initial = Decimal(str(equity_curve[0]))
        final = Decimal(str(equity_curve[-1]))
        if initial == 0:
            return None
        return (final - initial) / initial

    if equity_curve and len(equity_curve) == 1:
        return Decimal("0")

    final_equity = backtest_result.get("final_equity")
    if final_equity is not None:
        final = Decimal(str(final_equity))
        if INITIAL_EQUITY == 0:
            return None
        return (final - INITIAL_EQUITY) / INITIAL_EQUITY

    return None


async def re_evaluate_strategy(
    *,
    db: Optional[Any] = None,
    lookback_years: int = DEFAULT_LOOKBACK_YEARS,
) -> dict[str, Any]:
    """Run a weekly backtest and decide whether to continue or pause.

    Args:
        db: Optional database session to pass to the backtester.
        lookback_years: How many years of historical data to backtest.
            Must be at least 1.

    Returns:
        A dictionary with the decision (``"continue"`` or ``"pause"``),
        the backtest metrics used, and a human-readable reason.
    """
    if lookback_years < 1:
        raise ValueError("lookback_years must be at least 1")

    end_date = datetime.now(timezone.utc)
    start_date = end_date - timedelta(days=365 * lookback_years)

    logger.info(
        "Weekly strategy re-evaluation: backtesting from %s to %s",
        start_date.isoformat(),
        end_date.isoformat(),
    )

    try:
        backtest_result = await run_backtest(start_date, end_date, db=db)
    except Exception as exc:
        window = {"decision": "pause", "paused": True, "start_date": start_date, "end_date": end_date,
                  "lookback_years": lookback_years, "total_return": None}
        missing = _secrets_missing(exc)
        if missing is not None:
            names = list(missing.missing) or [ALPACA_API_KEY_SECRET_NAME, ALPACA_SECRET_KEY_SECRET_NAME]
            logger.warning('event="paper_re_evaluation_unavailable" missing=%s', ",".join(names))
            return {
                **window,
                "cause": SECRETS_MISSING,
                "missing_secrets": names,
                "error": _error_text(exc),
                "reason": (
                    f"No backtest ran: the Alpaca keys {', '.join(names)} are not stored "
                    "(Machines page -> Secrets). The strategy was not judged; trading stays paused until they are."
                ),
            }
        logger.exception("Backtest failed during weekly strategy re-evaluation")
        error = _error_text(exc)
        return {
            **window,
            "cause": BACKTEST_FAILED,
            "error": error,
            "reason": (
                f"No backtest ran: it failed with {error}. The strategy was not judged; "
                "operator approval required to resume."
            ),
        }

    # §17.2165 -- did it actually run? No bars or no trades is no judgement, whatever figure the result carries.
    not_run = why_backtest_not_run(backtest_result)
    if not_run is not None:
        logger.warning('event="paper_re_evaluation_not_judged" reason="%s"', not_run)
        return {
            "decision": "pause",
            "paused": True,
            "start_date": start_date,
            "end_date": end_date,
            "lookback_years": lookback_years,
            "total_return": None,
            "cause": NO_METRICS,
            "not_run_reason": not_run,
            "trade_count": backtest_result.get("trade_count") or 0,
            "reason": (
                f"The backtest was not judged: {not_run}. The strategy was not judged; "
                "operator approval required to resume."
            ),
        }

    return_fraction = _extract_return_fraction(backtest_result)

    if return_fraction is None:
        logger.error(
            "Backtest result missing return metrics: %s",
            backtest_result.keys(),
        )
        return {
            "decision": "pause",
            "paused": True,
            "start_date": start_date,
            "end_date": end_date,
            "lookback_years": lookback_years,
            "total_return": None,
            "cause": NO_METRICS,
            "reason": (
                "The backtest ran but its result is missing return metrics, so the strategy was not judged; "
                "operator approval required to resume."
            ),
        }

    if return_fraction > PAUSE_THRESHOLD:
        decision = "continue"
        paused = False
        cause = POSITIVE
        reason = (
            f"Backtest returned {return_fraction:.4%} over the last "
            f"{lookback_years} year(s); strategy may continue."
        )
    else:
        decision = "pause"
        paused = True
        cause = LOSING
        reason = (
            f"Backtest shows the strategy would lose money "
            f"({return_fraction:.4%}) over the last {lookback_years} year(s). "
            "Strategy paused; operator approval required to resume."
        )

    logger.info("Weekly strategy re-evaluation result: %s (%s)", decision, reason)

    return {
        "decision": decision,
        "paused": paused,
        "start_date": start_date,
        "end_date": end_date,
        "lookback_years": lookback_years,
        "total_return": float(return_fraction),
        "cause": cause,
        "reason": reason,
    }
