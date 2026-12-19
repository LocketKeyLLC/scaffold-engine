"""§17.3033–3034 — per-principal quotas: how much one caller may start.

Five limits, each with a configured default (``settings.quota_*``, 0 = unlimited) and an optional per-principal
override (``quota_overrides``, set with ``make quota-set``):

* ``concurrent_jobs`` — job runs this caller started that are still live in ``run_broker`` (checked in
  ``run_broker.start_job``, the one way a job's DAG runs);
* ``jobs_per_day`` — top-level jobs owned by the caller created since 00:00 UTC (checked by ``enforce_new_job``
  before every top-level ``INSERT INTO jobs``; a decomposition's components ride on their counted umbrella);
* ``llm_usd_per_day`` / ``llm_usd_per_month`` — ``llm_call_logs.cost_usd`` attributed to the caller (the job's owner,
  else the caller whose request made the call) since 00:00 UTC / the 1st of the month UTC (checked with the job and
  research checks: a caller over budget starts nothing new);
* ``research_per_day`` — research sessions owned by the caller started since 00:00 UTC (``enforce_new_research``,
  before the one ``INSERT INTO research_sessions``).

Over a limit is a 429 naming the limit, its value, the usage and when it resets (``Retry-After`` too). An admin is
exempt while ``quota_admin_exempt`` is on unless an override row names them.

§17.3186 — the defaults are conservative for every non-admin identity (app/config.py says why each number), and the
override row ``EVERYONE`` (``*``) changes them for everyone from the console without editing .env: a principal's
limits are the settings, then the ``*`` row, then its own row. The 429's ``message`` is plain language for the person
who hit it (what they used, when it resets, who can raise it); the exception handler in app/main.py also puts it at
the top level of the body, where the Open WebUI pipelines read an error's text. No caller in context (a scheduler tick,
a crash-resume) is the engine's own work and is not limited. Override rows are cached in-process for
``OVERRIDE_TTL_S`` (refreshed from the async checks and from ``authenticate_request``), so the synchronous
concurrency check reads no DB.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import text

from app.authz import Principal
from app.config import settings
from app.database import async_session
from app.modules import audit as _audit

logger = logging.getLogger("scaffold.quotas")

#: limit name → (settings field, unit, period)
LIMITS: dict[str, tuple[str, str, str]] = {
    "concurrent_jobs": ("quota_concurrent_jobs", "runs", "concurrent"),
    "jobs_per_day": ("quota_jobs_per_day", "jobs", "day"),
    "llm_usd_per_day": ("quota_llm_usd_per_day", "USD", "day"),
    "llm_usd_per_month": ("quota_llm_usd_per_month", "USD", "month"),
    "research_per_day": ("quota_research_per_day", "research runs", "day"),
}
_FLOAT_LIMITS = frozenset({"llm_usd_per_day", "llm_usd_per_month"})

#: §17.3186 — the override row that changes the defaults for everyone (no identity can be "*")
EVERYONE = "*"

OVERRIDE_TTL_S = 30.0
_overrides: dict[str, dict[str, float]] = {}
_overrides_at: float = 0.0


class QuotaExceeded(HTTPException):
    """429 with a body naming the limit, its value, the usage and when it resets; ``message`` is plain language."""

    def __init__(self, limit: str, value: float, used: float, resets_at: Optional[datetime]) -> None:
        when = resets_at.isoformat() if resets_at else None
        msg = plain_message(limit, value, used, resets_at)
        headers = {}
        if resets_at is not None:
            headers["Retry-After"] = str(max(1, int((resets_at - _now()).total_seconds())))
        super().__init__(status_code=status.HTTP_429_TOO_MANY_REQUESTS, headers=headers or None, detail={
            "error": "quota_exceeded", "limit": limit, "limit_value": value, "used": used, "resets_at": when,
            "message": msg,
        })
        self.limit = limit


#: §17.3186 — what each counted limit is, in the words its refusal uses
_WHAT = {
    "jobs_per_day": "new jobs for today",
    "research_per_day": "research runs for today",
    "llm_usd_per_day": "AI model budget for today",
    "llm_usd_per_month": "AI model budget for this month",
}
_ASK = "If you need more, ask the person who runs this engine to raise your limit."


def _in_words(delta: timedelta) -> str:
    mins = max(1, int(delta.total_seconds() // 60))
    if mins < 60:
        return f"{mins} minute{'s' if mins != 1 else ''}"
    hours = int(mins / 60 + 0.5)   # half up (round() is half-to-even: 2.5 h would read "2 hours")
    if hours < 48:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{int(hours / 24 + 0.5)} days"


def plain_message(limit: str, value: float, used: float, resets_at: Optional[datetime],
                  now: Optional[datetime] = None) -> str:
    """§17.3186 — the refusal as the person who hit it reads it: what they used, what the limit is, when it frees up
    and who can raise it. No setting names or status codes, and never the words a model provider's rate limit uses
    ("quota exceeded", "rate limit", "429"): the pipelines turn those into "the AI provider is busy", which this is
    not."""
    if limit == "concurrent_jobs":
        n = int(used)
        return (f"You already have {n} job{'s' if n != 1 else ''} running, and your limit is {int(value)} at a time. "
                f"This one can start when one of them finishes, or cancel one to start this now. {_ASK}")
    what = _WHAT.get(limit, limit)
    if limit in _FLOAT_LIMITS:
        shown = f"You have used ${used:.2f} of your ${value:.2f} {what}"
    else:
        shown = f"You have used {int(used)} of your {int(value)} {what}"
    if resets_at is None:
        return f"{shown}. {_ASK}"
    left = resets_at - (now or _now())
    return (f"{shown}. It resets at {resets_at.strftime('%H:%M')} UTC on {resets_at.strftime('%d %b')} "
            f"(in about {_in_words(left)}). {_ASK}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def period_start(period: str, now: Optional[datetime] = None) -> Optional[datetime]:
    now = now or _now()
    if period == "day":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "month":
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return None


def resets_at(period: str, now: Optional[datetime] = None) -> Optional[datetime]:
    start = period_start(period, now)
    if start is None:
        return None
    if period == "day":
        return start + timedelta(days=1)
    return (start.replace(year=start.year + 1, month=1) if start.month == 12
            else start.replace(month=start.month + 1))


# ── limits ─────────────────────────────────────────────────────────────────
def _coerce(name: str, v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f < 0:
        return None
    return f if name in _FLOAT_LIMITS else float(int(f))


async def refresh_overrides(*, force: bool = False) -> None:
    """Reload every override row (the table is small) when the cache is older than ``OVERRIDE_TTL_S``. Fail-soft: a
    failed read keeps the previous cache."""
    global _overrides, _overrides_at
    if not force and time.monotonic() - _overrides_at < OVERRIDE_TTL_S:
        return
    _overrides_at = time.monotonic()
    try:
        async with async_session() as db:
            rows = (await db.execute(text("SELECT identity, limits FROM quota_overrides"))).all()
    except Exception as exc:
        logger.warning('event="quota_overrides_unreadable" error=%s', str(exc)[:200])
        return
    fresh: dict[str, dict[str, float]] = {}
    for identity, limits in rows:
        if isinstance(limits, dict):
            fresh[str(identity)] = {k: c for k, v in limits.items()
                                    if k in LIMITS and (c := _coerce(k, v)) is not None}
    _overrides = fresh


def limits_for(principal: Principal) -> dict[str, float]:
    """The principal's effective limits (0 = unlimited): the defaults (the settings, then the ``*`` row), then their
    own override row; an admin with no override row is unlimited while ``quota_admin_exempt`` is on."""
    own = _overrides.get(principal.identity)
    if principal.is_admin and settings.quota_admin_exempt and own is None:
        return {name: 0.0 for name in LIMITS}
    out = defaults()
    if own:
        out.update(own)
    return out


# ── usage ──────────────────────────────────────────────────────────────────
def concurrent_runs(identity: str) -> int:
    from app.modules import run_broker
    return run_broker.live_job_runs_by(identity)


async def _count(db, sql: str, identity: str, since: datetime) -> float:
    v = (await db.execute(text(sql), {"who": identity, "since": since})).scalar()
    return float(v or 0)


_SQL = {
    "jobs_per_day": "SELECT count(*) FROM jobs WHERE owner = :who AND created_at >= :since AND parent_job_id IS NULL",
    "research_per_day": "SELECT count(*) FROM research_sessions WHERE owner = :who AND created_at >= :since",
    "llm_usd_per_day": "SELECT COALESCE(sum(cost_usd), 0) FROM llm_call_logs WHERE principal = :who "
                       "AND created_at >= :since",
    "llm_usd_per_month": "SELECT COALESCE(sum(cost_usd), 0) FROM llm_call_logs WHERE principal = :who "
                         "AND created_at >= :since",
}


async def used(db, name: str, identity: str, now: Optional[datetime] = None) -> float:
    if name == "concurrent_jobs":
        return float(concurrent_runs(identity))
    since = period_start(LIMITS[name][2], now)
    if since is None:
        return 0.0
    return await _count(db, _SQL[name], identity, since)


async def usage(db, principal: Principal) -> dict:
    """Every limit with the principal's usage, for ``GET /me/usage``."""
    await refresh_overrides()
    lim = limits_for(principal)
    now = _now()
    out = {}
    for name, (_, unit, period) in LIMITS.items():
        out[name] = {"used": round(await used(db, name, principal.identity, now), 6), "limit": lim[name],
                     "unlimited": lim[name] <= 0, "unit": unit, "period": period,
                     "resets_at": (r.isoformat() if (r := resets_at(period, now)) else None)}
    return {"identity": principal.identity, "role": principal.role,
            "exempt": principal.is_admin and settings.quota_admin_exempt and principal.identity not in _overrides,
            "limits": out}


# ── enforcement ────────────────────────────────────────────────────────────
async def _enforce(db, names: tuple[str, ...], what: str, principal: Optional[Principal]) -> None:
    p = principal or _audit.caller()
    if p is None:
        return
    await refresh_overrides()
    lim = limits_for(p)
    now = _now()
    for name in names:
        cap = lim.get(name, 0.0)
        if cap <= 0:
            continue
        n = await used(db, name, p.identity, now)
        if n >= cap:
            exc = QuotaExceeded(name, cap, n, resets_at(LIMITS[name][2], now))
            logger.warning('event="quota_exceeded" identity=%s limit=%s used=%s cap=%s what=%s',
                           p.identity, name, n, cap, what)
            await _audit.record("quota.exceeded", outcome="refused", principal=p, status_code=429,
                                target_type="quota", target_id=name, detail={"what": what, "used": n, "limit": cap})
            raise exc


async def enforce_new_job(db, principal: Optional[Principal] = None) -> None:
    """Before a top-level ``INSERT INTO jobs``: the caller's jobs today and LLM spend."""
    await _enforce(db, ("jobs_per_day", "llm_usd_per_day", "llm_usd_per_month"), "job", principal)


async def enforce_new_research(db=None, principal: Optional[Principal] = None) -> None:
    """Before ``INSERT INTO research_sessions``: the caller's research runs today and LLM spend. ``db=None`` opens
    a session (the research routes check up front, so a detached or streamed start can still answer 429)."""
    names = ("research_per_day", "llm_usd_per_day", "llm_usd_per_month")
    if db is not None:
        await _enforce(db, names, "research", principal)
        return
    if (principal or _audit.caller()) is None:
        return
    async with async_session() as own:
        await _enforce(own, names, "research", principal)


def response_body(exc: "QuotaExceeded") -> dict:
    """§17.3186 — the 429's JSON body: ``detail`` as before, plus the plain ``message`` at the top level."""
    detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
    return {"detail": detail, "message": detail.get("message")}


def refusal_payload(exc: "QuotaExceeded") -> dict:
    """An SSE ``error`` payload for a quota refusal met inside a stream (the 429 could not be the response)."""
    detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
    return {"message": detail.get("message"), "http_status": 429, "quota": detail}


def enforce_run_start(principal: Optional[Principal] = None) -> None:
    """Synchronous (``run_broker.start_job``): the caller's live job runs against ``concurrent_jobs``."""
    p = principal or _audit.caller()
    if p is None:
        return
    cap = limits_for(p).get("concurrent_jobs", 0.0)
    if cap <= 0:
        return
    n = concurrent_runs(p.identity)
    if n >= cap:
        logger.warning('event="quota_exceeded" identity=%s limit=concurrent_jobs used=%s cap=%s', p.identity, n, cap)
        _audit.record_soon("quota.exceeded", outcome="refused", principal=p, status_code=429, target_type="quota",
                           target_id="concurrent_jobs", detail={"what": "run", "used": n, "limit": cap})
        raise QuotaExceeded("concurrent_jobs", cap, float(n), None)


# ── operator tools (scripts/keyctl.py → make quota-set / quotas / quota-clear; §17.3140 the same functions back
#    the console's Settings → Access → Quotas through app/routers/access.py) ──
async def set_override(identity: str, limits: dict[str, Any], *, actor: str = "operator:keyctl") -> dict:
    """Merge ``limits`` into ``identity``'s override row (a value of None removes that one limit)."""
    identity = (identity or "").strip()
    if not 1 <= len(identity) <= 200:
        raise ValueError("identity is required (a key's owner tag, key:<id>, sso:…, 'admin', or * for everyone)")
    if not limits:
        raise ValueError("nothing to set: pass at least one limit")
    unknown = sorted(set(limits) - set(LIMITS))
    if unknown:
        raise ValueError(f"unknown limit(s): {', '.join(unknown)} (known: {', '.join(LIMITS)})")
    async with async_session() as db:
        row = (await db.execute(text("SELECT limits FROM quota_overrides WHERE identity = :i"),
                                {"i": identity})).first()
        merged = dict(row[0]) if row and isinstance(row[0], dict) else {}
        for k, v in limits.items():
            if v is None:
                merged.pop(k, None)
                continue
            c = _coerce(k, v)
            if c is None:
                raise ValueError(f"{k} must be a number >= 0 (0 = unlimited), got {v!r}")
            merged[k] = c
        await db.execute(text(
            "INSERT INTO quota_overrides (identity, limits, updated_at, updated_by) "
            "VALUES (:i, CAST(:l AS jsonb), now(), :by) "
            "ON CONFLICT (identity) DO UPDATE SET limits = EXCLUDED.limits, updated_at = now(), "
            "updated_by = EXCLUDED.updated_by"
        ), {"i": identity, "l": json.dumps(merged), "by": actor[:200]})
        await db.commit()
    await _audit.record("quota.set", actor=actor, target_type="quota_override", target_id=identity,
                        detail={"limits": merged})
    await refresh_overrides(force=True)
    return merged


async def clear_override(identity: str, *, actor: str = "operator:keyctl") -> bool:
    identity = (identity or "").strip()   # §17.3140 — the trim set_override applies (keyctl and the API alike)
    async with async_session() as db:
        res = await db.execute(text("DELETE FROM quota_overrides WHERE identity = :i"), {"i": identity})
        await db.commit()
    n = int(res.rowcount or 0)
    await _audit.record("quota.clear", actor=actor, outcome="ok" if n else "refused", target_type="quota_override",
                        target_id=identity)
    await refresh_overrides(force=True)
    return bool(n)


async def list_overrides() -> list[dict]:
    async with async_session() as db:
        rows = (await db.execute(text(
            "SELECT identity, limits, updated_at, updated_by FROM quota_overrides ORDER BY identity"
        ))).mappings().all()
    return [dict(r) for r in rows]


def configured_defaults() -> dict[str, float]:
    """The QUOTA_* settings alone (the built-in defaults, or .env)."""
    return {name: float(getattr(settings, field, 0) or 0) for name, (field, _, _) in LIMITS.items()}


def defaults() -> dict[str, float]:
    """§17.3186 — the defaults in force for a non-admin without an own row: the settings, then the ``*`` row."""
    out = configured_defaults()
    out.update(_overrides.get(EVERYONE) or {})
    return out
