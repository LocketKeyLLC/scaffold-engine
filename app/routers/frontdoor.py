"""§17.3180 — where the Open WebUI pipelines collect the engine-managed per-user key (app/modules/frontdoor.py).

One route, ``GET /frontdoor/owui/credential``. It is exempt from the X-API-Key gate (app/auth.py
``_AUTH_EXEMPT_PATHS``) because the pipelines must be able to reach it WITHOUT the engine's master key: it takes the
pipelines server's own key (OPENWEBUI_PIPELINES_KEY = the pipelines container's PIPELINES_API_KEY) as
``Authorization: Bearer``, compared in constant time; no configured token closes it (404). A wrong token is an
``auth.failure`` audit event like any refused credential.

The answer is ``{"mode": "shared", "key": "<the pipelines' own key>"}`` while per-person workspaces are off
(§17.3230: an engine-managed key minted on the first collection — the pipelines no longer hold the master key) or
``{"mode": "per_user", "key": "<the managed key>"}`` while on, with ``Cache-Control: no-store``; the key is never
logged. 503 when a key cannot be read or made (the engine's secret changed or is missing): the pipelines then send no
key and the engine refuses them until the operator acts on what the console says (fail closed).
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel

from app.database import async_session
from app.modules import audit as _audit
from app.modules import frontdoor

router = APIRouter(prefix="/frontdoor", tags=["Access"])

CREDENTIAL_PATH = "/frontdoor/owui/credential"


class FrontdoorCredential(BaseModel):
    #: ``shared`` (one workspace: ``key`` is the pipelines' own key) or ``per_user`` (``key`` acts for each user)
    mode: str
    key: str | None = None


def _bearer(request: Request) -> str | None:
    raw = request.headers.get("Authorization") or ""
    scheme, _, token = raw.partition(" ")
    return (token.strip() or None) if scheme.lower() == "bearer" else None


@router.get("/owui/credential", response_model=FrontdoorCredential, response_model_exclude_none=True)
async def owui_credential(request: Request, response: Response) -> dict:
    """The key the Open WebUI pipelines send: their own engine-managed key (shared mode) or the per-user key while
    per-person workspaces are on. Authenticated with the pipelines server's own key (``Authorization: Bearer``), not an
    engine API key."""
    response.headers["Cache-Control"] = "no-store"
    if not frontdoor.token_configured():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not configured on this engine")
    if not frontdoor.token_matches(_bearer(request)):
        _audit.note_auth_failure(request, "frontdoor_token")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid pipelines key")
    async with async_session() as db:
        try:
            return await frontdoor.credential(db)
        except LookupError:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                detail="the engine cannot read or make its Open WebUI key; see the console "
                                       "(Settings, Access, Open WebUI)") from None
