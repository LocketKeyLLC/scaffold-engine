"""§17.2910 — ``Idempotency-Key`` for the routes whose retry would create a second job or commit a step twice.

IETF httpapi "The Idempotency-Key HTTP Header Field" semantics, on ``POST /ideate``, ``POST /ideate/start`` and
``POST /assist/{session_id}/submit`` (``IDEMPOTENT_ROUTES``):

* The header is optional. Without it a route behaves exactly as before.
* The first request with a key claims it atomically (``INSERT … ON CONFLICT`` on the primary key
  ``(principal, route, idem_key)`` — no check-then-insert race), runs, and a 2xx result is stored (status + body).
* A repeat with the same key and the same request fingerprint (sha256 of method, path, query and the canonical
  JSON body) gets the stored response back without running again, marked ``Idempotent-Replayed: true``.
* The same key with a different fingerprint → 422.
* A repeat while the first is still running → 409 with ``Retry-After`` (immediately; not a wait — a held request
  would pin a worker for as long as Phase 1 runs). The clients retry a 409 with the same key and read the replay.
* An error (any non-2xx, or an exception) is NOT stored: the claim is released so a retry runs again. A refused
  request committed nothing to replay, and a 5xx is exactly what a retry is for.
* Keys are scoped to the caller (identity + API key id) and the concrete path: another key presenting the same
  value never sees the first one's response.
* A stored response lives ``TTL_SECONDS`` (24 h); after that the key may be reused, and the reaper's sweep
  (``cleanup._run_once`` → ``sweep_idempotency_keys``) deletes the row. An in-flight claim whose process died is
  taken over after ``LEASE_SECONDS``.

Storage is Postgres, not Redis: the claim has to be atomic and must survive a restart between the two attempts (a
retry after an orchestrator restart is the case this exists for), and Redis is optional in this engine (down in the
test lanes, LRU-evicting in production — see the chatmap incident). The claim/finalize/release statements run on
their own short sessions so the route's own session and transaction are untouched.
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Annotated, Any, Awaitable, Callable

from fastapi import Depends, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.authz import Principal, get_principal
from app.database import async_session

logger = logging.getLogger("scaffold")

HEADER = "Idempotency-Key"
REPLAYED_HEADER = "Idempotent-Replayed"
TTL_SECONDS = 24 * 3600
#: an in-flight claim older than this belongs to a process that died (sync /ideate is bounded by the 3600 s
#: client timeout; twice that is safe)
LEASE_SECONDS = 2 * 3600
RETRY_AFTER_SECONDS = 2
MAX_KEY_LEN = 255

#: (method, route template) of every route that honours the header — the gate test checks each declares it.
IDEMPOTENT_ROUTES: tuple[tuple[str, str], ...] = (
    ("POST", "/ideate"),
    ("POST", "/ideate/start"),
    ("POST", "/assist/{session_id}/submit"),
)

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias=HEADER,
        description=(
            "Optional. A client-generated unique value (a UUID) per logical action, reused on retry. A repeat with "
            "the same key and body returns the stored response without running again (Idempotent-Replayed: true); "
            "the same key with a different body is 422; a repeat while the first is still running is 409 with "
            "Retry-After. Scoped to the API key; kept 24 h. Only a 2xx result is stored."
        ),
    ),
]

IN_FLIGHT_DETAIL = "Idempotency-Key {key!r}: the first request with this key is still being processed; retry later"
MISMATCH_DETAIL = "Idempotency-Key {key!r} was already used with a different request body"
BAD_KEY_DETAIL = f"{HEADER} must be 1-{MAX_KEY_LEN} visible ASCII characters"


def principal_scope(principal: Principal) -> str:
    """The caller a key belongs to: identity AND API key id, so two keys never share a response."""
    return f"{principal.identity}|{principal.key_id if principal.key_id is not None else '-'}"


def request_fingerprint(method: str, path: str, query: str, body: bytes) -> str:
    """sha256 over method, path, query and the body — the body canonicalised when it is JSON, so a retry whose
    serializer reorders keys or spacing still matches."""
    try:
        canon = json.dumps(json.loads(body), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    except (ValueError, UnicodeDecodeError):
        canon = body
    h = hashlib.sha256()
    for part in (method.upper().encode(), path.encode(), query.encode(), canon):
        h.update(part)
        h.update(b"\x00")
    return h.hexdigest()


def _valid_key(key: str) -> bool:
    return 0 < len(key) <= MAX_KEY_LEN and all(0x21 <= ord(c) <= 0x7E for c in key)


_CLAIM_SQL = text(
    "INSERT INTO idempotency_keys (principal, route, idem_key, request_hash, claim_id) "
    "VALUES (:p, :r, :k, :h, :c) "
    "ON CONFLICT (principal, route, idem_key) DO UPDATE SET "
    " request_hash = EXCLUDED.request_hash, claim_id = EXCLUDED.claim_id, status_code = NULL, "
    " response_body = NULL, created_at = NOW(), completed_at = NULL "
    "WHERE idempotency_keys.created_at < NOW() - make_interval(secs => :ttl) "
    "   OR (idempotency_keys.status_code IS NULL "
    "       AND idempotency_keys.created_at < NOW() - make_interval(secs => :lease)) "
    "RETURNING claim_id"
)


async def _claim(scope: str, route: str, key: str, fp: str) -> tuple[str | None, Any]:
    """(claim_id, None) when this request owns the key; (None, row) with the existing row otherwise."""
    claim_id = uuid.uuid4().hex
    async with async_session() as db:
        got = (await db.execute(_CLAIM_SQL, {"p": scope, "r": route, "k": key, "h": fp, "c": claim_id,
                                             "ttl": TTL_SECONDS, "lease": LEASE_SECONDS})).scalar()
        await db.commit()
        if got == claim_id:
            return claim_id, None
        row = (await db.execute(text(
            "SELECT request_hash, status_code, response_body FROM idempotency_keys "
            "WHERE principal = :p AND route = :r AND idem_key = :k"), {"p": scope, "r": route, "k": key})).first()
    return None, row


async def _finalize(scope: str, route: str, key: str, claim_id: str, status: int, body: str) -> None:
    async with async_session() as db:
        await db.execute(text(
            "UPDATE idempotency_keys SET status_code = :s, response_body = :b, completed_at = NOW() "
            "WHERE principal = :p AND route = :r AND idem_key = :k AND claim_id = :c"),
            {"s": status, "b": body, "p": scope, "r": route, "k": key, "c": claim_id})
        await db.commit()


async def _release(scope: str, route: str, key: str, claim_id: str) -> None:
    async with async_session() as db:
        await db.execute(text(
            "DELETE FROM idempotency_keys "
            "WHERE principal = :p AND route = :r AND idem_key = :k AND claim_id = :c AND status_code IS NULL"),
            {"p": scope, "r": route, "k": key, "c": claim_id})
        await db.commit()


@dataclass(frozen=True)
class IdempotencyContext:
    """What a keyed request brings: the request (method, path, body), the caller, the key."""

    request: Request
    principal: Principal
    key: str


async def idempotency_context(
    request: Request,
    idempotency_key: IdempotencyKey = None,
    principal: Principal = Depends(get_principal),
) -> IdempotencyContext | None:
    """The route dependency: None without the header. A route declares
    ``idem: IdempotencyContext | None = Depends(idempotency_context)`` — an in-process caller that calls the route
    function directly (assist_turn → assist_submit) passes nothing and gets the unkeyed behaviour."""
    if idempotency_key is None:
        return None
    return IdempotencyContext(request=request, principal=principal, key=idempotency_key)


async def run_idempotent(ctx: Any, handler: Callable[[], Awaitable[Any]]) -> Any:
    """Run ``handler`` under the key's semantics (module docstring). No key (``ctx`` not an
    ``IdempotencyContext`` — None, or the unresolved ``Depends`` default of an in-process call) → ``handler()``."""
    if not isinstance(ctx, IdempotencyContext):
        return await handler()
    request, principal, key = ctx.request, ctx.principal, ctx.key
    if not _valid_key(key):
        raise HTTPException(status_code=400, detail=BAD_KEY_DETAIL)
    scope = principal_scope(principal)
    route = f"{request.method.upper()} {request.url.path}"
    fp = request_fingerprint(request.method, request.url.path, request.url.query, await request.body())
    claim_id, row = await _claim(scope, route, key, fp)
    if claim_id is None:
        if row is None:  # deleted between the claim and the read (released by a failed first try) — not ours
            raise HTTPException(status_code=409, detail=IN_FLIGHT_DETAIL.format(key=key),
                                headers={"Retry-After": str(RETRY_AFTER_SECONDS)})
        if row.request_hash != fp:
            raise HTTPException(status_code=422, detail=MISMATCH_DETAIL.format(key=key))
        if row.status_code is None:
            raise HTTPException(status_code=409, detail=IN_FLIGHT_DETAIL.format(key=key),
                                headers={"Retry-After": str(RETRY_AFTER_SECONDS)})
        logger.info("idempotency_replay route=%s status=%s", route, row.status_code)
        return _json_response(row.response_body, row.status_code, replayed=True)
    try:
        result = await handler()
    except BaseException:
        await _release_quietly(scope, route, key, claim_id)
        raise
    if isinstance(result, JSONResponse) or not hasattr(result, "status_code"):
        status = getattr(result, "status_code", 200)
        body = (result.body.decode() if isinstance(result, JSONResponse) else
                json.dumps(jsonable_encoder(result), ensure_ascii=False, allow_nan=False, separators=(",", ":")))
        if 200 <= status < 300:
            await _finalize(scope, route, key, claim_id, status, body)
            return _json_response(body, status, replayed=False)
    # a non-JSON response or a non-2xx one: nothing to replay
    await _release_quietly(scope, route, key, claim_id)
    return result


async def _release_quietly(scope: str, route: str, key: str, claim_id: str) -> None:
    try:
        await _release(scope, route, key, claim_id)
    except Exception:  # noqa: BLE001 — the lease takes the claim over later; the original outcome stands
        logger.warning("idempotency_release_failed route=%s", route, exc_info=True)


def _json_response(body: str, status: int, *, replayed: bool) -> Response:
    """The stored bytes as they are: the first answer and every replay are byte-identical."""
    return Response(content=body.encode(), status_code=status, media_type="application/json",
                    headers={REPLAYED_HEADER: "true"} if replayed else None)


async def sweep_idempotency_keys(db: AsyncSession) -> int:
    """Delete keys older than ``TTL_SECONDS`` (finished or a dead claim). Called from the reaper sweep."""
    res = await db.execute(text(
        "DELETE FROM idempotency_keys WHERE created_at < NOW() - make_interval(secs => :ttl)"),
        {"ttl": TTL_SECONDS})
    await db.commit()
    n = int(getattr(res, "rowcount", 0) or 0)
    if n:
        logger.info("idempotency_keys_swept deleted=%d", n)
    return n
