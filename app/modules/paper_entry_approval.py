# app/modules/paper_entry_approval.py
"""Paper trading lab approval entry point (POST /labs/paper/approval).

§17.2677 — every batch (scheduled or on demand) now puts each proposal it writes to the operator itself; this
entry point no longer re-runs the batch (that batch skipped the day's signals as already proposed, so it asked
about nothing while the scheduled batch's proposals waited unasked). It opens the operator question for every
proposal still waiting: written today, no approval row, and no decision job open for it (an ask that failed, or
one withdrawn). A proposal from an earlier day has expired (§17.2680) and is not asked about. While the strategy
is paused (§17.2683) nothing is asked.

The operator's answer is recorded by the approval gate's answer handler.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import text

from app.database import async_session
from app.modules.paper_operator_approval_gate import APPROVAL_MODULE, approval_proposal, request_approval

logger = logging.getLogger("scaffold")

_PENDING_SQL = text(
    """
    SELECT p.id AS proposal_id, p.ticker, p.side, p.quantity, p.limit_price, p.rationale
    FROM proposal p
    WHERE p.data_ts >= :day_start AND p.data_ts < :day_end
      AND NOT EXISTS (SELECT 1 FROM approval a WHERE a.proposal_id = p.id)
      AND NOT EXISTS (SELECT 1 FROM jobs j
                      WHERE j.metadata->>'on_answer' = :handler
                        AND j.title = 'Paper proposal ' || p.id::text
                        AND j.status NOT IN ('cancelled', 'failed'))
    ORDER BY p.id
    """
)


async def run_approval_entry_point(
    *,
    db: Optional[Any] = None,
    timestamp: Optional[datetime] = None,
) -> dict[str, Any]:
    """Open an operator approval question for each of today's proposals still waiting for one.

    Returns ``approvals_requested`` and per-proposal ``results`` (``decision: pending`` with the question's job
    id); ``paused`` and ``reason`` while the strategy is paused.
    """
    own_db = db is None
    if own_db:
        db = async_session()
    try:
        now = timestamp or datetime.now(timezone.utc)
        from app.modules.paper_lab_schedule import strategy_pause   # the schedule imports the batch
        paused = await strategy_pause(db)
        if paused:
            return {"approvals_requested": 0, "approvals": 0, "results": [], "paused": True,
                    "reason": paused.get("reason")}
        day_start = datetime.combine(now.date(), datetime.min.time(), tzinfo=timezone.utc)
        rows = (await db.execute(_PENDING_SQL, {
            "day_start": day_start, "day_end": day_start + timedelta(days=1),
            "handler": f"{APPROVAL_MODULE}:handle_approval_answer"})).mappings().all()
        results: list[dict[str, Any]] = []
        for row in rows:
            asked = await request_approval(approval_proposal(dict(row)), db=db)
            results.append({"proposal_id": row["proposal_id"], "ticker": row["ticker"], "decision": "pending",
                            "job_id": asked.get("job_id")})
        return {"approvals_requested": len(results), "approvals": 0, "results": results}
    finally:
        if own_db:
            await db.close()


__all__ = ["run_approval_entry_point"]
