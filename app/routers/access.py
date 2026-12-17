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
    #: the QUOTA_* settings (0 = unlimited); read-only here
    defaults: dict[str, float]
    limits: dict[str, QuotaLimitInfo]
    #: an admin with no override row is not limited
    admin_exempt: bool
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
    """The default quotas and every per-principal override."""
    return {"defaults": quotas.defaults(),
            "limits": {k: {"unit": unit, "period": period} for k, (_, unit, period) in quotas.LIMITS.items()},
            "admin_exempt": bool(settings.quota_admin_exempt),
            "overrides": [{**r, "limits": r["limits"] or {}} for r in await quotas.list_overrides()]}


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
