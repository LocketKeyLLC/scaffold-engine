"""§17.3030–3032 — the audit log: one append-only ``audit_events`` table, written through ONE helper (``record``).

Two writers feed it, both through ``record``:

* **Every state-changing request**, structurally. Each API router is built with ``route_class=AuditedRoute``; the
  route wraps its handler so every non-GET/HEAD/OPTIONS request writes one row with the caller (identity, role,
  key id, On-Behalf-Of service, SSO session reference), source address, route template, path ids, status code and
  outcome — including a refusal raised by a dependency (401/403/404/429) or a crash (500). A router built without
  it is caught by tests/test_audit_log_17_3030.py, which walks every route of the live app (and of the mounted
  /v1 app) and fails on a mutating route that is not an ``AuditedRoute`` and not in ``UNAUDITED_ROUTES``.
* **Domain events** where the route alone does not say enough or there is no route: a key minted or revoked by
  keyctl, an SSO login (a GET callback) or mapping, an On-Behalf-Of mapping, a model change set or its undo, a
  secret stored, deleted, revealed or read for a run (its NAME only, never the value), a run decision (and whether it
  approved a parked run, i.e. overrode the destructive-step gate), an MCP tool that changes state, auth successes
  (one per principal + credential + address per window) and failures (aggregated per address per window).

The table refuses UPDATE and every DELETE but the retention sweep's (migration 0022's trigger). A write failure is
logged at WARNING and counted (``write_failures``), never raised: an audit outage must not take the API down, and
the counter plus the log line make the outage visible.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import text

from app.authz import ADMIN_PRINCIPAL, Principal
from app.config import settings
from app.database import async_session

logger = logging.getLogger("scaffold.audit")

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: the caller of the request (or task) in flight: set by ``app.auth.authenticate_request`` on success. The cost
#: attribution (``llm_call_logs.principal``) and the quota checks read it; tasks started by the request inherit it.
current_principal: ContextVar[Optional[Principal]] = ContextVar("scaffold_current_principal", default=None)

#: mutating routes deliberately NOT written by ``AuditedRoute``, as ``"METHOD /template": reason``. Empty: every
#: mutating route is audited. An entry needs a reason a reviewer can check.
UNAUDITED_ROUTES: dict[str, str] = {}

#: mounted sub-apps and how their mutations are audited (the gate test fails on a mount not listed here)
AUDITED_MOUNTS: dict[str, str] = {
    "/ui": "static SPA assets: GET only",
    "/v1": "a FastAPI app whose router uses AuditedRoute (walked by the gate test)",
    "/mcp": "app.mcp_server._caller records every state-changing tool (MCP_READ_TOOLS are the reads)",
    # §17.3049 — a delivered paper lab mounts its static assets at runtime (paper_serve_static_asset_under.install);
    # a StaticFiles mount answers GET/HEAD only. It was missing here, so the gate failed whenever a test earlier in
    # the same process had installed it (CI shard order).
    "/labs/paper/static": "the paper lab's static assets (StaticFiles): GET only",
}

#: §17.3030 — path parameter → target type, for the ``target_type`` column (others: the parameter name minus ``_id``)
_TARGET_TYPES = {"job_id": "job", "session_id": "session", "run_id": "research_run", "spec_id": "spec",
                 "schedule_id": "schedule", "proposal_id": "model_proposal", "node_key": "step",
                 "provider": "model_provider", "role": "model_role", "name": "name", "recipe_id": "recipe",
                 "chat_id": "chat"}

#: detail keys never written, whatever a caller passes (a value must never reach the log)
_SECRET_KEYS = ("value", "secret", "password", "token", "api_key", "key_value", "raw_key", "authorization")

write_failures = 0
_MAX_DETAIL_CHARS = 4000


# ── who / where ────────────────────────────────────────────────────────────
def bind_principal(principal: Principal) -> None:
    """Make ``principal`` the current caller for this request's context (and every task it starts)."""
    current_principal.set(principal)


def caller() -> Optional[Principal]:
    return current_principal.get()


def _request_id() -> Optional[str]:
    try:
        import structlog
        rid = structlog.contextvars.get_contextvars().get("request_id")
        return str(rid)[:64] if rid else None
    except Exception:
        return None


def client_ip(request: Any) -> Optional[str]:
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    return str(host)[:64] if host else None


def _principal_of(request: Any) -> Optional[Principal]:
    state = getattr(request, "state", None)
    p = getattr(state, "principal", None) if state is not None else None
    if isinstance(p, Principal):
        return p
    if settings.scaffold_auth_disabled:
        return ADMIN_PRINCIPAL
    return None


def _clean_detail(detail: Optional[dict]) -> dict:
    if not detail:
        return {}
    out: dict = {}
    for k, v in detail.items():
        key = str(k)[:64]
        if any(s in key.lower() for s in _SECRET_KEYS):
            continue
        out[key] = v
    raw = json.dumps(out, default=str)
    if len(raw) > _MAX_DETAIL_CHARS:
        return {"truncated": raw[:_MAX_DETAIL_CHARS]}
    return json.loads(raw)


def outcome_for_status(status_code: int) -> str:
    if status_code >= 500:
        return "error"
    if status_code in (401, 403):
        return "denied"
    if status_code >= 400:
        return "refused"
    return "ok"


# ── THE writer ─────────────────────────────────────────────────────────────
_INSERT = text(
    "INSERT INTO audit_events (action, outcome, actor, role, key_id, via_service, session_ref, source_ip, method, "
    "route, status_code, target_type, target_id, request_id, detail) VALUES (:action, :outcome, :actor, :role, "
    ":key_id, :via_service, :session_ref, :source_ip, :method, :route, :status_code, :target_type, :target_id, "
    ":request_id, CAST(:detail AS jsonb))"
)


def event_row(action: str, *, outcome: str = "ok", principal: Optional[Principal] = None, request: Any = None,
              actor: Optional[str] = None, target_type: Optional[str] = None, target_id: Any = None,
              status_code: Optional[int] = None, route: Optional[str] = None, method: Optional[str] = None,
              source_ip: Optional[str] = None, detail: Optional[dict] = None) -> dict:
    """The bind parameters of one ``audit_events`` row (pure: what ``record`` writes)."""
    if outcome not in ("ok", "denied", "refused", "error"):
        outcome = "error"
    p = principal or (_principal_of(request) if request is not None else None) or current_principal.get()
    return {
        "action": action[:200],
        "outcome": outcome,
        "actor": (actor or (p.identity if p else None)),
        "role": p.role if p else None,
        "key_id": p.key_id if p else None,
        "via_service": p.via_service if p else None,
        "session_ref": getattr(p, "session_ref", None) if p else None,
        "source_ip": source_ip or (client_ip(request) if request is not None else None),
        "method": method or (getattr(request, "method", None) if request is not None else None),
        "route": route,
        "status_code": status_code,
        "target_type": target_type,
        "target_id": None if target_id is None else str(target_id)[:200],
        "request_id": _request_id(),
        "detail": json.dumps(_clean_detail(detail), default=str),
    }


async def write_row(row: dict) -> bool:
    """Insert one row on its own short-lived session (never the caller's: a rolled-back caller must still leave its
    refusal on record). False — logged and counted — when it could not be written."""
    global write_failures
    if not settings.audit_enabled:
        return False
    try:
        async with async_session() as db:
            await db.execute(_INSERT, row)
            await db.commit()
        return True
    except Exception as exc:
        write_failures += 1
        logger.warning('event="audit_write_failed" action=%s failures=%d error=%s', row.get("action"),
                       write_failures, str(exc)[:200])
        return False


async def record(action: str, **kw: Any) -> bool:
    """THE audit helper: write one event. Keyword arguments as ``event_row``. Never raises."""
    try:
        row = event_row(action, **kw)
    except Exception:
        logger.warning('event="audit_row_failed" action=%s', action, exc_info=True)
        return False
    return await write_row(row)


_pending: set[asyncio.Task] = set()


def record_soon(action: str, **kw: Any) -> None:
    """``record`` from synchronous code: scheduled on the running loop (kept referenced until done). The row is
    built NOW, so it carries this context's caller and request id."""
    try:
        row = event_row(action, **kw)
        loop = asyncio.get_running_loop()
    except Exception:
        return
    task = loop.create_task(write_row(row))
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain() -> None:
    """Wait for every ``record_soon`` write (tests; shutdown).

    §17.3530 — finished tasks are dropped HERE, not left to their done-callback: that callback is only scheduled
    (``call_soon``) when a task finishes, and awaiting a ``gather`` of already-finished tasks never yields to the
    loop, so a drain entered in that window spun forever on ``while _pending`` (CI 2026-12-23: a finished
    ``write_row`` task, ``result=True``, still pending after 900 s)."""
    while True:
        _pending.difference_update([t for t in _pending if t.done()])
        if not _pending:
            return
        await asyncio.gather(*list(_pending), return_exceptions=True)


# ── the structural writer: every mutating route ────────────────────────────
def _target_of(path_params: dict) -> tuple[Optional[str], Optional[str]]:
    if not path_params:
        return None, None
    for name in list(path_params):
        if name.endswith("_id") or name in _TARGET_TYPES:
            return _TARGET_TYPES.get(name, name.removesuffix("_id")), str(path_params[name])
    name = next(iter(path_params))
    return _TARGET_TYPES.get(name, name), str(path_params[name])


def route_action(method: str, template: str) -> str:
    return f"http:{method} {template}"


async def record_request(request: Request, template: str, status_code: int) -> None:
    root = request.scope.get("root_path") or ""
    route = f"{root}{template}" if root and not template.startswith(root) else template
    params = dict(request.path_params or {})
    target_type, target_id = _target_of(params)
    detail = {"params": params} if len(params) > 1 else None
    await record(route_action(request.method, route), outcome=outcome_for_status(status_code), request=request,
                 route=route, status_code=status_code, target_type=target_type, target_id=target_id,
                 detail=detail)


class AuditedRoute(APIRoute):
    """An ``APIRoute`` whose non-safe requests each write one ``audit_events`` row with the outcome — the handler's
    status, a dependency's refusal or a crash. Every API router is built with ``route_class=AuditedRoute``."""

    def get_route_handler(self) -> Callable:
        inner = super().get_route_handler()
        # FastAPI builds an included router's handler under the inclusion's context (its prefix applied); read the
        # template from there when it is set, else the route's own
        try:
            from fastapi.routing import _effective_route_context_var  # type: ignore[attr-defined]
            ctx = _effective_route_context_var.get(None)
        except (ImportError, LookupError):
            ctx = None
        template = (getattr(ctx, "path_format", "") or getattr(ctx, "path", "") or self.path_format) \
            if ctx is not None else self.path_format

        async def audited(request: Request):
            if request.method in SAFE_METHODS:
                return await inner(request)
            try:
                response = await inner(request)
            except HTTPException as exc:
                await record_request(request, template, exc.status_code)
                raise
            except RequestValidationError:
                await record_request(request, template, 422)
                raise
            except Exception:
                await record_request(request, template, 500)
                raise
            await record_request(request, template, getattr(response, "status_code", 200))
            return response

        return audited


# ── auth events (rate-limited) ─────────────────────────────────────────────
_success_seen: dict[tuple, float] = {}
#: (source_ip, reason) → [window_started_at, suppressed_count, last_path]
_failures: dict[tuple, list] = {}
_MAX_TRACKED = 10000


def _prune(d: dict, older_than: float, stamp: Callable[[Any], float]) -> None:
    if len(d) <= _MAX_TRACKED:
        return
    for k in [k for k, v in d.items() if stamp(v) < older_than]:
        d.pop(k, None)


def note_auth_success(request: Any, principal: Principal) -> None:
    """One ``auth.success`` row per principal + credential + address per ``audit_auth_success_window_secs``."""
    window = settings.audit_auth_success_window_secs
    now = time.monotonic()
    key = (principal.identity, principal.key_id, principal.via_service, getattr(principal, "session_ref", None),
           client_ip(request))
    last = _success_seen.get(key)
    if last is not None and now - last < window:
        return
    _success_seen[key] = now
    _prune(_success_seen, now - window, lambda v: v)
    record_soon("auth.success", principal=principal, request=request,
                route=getattr(getattr(request, "url", None), "path", None),
                detail={"credential": _credential_kind(principal)})


def _credential_kind(p: Principal) -> str:
    if getattr(p, "session_ref", None):
        return "sso_session"
    if p.via_service:
        return "on_behalf_of"
    if p.key_id is not None:
        return "scoped_key"
    return "master_key"


def note_auth_failure(request: Any, reason: str) -> None:
    """A refused credential. The first per address + reason in a window is written at once; the rest of that window
    are counted and written as ONE row when the next failure after the window (or ``flush_auth_failures``) comes."""
    window = settings.audit_auth_failure_window_secs
    now = time.monotonic()
    ip = client_ip(request)
    path = getattr(getattr(request, "url", None), "path", None)
    key = (ip, reason)
    slot = _failures.get(key)
    if slot is not None and now - slot[0] < window:
        slot[1] += 1
        slot[2] = path
        return
    if slot is not None and slot[1]:
        _write_failure_rollup(key, slot, window)
    _failures[key] = [now, 0, path]
    _prune(_failures, now - window, lambda v: v[0])
    record_soon("auth.failure", outcome="denied", principal=None, actor=None, request=request, route=path,
                status_code=401, detail={"reason": reason, "count": 1})


def _write_failure_rollup(key: tuple, slot: list, window: int) -> None:
    ip, reason = key
    record_soon("auth.failure", outcome="denied", actor=None, source_ip=ip, route=slot[2], status_code=401,
                detail={"reason": reason, "count": slot[1], "aggregated": True, "window_secs": window})


def flush_auth_failures(*, force: bool = False) -> int:
    """Write the counted failures of every closed window (every window with ``force``). Returns rows written."""
    window = settings.audit_auth_failure_window_secs
    now = time.monotonic()
    n = 0
    for key, slot in list(_failures.items()):
        if force or now - slot[0] >= window:
            if slot[1]:
                _write_failure_rollup(key, slot, window)
                n += 1
            _failures.pop(key, None)
    return n


# ── read side ──────────────────────────────────────────────────────────────
def encode_cursor(at: datetime, row_id: int) -> str:
    return f"{at.astimezone(timezone.utc).isoformat()}|{row_id}"


def decode_cursor(raw: str) -> tuple[datetime, int]:
    at_s, _, id_s = (raw or "").rpartition("|")
    try:
        return datetime.fromisoformat(at_s), int(id_s)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid cursor") from exc


#: one static statement: an unset filter is a NULL parameter that matches every row
_QUERY = text(
    "SELECT id, at, action, outcome, actor, role, key_id, via_service, session_ref, source_ip, method, route, "
    "status_code, target_type, target_id, request_id, detail FROM audit_events WHERE "
    "(CAST(:actor AS text) IS NULL OR actor = :actor) "
    "AND (CAST(:action AS text) IS NULL OR starts_with(action, :action)) "
    "AND (CAST(:target AS text) IS NULL OR target_id = :target) "
    "AND (CAST(:outcome AS text) IS NULL OR outcome = :outcome) "
    "AND (CAST(:since AS timestamptz) IS NULL OR at >= :since) "
    "AND (CAST(:until AS timestamptz) IS NULL OR at < :until) "
    "AND (CAST(:c_at AS timestamptz) IS NULL OR (at, id) < (CAST(:c_at AS timestamptz), CAST(:c_id AS bigint))) "
    "ORDER BY at DESC, id DESC LIMIT :lim"
)


async def query(db, *, actor: Optional[str] = None, action: Optional[str] = None, target: Optional[str] = None,
                outcome: Optional[str] = None, since: Optional[datetime] = None, until: Optional[datetime] = None,
                cursor: Optional[str] = None, limit: int = 50) -> dict:
    """Newest first. ``action`` matches as a prefix (``key.``, ``http:POST /jobs``); ``target`` the target id.
    Returns ``{"events": [...], "next_cursor": str | None}`` (keyset paging on (at, id))."""
    c_at, c_id = decode_cursor(cursor) if cursor else (None, None)
    params: dict[str, Any] = {"lim": limit + 1, "actor": actor or None, "action": action or None,
                              "target": target or None, "outcome": outcome or None, "since": since,
                              "until": until, "c_at": c_at, "c_id": c_id}
    rows = (await db.execute(_QUERY, params)).mappings().all()
    events = [dict(r) for r in rows[:limit]]
    next_cursor = encode_cursor(events[-1]["at"], events[-1]["id"]) if len(rows) > limit and events else None
    return {"events": events, "next_cursor": next_cursor}


async def sweep(db) -> int:
    """Delete rows older than ``audit_retention_days`` (0 = keep forever) — the one DELETE the table allows, enabled
    for this transaction only."""
    days = int(settings.audit_retention_days or 0)
    if days <= 0:
        return 0
    await db.execute(text("SELECT set_config('scaffold.audit_sweep', 'on', true)"))
    res = await db.execute(text("DELETE FROM audit_events WHERE at < now() - make_interval(days => :d)"), {"d": days})
    await db.commit()
    n = int(getattr(res, "rowcount", 0) or 0)
    if n:
        logger.info('event="audit_swept" deleted=%d older_than_days=%d', n, days)
    return n
