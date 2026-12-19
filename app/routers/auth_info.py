"""§17.815 — caller identity for the SPA login flow (plan 5.3).

Mounted in ``app/main.py``; inherits the global ``Depends(require_api_key)``,
so reaching it at all proves the key is valid — the endpoint just reports who
that key is. The SPA calls this after the operator pastes a key to show
"signed in as X (role)" and to gate admin-only navigation client-side (the
server still enforces authz on every route — this is display, not security).
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends
from app.modules.audit import AuditedRoute  # §17.3030 — every mutating route is audited

from app.authz import Principal, get_principal
from app.config import settings
from app.modules import lan_presence
from app.version import engine_identity, served_ui_build

router = APIRouter(route_class=AuditedRoute, tags=["Auth"])


@router.get("/auth/whoami")
async def whoami(principal: Principal = Depends(get_principal)) -> dict:
    """The authenticated caller's identity, role, and the auth mode in force."""
    return {
        "identity": principal.identity,
        "role": principal.role,
        "is_admin": principal.is_admin,
        "key_id": principal.key_id,
        # §17.2960 — the service key's identity when it acts for this front-door user, else None
        "via_service": principal.via_service,
        "multi_user": bool(settings.multi_user_enabled),
        # §17.3060 — the running build, so a console or CLI can say which engine it talks to
        "engine": engine_identity(),
        # §17.3130 — the console build the engine serves now; a tab whose own UI_BUILD differs was loaded before a
        # deploy and says so (Settings › About)
        "ui_build": await asyncio.to_thread(served_ui_build),
        # §17.3168 — where devices at home reach this engine: by name, and the address today (Settings › About)
        "lan": lan_presence.summary(),
    }
