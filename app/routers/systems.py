"""§17.2309 — GET /systems: what the engine built, read off the host (app/modules/your_systems.py)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from app.modules.audit import AuditedRoute  # §17.3030 — every mutating route is audited
from sqlalchemy.ext.asyncio import AsyncSession

from app.authz import require_admin
from app.database import get_db

router = APIRouter(route_class=AuditedRoute, tags=["Setup"], dependencies=[Depends(require_admin)])


@router.get("/systems")
async def list_systems(refresh: bool = Query(default=False), db: AsyncSession = Depends(get_db)) -> dict:
    """Guests on the host (containers and VMs) with their address, the services listening in each, the
    jobs that built or changed them, and the logins the engine holds for the operator (names and hints
    only — values come from POST /setup/secrets/{name}/reveal). Read-only; cached two minutes unless
    `refresh=true`. A guest the engine could not read carries `unread` instead of looking empty."""
    from app.modules import your_systems
    return await your_systems.read_systems(db, refresh=refresh)
