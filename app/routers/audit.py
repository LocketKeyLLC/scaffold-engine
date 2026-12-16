"""§17.3032 / §17.3034 — the audit log (admin) and the caller's own quota usage.

``GET /audit`` is admin-only: the log names every caller, so a user never reads it (not even filtered to their own
rows — the brief: users never see others' events, and the log's other columns describe the engine's security).
``GET /me/usage`` is any caller's own limits and usage (``app.modules.quotas``).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.authz import Principal, get_principal, require_admin
from app.database import get_db
from app.modules import audit as audit_log
from app.modules import quotas
from app.modules.audit import AuditedRoute

router = APIRouter(route_class=AuditedRoute, tags=["Audit"])


class AuditEvent(BaseModel):
    id: int
    at: datetime
    action: str
    outcome: str
    actor: Optional[str] = None
    role: Optional[str] = None
    key_id: Optional[int] = None
    via_service: Optional[str] = None
    session_ref: Optional[str] = None
    source_ip: Optional[str] = None
    method: Optional[str] = None
    route: Optional[str] = None
    status_code: Optional[int] = None
    target_type: Optional[str] = None
    target_id: Optional[str] = None
    request_id: Optional[str] = None
    detail: dict[str, Any] = {}


class AuditPage(BaseModel):
    events: list[AuditEvent]
    #: pass as ``cursor`` for the next (older) page; null on the last page
    next_cursor: Optional[str] = None


class QuotaLimit(BaseModel):
    used: float
    #: 0 = unlimited
    limit: float
    unlimited: bool
    unit: str
    period: str
    resets_at: Optional[str] = None


class UsageOut(BaseModel):
    identity: str
    role: str
    #: an admin with no override row is not limited (``QUOTA_ADMIN_EXEMPT``)
    exempt: bool
    limits: dict[str, QuotaLimit]


@router.get("/audit", response_model=AuditPage, dependencies=[Depends(require_admin)])
async def list_audit_events(
    actor: Optional[str] = Query(None, max_length=200, description="exact identity"),
    action: Optional[str] = Query(None, max_length=200, description="prefix: key. / sso. / http:POST /jobs"),
    target: Optional[str] = Query(None, max_length=200, description="exact target id (a job id, a key id …)"),
    outcome: Optional[Literal["ok", "denied", "refused", "error"]] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    cursor: Optional[str] = Query(None, max_length=100),
    limit: int = Query(50, ge=1, le=200),
    db=Depends(get_db),
) -> dict:
    """The audit log, newest first, keyset-paged (admin only)."""
    return await audit_log.query(db, actor=actor, action=action, target=target, outcome=outcome, since=since,
                                 until=until, cursor=cursor, limit=limit)


@router.get("/me/usage", response_model=UsageOut)
async def my_usage(principal: Principal = Depends(get_principal), db=Depends(get_db)) -> dict:
    """The caller's own quota limits, usage and reset times."""
    return await quotas.usage(db, principal)
