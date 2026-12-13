"""Execute an approved paper order through the Alpaca paper client.

§17.2680–§17.2682 — `submit_approved` is the one place an approved proposal becomes an order; the approval
handler and POST /labs/paper/execution both send through it. Per approval it:

  1. takes a transaction-scoped advisory lock on the approval (two senders never race the same approval);
  2. returns the order already recorded for it, if any (``broker_order_id`` is unique per approval);
  3. asks Alpaca for the order with the approval's deterministic ``client_order_id``
     (``scaffold-approval-<id>``) and records it when one exists -- a send whose answer or record was lost is never
     sent again;
  4. otherwise re-checks, at send time, what the proposal-time screen checked days earlier: the strategy pause
     (the lab's kill switch), that the proposal is from today's trading day (it expires at the end of it), and the
     deterministic risk screen against the live account, today's day-start equity, today's order count and the
     market price; a refusal is recorded as a ``pre_send`` risk_check row (terminal: the approval is never sent);
  5. sends with the ``client_order_id``; on any send error it asks Alpaca again by that id before giving up;
  6. records the broker order id in the same transaction that holds the lock.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import text

from app.database import async_session
from app.modules.paper_alpaca_paper_client import AlpacaOrder, AlpacaPaperClient
from app.modules.paper_audit_trail_writer import write_risk_check
from app.modules.paper_daily_signal_proposal_batch_data import load_account_state, load_prices
from app.modules.paper_day_start_equity_recording import get_day_start_equity
from app.modules.paper_risk_control_module import MAX_ORDERS_PER_DAY, screen_proposals

logger = logging.getLogger("scaffold")

#: the advisory-lock namespace (first key of pg_advisory_xact_lock(int, int)) for paper approvals
APPROVAL_LOCK_NAMESPACE = 72017
#: a refusal at send time is recorded as a risk_check row of this type; it ends the approval
PRE_SEND_CHECK = "pre_send"


def client_order_id_for(approval_id: int) -> str:
    """The approval's deterministic Alpaca ``client_order_id``: the same approval always asks for the same order."""
    return f"scaffold-approval-{int(approval_id)}"


async def _orders_submitted_on(db: Any, day: datetime) -> int:
    start = datetime.combine(day.date(), datetime.min.time(), tzinfo=timezone.utc)
    return int((await db.execute(text(
        "SELECT COUNT(*) FROM broker_order_id WHERE submitted_ts >= :s AND submitted_ts < :e"),
        {"s": start, "e": start + timedelta(days=1)})).scalar_one())


async def _send_time_refusal(db: Any, row: Any, now: datetime) -> tuple[Optional[str], dict[str, Any]]:
    """The reason this approval may not be sent now (None = send), and the figures the verdict read."""
    from app.modules.paper_lab_schedule import strategy_pause   # the schedule imports the batch: import at call time

    paused = await strategy_pause(db)
    if paused:
        return f"the strategy is paused: {paused.get('reason')}", {"paused": True}
    proposed = row.proposed_ts
    if proposed is not None and proposed.tzinfo is None:
        proposed = proposed.replace(tzinfo=timezone.utc)
    if proposed is not None and proposed.date() != now.date():
        return (f"expired: proposed on {proposed.date().isoformat()}, not sent on that trading day "
                f"(today is {now.date().isoformat()})"), {"proposed_ts": proposed.isoformat()}
    day_start = await get_day_start_equity(db=db, trading_day=now.date())
    if day_start is None:
        return f"no day-start equity recorded for {now.date().isoformat()}; the daily-loss check cannot run", {}
    orders_today = await _orders_submitted_on(db, now)
    account = await load_account_state()
    ticker = str(row.ticker).upper()
    prices = account.get("prices")
    if prices is None:
        prices = await load_prices([ticker])
    screened = screen_proposals(
        [{"ticker": ticker, "side": row.side, "quantity": row.quantity, "order_type": row.order_type,
          "limit_price": row.limit_price}],
        equity=account["equity"], day_start_equity=day_start, orders_today=orders_today,
        positions=account.get("positions") or {}, position_values=account.get("position_values") or {},
        prices=prices)[0]
    if not screened.decision.allowed:
        return f"risk screen at send time: {screened.decision.reason}", screened.metrics
    return None, screened.metrics


async def _record(db: Any, approval_id: int, proposal_id: int, order: AlpacaOrder) -> int:
    row_id = int((await db.execute(text(
        "INSERT INTO broker_order_id (approval_id, proposal_id, broker_order_id) "
        "VALUES (:a, :p, :b) RETURNING id"), {"a": approval_id, "p": proposal_id, "b": order.id})).scalar_one())
    await db.commit()
    return row_id


async def submit_approved(approval_id: int, *, now: Optional[datetime] = None) -> dict[str, Any]:
    """Send one approved proposal, at most once (see the module docstring). Returns ``status``: ``submitted``,
    ``recorded`` (Alpaca already had the order), ``already_sent``, ``refused`` (with ``reason``) or ``rejected``
    (the approval is not an approval). Raises when the order could not be sent and Alpaca has no order for it; the
    approval stays unsent and a later POST /execution tries again."""
    now = now or datetime.now(timezone.utc)
    async with async_session() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(:ns, CAST(:id AS integer))"),
                         {"ns": APPROVAL_LOCK_NAMESPACE, "id": int(approval_id)})
        row = (await db.execute(text(
            "SELECT a.id, a.proposal_id, a.decision, p.ticker, p.side, p.quantity, p.order_type, p.limit_price, "
            "p.data_ts AS proposed_ts FROM approval a JOIN proposal p ON p.id = a.proposal_id WHERE a.id = :id"),
            {"id": approval_id})).first()
        if row is None:
            raise ValueError(f"Approval {approval_id} not found")
        base = {"approval_id": int(approval_id), "proposal_id": int(row.proposal_id)}
        if row.decision != "approved":
            return {**base, "status": "rejected", "broker_order_id": None, "order": None}
        sent = (await db.execute(text("SELECT id, broker_order_id FROM broker_order_id WHERE approval_id = :id"),
                                 {"id": approval_id})).first()
        if sent is not None:
            return {**base, "status": "already_sent", "broker_order_id": int(sent.id), "order": None,
                    "broker_order": sent.broker_order_id}
        refused = (await db.execute(text(
            "SELECT reason FROM risk_check WHERE proposal_id = :p AND check_type = :t AND NOT passed "
            "ORDER BY id LIMIT 1"), {"p": row.proposal_id, "t": PRE_SEND_CHECK})).first()
        if refused is not None:
            return {**base, "status": "refused", "reason": refused.reason, "broker_order_id": None, "order": None}

        coid = client_order_id_for(approval_id)
        client = AlpacaPaperClient()
        try:
            order = await client.get_order_by_client_order_id(coid)
            if order is not None:
                logger.warning('event="paper_order_recovered" approval=%s client_order_id=%s order=%s: Alpaca '
                               "already had it; recorded, not sent again", approval_id, coid, order.id)
                return {**base, "status": "recorded", "order": order,
                        "broker_order_id": await _record(db, approval_id, row.proposal_id, order)}
            reason, metrics = await _send_time_refusal(db, row, now)
            if reason is not None:
                await write_risk_check(proposal_id=int(row.proposal_id), check_type=PRE_SEND_CHECK, passed=False,
                                       reason=reason, metrics=metrics)
                logger.info('event="paper_order_refused_at_send" approval=%s reason=%s', approval_id, reason)
                return {**base, "status": "refused", "reason": reason, "broker_order_id": None, "order": None}
            try:
                order = await client.submit_order(
                    symbol=row.ticker,
                    qty=Decimal(str(row.quantity)),
                    side=row.side,
                    order_type=row.order_type,  # client maps this to the Alpaca `type` field
                    time_in_force="day",
                    limit_price=Decimal(str(row.limit_price)) if row.limit_price is not None else None,
                    client_order_id=coid,
                )
            except Exception:
                # the send may have reached Alpaca with its answer lost: ask by the id before giving up
                order = await client.get_order_by_client_order_id(coid)
                if order is None:
                    raise
            await write_risk_check(proposal_id=int(row.proposal_id), check_type=PRE_SEND_CHECK, passed=True,
                                   reason=f"Passed at send time: not paused, proposed today, allow-list, 5% "
                                          f"position, 3% daily loss, {MAX_ORDERS_PER_DAY} orders a day",
                                   metrics=metrics)
            return {**base, "status": "submitted", "order": order,
                    "broker_order_id": await _record(db, approval_id, row.proposal_id, order)}
        finally:
            await client.close()


async def execute_order(approval: dict[str, Any]) -> dict[str, Any]:
    """Execute the approved proposal associated with the given approval (through `submit_approved`).

    Args:
        approval: A dict containing at least the keys `id`, `proposal_id`, and `decision`.

    Returns:
        `submit_approved`'s result: `broker_order_id` (the row id), `order`, `proposal_id`, `status`.

    Raises:
        KeyError: If any of `id`, `proposal_id`, or `decision` is missing from `approval`.
        ValueError: If the approval does not exist.
        Exception: The send failed and Alpaca has no order for it.
    """
    for key in ("id", "proposal_id", "decision"):
        if key not in approval:
            raise KeyError(f"approval dict is missing required key {key!r}")
    if approval["decision"] != "approved":
        logger.info("Approval %s is not approved (decision=%s); no order will be sent.",
                    approval["id"], approval["decision"])
        return {"broker_order_id": None, "order": None, "proposal_id": approval["proposal_id"], "status": "rejected"}
    return await submit_approved(int(approval["id"]))
