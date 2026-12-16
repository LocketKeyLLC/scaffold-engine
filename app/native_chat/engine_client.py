"""In-process client for the engine's own HTTP endpoints (§17.790).

Native chat handlers reach the engine through an ``httpx.ASGITransport`` bound to
the FastAPI app rather than re-implementing each endpoint's query/render logic or
opening a real socket back to :8000. This reuses every existing route (jobs,
status, research, delete, …) with its real DB handling and response shape, runs
in-process on the same event loop (no deadlock — unlike a *sync* loopback, see the
``web_loopback_needs_sync_def`` gotcha), and re-runs auth so the surface stays gated.

§17.3010 — the loopback authenticates as the CALLER, not as the engine: the /v1
handler binds the credentials its own request presented (``bind_caller``: the
key, plus ``X-Scaffold-On-Behalf-Of`` when a service key is acting for a user)
and every in-process request carries them, so the route it reaches scopes rows
to the caller's owner and refuses a user key on admin-only routes. Nothing bound
means no credential is sent (fail closed: the engine answers 401 unless auth is
disabled) — it used to send the master key, which made every /v1 caller admin.
§17.3020 — a browser signed in with SSO presents no key: its session cookie (and,
for a write, its X-CSRF-Token) is bound instead and forwarded the same way.

The client is built lazily on first use — ``app.main`` is imported at call time,
never at module load, so there is no import cycle (this module is imported while
``app.main`` is still constructing the app).
"""
from __future__ import annotations

import logging
from contextvars import ContextVar, Token
from typing import Any, AsyncIterator

import httpx

from app.modules.on_behalf_of import HEADER as _OBO_HEADER
from app.modules.sso import CSRF_HEADER as _CSRF_HEADER
from app.modules.sso import SESSION_COOKIE as _SESSION_COOKIE

logger = logging.getLogger("scaffold.native_chat")

_client: httpx.AsyncClient | None = None

#: §17.3010 — the credentials of the request this turn serves: (key, on-behalf-of user or None, SSO session or None)
_caller: ContextVar[tuple[str, str | None, tuple[str, str | None] | None] | None] = ContextVar(
    "native_chat_caller", default=None)


def bind_caller(key: str, on_behalf_of: str | None = None,
                session: tuple[str, str | None] | None = None) -> Token:
    """Make every in-process request in this context authenticate as the caller (its key, and the front-door user a
    service key is acting for — or, §17.3020, its SSO ``(session token, CSRF token)`` when it presented no key).
    Returns the token for ``reset_caller``."""
    return _caller.set((key or "", on_behalf_of or None, session if session and session[0] else None))


def reset_caller(token: Token) -> None:
    _caller.reset(token)


def _caller_headers() -> dict[str, str]:
    """The auth headers of the bound caller; empty when none is bound (fail closed — never the engine's own key)."""
    bound = _caller.get()
    if bound is None:
        return {}
    key, obo, session = bound
    headers = {"X-API-Key": key} if key else {}
    if obo:
        headers[_OBO_HEADER] = obo
    if not key and session is not None:
        token, csrf = session
        headers["Cookie"] = f"{_SESSION_COOKIE}={token}"
        if csrf:
            headers[_CSRF_HEADER] = csrf
    return headers


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        from app.main import app as engine_app

        _client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=engine_app),
            base_url="http://engine",
            timeout=httpx.Timeout(3600.0, connect=10.0),
        )
    return _client


async def get_json(path: str, *, params: dict[str, Any] | None = None) -> tuple[int, Any]:
    """GET ``path`` in-process. Returns ``(status_code, parsed_json_or_text)``."""
    resp = await _get_client().get(path, params=params, headers=_caller_headers())
    return resp.status_code, _body(resp)


async def request_json(
    method: str, path: str, *, json: Any | None = None, params: dict[str, Any] | None = None
) -> tuple[int, Any]:
    """Arbitrary in-process request. Returns ``(status_code, parsed_body)``."""
    resp = await _get_client().request(method, path, json=json, params=params, headers=_caller_headers())
    return resp.status_code, _body(resp)


async def stream_sse(
    path: str, *, json: Any | None = None
) -> AsyncIterator[tuple[str, Any]]:
    """POST ``path`` and yield ``(event, data)`` from its SSE stream.

    ``data`` is JSON-parsed when possible. Mirrors the engine's SSE wire format
    (``event: <name>\\n`` / ``data: <json>\\n\\n``); keepalive comment lines are
    skipped. Used to relay long-running endpoints (research, execute) as chat text.
    """
    import json as _json

    async with _get_client().stream("POST", path, json=json, headers=_caller_headers()) as resp:
        if resp.status_code != 200:
            body = await resp.aread()
            yield "error", {"detail": f"HTTP {resp.status_code}: {body[:200].decode('utf-8', 'replace')}"}
            return
        event = "message"
        async for line in resp.aiter_lines():
            if not line:
                event = "message"
                continue
            if line.startswith(":"):
                continue  # keepalive comment
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                raw = line[len("data:"):].strip()
                try:
                    data = _json.loads(raw)
                except ValueError:
                    data = raw
                yield event, data


def _body(resp: httpx.Response) -> Any:
    ct = resp.headers.get("content-type", "")
    if "application/json" in ct:
        try:
            return resp.json()
        except ValueError:
            return resp.text
    return resp.text


async def aclose() -> None:
    """Close the shared client (test teardown / shutdown)."""
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
