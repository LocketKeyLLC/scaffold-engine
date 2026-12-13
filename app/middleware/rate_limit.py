"""§17.2604 — per-key rate and concurrency limits on the routes that spend model calls.

§17.97 deferred rate limiting because the engine was "single-operator, loopback-only". It is not any more:
MULTI_USER_ENABLED is on live (§17.807/810) and docker-compose.lan.yml exists, so one ``role=user`` key looping
POST /optimize or /route drove model calls billed to the operator's provider accounts and competed with the
operator's jobs for the same quota.

One app-level dependency (``limit_expensive``, installed beside ``require_api_key`` in app/main.py) is the
chokepoint: it reads the matched route's METHOD + path TEMPLATE and, when that is in ``EXPENSIVE``, applies

* a token bucket per principal (``rate_limit_expensive_per_minute``, burst = the same number) → 429 +
  ``Retry-After`` when empty;
* an in-flight cap per principal (``rate_limit_expensive_concurrent_per_key``) → 429 while that many of its
  expensive requests are still running (a streaming route holds its slot until the stream ends);
* for the routes that create a job (``JOB_CREATING``), an active-job cap per owner
  (``rate_limit_active_jobs_per_owner``) read from the jobs table.

In-process (single-node deploy: one orchestrator process, no new dependency). Admin principals are exempt —
the operator's own work is never throttled by a guard written for the keys they hand out. A setting of 0
turns that limit off.
"""
from __future__ import annotations

import math
import time
from typing import AsyncIterator

from fastapi import HTTPException, Request
from sqlalchemy import text

from app.authz import ADMIN_PRINCIPAL, Principal
from app.config import settings

#: (METHOD, route path template) of every route whose request makes model calls (or starts work that does).
#: An allow-list: a new expensive route is throttled only once it is listed — the inventory test fails CI for an
#: LLM-calling route left out.
EXPENSIVE: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/optimize"), ("POST", "/route"), ("POST", "/rag"), ("POST", "/gt"), ("POST", "/gt/search"),
    ("POST", "/research"), ("POST", "/research/start"), ("POST", "/research/runs"),
    ("POST", "/research/runs/reply"), ("POST", "/research/reply"), ("POST", "/research/pdf"),
    ("POST", "/ideate"), ("POST", "/ideate/start"), ("POST", "/ideate/revise"), ("POST", "/ideate/confirm"),
    ("POST", "/decompose"), ("POST", "/execute"), ("POST", "/exec/retry"),
    ("POST", "/jobs/{job_id}/advance"),
    ("POST", "/design"), ("POST", "/design/{job_id}/advance"),
    ("POST", "/specs/{spec_id}/topology-select"),
    ("POST", "/topology-selections/{topology_selection_id}/size"),
})

#: routes that create a new job (the active-job cap applies)
JOB_CREATING: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/ideate"), ("POST", "/ideate/start"), ("POST", "/decompose"), ("POST", "/design"),
})

#: statuses in which a job is still being worked on (counted by the active-job cap)
ACTIVE_JOB_STATUSES = ("refining", "researching", "planning", "executing", "running",
                       "assisted_executing", "assisted_running", "aggregating")

_buckets: dict[str, tuple[float, float]] = {}       # identity → (tokens, last refill at)
_inflight: dict[str, int] = {}
# No lock: the bucket and in-flight updates below never await, so on the one event loop they are atomic.


def reset() -> None:
    """Forget every bucket and in-flight count (tests; a settings change)."""
    _buckets.clear()
    _inflight.clear()


def _too_many(why: str, retry_after: int) -> HTTPException:
    return HTTPException(status_code=429, detail={"error": why, "retry_after_s": retry_after},
                         headers={"Retry-After": str(retry_after)})


def take_token(identity: str, per_minute: int, now: float | None = None) -> int:
    """Take one token from ``identity``'s bucket. Returns 0 when taken, else the whole seconds until one is."""
    now = time.monotonic() if now is None else now
    rate = per_minute / 60.0
    tokens, at = _buckets.get(identity, (float(per_minute), now))
    tokens = min(float(per_minute), tokens + (now - at) * rate)
    if tokens >= 1.0:
        _buckets[identity] = (tokens - 1.0, now)
        return 0
    _buckets[identity] = (tokens, now)
    return max(1, math.ceil((1.0 - tokens) / rate))


async def _active_jobs(owner: str) -> int:
    from app.database import async_session
    async with async_session() as db:
        return int((await db.execute(text(
            "SELECT count(*) FROM jobs WHERE owner = :o AND status = ANY(:st)"),
            {"o": owner, "st": list(ACTIVE_JOB_STATUSES)})).scalar() or 0)


def _route_key(request: Request) -> tuple[str, str] | None:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return (request.method, path) if path else None


async def limit_expensive(request: Request) -> AsyncIterator[None]:
    """App-level dependency: the per-key limits for ``EXPENSIVE`` routes (a no-op everywhere else)."""
    key = _route_key(request)
    principal: Principal = getattr(request.state, "principal", ADMIN_PRINCIPAL)
    if key not in EXPENSIVE or principal.is_admin:
        yield
        return
    who = principal.identity
    per_minute = int(settings.rate_limit_expensive_per_minute)
    if per_minute:
        wait = take_token(who, per_minute)
        if wait:
            raise _too_many(f"rate limit: at most {per_minute} model-calling requests a minute per key", wait)
    cap = int(settings.rate_limit_expensive_concurrent_per_key)
    if cap and _inflight.get(who, 0) >= cap:
        raise _too_many(f"at most {cap} model-calling requests at once per key -- wait for one to finish", 5)
    _inflight[who] = _inflight.get(who, 0) + 1
    try:
        jobs_cap = int(settings.rate_limit_active_jobs_per_owner)
        if jobs_cap and key in JOB_CREATING and await _active_jobs(who) >= jobs_cap:
            raise _too_many(f"at most {jobs_cap} jobs in progress per owner -- finish or cancel one first", 30)
        yield
    finally:
        n = _inflight.get(who, 1) - 1
        if n > 0:
            _inflight[who] = n
        else:
            _inflight.pop(who, None)
