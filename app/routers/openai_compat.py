"""Native OpenAI-compatible surface — ``/v1/*`` (§17.788).

Mounted as a **sub-app** in ``app/main.py`` (``app.mount("/v1", openai_app)``), so
it bypasses the parent app's global ``Depends(require_api_key)`` and carries its
own :func:`app.auth.require_openai_key` guard (Bearer OR X-API-Key; §17.3010 any
key the API accepts — master, scoped, service + On-Behalf-Of). Errors are
rendered as the OpenAI ``{"error": {...}}`` envelope that stock OpenAI SDKs
expect. Mounting (rather than ``include_router``) also keeps these routes out of
the main OpenAPI snapshot — the OpenAI contract is a separate surface.

Phase 0 (this file): the wire protocol end-to-end. ``POST /v1/chat/completions``
is a thin passthrough to ``model_router`` (role ``model_general``), streaming or
not; ``GET /v1/models`` advertises the single ``scaffold-engine`` model. The
native dispatcher (triage, NL routing, /go auto-chain) replaces the passthrough
in later phases — see ``docs/native_openai_surface_plan.md``.
"""
from __future__ import annotations

import json
import logging

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import model_router, native_chat, openai_schemas as oai
from app.auth import require_openai_key
from app.modules.audit import AuditedRoute
from app.authz import get_principal
from app.config import settings
from app.modules import on_behalf_of as _obo
from app.modules import sso as _sso
from app.native_chat import engine_client as _ec

logger = logging.getLogger("scaffold")

# Sub-app: docs/openapi disabled — this surface is the OpenAI contract, not ours.
openai_app = FastAPI(
    title="Scaffold Engine — OpenAI-compatible surface",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
# §17.3030 — every mutating /v1 request is audited (AuditedRoute)
openai_app.router.route_class = AuditedRoute

_SSE_HEADERS = {"X-Accel-Buffering": "no", "Cache-Control": "no-cache"}


def _error_envelope(status_code: int, message: str, err_type: str, code: str | None) -> JSONResponse:
    """Render an OpenAI-shaped error body: ``{"error": {message, type, code}}``."""
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": err_type, "code": code}},
    )


@openai_app.exception_handler(StarletteHTTPException)
async def _http_exc_handler(request: Request, exc: StarletteHTTPException):
    err_type = "invalid_request_error" if exc.status_code < 500 else "api_error"
    if exc.status_code == 401:
        err_type = "authentication_error"
    return _error_envelope(exc.status_code, str(exc.detail), err_type, None)


@openai_app.exception_handler(RequestValidationError)
async def _validation_exc_handler(request: Request, exc: RequestValidationError):
    return _error_envelope(400, str(exc.errors()), "invalid_request_error", None)


@openai_app.get("/models")
async def list_models(_: str = Depends(require_openai_key)) -> oai.ModelList:
    """Advertise the engine as a single OpenAI-selectable model."""
    return oai.model_list(settings.native_openai_model_id)


def _caller(request: Request, key: str) -> tuple[str, str | None, tuple[str, str | None] | None]:
    """§17.3010 — the credentials the turn's in-process engine calls must carry: the caller's own key, plus the
    front-door user when the key is a service key acting On-Behalf-Of one (``via_service`` is set only then; any
    other key's header was ignored by auth and is not forwarded). §17.3020 — no key: the caller is a browser
    signed in with SSO, so its session cookie and X-CSRF-Token are what the loopback carries."""
    principal = get_principal(request)
    session = None
    if not key:
        token = request.cookies.get(_sso.SESSION_COOKIE)
        session = (token, request.headers.get(_sso.CSRF_HEADER)) if token else None
    return key, (_obo.presented(request.headers) if principal.via_service else None), session


async def _as_caller(caller: tuple[str, str | None, tuple[str, str | None] | None], agen):
    """Re-bind the caller inside the response's streaming task: StreamingResponse iterates in a task whose context
    is copied after the handler returned (and reset its binding)."""
    _ec.bind_caller(*caller)
    async for piece in agen:
        yield piece


@openai_app.post("/chat/completions")
async def chat_completions(
    body: oai.ChatCompletionRequest,
    request: Request,
    key: str = Depends(require_openai_key),
):
    """OpenAI ``chat.completions`` — native dispatch.

    A plain message is first routed through ``native_chat.route`` (NL command
    routing + confirm-cards, §17.790); when that handles the turn its rendered
    text is streamed as the completion. Otherwise the turn falls through to the
    ``model_general`` passthrough (Phase 3 replaces the passthrough with triage).
    Honors ``stream``.
    """
    router_messages = oai.to_router_messages(body.messages)
    temperature = body.resolved_temperature(0.7)
    max_tokens = body.resolved_max_tokens(4096)
    completion_id = oai.new_completion_id()
    model_id = body.model or settings.native_openai_model_id
    caller = _caller(request, key)

    token = _ec.bind_caller(*caller)
    try:
        route_gen = await native_chat.route(router_messages)

        if body.stream:
            text_agen = route_gen if route_gen is not None else _passthrough_text(
                router_messages, temperature, max_tokens
            )
            return StreamingResponse(
                _frame_text(_as_caller(caller, text_agen), completion_id, model_id),
                media_type="text/event-stream",
                headers=_SSE_HEADERS,
            )

        # Non-stream. A handled command has no meaningful token usage (synthetic
        # zeros); the passthrough reports the model's real usage.
        if route_gen is not None:
            parts = [piece async for piece in route_gen]
            return oai.completion_response(
                completion_id=completion_id, model=model_id, content="".join(parts),
            )
    finally:
        _ec.reset_caller(token)

    resp = await model_router.chat(
        router_messages, role="model_general",
        temperature=temperature, max_tokens=max_tokens,
    )
    if not resp.success:
        return _error_envelope(
            502, resp.error or "generation failed", "api_error", "generation_failed"
        )
    return oai.completion_response(
        completion_id=completion_id,
        model=model_id,
        content=resp.text,
        prompt_tokens=resp.tokens_prompt,
        completion_tokens=resp.tokens_completion,
    )


async def _frame_text(text_agen, completion_id, model_id):
    """Wrap an async iterator of text pieces in OpenAI ``chat.completion.chunk``
    SSE frames: assistant role delta, content deltas, terminal
    ``finish_reason:"stop"``, then ``data: [DONE]``. A mid-stream error is
    surfaced as a final content delta (status is already committed)."""
    def _frame(delta, finish_reason=None) -> str:
        return "data: " + json.dumps(
            oai.chunk(
                completion_id=completion_id,
                model=model_id,
                delta=delta,
                finish_reason=finish_reason,
            )
        ) + "\n\n"

    yield _frame({"role": "assistant"})
    try:
        async for piece in text_agen:
            if piece:
                yield _frame({"content": piece})
    except Exception as exc:  # pragma: no cover - defensive; status already sent
        logger.warning('event="openai_stream_error" error=%s', exc)
        yield _frame({"content": f"\n\n[stream error: {exc}]"})
    yield _frame({}, finish_reason="stop")
    yield "data: [DONE]\n\n"


async def _passthrough_text(messages, temperature, max_tokens):
    """Text pieces from the model_general passthrough (fallback when no command
    matched). Phase 3 replaces this with conversational triage."""
    async for piece in model_router.stream_chat(
        messages, role="model_general", temperature=temperature, max_tokens=max_tokens
    ):
        yield piece
