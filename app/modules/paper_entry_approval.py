# app/modules/paper_entry_approval.py
"""Paper trading lab approval entry point.

Runs the end-to-end approval path: generate signals, propose trades,
run risk checks, and ask the operator to approve each proposal that
passed them.

§17.2164 -- it crashed whenever a signal existed: `propose_trades` got
``equity=None`` (TypeError on ``None <= 0``), `evaluate_proposal` was called
with ``symbol=`` (its parameter is ``ticker``), and the proposal id was read
from ``"id"`` (proposals carry ``signal_id``; nothing was written, so there was
no proposal id at all). It also wrote an approval row the moment it asked,
before the operator answered. It now runs the batch's own path -- live
account, `screen_proposals`, each allowed proposal and its risk check
written -- and opens one approval question per written proposal. The
operator's answer is recorded by the approval gate's answer handler.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from app.database import async_session
from app.modules.paper_daily_signal_proposal_batch import run_on_demand_batch
from app.modules.paper_operator_approval_gate import request_approval

logger = logging.getLogger("scaffold")


def _approval_proposal(result: dict[str, Any]) -> dict[str, Any]:
    """The proposal as the approval gate shows it (``symbol``, Decimal figures, the risk verdict)."""
    def _dec(value: Any) -> Optional[Decimal]:
        return None if value in (None, "") else Decimal(str(value))
    return {
        "proposal_id": result["proposal_id"],
        "symbol": result["ticker"],
        "ticker": result["ticker"],
        "side": result["side"],
        "quantity": _dec(result.get("quantity")),
        "limit_price": _dec(result.get("limit_price")),
        "rationale": result.get("rationale") or "",
        "risk_check": {"allowed": True, "reason": None, "metrics": result.get("risk_metrics") or {}},
    }


async def run_approval_entry_point(
    *,
    db: Optional[Any] = None,
    timestamp: Optional[datetime] = None,
) -> dict[str, Any]:
    """Run the approval path end to end.

    Runs the signal-to-proposal batch (signals, proposals, the deterministic
    risk screen with the live account, audit-trail writes) and opens an
    operator approval question for each proposal that passed. Returns a
    summary with counts and per-proposal results; ``rejected`` names the
    proposals the risk screen refused, with the reason.
    """
    own_db = db is None
    if own_db:
        db = async_session()
    try:
        now = timestamp or datetime.now(timezone.utc)
        batch = await run_on_demand_batch(db=db, timestamp=now)

        results: list[dict[str, Any]] = []
        for written in batch.get("results") or []:
            approval = await request_approval(_approval_proposal(written), db=db)
            results.append(
                {
                    "proposal_id": written["proposal_id"],
                    "ticker": written["ticker"],
                    "decision": "pending",
                    "job_id": approval.get("job_id"),
                }
            )
        for refused in batch.get("rejected") or []:
            results.append({"proposal_id": None, "ticker": refused.get("ticker"), "decision": "rejected",
                            "reason": refused.get("reason")})

        summary: dict[str, Any] = {
            "signals": batch.get("signals", 0),
            "proposals": batch.get("proposals", 0),
            "approvals_requested": len(batch.get("results") or []),
            "approvals": 0,
            "results": results,
        }
        if batch.get("aborted"):
            summary["aborted"] = batch["aborted"]
        return summary
    finally:
        if own_db:
            await db.close()


__all__ = ["run_approval_entry_point"]
