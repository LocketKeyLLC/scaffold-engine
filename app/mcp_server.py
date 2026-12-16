"""Expose the Scaffold Engine itself as an MCP server (§17.772, producer side).

One ``MCPServer`` instance publishes the engine's high-value capabilities as
MCP tools. It is served two ways:

  * **Streamable HTTP**, mounted at ``/mcp`` on the main orchestrator (gated by
    ``settings.mcp_server_enabled``, guarded by X-API-Key). See ``main.py``.
  * **stdio**, via ``python -m app.mcp_server`` — for desktop MCP clients that
    launch a subprocess (e.g. ``docker exec -i scaffold-orchestrator python -m
    app.mcp_server``). Always available (exec-gated, not flag-gated).

Tool handlers call the engine's internal module functions **directly** — never
via a loopback HTTP request. Under the single-worker uvicorn model a mounted
in-process tool that looped back to ``:8000`` would deadlock the event loop
(the §web-loopback lesson); calling the functions directly also skips a
redundant round of auth + serialization.

Long-running work (run_job, research) is spawned as a background task and the
tool returns immediately with an id to poll — a single MCP tool call can't
block for the minutes/hours a full build takes.

§17.3011 — every tool acts as its CALLER. The /mcp guard resolves the presented
key through ``app.auth.authenticate_request`` (the chokepoint every API route
uses: master key, scoped keys, service key + On-Behalf-Of) and leaves the
Principal on the request; each tool reads it with ``_caller(ctx, name)``, which
also enforces the tool's level in ``TOOL_ACCESS`` (``user`` = any caller, rows
owner-scoped in the tool; ``admin`` = admin principals only; a tool missing from
the table is refused). stdio runs as the admin principal (exec into the
container is operator access) unless ``SCAFFOLD_MCP_KEY`` names a key to act as.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from typing import Any, Literal
from uuid import UUID

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import text

from app.authz import ADMIN_PRINCIPAL, Principal, can_access
from app.config import settings
from app.database import async_session
from app.modules import audit as _audit

logger = logging.getLogger("scaffold.mcp")

SERVER_VERSION = "1.0.0"

mcp = MCPServer(
    name="scaffold-engine",
    version=SERVER_VERSION,
    instructions=(
        "Scaffold Engine — a self-hosted DAG orchestration engine for multi-step "
        "LLM workflows. Use `ideate` to turn an idea into a feasibility-checked "
        "job, `run_job` to execute it (research → DAG → run) in the background, "
        "and `job_status`/`job_results` to track and collect output. `rag_query` "
        "searches the ingested knowledge corpus; `research` runs autonomous web "
        "research."
    ),
)

# Strong refs to detached background tasks so they are not GC'd mid-flight.
_BG_TASKS: set[asyncio.Task] = set()


def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


def _valid_uuid(job_id: str) -> UUID | None:
    try:
        return UUID(job_id)
    except (ValueError, AttributeError, TypeError):
        return None


# ---------------------------------------------------------------------------
# §17.3011 — who is calling, and may they call this tool
# ---------------------------------------------------------------------------
ACCESS_USER = "user"
ACCESS_ADMIN = "admin"

#: Every published tool's level. ``user``: any authenticated caller — the tool scopes every row it reads or writes to
#: the caller's owner (admins see all), like the HTTP route it mirrors. ``admin``: refused for a non-admin, like the
#: route's ``require_admin``. A tool missing here is treated as admin-only (fail closed); a test keeps this table and
#: the registered tools equal.
TOOL_ACCESS: dict[str, str] = {
    "ideate": ACCESS_USER,             # POST /ideate — the job is stamped with the caller as owner
    "run_job": ACCESS_USER,            # POST /jobs/{id}/advance — the caller's own job only
    "job_status": ACCESS_USER,         # GET /exec/status/{id} — owner-scoped
    "job_results": ACCESS_USER,        # GET /exec/nodes/{id} — owner-scoped
    "list_jobs": ACCESS_USER,          # GET /jobs — owner-scoped
    "rag_query": ACCESS_USER,          # POST /rag — the shared corpus, open to every key
    "research": ACCESS_USER,           # POST /research/start — the session is stamped with the caller as owner
    "research_sessions": ACCESS_USER,  # GET /research/sessions — owner-scoped
    "model_changes": ACCESS_ADMIN,     # GET /models/changes — require_admin
}

#: The principal of a transport with no HTTP request (stdio, an in-process ``Client(mcp)``); set by ``main()``.
_local_principal: Principal = ADMIN_PRINCIPAL


def set_local_principal(principal: Principal) -> None:
    """The principal tools act as when the call did not arrive over HTTP (stdio / in-process)."""
    global _local_principal
    _local_principal = principal


def _request_principal(ctx: Context | None) -> Principal:
    """The caller of this tool call. Over HTTP it is the Principal the /mcp guard attached to the request; a request
    without one is refused (fail closed — the guard always attaches one, so this is a mount that skipped it). With no
    HTTP request (stdio / in-process) it is ``_local_principal``."""
    request = None
    if ctx is not None:
        try:
            request = ctx.request_context.request
        except ValueError:          # no request context: called outside a session
            request = None
    if request is None:
        return _local_principal
    principal = getattr(getattr(request, "state", None), "principal", None)
    if not isinstance(principal, Principal):
        raise ToolError("Unauthenticated: no caller on this MCP request")
    return principal


#: §17.3030 — the tools that only read. Every other tool (and any tool added later) changes state and is written to
#: the audit log by ``_caller``, refused or not.
MCP_READ_TOOLS: frozenset[str] = frozenset({
    "job_status", "job_results", "list_jobs", "rag_query", "research_sessions", "model_changes",
})


def _caller(ctx: Context | None, tool: str) -> Principal:
    """The caller, after checking the tool's level in ``TOOL_ACCESS`` (unknown tool → admin-only).

    §17.3030 — the caller becomes this tool call's context principal (the tool runs in the MCP session's task, not
    the HTTP request's, so the cost attribution and the quota checks would not see it otherwise), and a tool that
    changes state is written to the audit log."""
    principal = _request_principal(ctx)
    _audit.bind_principal(principal)
    if TOOL_ACCESS.get(tool, ACCESS_ADMIN) != ACCESS_USER and not principal.is_admin:
        if tool not in MCP_READ_TOOLS:
            _audit.record_soon(f"mcp.tool:{tool}", outcome="denied", principal=principal, route="/mcp",
                               method="POST", status_code=403)
        raise ToolError(f"Admin privileges required for the {tool} tool")
    if tool not in MCP_READ_TOOLS:
        _audit.record_soon(f"mcp.tool:{tool}", principal=principal, route="/mcp", method="POST")
    return principal


def _owner_param(principal: Principal) -> str | None:
    """The ``:owner`` bind of the tools' static ``(CAST(:owner AS text) IS NULL OR owner = :owner)`` predicate: None
    (no restriction) for an admin, the identity for anyone else — ``authz.owner_filter``'s rule without SQL building."""
    return None if principal.is_admin else principal.identity


async def _visible_job(db, principal: Principal, job_id: str) -> bool:
    """May ``principal`` see this job? A missing job and another user's job answer alike (no existence leak)."""
    row = (await db.execute(text("SELECT owner FROM jobs WHERE id = :id"), {"id": job_id})).first()
    return row is not None and can_access(principal, row[0])


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
@mcp.tool()
async def ideate(idea: str, domain: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
    """Turn a raw idea into a refined brief + feasibility assessment, creating a
    job that halts awaiting confirmation. Returns the job_id and the assessment;
    call `run_job(job_id)` to execute it."""
    principal = _caller(ctx, "ideate")
    from app.modules.ideation_workflow import analyze_and_confirm, get_ideation_slot_sem

    async with get_ideation_slot_sem():
        async with async_session() as db:
            result = await analyze_and_confirm(idea, db, domain=domain, owner=principal.identity)
    return result if isinstance(result, dict) else {"result": str(result)}


@mcp.tool()
async def run_job(job_id: str, ctx: Context | None = None) -> dict[str, Any]:
    """Execute a confirmed job end-to-end in the background: Phase-2 research →
    DAG generation → node execution. Returns immediately; poll `job_status`."""
    principal = _caller(ctx, "run_job")
    if _valid_uuid(job_id) is None:
        return {"error": "job_id must be a valid UUID", "job_id": job_id}
    async with async_session() as db:
        if not await _visible_job(db, principal, job_id):
            return {"error": f"job not found: {job_id}"}

    async def _drive() -> None:
        from app.modules.dag_generator import generate_dag
        from app.modules import run_broker
        from app.modules.ideation_workflow import research_and_compile

        try:
            async with async_session() as db:
                r = await research_and_compile(job_id, db)
            if isinstance(r, dict) and r.get("error"):
                logger.error("mcp_run_job: research failed job=%s err=%s", job_id, r["error"])
                return
            async with async_session() as db:
                r = await generate_dag(job_id, db)
            if isinstance(r, dict) and r.get("error"):
                logger.error("mcp_run_job: dag failed job=%s err=%s", job_id, r["error"])
                return
            # §17.2130 — through the broker, so the run is cancellable and attachable like any other.
            await run_broker.run_job(job_id)
            logger.info("mcp_run_job: completed job=%s", job_id)
        except Exception:
            logger.exception("mcp_run_job: background run failed job=%s", job_id)

    _spawn(_drive())
    return {
        "job_id": job_id,
        "status": "running",
        "note": "Job is executing in the background. Poll job_status(job_id).",
    }


@mcp.tool()
async def job_status(job_id: str, ctx: Context | None = None) -> dict[str, Any]:
    """Execution state for a job: overall status plus per-node status counts."""
    principal = _caller(ctx, "job_status")
    uid = _valid_uuid(job_id)
    if uid is None:
        return {"error": "job_id must be a valid UUID", "job_id": job_id}
    from app.modules.execution_handler import execution_status

    async with async_session() as db:
        if not await _visible_job(db, principal, job_id):
            return {"error": f"job not found: {job_id}"}
        return await execution_status(uid, db)


@mcp.tool()
async def job_results(job_id: str, ctx: Context | None = None) -> dict[str, Any]:
    """The compiled deliverable for a job plus each node's output text."""
    principal = _caller(ctx, "job_results")
    uid = _valid_uuid(job_id)
    if uid is None:
        return {"error": "job_id must be a valid UUID", "job_id": job_id}
    from app.modules.execution_handler import node_outputs

    async with async_session() as db:
        row = (await db.execute(
            text(
                "SELECT title, status, deliverable_kind, compiled_output "
                "FROM jobs WHERE id = :id AND (CAST(:owner AS text) IS NULL OR owner = :owner)"
            ),
            {"id": job_id, "owner": _owner_param(principal)},
        )).mappings().first()
        if not row:
            return {"error": f"job not found: {job_id}"}
        nodes = await node_outputs(uid, db)
    return {
        "job_id": job_id,
        "title": row["title"],
        "status": row["status"],
        "deliverable_kind": row["deliverable_kind"],
        "compiled_output": row["compiled_output"],
        "nodes": nodes.get("nodes") if isinstance(nodes, dict) else nodes,
    }


@mcp.tool()
async def list_jobs(limit: int = 20, status: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
    """List recent jobs (id, title, status, timestamps), newest first. Optionally
    filter by status (e.g. 'completed', 'executing', 'awaiting_confirmation')."""
    principal = _caller(ctx, "list_jobs")
    limit = max(1, min(int(limit), 100))
    sql = text(
        "SELECT id, title, status, job_type, created_at, completed_at FROM jobs "
        "WHERE (CAST(:owner AS text) IS NULL OR owner = :owner) AND (CAST(:st AS text) IS NULL OR status = :st) "
        "ORDER BY created_at DESC LIMIT :lim"
    )
    params = {"lim": limit, "owner": _owner_param(principal), "st": status or None}
    async with async_session() as db:
        rows = (await db.execute(sql, params)).mappings().all()
    return {
        "count": len(rows),
        "jobs": [
            {
                "id": str(r["id"]),
                "title": r["title"],
                "status": r["status"],
                "job_type": r["job_type"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
            }
            for r in rows
        ],
    }


@mcp.tool()
async def rag_query(
    query: str, top_k: int = 8, domain: str | None = None, ctx: Context | None = None
) -> dict[str, Any]:
    """Search the ingested knowledge corpus (embed → vector+keyword → rerank)
    and return the top matching passages."""
    _caller(ctx, "rag_query")
    from app.modules.rag_pipeline import query_rag

    result = await query_rag(query, top_k=max(1, min(int(top_k), 50)), domain=domain)
    return dict(result) if isinstance(result, dict) else {"result": result}


@mcp.tool()
async def research(
    topic: str, depth: Literal["shallow", "medium", "deep"] = "medium", domain: str | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Start autonomous web research on a topic (decompose → search → extract →
    ingest → iterate) in the background. Returns immediately; use
    `research_sessions` to find the resulting session and its status."""
    principal = _caller(ctx, "research")
    from app.modules.quotas import QuotaExceeded, enforce_new_research
    from app.modules.research_agent import run_research

    try:
        await enforce_new_research(None, principal)          # §17.3033 — over quota: say so now
    except QuotaExceeded as exc:
        raise ToolError(exc.detail["message"] if isinstance(exc.detail, dict) else str(exc.detail)) from exc

    async def _drive() -> None:
        try:
            async for _ in run_research(topic=topic, depth=depth, domain=domain, owner=principal.identity):
                pass
        except Exception:
            logger.exception("mcp_research: background run failed topic=%s", topic)

    _spawn(_drive())
    return {
        "status": "researching",
        "topic": topic,
        "note": "Research is running in the background. Use research_sessions() to track it.",
    }


@mcp.tool()
async def research_sessions(limit: int = 10, ctx: Context | None = None) -> dict[str, Any]:
    """List recent autonomous-research sessions (topic, status, coverage), newest
    first — the way to locate a session started by `research`."""
    principal = _caller(ctx, "research_sessions")
    limit = max(1, min(int(limit), 50))
    async with async_session() as db:
        rows = (await db.execute(
            text(
                "SELECT id, topic, status, depth, coverage_pct, "
                "total_entries_ingested, created_at, completed_at "
                "FROM research_sessions WHERE (CAST(:owner AS text) IS NULL OR owner = :owner) "
                "ORDER BY created_at DESC LIMIT :lim"
            ),
            {"lim": limit, "owner": _owner_param(principal)},
        )).mappings().all()
    return {
        "count": len(rows),
        "sessions": [
            {
                "id": str(r["id"]),
                "topic": r["topic"],
                "status": r["status"],
                "depth": r["depth"],
                "coverage_pct": r["coverage_pct"],
                "entries_ingested": r["total_entries_ingested"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
            }
            for r in rows
        ],
    }


@mcp.tool()
async def model_changes(limit: int = 20, ctx: Context | None = None) -> dict[str, Any]:
    """Admin only. Recent model change-sets (which role moved to which model, who, when), newest first — the
    MCP twin of GET /models/changes."""
    _caller(ctx, "model_changes")
    from app.modules import model_overrides

    async with async_session() as db:
        return {"changes": await model_overrides.list_change_sets(db, max(1, min(int(limit), 200)))}


# ---------------------------------------------------------------------------
# HTTP mount plumbing (used by main.py)
# ---------------------------------------------------------------------------
def _build_streamable_http_app():
    """One Starlette app for the Streamable-HTTP transport, with its OWN
    session manager (the SDK makes a new one on every call).

    ``streamable_http_path='/'`` so that mounting the app under ``/mcp`` serves
    the endpoint at ``/mcp`` (the SDK default ``/mcp`` would double to
    ``/mcp/mcp``). ``transport_security`` allows the reverse-proxy/bridge hosts
    the engine is reached by — the endpoint is already X-API-Key gated, so the
    SDK's DNS-rebinding host allowlist would otherwise reject legitimate
    non-localhost Host headers with a 421."""
    from mcp.server.transport_security import TransportSecuritySettings

    return mcp.streamable_http_app(
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )


# §17.2037 (#182) — `StreamableHTTPSessionManager.run()` is once-per-instance.
# The mount used to hold the ONE manager made at import, so a second lifespan
# entry (every `with TestClient(app)` after the first; §17.808 only kept it
# from crashing startup) left /mcp with no running manager behind it. Each
# `session_manager_context()` now builds a fresh transport app, and the mount
# forwards to whichever one is live.
_live_app = None


class _LiveStreamableHTTPApp:
    """The ASGI app mounted at ``/mcp``: forwards to the transport app whose
    session manager the current lifespan is running."""

    async def __call__(self, scope, receive, send):
        target = _live_app
        if target is None:
            if scope["type"] == "http":
                await send({"type": "http.response.start", "status": 503,
                            "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body",
                            "body": b"MCP session manager is not running"})
            return
        await target(scope, receive, send)


def streamable_http_app():
    """The ASGI app to mount at ``/mcp``. Its session manager is started (and
    rebuilt) by ``session_manager_context()`` in the parent app's lifespan."""
    return _LiveStreamableHTTPApp()


def live_session_manager():
    """The session manager behind the mount right now, or None outside a
    lifespan."""
    return None if _live_app is None else mcp.session_manager


@contextlib.asynccontextmanager
async def session_manager_context():
    """Run a FRESH Streamable-HTTP session manager for the life of the parent
    app and point the mount at it. Enter it around the orchestrator's lifespan
    ``yield`` when ``settings.mcp_server_enabled``."""
    global _live_app
    built = _build_streamable_http_app()
    async with mcp.session_manager.run():
        _live_app = built
        try:
            yield
        finally:
            if _live_app is built:
                _live_app = None


class ApiKeyASGIGuard:
    """ASGI middleware authenticating every request to the mounted MCP app.

    A mounted sub-app does NOT inherit the parent FastAPI's route dependencies,
    so the engine's global ``require_api_key`` gate does not cover ``/mcp``.
    This wrapper reinstates it through the SAME chokepoint
    (``app.auth.authenticate_request``): ``X-API-Key`` or ``Authorization:
    Bearer`` carrying the master key, a scoped key (multi-user) or a service key
    with ``X-Scaffold-On-Behalf-Of``. The resolved Principal is left on the
    request (``scope["state"]``), where every tool reads it (``_caller``) to
    scope rows to the caller and refuse admin-only tools to a user.

    §17.3011 — it used to compare against the master key only (and the tools
    ran unscoped), so MCP was admin-only by construction.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # The MCP transport is HTTP only: refuse anything else rather than pass it through unauthenticated.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        from fastapi import HTTPException
        from starlette.requests import Request

        from app import auth

        request = Request(scope)
        if settings.scaffold_auth_disabled:
            request.state.principal = ADMIN_PRINCIPAL
            await self.app(scope, receive, send)
            return
        key = auth.presented_key(request.headers.get("authorization"), request.headers.get("x-api-key"))
        try:
            # §17.3020 — no key: a signed-in SSO browser's session cookie (None while SSO is off)
            ok = await auth.authenticate_request(request, key)
        except HTTPException as exc:      # a malformed On-Behalf-Of user → 400; a session write without CSRF → 403
            await _send_error(send, exc.status_code, str(exc.detail))
            return
        if ok:
            await self.app(scope, receive, send)
            return
        await _send_error(send, 401, "Invalid or missing API key")


async def _send_error(send, status_code: int, detail: str) -> None:
    import json

    body = json.dumps({"detail": detail}).encode()
    await send({
        "type": "http.response.start",
        "status": status_code,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": body})


# ---------------------------------------------------------------------------
# stdio entrypoint — `python -m app.mcp_server`
# ---------------------------------------------------------------------------
async def resolve_stdio_principal(environ=None) -> Principal:
    """§17.3011 — who a stdio session acts as. ``SCAFFOLD_MCP_KEY`` names a key to act as, resolved by the same
    ``app.auth.principal_for_key`` as every HTTP surface (``SCAFFOLD_MCP_ON_BEHALF_OF`` for a service key's user).
    Unset, the session is the admin principal: running ``python -m app.mcp_server`` inside the container already
    holds every credential the container has. A key that authenticates as nobody is an error, never a fallback."""
    env = os.environ if environ is None else environ
    key = (env.get("SCAFFOLD_MCP_KEY") or "").strip()
    if not key:
        return ADMIN_PRINCIPAL
    from app import auth

    obo = (env.get("SCAFFOLD_MCP_ON_BEHALF_OF") or "").strip() or None
    principal = await auth.principal_for_key(key, on_behalf_of=obo, method="STDIO", path="/mcp/stdio")
    if principal is None:
        raise SystemExit("SCAFFOLD_MCP_KEY does not authenticate (wrong, revoked, or multi-user mode is off)")
    return principal


def main() -> None:
    import anyio

    logging.basicConfig(level=logging.INFO)

    async def _run() -> None:
        principal = await resolve_stdio_principal()
        set_local_principal(principal)
        logger.info("scaffold-engine MCP server starting on stdio as %s (%s)", principal.identity, principal.role)
        await mcp.run_stdio_async()

    anyio.run(_run)


if __name__ == "__main__":
    main()
