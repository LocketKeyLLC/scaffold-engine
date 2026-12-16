"""§17.803 — role→model swap proposals: review + apply surface.

Mounted in ``app/main.py``; inherits the global ``Depends(require_api_key)``.

  GET  /models/proposals            — open (staged) proposals, newest first
  POST /models/proposals/{id}/accept  — apply the swap via set_override
  POST /models/proposals/{id}/dismiss — drop the proposal (no override written)

Proposals are STAGED by the periodic learning job (app/modules/model_role_
learning). This router is the human gate — the OWUI ``/model proposals`` +
confirm-card flow calls these endpoints. Nothing here runs the A/B; it only
reads staged rows and applies an operator-confirmed decision.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from app.modules.audit import AuditedRoute  # §17.3030 — every mutating route is audited
from sqlalchemy.ext.asyncio import AsyncSession

from app.authz import Principal, get_principal, require_admin
from app.database import get_db
from app.modules import model_role_learning as _mrl
from app.utils.ids import Int64Path

router = APIRouter(route_class=AuditedRoute, tags=["Models"])


@router.get("/models/proposals")
async def list_proposals_endpoint(db: AsyncSession = Depends(get_db)) -> dict:
    """Open role→model swap proposals awaiting review, newest first."""
    proposals = await _mrl.list_open_proposals(db)
    return {"proposals": proposals, "count": len(proposals)}


# §17.2123 — accepting a proposal sets an engine-wide role override (the same
# write PUT /models/roles/{role} gates on admin); dismissing one closes it for
# every user. Both are admin only.
@router.post("/models/proposals/{proposal_id}/accept", dependencies=[Depends(require_admin)])
async def accept_proposal_endpoint(
    proposal_id: Int64Path, db: AsyncSession = Depends(get_db),  # model_role_proposals.id is int8 (§17.1131)
    principal: Principal = Depends(get_principal),               # §17.2920 — the change-set's actor
) -> dict:
    """Apply a staged swap (set_override) and mark the proposal accepted.

    404 if the proposal is missing or no longer open (already accepted/
    dismissed/superseded) — a stale confirm card must not silently re-apply.
    """
    result = await _mrl.accept_proposal(proposal_id, db, actor=principal.identity)
    if result is None:
        raise HTTPException(status_code=404, detail="proposal not found or not open")
    return result


@router.post("/models/proposals/{proposal_id}/dismiss", dependencies=[Depends(require_admin)])
async def dismiss_proposal_endpoint(
    proposal_id: Int64Path, db: AsyncSession = Depends(get_db),  # model_role_proposals.id is int8 (§17.1131)
) -> dict:
    """Dismiss a staged proposal without applying it."""
    result = await _mrl.dismiss_proposal(proposal_id, db)
    if result is None:
        raise HTTPException(status_code=404, detail="proposal not found or not open")
    return result
