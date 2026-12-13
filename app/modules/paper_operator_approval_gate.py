# app/modules/paper_operator_approval_gate.py
"""Operator approval gate for paper-trading proposals."""
from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import text

from app.database import async_session
from app.modules.operator_ask import answer_handler, decision, open_decision_job
from app.modules.paper_order_executor import submit_approved

logger = logging.getLogger("scaffold")

APPROVAL_MODULE = "app.modules.paper_operator_approval_gate"


def _json_safe(value: Any) -> Any:
    """Recursively convert non-JSON-native types to JSON-safe equivalents."""
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return value


def _format_decimal(value: Optional[Decimal]) -> str:
    if value is None:
        return "—"
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _proposal_display(proposal: dict[str, Any]) -> str:
    symbol = proposal.get("symbol", "?")
    side = proposal.get("side", "?")
    quantity = _format_decimal(proposal.get("quantity"))
    limit_price = _format_decimal(proposal.get("limit_price"))
    rationale = proposal.get("rationale", "").strip() or "(no rationale)"
    risk = proposal.get("risk_check", {})
    risk_allowed = risk.get("allowed", False)
    risk_reason = risk.get("reason") or "passed"
    return (
        f"Symbol: {symbol}\n"
        f"Side: {side}\n"
        f"Quantity: {quantity}\n"
        f"Limit price: {limit_price}\n"
        f"Risk check: {'allowed' if risk_allowed else 'rejected'} — {risk_reason}\n"
        f"Rationale: {rationale}"
    )


def approval_proposal(result: dict[str, Any]) -> dict[str, Any]:
    """A written proposal as the approval gate shows it (``symbol``, Decimal figures, the risk verdict)."""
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


async def _record_rejection(db: Any, proposal: dict[str, Any], reason: str) -> None:
    await db.execute(
        text(
            """
            INSERT INTO approval (proposal_id, operator_id, decision, reason)
            VALUES (:proposal_id, :operator_id, :decision, :reason)
            """
        ),
        {
            "proposal_id": proposal.get("proposal_id"),
            "operator_id": "operator",
            "decision": "rejected",
            "reason": reason,
        },
    )
    await db.commit()


async def _record_approval(
    db: Any,
    *,
    proposal_id: int,
    operator_id: str,
    decision: str,
    reason: Optional[str] = None,
) -> int:
    result = await db.execute(
        text(
            """
            INSERT INTO approval (proposal_id, operator_id, decision, reason)
            VALUES (:proposal_id, :operator_id, :decision, :reason)
            RETURNING id
            """
        ),
        {
            "proposal_id": proposal_id,
            "operator_id": operator_id,
            "decision": decision,
            "reason": reason,
        },
    )
    approval_id = int(result.scalar_one())
    await db.commit()
    return approval_id


async def request_approval(proposal: dict[str, Any], *, db: Optional[Any] = None) -> dict[str, Any]:
    """Open a decision job for one proposal and return its approval dict.

    The returned dict carries the proposal payload and the job id; the
    operator's answer arrives later via the @answer_handler.
    """
    owns_db = db is None
    if db is None:
        db = async_session()

    try:
        proposal_id = proposal.get("proposal_id")
        key = f"approve_proposal_{proposal_id}"
        # §17.2680 -- a proposal is sent only on the trading day it was proposed (the screen it passed is that day's)
        question = "Approve this paper-trading proposal? (it expires at the end of today's trading day)"
        detail = _proposal_display(proposal)

        # Build a JSON-safe copy for the decision payload.
        serializable_proposal = _json_safe(proposal)

        decisions = [
            decision(
                key=key,
                question=question,
                detail=detail,
                options=["Approve", "Reject"],
                payload={
                    "proposal": serializable_proposal,
                    "proposal_id": proposal_id,
                },
            )
        ]

        job_id = await open_decision_job(
            db,
            title=f"Paper proposal {proposal_id}",
            decisions=decisions,
            owner="operator",
            on_answer=f"{APPROVAL_MODULE}:handle_approval_answer",
        )

        return {
            "job_id": job_id,
            "proposal_id": proposal_id,
            "status": "pending",
            "proposal": proposal,
        }
    finally:
        if owns_db:
            await db.close()


async def _approver(db: Any, job_id: str) -> str:
    """Who the approval is recorded for: the decision job's owner (the lab's operator), never the option label."""
    try:
        row = (await db.execute(text("SELECT owner FROM jobs WHERE id = CAST(:j AS uuid)"), {"j": str(job_id)})).first()
    except Exception:  # noqa: BLE001 - an unreadable owner is recorded as the operator, never a failed approval
        await db.rollback()
        row = None
    return str(row[0]) if row and row[0] else "operator"


@answer_handler
async def handle_approval_answer(
    job_id: str,
    node_key: str,
    answer: dict[str, Any],
    payload: dict[str, Any],
) -> None:
    """Handle an operator answer for a paper proposal.

    Runs when the operator answers in the UI. Only acts when approved.
    """
    if not answer.get("approved"):
        proposal = payload.get("proposal", {})
        reason = answer.get("note") or "rejected by operator"
        async with async_session() as db:
            await _record_rejection(db, proposal, reason)
        logger.info("Proposal %s rejected by operator: %s", payload.get("proposal_id"), reason)
        return

    proposal_id = payload.get("proposal_id")
    async with async_session() as db:
        # §17.2676 -- the approver, not the option picked: this recorded answer["choice"] ('Approve') as the
        # operator id, and POST /execution (which read only approvals of the caller's identity) never matched it
        operator_id = await _approver(db, job_id)
        approval_id = await _record_approval(
            db,
            proposal_id=proposal_id,
            operator_id=operator_id,
            decision="approved",
        )
    logger.info("Proposal %s approved by operator", proposal_id)

    # §17.2041 -- the approved order is placed now, through the order executor
    # (operator_ask: "an approved order is placed then, not on some later
    # poll"). Only this approved branch reaches it. A failure -- the Alpaca keys
    # not stored yet, the broker refusing -- leaves the approval recorded with no
    # broker order id, and the lab's POST /execution sends it once it can.
    # §17.2680 -- through the one send chokepoint: pause, expiry and risk screen re-run now, one order per approval.
    try:
        placed = await submit_approved(approval_id)
        logger.info(
            "Proposal %s order %s (broker_order_id row %s%s)",
            proposal_id,
            placed.get("status"),
            placed.get("broker_order_id"),
            f"; {placed['reason']}" if placed.get("reason") else "",
        )
    except Exception as exc:  # noqa: BLE001 - the approval stands; /execution sends it later
        logger.warning(
            "Proposal %s approved but its order was not placed: %s", proposal_id, exc
        )


__all__ = [
    "APPROVAL_MODULE",
    "approval_proposal",
    "handle_approval_answer",
    "request_approval",
]
