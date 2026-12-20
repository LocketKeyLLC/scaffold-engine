# app/modules/paper_operator_view.py
"""Operator view for the paper trading pipeline.

Reads from the audit trail (proposal, approval, fill, pnl) and returns a
consolidated view: pending proposals first, then equity curve vs SPY,
open positions, and performance metrics. No live trading logic; no
network or secrets access.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy import text

from app.database import async_session

logger = logging.getLogger("scaffold")

#: §17.2688 — how many of the newest orders, fills and proposals the view returns; how many audit events
RECENT_ROWS = 50
AUDIT_ROWS = 200


async def _get_view(db: Any) -> dict[str, Any]:
    """Run all queries against the given session and build the view."""

    # Pending proposals: proposals with no approval row yet.
    pending_query = text(
        """
        SELECT p.id, p.ticker, p.side, p.quantity, p.limit_price,
               p.order_type, p.rationale, p.signal_id, p.data_ts, p.model_ts
        FROM proposal p
        WHERE NOT EXISTS (
            SELECT 1 FROM approval a WHERE a.proposal_id = p.id
        )
        ORDER BY p.id
        """
    )
    pending_rows = (await db.execute(pending_query)).fetchall()
    pending_proposals = [dict(row._mapping) for row in pending_rows]

    # Open positions: net quantity per ticker from fills, joined to proposal.
    positions_query = text(
        """
        SELECT p.ticker,
               COALESCE(SUM(CASE WHEN f.side = 'buy' THEN f.quantity
                                 ELSE -f.quantity END), 0) AS net_qty
        FROM fill f
        JOIN broker_order_id b ON f.broker_order_id = b.id
        JOIN proposal p ON b.proposal_id = p.id
        GROUP BY p.ticker
        HAVING COALESCE(SUM(CASE WHEN f.side = 'buy' THEN f.quantity
                                 ELSE -f.quantity END), 0) > 0
        """
    )
    positions_rows = (await db.execute(positions_query)).fetchall()
    # §17.2688 -- in the fields the dashboard shows (it read side/quantity; the rows carried only ticker/net_qty)
    open_positions = [{**dict(row._mapping), "quantity": row.net_qty, "side": "long"} for row in positions_rows]

    recent_orders = [dict(r._mapping) for r in (await db.execute(text(
        f"""
        SELECT b.id, b.broker_order_id, b.submitted_ts, p.ticker, p.side, p.quantity, p.order_type,
               CASE WHEN COALESCE((SELECT SUM(f.quantity) FROM fill f WHERE f.broker_order_id = b.id), 0) >= p.quantity
                    THEN 'filled'
                    WHEN EXISTS (SELECT 1 FROM fill f WHERE f.broker_order_id = b.id) THEN 'partially filled'
                    ELSE 'submitted' END AS status
        FROM broker_order_id b JOIN proposal p ON p.id = b.proposal_id
        ORDER BY b.submitted_ts DESC LIMIT {RECENT_ROWS}
        """))).fetchall()]  # noqa: S608 — int constant

    fills = [dict(r._mapping) for r in (await db.execute(text(
        f"""
        SELECT f.id, f.fill_id, f.filled_ts, f.side, f.quantity, f.price, f.commission, p.ticker
        FROM fill f JOIN broker_order_id b ON b.id = f.broker_order_id JOIN proposal p ON p.id = b.proposal_id
        ORDER BY f.filled_ts DESC LIMIT {RECENT_ROWS}
        """))).fetchall()]  # noqa: S608 — int constant

    proposals = [{**dict(r._mapping), "sources": [r.signal_type] if r.signal_type else []}
                 for r in (await db.execute(text(
                     f"""
        SELECT p.id, p.ticker, p.side, p.quantity, p.limit_price, p.order_type, p.rationale, p.data_ts,
               s.signal_type,
               COALESCE((SELECT a.decision FROM approval a WHERE a.proposal_id = p.id ORDER BY a.id DESC LIMIT 1),
                        'pending') AS decision
        FROM proposal p JOIN signal s ON s.id = p.signal_id
        ORDER BY p.id DESC LIMIT {RECENT_ROWS}
        """))).fetchall()]  # noqa: S608 — int constant

    # who/when/what of every recorded step: the screen's verdicts, the operator's answers, the orders sent
    audit = [dict(r._mapping) for r in (await db.execute(text(
        f"""
        SELECT * FROM (
            SELECT rc.data_ts, 'risk_check ' || rc.check_type AS event_type, p.ticker,
                   CASE WHEN rc.passed THEN 'passed' ELSE 'refused' END || COALESCE(': ' || rc.reason, '') AS details
            FROM risk_check rc JOIN proposal p ON p.id = rc.proposal_id
            UNION ALL
            SELECT a.data_ts, 'approval ' || a.decision, p.ticker,
                   'by ' || a.operator_id || COALESCE(': ' || a.reason, '')
            FROM approval a JOIN proposal p ON p.id = a.proposal_id
            UNION ALL
            SELECT b.submitted_ts, 'order sent', p.ticker, 'broker order ' || b.broker_order_id
            FROM broker_order_id b JOIN proposal p ON p.id = b.proposal_id
        ) events ORDER BY data_ts DESC LIMIT {AUDIT_ROWS}
        """))).fetchall()]  # noqa: S608 — int constant

    # Equity curve vs SPY from pnl rows.
    equity_query = text(
        """
        SELECT as_of_ts, equity, spy_benchmark_return
        FROM pnl
        ORDER BY as_of_ts ASC
        """
    )
    equity_rows = (await db.execute(equity_query)).fetchall()
    equity_curve = [dict(row._mapping) for row in equity_rows]

    # Latest metrics from the most recent pnl row.
    metrics_query = text(
        """
        SELECT cumulative_return, max_drawdown, sharpe_ratio, turnover
        FROM pnl
        ORDER BY as_of_ts DESC
        LIMIT 1
        """
    )
    metrics_row = (await db.execute(metrics_query)).fetchone()
    if metrics_row is not None:
        metrics = dict(metrics_row._mapping)
    else:
        metrics = {
            "cumulative_return": None,
            "max_drawdown": None,
            "sharpe_ratio": None,
            "turnover": None,
        }

    return {
        "pending_proposals": pending_proposals,
        "open_positions": open_positions,
        "recent_orders": recent_orders,
        "fills": fills,
        "proposals": proposals,
        "audit": audit,
        "equity_curve": equity_curve,
        "metrics": metrics,
    }


async def get_operator_view(*, db: Optional[Any] = None) -> dict[str, Any]:
    """Return a consolidated operator view from the audit trail.

    Args:
        db: Optional async SQLAlchemy session. If None, a new session is
            opened and closed internally.

    Returns:
        A dict with keys: ``pending_proposals`` (list of dicts),
        ``open_positions`` (list of dicts, with ``quantity`` and ``side``), ``recent_orders``, ``fills``,
        ``proposals`` (newest first), ``audit`` (risk checks, approvals and orders: ``data_ts``, ``event_type``,
        ``ticker``, ``details``), ``equity_curve`` (list of dicts), and ``metrics`` (dict).
    """
    if db is not None:
        return await _get_view(db)
    async with async_session() as session:
        return await _get_view(session)
