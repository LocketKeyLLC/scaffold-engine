"""§17.3020 — single sign-on routes: start a login, the provider's callback, logout.

All three are auth-exempt (``app.auth._AUTH_EXEMPT_PATHS``): a browser that is not signed in yet must reach them.
With SSO off (``OIDC_ENABLED`` false or half-configured) the login and callback answer 404 and logout only clears
cookies, so an install that never turns SSO on behaves exactly as before. The mechanics live in
``app/modules/sso.py``.
"""
from __future__ import annotations

import logging
import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from app.modules.audit import AuditedRoute  # §17.3030 — every mutating route is audited
from fastapi.responses import JSONResponse, RedirectResponse

from app.modules import sso

logger = logging.getLogger("scaffold")

router = APIRouter(route_class=AuditedRoute, tags=["Auth"])


def _require_enabled() -> None:
    if not sso.enabled():
        raise HTTPException(status_code=404, detail="Single sign-on is not enabled on this engine")


def _refused(code: str) -> RedirectResponse:
    """Back to the SPA's sign-in card with a short reason it can show; no session is set."""
    resp = RedirectResponse(f"{sso.DEFAULT_RETURN_TO}?sso_error={quote(code)}", status_code=302)
    sso.clear_state_cookie(resp)
    return resp


@router.get("/auth/oidc/login", include_in_schema=True)
async def oidc_login(return_to: str | None = None) -> RedirectResponse:
    """Start an OpenID Connect sign-in: redirect the browser to the provider (Authorization Code + PKCE)."""
    _require_enabled()
    try:
        url, state = await sso.begin_login(return_to)
    except sso.SsoError as exc:
        logger.warning('event="sso_login_refused" stage=start reason=%s detail="%s"', exc.code, exc.detail)
        return _refused(exc.code)
    resp = RedirectResponse(url, status_code=302)
    sso.set_state_cookie(resp, state)
    return resp


@router.get("/auth/oidc/callback")
async def oidc_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    """The provider's redirect back: verify everything, open a session, land in the SPA."""
    _require_enabled()
    if error:
        # the provider's error code is attacker-reachable text: keep it to the RFC 6749 alphabet before logging it
        logger.warning('event="sso_login_refused" stage=provider reason=provider_error error=%s',
                       re.sub(r"[^A-Za-z0-9_.-]", "?", error[:60]))
        return _refused("provider_error")
    try:
        claims, return_to = await sso.finish_login(code, state, request.cookies.get(sso.STATE_COOKIE))
        token, csrf = await sso.open_session(claims)
    except sso.SsoError as exc:
        logger.warning('event="sso_login_refused" stage=callback reason=%s detail="%s"', exc.code, exc.detail)
        return _refused(exc.code)
    resp = RedirectResponse(return_to, status_code=302)
    sso.clear_state_cookie(resp)
    sso.set_session_cookies(resp, token, csrf)
    return resp


@router.post("/auth/logout")
async def logout(request: Request) -> JSONResponse:
    """End this browser's SSO session: revoke it server-side (needs the session's X-CSRF-Token) and clear the
    cookies. A browser without a session (or SSO off) just gets its cookies cleared."""
    token = request.cookies.get(sso.SESSION_COOKIE)
    csrf = request.headers.get(sso.CSRF_HEADER)
    revoked = False
    if token and sso.enabled():
        # a live session without its CSRF token is a 403 here too (never revoked, never cleared, on a cookie alone);
        # an already-dead session (None) just gets its stale cookies cleared
        if await sso.principal_for_session(token, method="POST", csrf=csrf) is not None:
            revoked = await sso.revoke_session(token, csrf)
    resp = JSONResponse({"revoked": revoked})
    sso.clear_session_cookies(resp)
    if revoked:
        logger.info('event="sso_logout" revoked=true')
    return resp
