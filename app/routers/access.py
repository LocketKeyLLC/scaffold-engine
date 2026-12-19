"""§17.3140 — Access administration over HTTP (admin only): scoped API keys, front-door delegates, single sign-on
subjects and per-principal quotas — the console's Settings → Access tabs.

Until now these lived only in ``scripts/keyctl.py`` (``make key-add`` … ``make quota-clear``). Every handler here
calls the SAME module function keyctl calls (``app.modules.api_keys`` / ``on_behalf_of`` / ``sso`` / ``quotas``):
the validation, the row written and the domain audit event (``key.mint``, ``key.revoke``, ``delegate.map``,
``sso.map``, ``sso.revoke``, ``quota.set``, ``quota.clear``) are the module's, so the CLI and the API cannot drift.
The router is an ``AuditedRoute`` too, so each mutation also writes its ``http:…`` row with the caller.

A minted key's raw value is in the ``POST /admin/keys`` response ONLY — it is never stored (only its SHA-256), never
logged, never in an audit row, and no route returns it again. The response says ``Cache-Control: no-store``.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field

from app.authz import Principal, require_admin
from app.config import settings
from app.database import get_db
from app.modules import api_keys as ak
from app.modules import frontdoor
from app.modules import on_behalf_of as obo
from app.modules import quotas
from app.modules import sso
from app.modules.audit import AuditedRoute
from app.routers.audit import UsageOut
from app.utils.ids import Int64Path

router = APIRouter(route_class=AuditedRoute, prefix="/admin", tags=["Access"],
                   dependencies=[Depends(require_admin)])

Role = Literal["user", "admin"]


def _bad(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


# ── keys ───────────────────────────────────────────────────────────────────
class ApiKeyOut(BaseModel):
    id: int
    label: str
    owner: Optional[str] = None
    role: str
    #: §17.2960 a service key: acts for its front door's users (X-Scaffold-On-Behalf-Of)
    acts_for_users: bool = False
    #: §17.3180 minted and handed out by the engine itself (``owui-frontdoor``: Settings → Access → Open WebUI)
    managed: Optional[str] = None
    created_at: datetime
    revoked_at: Optional[datetime] = None


class ApiKeyCreate(BaseModel):
    label: str = Field(..., max_length=ak.MAX_LABEL, description="a human label, e.g. 'alice laptop'")
    owner: Optional[str] = Field(None, max_length=ak.MAX_OWNER,
                                 description="the user identity; keys with the same owner are one user")
    role: Role = "user"
    service: bool = Field(False, description="a service key: honour X-Scaffold-On-Behalf-Of (a front door)")


class ApiKeyMinted(ApiKeyOut):
    #: the raw key — in this response only; it is not stored and cannot be read again
    raw_key: str


class RevokeOut(BaseModel):
    revoked: int


@router.get("/keys", response_model=list[ApiKeyOut])
async def list_keys(include_revoked: bool = False, db=Depends(get_db)) -> list[dict]:
    """Scoped API keys (never their hashes). ``include_revoked`` adds revoked ones."""
    return await ak.list_keys(db, include_revoked=include_revoked)


@router.post("/keys", response_model=ApiKeyMinted, status_code=status.HTTP_201_CREATED)
async def create_key(body: ApiKeyCreate, response: Response, db=Depends(get_db)) -> dict:
    """Mint a scoped key. The raw key is returned ONCE, in this response; store it now."""
    try:
        label, owner = ak.validate_mint(label=body.label, owner=body.owner, role=body.role)
        key_id, raw = await ak.add_key(db, label=label, owner=owner, role=body.role, acts_for_users=body.service)
    except ValueError as exc:
        raise _bad(exc) from None
    response.headers["Cache-Control"] = "no-store"
    row = next((r for r in await ak.list_keys(db, include_revoked=True) if r["id"] == key_id), None)
    if row is None:   # minted and committed a moment ago; only a concurrent hard delete gets here
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="the new key was not found")
    return {**row, "raw_key": raw}


@router.post("/keys/{key_id}/revoke", response_model=RevokeOut)
async def revoke_key(key_id: Int64Path, db=Depends(get_db)) -> dict:
    """Revoke one key at once (its next request is a 401). 404 when no live key has this id."""
    n = await ak.revoke_key(db, key_id=key_id)
    if not n:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"no live key #{key_id} (already revoked, or not found)")
    return {"revoked": n}


# ── front-door delegates (§17.2960) ────────────────────────────────────────
class DelegateOut(BaseModel):
    service: str
    external_id: str
    identity: Optional[str] = None
    #: the identity this user's requests carry (the mapped one, else ``<service>/<user id>``)
    acts_as: str
    role: str
    first_key_id: Optional[int] = None
    created_at: Optional[datetime] = None
    mapped_at: Optional[datetime] = None
    #: §17.3182 the front door's display name for this user (display only), and when they were last seen
    display_name: Optional[str] = None
    last_seen_at: Optional[datetime] = None


class DelegateMap(BaseModel):
    service: str = Field(..., max_length=200, description="the service key's owner tag (or key:<id>)")
    external_id: str = Field(..., max_length=128, description="the front door's user id")
    role: Role = "user"
    identity: Optional[str] = Field(None, max_length=200, description="act as this identity (blank = derived)")


@router.get("/delegates", response_model=list[DelegateOut])
async def list_delegates(db=Depends(get_db)) -> list[dict]:
    """Every front-door user a service key has acted for, or the operator mapped."""
    return await obo.list_principals(db)


@router.post("/delegates/map", response_model=DelegateOut)
async def map_delegate(body: DelegateMap, db=Depends(get_db)) -> dict:
    """Give a front-door user an identity and a role (``make key-delegate-map``)."""
    try:
        await obo.map_principal(db, service=body.service, external_id=body.external_id, identity=body.identity,
                                role=body.role)
    except ValueError as exc:
        raise _bad(exc) from None
    service, external_id = body.service.strip(), body.external_id.strip()
    row = next((r for r in await obo.list_principals(db)
                if r["service"] == service and r["external_id"] == external_id), None)
    if row is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="the mapping was not found")
    return row


class ThisIsMe(BaseModel):
    service: str = Field(..., max_length=200)
    external_id: str = Field(..., max_length=128)


@router.post("/delegates/this-is-me", response_model=DelegateOut)
async def this_is_me(body: ThisIsMe, principal: Principal = Depends(require_admin), db=Depends(get_db)) -> dict:
    """§17.3183 — "This is me": this front-door account is the calling admin. It acts as the caller's own identity
    with the admin role, so the operator keeps their admin view (and their own jobs) in Open WebUI."""
    return await map_delegate(DelegateMap(service=body.service, external_id=body.external_id, role="admin",
                                          identity=principal.identity), db=db)


# ── Open WebUI per-person workspaces (§17.3180) ────────────────────────────
class FrontdoorStatus(BaseModel):
    #: ``shared`` (every Open WebUI user acts as the admin) or ``per_user`` (each is their own engine user)
    mode: Literal["shared", "per_user"]
    on: bool
    since: Optional[datetime] = None
    key_id: Optional[int] = None
    #: false while on: the engine cannot decrypt its key (its secret changed) — replace it
    key_readable: bool = False
    #: the engine has OPENWEBUI_PIPELINES_KEY, so the pipelines can collect their key
    pipelines_token_configured: bool
    #: when the pipelines last collected the current key (this engine process); null = not yet
    collected_at: Optional[datetime] = None
    recheck_seconds: int
    #: Open WebUI users seen so far, and how many of them act as an admin
    people: int
    admins: int
    service: str
    #: the state in one plain sentence (the console and `make doctor` show it)
    summary: str
    #: §17.3230 — the pipelines' own engine-managed key while shared (never the master key); null = not made yet (it
    #: is made when Open WebUI first collects it)
    shared_key_id: Optional[int] = None
    shared_key_since: Optional[datetime] = None
    shared_key_readable: bool = False
    #: when the pipelines last collected the current shared key (this engine process); null = not yet
    shared_key_collected_at: Optional[datetime] = None


@router.get("/frontdoor/owui", response_model=FrontdoorStatus)
async def frontdoor_status(db=Depends(get_db)) -> dict:
    """Whether each Open WebUI user has their own workspace, and whether Open WebUI has picked up its key."""
    return await frontdoor.status_of(db)


@router.post("/frontdoor/owui/on", response_model=FrontdoorStatus)
async def frontdoor_on(db=Depends(get_db)) -> dict:
    """Give each Open WebUI user their own private workspace: the engine mints its Open WebUI key and the pipelines
    collect it themselves. While on, pressing it again replaces the key (the old one stops at once)."""
    try:
        return await frontdoor.turn_on(db)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None


@router.post("/frontdoor/owui/off", response_model=FrontdoorStatus)
async def frontdoor_off(db=Depends(get_db)) -> dict:
    """Go back to one shared workspace: the per-user key is revoked and Open WebUI collects its own shared key."""
    return await frontdoor.turn_off(db)


@router.post("/frontdoor/owui/shared/rotate", response_model=FrontdoorStatus)
async def frontdoor_shared_rotate(db=Depends(get_db)) -> dict:
    """§17.3230 — replace Open WebUI's own key (one shared workspace): the old key stops at once and Open WebUI
    collects the new one with its next message."""
    try:
        return await frontdoor.rotate_shared(db)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None


# ── single sign-on subjects (§17.3020) ─────────────────────────────────────
class SsoSubjectOut(BaseModel):
    issuer: str
    subject: str
    identity: Optional[str] = None
    acts_as: str
    role: str
    #: false: never mapped by an operator (a ``user`` unless the OIDC_ADMIN_* allow-list raises it at login)
    mapped: bool
    display_name: Optional[str] = None
    created_at: Optional[datetime] = None
    last_login_at: Optional[datetime] = None
    mapped_at: Optional[datetime] = None
    live_sessions: int = 0


class SsoSubjects(BaseModel):
    #: single sign-on is configured and on (OIDC_ENABLED + the provider settings)
    enabled: bool
    issuer: str
    subjects: list[SsoSubjectOut]


class SsoMap(BaseModel):
    subject: str = Field(..., max_length=255)
    issuer: Optional[str] = Field(None, max_length=500, description="default: the configured OIDC_ISSUER")
    role: Role = "user"
    identity: Optional[str] = Field(None, max_length=200, description="act as this identity (blank = derived)")


class SsoRevoke(BaseModel):
    subject: str = Field(..., max_length=255)
    issuer: Optional[str] = Field(None, max_length=500)


@router.get("/sso/subjects", response_model=SsoSubjects)
async def list_sso_subjects() -> dict:
    """Every SSO subject that has signed in or been mapped, with its live session count."""
    return {"enabled": sso.enabled(), "issuer": settings.oidc_issuer.strip(),
            "subjects": await sso.list_principals()}


@router.post("/sso/subjects/map", response_model=SsoSubjectOut)
async def map_sso_subject(body: SsoMap) -> dict:
    """Give an SSO subject a role (and optionally an identity); live sessions take it at once."""
    try:
        await sso.map_principal(subject=body.subject, role=body.role, identity=body.identity, issuer=body.issuer)
    except ValueError as exc:
        raise _bad(exc) from None
    issuer = (body.issuer or settings.oidc_issuer).strip()
    row = next((r for r in await sso.list_principals()
                if r["subject"] == body.subject.strip() and r["issuer"] == issuer), None)
    if row is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="the mapping was not found")
    return row


@router.post("/sso/subjects/revoke", response_model=RevokeOut)
async def revoke_sso_subject(body: SsoRevoke) -> dict:
    """End every live session of one subject (they must sign in again). 0 when none was live."""
    try:
        return {"revoked": await sso.revoke_subject(subject=body.subject, issuer=body.issuer)}
    except ValueError as exc:
        raise _bad(exc) from None


# ── quotas (§17.3033) ──────────────────────────────────────────────────────
class QuotaLimitInfo(BaseModel):
    unit: str
    period: str


class QuotaOverrideOut(BaseModel):
    identity: str
    limits: dict[str, float]
    updated_at: Optional[datetime] = None
    updated_by: Optional[str] = None


class QuotasOut(BaseModel):
    #: the defaults in force for every non-admin without an own row (0 = unlimited): the QUOTA_* settings, then the
    #: console's everyone row (§17.3186)
    defaults: dict[str, float]
    #: the QUOTA_* settings alone (the built-in defaults unless .env sets them)
    builtin_defaults: dict[str, float] = Field(default_factory=dict)
    #: the limits the console set for everyone (identity "*"); empty when the built-in defaults apply
    everyone: dict[str, float] = Field(default_factory=dict)
    limits: dict[str, QuotaLimitInfo]
    #: an admin with no override row is not limited
    admin_exempt: bool
    #: per-person rows (the everyone row is not among them)
    overrides: list[QuotaOverrideOut]


class QuotaSet(BaseModel):
    identity: str = Field(..., max_length=200)
    #: limit name → value (0 = unlimited) or null (drop that one override: back to the default)
    limits: dict[str, Optional[float]]


class QuotaClear(BaseModel):
    identity: str = Field(..., max_length=200)


class QuotaClearOut(BaseModel):
    cleared: bool


@router.get("/quotas", response_model=QuotasOut)
async def list_quotas() -> dict:
    """The default quotas and every per-principal override. §17.3186 — ``identity: "*"`` in /quotas/set changes the
    defaults for everyone; it is reported as ``everyone``, not as a person."""
    await quotas.refresh_overrides(force=True)
    rows = await quotas.list_overrides()
    everyone = next((r["limits"] or {} for r in rows if r["identity"] == quotas.EVERYONE), {})
    return {"defaults": quotas.defaults(), "builtin_defaults": quotas.configured_defaults(), "everyone": everyone,
            "limits": {k: {"unit": unit, "period": period} for k, (_, unit, period) in quotas.LIMITS.items()},
            "admin_exempt": bool(settings.quota_admin_exempt),
            "overrides": [{**r, "limits": r["limits"] or {}} for r in rows if r["identity"] != quotas.EVERYONE]}


@router.post("/quotas/set", response_model=QuotaOverrideOut)
async def set_quota(body: QuotaSet, principal: Principal = Depends(require_admin)) -> dict:
    """Merge limits into one principal's override (null drops one limit)."""
    try:
        merged = await quotas.set_override(body.identity, body.limits, actor=principal.identity)
    except ValueError as exc:
        raise _bad(exc) from None
    identity = body.identity.strip()
    row = next((r for r in await quotas.list_overrides() if r["identity"] == identity), None)
    return {**(row or {"identity": identity}), "limits": merged}


@router.post("/quotas/clear", response_model=QuotaClearOut)
async def clear_quota(body: QuotaClear, principal: Principal = Depends(require_admin)) -> dict:
    """Put one principal back on the defaults. 404 when it had no override."""
    if not await quotas.clear_override(body.identity.strip(), actor=principal.identity):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"no override for {body.identity!r}")
    return {"cleared": True}


@router.get("/quotas/usage", response_model=UsageOut)
async def principal_usage(
    identity: str = Query(..., min_length=1, max_length=200),
    role: Role = "user",
    db=Depends(get_db),
) -> dict:
    """One principal's limits and usage (``GET /me/usage`` for someone else). ``role`` matters only for an admin
    with no override row (exempt while QUOTA_ADMIN_EXEMPT is on)."""
    return await quotas.usage(db, Principal(identity=identity.strip(), role=role))
