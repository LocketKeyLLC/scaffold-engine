# app/modules/paper_daily_signal_proposal_batch.py
"""Daily batch entry points for the paper trading pipeline.

Runs the signal-to-proposal stage once daily before US market open and
on demand. Reads signals via the data layer, applies deterministic sizing
and risk limits through `propose_trades`, and writes each eligible
proposal plus a passed risk check to the append-only audit trail.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.database import async_session
from app.modules.paper_daily_signal_proposal_batch_data import (
    load_account_state,
    load_batch_context,
    load_batch_signals,
    load_prices,
)
from app.modules.paper_risk_control_module import MAX_ORDERS_PER_DAY, screen_proposals
from app.modules.paper_signal_generator import tradable
from app.modules.paper_trade_proposer import MAX_PROPOSALS_PER_BATCH, propose_trades
from app.modules.paper_audit_trail_writer import write_proposal, write_risk_check
from app.modules.paper_operator_approval_gate import approval_proposal, request_approval

logger = logging.getLogger("scaffold")


def _empty(signals: int = 0, **extra: Any) -> dict[str, Any]:
    return {"signals": signals, "proposals": 0, "proposals_written": 0, "risk_checks_written": 0,
            "results": [], "rejected": [], **extra}


async def _run_batch(
    *,
    db: Optional[Any] = None,
    timestamp: Optional[datetime] = None,
    account: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Shared implementation for daily and on-demand batch runs (and the approval path, §17.2164).

    ``account``: the paper account's live ``equity``, ``positions`` and ``position_values`` (and optionally
    ``prices``, ticker -> last trade price); read from Alpaca when not given. Without it nothing is proposed: a risk screen against made-up figures is no screen.
    """
    own_db = db is None
    if own_db:
        db = async_session()
    try:
        now = timestamp or datetime.now(timezone.utc)
        trading_day = now.date()

        # §17.2683 -- the pause is the lab's kill switch: every batch (scheduled, on demand) stops here while it holds
        from app.modules.paper_lab_schedule import strategy_pause   # the schedule imports this module
        paused = await strategy_pause(db)
        if paused:
            logger.info('event="paper_batch_paused" reason=%s', paused.get("reason"))
            return _empty(paused=True, reason=paused.get("reason"))

        context = await load_batch_context(
            timestamp=now, trading_day=trading_day, db=db
        )
        day_start_equity = context["day_start_equity"]
        orders_today = context["orders_today"]

        if day_start_equity is None:
            logger.warning(
                "No day-start equity recorded for %s; batch run aborted.",
                trading_day,
            )
            return _empty()

        if account is None:
            try:
                account = await load_account_state()
            except Exception as exc:  # noqa: BLE001 - keys not stored / API down: propose nothing, say why
                reason = f"the paper account could not be read ({type(exc).__name__}: {exc})"[:300]
                logger.warning('event="paper_batch_no_account" %s; batch proposes nothing', reason)
                return _empty(aborted=reason)

        read = await load_batch_signals(timestamp=now, db=db)
        # §17.2165 -- the batch trades what the backtest judges: signals scoring at least ACCEPT_SCORE (Form 4,
        # 13F, Congress); FINRA, news and Reddit are context
        signals = [s for s in read if tradable(s)]
        if not signals:
            return _empty(len(read))

        positions = account.get("positions") or {}
        prices = account.get("prices")
        if prices is None:
            prices = await load_prices(sorted({str(s.get("ticker") or "").upper() for s in signals} - {""}))
        proposals = await propose_trades(
            signals,
            equity=account["equity"],
            day_start_equity=day_start_equity,
            orders_today=orders_today,
            db=db,
            positions=positions,
            prices=prices,
        )

        # §17.2164 -- every proposal through the deterministic risk screen, with the live account and a running
        # order count; only an allowed one goes on. The verdict written is the screen's own.
        screened = screen_proposals(
            proposals,
            equity=account["equity"],
            day_start_equity=day_start_equity,
            orders_today=orders_today,
            positions=positions,
            position_values=account.get("position_values") or {},
            max_per_batch=MAX_PROPOSALS_PER_BATCH,
            prices=prices,
        )

        results: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        proposals_written = 0
        risk_checks_written = 0

        for item in screened:
            proposal = item.proposal
            if not item.decision.allowed:
                logger.info('event="paper_proposal_rejected" ticker=%s side=%s reason=%s',
                            proposal.get("ticker"), proposal.get("side"), item.decision.reason)
                rejected.append({"ticker": proposal.get("ticker"), "side": proposal.get("side"),
                                 "quantity": proposal.get("quantity"), "reason": item.decision.reason})
                continue
            proposal_id = await write_proposal(
                signal_id=proposal["signal_id"],
                ticker=proposal["ticker"],
                side=proposal["side"],
                quantity=proposal["quantity"],
                order_type=proposal.get("order_type", "market"),
                limit_price=proposal.get("limit_price"),
                rationale=proposal["rationale"],
            )
            await write_risk_check(
                proposal_id=proposal_id,
                check_type="batch_deterministic",
                passed=True,
                reason="Passed deterministic risk controls: allow-list, 5% position, 3% daily loss, "
                       f"{MAX_ORDERS_PER_DAY} orders a day",
                metrics=item.metrics,
            )
            proposals_written += 1
            risk_checks_written += 1
            written = {
                "proposal_id": proposal_id,
                "ticker": proposal["ticker"],
                "side": proposal["side"],
                "quantity": proposal["quantity"],
                "limit_price": proposal.get("limit_price"),
                "rationale": proposal["rationale"],
                "risk_metrics": item.metrics,
            }
            # §17.2677 -- every written proposal is put to the operator here, whichever path ran the batch: the
            # scheduled batch wrote proposals no one was ever asked about (only POST /approval asked). A failed ask
            # leaves the proposal pending; POST /approval asks for it.
            try:
                asked = await request_approval(approval_proposal(written), db=db)
                written["job_id"] = asked.get("job_id")
            except Exception as exc:  # noqa: BLE001 - the proposal stands; /approval asks again
                logger.warning('event="paper_approval_not_asked" proposal=%s error=%s', proposal_id, exc)
                written["job_id"] = None
            results.append(written)

        return {
            "signals": len(read),
            "proposals": len(proposals),
            "proposals_written": proposals_written,
            "risk_checks_written": risk_checks_written,
            "results": results,
            "rejected": rejected,
            "approvals_requested": sum(1 for r in results if r.get("job_id")),
        }
    finally:
        if own_db:
            await db.close()


async def run_daily_batch(
    *,
    db: Optional[Any] = None,
    timestamp: Optional[datetime] = None,
) -> dict[str, Any]:
    """Run the daily signal-to-proposal batch.

    Intended to be invoked once per trading day before US market open.
    """
    return await _run_batch(db=db, timestamp=timestamp)


async def run_on_demand_batch(
    *,
    db: Optional[Any] = None,
    timestamp: Optional[datetime] = None,
) -> dict[str, Any]:
    """Run the signal-to-proposal batch on demand.

    Suitable for manual or test invocations at any time.
    """
    return await _run_batch(db=db, timestamp=timestamp)


__all__ = ["run_daily_batch", "run_on_demand_batch"]
