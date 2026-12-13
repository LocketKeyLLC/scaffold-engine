"""Paper-trading execution entry point.

Sends operator-approved proposals to Alpaca's paper account and records the
resulting broker order ids on the append-only audit trail.

§17.2680–§17.2682 — every send goes through `paper_order_executor.submit_approved` (the one chokepoint: an
advisory lock per approval, a deterministic client_order_id looked up before any resend, and the pause, expiry and
risk screen re-run at send time). §17.2676 — approvals are the lab's, not one key's: this read only approvals whose
``operator_id`` was the caller's identity, but the approval handler recorded the option label ('Approve'), so an
approved order whose first send failed was never retried. Who may send is the route's question (admin only).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import text

from app.modules.paper_order_executor import PRE_SEND_CHECK, submit_approved

logger = logging.getLogger("scaffold")

# Fixed paper base URL (module constant, must never change at runtime).
PAPER_BASE_URL: str = "https://paper-api.alpaca.markets"


async def run_execution_entry_point(
    *,
    db,
    timestamp: datetime,
) -> dict[str, Any]:
    """Send approved, not-yet-executed proposals and record broker order ids.

    Reads every approval with ``decision = 'approved'`` that has no ``broker_order_id`` row yet and was not refused
    at send time, and sends each through `submit_approved`. Send failures are logged and skipped; the rest continue.
    """
    rows = (await db.execute(
        text(
            """
            SELECT a.id AS approval_id, a.proposal_id
            FROM approval a
            WHERE a.decision = 'approved'
              AND NOT EXISTS (SELECT 1 FROM broker_order_id boi WHERE boi.approval_id = a.id)
              AND NOT EXISTS (SELECT 1 FROM risk_check rc WHERE rc.proposal_id = a.proposal_id
                              AND rc.check_type = :pre_send AND NOT rc.passed)
            ORDER BY a.id
            """
        ),
        {"pre_send": PRE_SEND_CHECK},
    )).fetchall()
    # end the read before the sends (each holds its own lock and transaction)
    await db.commit()

    orders = 0
    results: list[dict[str, Any]] = []
    for row in rows:
        try:
            sent = await submit_approved(int(row.approval_id), now=timestamp)
        except Exception as exc:  # noqa: BLE001 - log and continue, like the other entry points
            logger.error("Failed to send order for approval %s: %s", row.approval_id, exc)
            results.append({"approval_id": row.approval_id, "proposal_id": row.proposal_id,
                            "status": "error", "error": str(exc)})
            continue
        entry: dict[str, Any] = {"approval_id": row.approval_id, "proposal_id": row.proposal_id,
                                 "status": "sent" if sent["status"] in ("submitted", "recorded") else sent["status"]}
        if sent.get("order") is not None:
            entry["broker_order_id"] = sent["order"].id
            orders += 1
        if sent.get("reason"):
            entry["reason"] = sent["reason"]
        results.append(entry)

    return {
        "approvals": orders,
        "fills": 0,
        "orders": orders,
        "proposals": len(rows),
        "results": results,
    }
