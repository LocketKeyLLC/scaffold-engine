"""Scaffold Engine — Model router.

Ollama dispatch with:
  - Timeout handling (cloud vs local)
  - Retry cascade (3x same model → fallback swap)
  - Performance metric capture (for Step 9 middleware)

Step 7 of 23-step build plan.

Sprint E refactor: ``ModelResponse`` is now defined in
``app.providers.base`` and re-exported here so existing imports keep
working. Concrete provider classes live in ``app.providers.*``;
``OllamaProvider`` delegates back into this module so tests that
``patch.object(model_router, "_call_ollama", ...)`` keep intercepting
all dispatch paths — including those reached through the provider
abstraction. The provider abstraction is what later sprints (E.7+)
use to route per-role calls to non-Ollama backends.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Optional

import httpx

from app.config import settings
from app.utils import cut_reply as _cut_reply
from app.utils import think_policy as _think_policy
from app.providers.base import ModelResponse, Tool, ToolCall

if TYPE_CHECKING:  # §17.1059 — annotation-only; the runtime import lives in the provider seam
    from app.providers.base import LLMProvider
from app.utils.llm_parsing import (
    parse_json_array, parse_json_object, parse_json_object_for_schema, parse_tool_call_text,
)
from app.utils.tool_call_args import read_tool_args
from app.utils.exc_text import describe_exc  # §17.2084

logger = logging.getLogger("scaffold.router")

# ---------------------------------------------------------------------------
# Ollama HTTP client — delegates to the shared pool in app.utils.http_clients
# (initialized eagerly at app lifespan startup; closed by close_clients()).
# ---------------------------------------------------------------------------


def _get_client() -> httpx.AsyncClient:
    """Return the shared Ollama AsyncClient.

    Kept as a thin wrapper rather than importing ``get_ollama_client``
    everywhere so existing tests that ``patch.object(model_router,
    "_get_client", return_value=...)`` continue to work without
    modification.
    """
    from app.utils.http_clients import get_ollama_client
    return get_ollama_client()


async def close_client() -> None:
    """No-op retained for backward compatibility.

    The Ollama client is owned by ``app.utils.http_clients`` and is
    closed by its ``close_clients()`` shutdown hook. This function is
    preserved so existing callers in main.py's lifespan don't break;
    new code should rely on ``close_clients()`` directly.
    """
    return None

# ---------------------------------------------------------------------------
# Cloud model detection
# ---------------------------------------------------------------------------

CLOUD_MODELS = frozenset({
    settings.model_cloud_heavy,
    settings.model_cloud_alt,
})


def _is_cloud(model: str) -> bool:
    # §17.596 — Ollama cloud tags use BOTH suffix forms: "-cloud"
    # (qwen3.5:397b-cloud) and ":cloud" (kimi-k2.7-code:cloud,
    # qwen3-coder-next:cloud, the shipped coder/verifier/extract roles). Match
    # both so cloud roles get cloud_timeout instead of the ~30-min local_timeout
    # that aborts genuinely slow cloud calls early.
    return (
        model in CLOUD_MODELS
        or model.endswith("-cloud")
        or model.endswith(":cloud")
    )

def _timeout_for(model: str) -> int:
    return settings.cloud_timeout if _is_cloud(model) else settings.local_timeout


def _model_lacks_native_tools(model: str) -> bool:
    """§17.547 — True if ``model`` is known not to emit native ``tool_calls``.

    Ollama's ``supports_native_tools`` flag is provider-wide, but tool-call
    support is really per-model: qwen3.5 thinking models return their answer in
    content/thinking and never populate ``message.tool_calls``, yielding a 100%
    tool-call miss. ``tool_call`` routes these through the JSON-coaxing fallback
    instead. Substring match (case-insensitive) on ``settings.tool_call_coax_models``.
    """
    m = (model or "").lower()
    return any(sub.lower() in m for sub in settings.tool_call_coax_models)


def _smart_fallback(model: str, default_fallback: str) -> str:
    """Map non-existent models to appropriate fallbacks."""
    model_lower = model.lower()
    # Code-related models → coder
    if any(x in model_lower for x in ["code", "coder", "codegen"]):
        return settings.model_coder
    return default_fallback


async def _registered_cloud_tag(model: str, resp: "ModelResponse") -> bool:
    """§17.1623 — True when ``model`` is a cloud tag the daemon reported as not
    found and the engine has just pulled it (worth one more call). Fail-soft."""
    from app.modules.cloud_role_tags import ensure_cloud_role_tags, is_cloud_tag
    if not is_cloud_tag(model) or "not found" not in (resp.error or ""):
        return False
    try:
        return model in (await ensure_cloud_role_tags(tags={model}))["pulled"]
    except Exception as exc:
        logger.warning("cloud_role_tag_ensure_failed: tag=%s err=%s", model, describe_exc(exc))
        return False


# ---------------------------------------------------------------------------
# Core dispatch
# ---------------------------------------------------------------------------

async def post_to_pool(endpoint: str, payload: dict[str, Any], model: str, timeout: float) -> "httpx.Response":
    """§17.1727 — POST one Ollama call to the pool member chosen for ``model`` (``ollama_pool``); a member that
    refuses the connection is set aside and the next holder is tried. With no pool this is one POST to
    ``ollama_base_url``, as it always was. Raises what the last attempt raised."""
    from app.modules import ollama_pool
    client = _get_client()
    order = await ollama_pool.candidates(model)
    for i, base in enumerate(order):
        try:
            async with ollama_pool.held(base):
                return await client.post(f"{base}{endpoint}", json=payload, timeout=timeout)
        except Exception as exc:
            if i + 1 < len(order) and ollama_pool.is_connect_error(exc):
                ollama_pool.on_connect_error(base, exc)
                continue
            raise
    raise RuntimeError("ollama pool: no server to call")  # unreachable: candidates() always names the primary


async def _call_ollama(
    endpoint: str,
    payload: dict[str, Any],
    model: str,
    timeout: int,
) -> ModelResponse:
    """Single Ollama API call. Returns ModelResponse regardless of outcome."""
    start = time.monotonic()
    try:
        resp = await post_to_pool(endpoint, payload, model, timeout)
        elapsed_ms = int((time.monotonic() - start) * 1000)

        if resp.status_code != 200:
            return ModelResponse(
                model=model,
                success=False,
                error=f"HTTP {resp.status_code}: {resp.text[:200]}",
                total_duration_ms=elapsed_ms,
                provider="ollama",
            )

        data = resp.json()
        # Extract text from the response format
        text = (
            data.get("response")            # /api/generate
            or data.get("message", {}).get("content", "")  # /api/chat
            or ""
        )

        # Extract performance metrics from Ollama response
        tokens_prompt = data.get("prompt_eval_count")
        tokens_completion = data.get("eval_count")
        # Ollama reports durations in nanoseconds
        ttft_ns = data.get("prompt_eval_duration")
        ttft_ms = int(ttft_ns / 1_000_000) if ttft_ns else None
        eval_duration_ns = data.get("eval_duration")
        tps = None
        if tokens_completion and eval_duration_ns and eval_duration_ns > 0:
            tps = round(tokens_completion / (eval_duration_ns / 1e9), 2)

        return ModelResponse(
            text=text.strip(),
            model=model,
            success=True,
            ttft_ms=ttft_ms,
            total_duration_ms=elapsed_ms,
            tokens_prompt=tokens_prompt,
            tokens_completion=tokens_completion,
            tokens_per_sec=tps,
            provider="ollama",
            raw=data,
            )

    except httpx.TimeoutException:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        return ModelResponse(
            model=model,
            success=False,
            error=f"Timeout after {timeout}s",
            total_duration_ms=elapsed_ms,
            provider="ollama",
        )
    except Exception as e:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        return ModelResponse(
            model=model,
            success=False,
            error=str(e),
            total_duration_ms=elapsed_ms,
            provider="ollama",
        )


# ---------------------------------------------------------------------------
# Retry + fallback wrapper
# ---------------------------------------------------------------------------

# HTTP status codes worth retrying. Everything else (auth, validation, 404)
# won't recover by waiting — bail to fallback immediately.
# 529 = Anthropic "overloaded_error" (returned on hosted-API brownouts); it is
# transient and retryable just like 429/5xx (§17.610).
_RETRYABLE_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504, 529})

# Extracts the HTTP status from an error string. Matches both the Ollama path's
# "HTTP 429: ..." and the provider-prefixed "openai HTTP 429: ..." /
# "anthropic HTTP 529: ..." forms (§17.610), so cloud errors classify correctly.
_HTTP_CODE_RE = re.compile(r"HTTP (\d{3})")

#: §17.1889 — a 429 that names the ACCOUNT'S usage limit ("you have reached your weekly usage limit", "quota
#: exceeded") is not a brownout: no retry clears it, and the fallback is a local CPU model that cannot draw what a
#: cloud model was asked for. Live (5b4880c0 T5, 2026-10-31 12:49 UTC): three 429s, then "Falling back from
#: deepseek-v4-pro:cloud → qwen3.5:latest" and a 30-minute CPU draw nobody asked for, until the operator cancelled.
_QUOTA_RE = re.compile(r"usage limit|quota", re.I)
QUOTA_PREFIX = "the model account's usage limit is reached"


#: §17.2190 — monotonic time of the last usage-limit refusal in this process (0 = never). Read by work that is
#: optional (the assist guide pre-write) so it never spends the last of an account's quota.
_LAST_QUOTA_HIT: float = 0.0


def _note_quota_refusal(resp: ModelResponse, model: str, fallback: str | None) -> ModelResponse:
    """§17.1889/§17.2190 — the account's usage limit refused a call: no retry clears it, and a CPU fallback drawing
    in a cloud model's place is a silent, week-long degradation. Say it once, where the run and the operator look,
    and arm ``quota_hit_recently``. §17.2562 — shared by BOTH retry paths: the provider path (every tool_call and
    every hosted provider) returned on a quota 429 without arming the gate or naming the limit."""
    global _LAST_QUOTA_HIT
    if not (resp.error or "").startswith(QUOTA_PREFIX):
        resp.error = (f"{QUOTA_PREFIX} ({model}): {resp.error} -- the run stops rather than falling back to "
                      f"{fallback or 'nothing'}; add credits or wait for the limit to reset, then press Run again")
    logger.error("model_quota_exhausted model=%s fallback_skipped=%s", model, fallback)
    _LAST_QUOTA_HIT = time.monotonic()   # §17.2190
    from app.utils.progress import turn_note
    turn_note(f"The model call to {model} was refused: {QUOTA_PREFIX}. Nothing is being drawn on the local "
              f"model in its place.")
    return resp


def quota_hit_recently(window_s: float) -> bool:
    """§17.2190 — whether a model call was refused for the account's usage limit in the last ``window_s``."""
    return bool(_LAST_QUOTA_HIT) and (time.monotonic() - _LAST_QUOTA_HIT) < window_s


def quota_exhausted(error: str | None) -> bool:
    """§17.1889 — whether a model error names the account's usage limit (a 429 no retry or fallback can clear)."""
    e = error or ""
    return e.startswith(QUOTA_PREFIX) or bool(_HTTP_CODE_RE.search(e) and "429" in e and _QUOTA_RE.search(e))

# Full-jitter exponential backoff: sleep ∈ [0, min(BASE * 2^attempt, CAP)].
# Base 0.5s / cap 8s gives windows of [0,0.5], [0,1], [0,2], [0,4], [0,8] —
# enough to ride out an Ollama brownout without piling on, and the 0-floor
# decorrelates concurrent retries (AWS "full jitter" pattern).
_BACKOFF_BASE_SEC = 0.5
_BACKOFF_CAP_SEC = 8.0


def _short_error(err: str | None) -> str:
    """'HTTP 500' / 'timeout' / the first 60 chars — a status line, not a stack."""
    e = (err or "").strip()
    m = re.match(r"(HTTP \d{3})", e)
    if m:
        return m.group(1)
    return (e[:60] + "…") if len(e) > 60 else (e or "no detail")


def _classify_failure(resp: ModelResponse) -> str:
    """Return ``'retry'`` for transient failures, ``'fail_fast'`` for
    deterministic ones.

    Transient: timeouts, 5xx, 429, connection-class exceptions (RST,
    ECONNREFUSED, DNS) — these can recover on a second attempt.
    Deterministic: 4xx other than 408/425/429 — auth, validation, missing
    model. Retrying the same primary just delays the inevitable fallback.
    """
    err = resp.error or ""
    if err.startswith("Timeout"):
        return "retry"
    m = _HTTP_CODE_RE.search(err)
    if m:
        code = int(m.group(1))
        if code == 429 and _QUOTA_RE.search(err):
            return "quota"                                  # §17.1889 -- the account, not the moment
        return "retry" if code in _RETRYABLE_HTTP_CODES else "fail_fast"
    # Generic exception path (httpx connect errors, RST, DNS, etc.) — and
    # unparseable HTTP strings — are almost always transient, so retry.
    return "retry"


def _backoff_seconds(attempt: int) -> float:
    """Full-jitter exponential backoff. ``attempt`` is 0-indexed: 0 is the
    delay *after* the first failed call, before the second call."""
    capped = min(_BACKOFF_BASE_SEC * (2 ** attempt), _BACKOFF_CAP_SEC)
    return random.uniform(0.0, capped)  # noqa: S311 — retry jitter, not a secret


async def _sleep_for_attempt(attempt: int) -> None:
    """Coroutine wrapper around the backoff sleep so tests can patch it."""
    await asyncio.sleep(_backoff_seconds(attempt))


def _strip_nul(resp: ModelResponse) -> ModelResponse:
    """§17.2563 — a NUL byte in a model reply is removed here, where every reply passes. Postgres rejects it in a
    text or jsonb column, so the Phase-3 terminal write of a step whose draft carried one raised, leaving the step
    `running` and failing the run (§17.598 named a NUL in CodeGen output as a real trigger)."""
    try:
        if isinstance(resp.text, str) and "\x00" in resp.text:
            resp.text = resp.text.replace("\x00", "")
            logger.warning("model_reply_nul_stripped model=%s", resp.model)
        for tc in getattr(resp, "tool_calls", None) or []:
            args = getattr(tc, "arguments", None)
            if isinstance(args, dict):
                tc.arguments = _strip_nul_obj(args)
    except Exception:                                    # pragma: no cover - defensive
        logger.debug("strip_nul_escape", exc_info=True)
    return resp


def _strip_nul_obj(v: Any) -> Any:
    if isinstance(v, str):
        return v.replace("\x00", "")
    if isinstance(v, dict):
        return {k: _strip_nul_obj(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_strip_nul_obj(x) for x in v]
    return v


#: §17.2564 — the telemetry writer. Every LLM call awaited two Postgres inserts (llm_call_logs + llm_traces), each
#: on its own pooled session, before it returned -- "fire-and-forget" in the docstrings, inline in fact. The call
#: path now enqueues (put_nowait, in a copy of the caller's context so job/node/call-kind/trace ContextVars are the
#: caller's) and ONE long-lived task writes; a full queue drops the row and counts it, never blocks.
TELEMETRY_QUEUE_MAX = 2000
_telemetry_q: "asyncio.Queue | None" = None
_telemetry_task: "asyncio.Task | None" = None
telemetry_dropped = 0


async def _write_telemetry(resp: ModelResponse) -> None:
    try:
        from app.utils.cost_tracking import record_llm_call
    except ImportError:
        logger.warning("record_call_import_failed: cost_tracking unavailable")
    else:
        try:
            await record_llm_call(resp, accrue=False)
        except Exception:
            logger.exception("record_call_unexpected_escape")
    # §17.786 — capture the full request/response CONTENT into llm_traces (no-op unless trace capture is on).
    try:
        from app.utils.trace_capture import record_trace
        await record_trace(resp)
    except Exception:
        logger.debug("record_trace_escape", exc_info=True)


async def _telemetry_writer() -> None:
    q = _telemetry_q
    if q is None:                                       # §17.3327 — started only after the queue is made
        raise RuntimeError("telemetry writer started before its queue was created")
    while True:
        ctx, resp = await q.get()
        try:
            await asyncio.create_task(_write_telemetry(resp), context=ctx)
        except asyncio.CancelledError:
            raise
        except Exception:                                # pragma: no cover - _write_telemetry swallows
            logger.debug("telemetry_writer_escape", exc_info=True)
        finally:
            q.task_done()


def _enqueue_telemetry(resp: ModelResponse) -> bool:
    """Hand one call's telemetry to the writer. False (and counted) when it was dropped."""
    import contextvars
    global _telemetry_q, _telemetry_task, telemetry_dropped
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    # one writer per event loop (tests run a fresh loop each; a writer bound to a closed loop is replaced)
    if _telemetry_q is None or _telemetry_task is None or _telemetry_task.done() \
            or _telemetry_task.get_loop() is not loop:
        _telemetry_q = asyncio.Queue(maxsize=TELEMETRY_QUEUE_MAX)
        _telemetry_task = loop.create_task(_telemetry_writer(), name="llm-telemetry-writer")
    try:
        _telemetry_q.put_nowait((contextvars.copy_context(), resp))
        return True
    except asyncio.QueueFull:
        telemetry_dropped += 1
        if telemetry_dropped == 1 or telemetry_dropped % 100 == 0:
            logger.warning("llm_telemetry_dropped total=%d (writer queue full at %d)",
                           telemetry_dropped, TELEMETRY_QUEUE_MAX)
        return False


async def drain_telemetry(timeout: float = 10.0) -> None:
    """Wait until every queued telemetry row is written (shutdown, and tests that read the rows back)."""
    q = _telemetry_q
    if q is None or _telemetry_task is None or _telemetry_task.done():
        return
    try:
        await asyncio.wait_for(q.join(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("llm_telemetry_drain_timeout pending=%d", q.qsize())


async def stop_telemetry_writer(timeout: float = 10.0) -> None:
    """§17.2950 — drain the queued rows, then stop the writer (the next call starts a new one). Shutdown calls it so
    the process ends with no writer task pending; the test suite calls it after each coroutine test so a writer
    started by one test never runs into the next one's mocks on the shared session loop."""
    global _telemetry_q, _telemetry_task
    task = _telemetry_task
    if task is None:
        return
    try:
        here = asyncio.get_running_loop()
    except RuntimeError:
        return
    if task.get_loop() is here:
        await drain_telemetry(timeout=timeout)
        if not task.done():
            task.cancel()
            await asyncio.wait([task], timeout=timeout)
    if _telemetry_task is task:                    # a call during the drain may have started a newer writer
        _telemetry_q, _telemetry_task = None, None


async def _record_call(resp: ModelResponse) -> ModelResponse:
    """Sprint J.3.a — cost/latency telemetry hook, now really fire-and-forget (§17.2564).

    The per-turn latency accrual and the OTel span happen inline (they are in-memory and the turn reads them);
    the two DB rows (``llm_call_logs`` via ``record_llm_call``, ``llm_traces`` via ``record_trace``) go to the
    bounded writer. Returns the input so callers can inline ``return await _record_call(resp)``. §17.2563 — the
    reply's NUL bytes are stripped here first.
    """
    _strip_nul(resp)
    from app.utils.best_effort import best_effort
    with best_effort("turn_timing_note_failed"):   # §17.3290 — per-turn latency is telemetry
        from app.utils import turn_timing
        turn_timing.note_llm_call(int(getattr(resp, "total_duration_ms", 0) or 0))
    # §17.435 — emit a gen_ai.* OTel span for LLM observability (Phoenix).
    # No-op unless OTel is initialized; guarded so it never breaks the call.
    try:
        from app.observability.llm_spans import record_llm_span
        record_llm_span(resp)
    except Exception:
        logger.debug("record_llm_span_escape", exc_info=True)
    _enqueue_telemetry(resp)
    return resp


def _mask(text: Any) -> Any:
    """§17.2557 — a credential-shaped value in a model request is masked HERE, the one place every request passes
    (generate/chat/stream_chat/tool_call), before it is sent and before the trace snapshot is taken. Non-strings and
    an empty string pass through; never raises."""
    if not isinstance(text, str) or not text:
        return text
    try:
        from app.modules.redaction import mask_secret_formats
        out, kinds = mask_secret_formats(text)
    except Exception:                                    # pragma: no cover - defensive
        logger.warning("model_request_mask_failed", exc_info=True)
        return text
    if kinds:
        logger.warning("model_request_secret_masked kinds=%s", sorted(set(kinds)))
    return out


def _mask_messages(messages: Any) -> Any:
    """§17.2557 — a masked COPY of a chat message list (the caller's history is not rewritten); a content given
    as a list of parts masks each text part."""
    if not isinstance(messages, list):
        return messages
    out = []
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        c = m.get("content")
        if isinstance(c, str):
            m = {**m, "content": _mask(c)}
        elif isinstance(c, list):
            m = {**m, "content": [({**p, "text": _mask(p.get("text"))} if isinstance(p, dict) and "text" in p else p)
                                  for p in c]}
        out.append(m)
    return out


def _begin_trace(
    kind: str,
    *,
    prompt: str | None = None,
    messages: list[dict[str, Any]] | None = None,
    system: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    role: str | None = None,
) -> None:
    """§17.786 — stash the in-flight request for the trace writer.

    Called at the top of each public entry point (generate/chat/tool_call/
    embed). The resolved model/provider/tokens are read from the returned
    ``ModelResponse`` at write time, so this only needs the request content +
    sampling params known here. No-op (and cheap) when trace capture is off;
    never raises."""
    try:
        from app.utils.trace_capture import set_current_request
        set_current_request(
            kind, prompt=prompt, messages=messages, system=system,
            temperature=temperature, max_tokens=max_tokens, role=role,
        )
    except Exception:
        logger.debug("begin_trace_escape", exc_info=True)


async def _dispatch_with_retry(
    endpoint: str,
    payload: dict[str, Any],
    model: str,
    fallback: str | None = None,
    max_retries: int | None = None,
) -> ModelResponse:
    """Retry cascade with exponential backoff + per-error-class branching.

    Transient failures (timeout, 5xx, 429, connection-class) are retried on
    the primary up to ``max_retries`` times, sleeping with full-jitter
    exponential backoff between attempts. Deterministic failures (4xx
    other than 408/425/429) skip remaining primary attempts and jump
    straight to the fallback — waiting won't fix a 401 or a missing model.
    """
    retries = max_retries if max_retries is not None else settings.max_retries
    # §16.7 — /api/embed has no valid fallback: the embedder is config-only
    # (dim-locked at 512) and the global ``model_fallback`` is a chat model that
    # returns HTTP 501 on /api/embed, so injecting it just burns a doomed
    # round-trip. Honor the embed callers' explicit ``fallback=None`` instead.
    # Chat/generate/classify keep the smart-fallback default unchanged.
    if endpoint != "/api/embed":
        fallback = fallback or _smart_fallback(model, settings.model_fallback)

    # §17.409 (arch-review R4) — shallow-copy so the per-attempt/fallback
    # ``payload["model"] = …`` swaps below never mutate the caller's dict.
    payload = dict(payload)

    # Phase 1: retry primary model
    last_resp = ModelResponse(model=model, success=False, error="no attempt", provider="ollama")
    attempts_used = 0
    for attempt in range(retries):
        attempts_used = attempt + 1
        payload["model"] = model
        last_resp = await _call_ollama(
            endpoint, payload, model, _timeout_for(model),
        )
        if last_resp.success:
            last_resp.retries = attempt
            return last_resp

        classification = _classify_failure(last_resp)
        # §17.2095 — an embed failure is logged ONCE, by the embed chokepoint
        # (``dispatch_embed``), naming the error. Here an embed attempt is
        # logged only when another attempt follows it (a retry notice); its
        # final attempt, and the "exhausted" line below, would just repeat it.
        if not (endpoint == "/api/embed"
                and (classification != "retry" or attempt + 1 >= retries)):
            logger.warning(
                "Attempt %d/%d failed for %s [%s]: %s",
                attempt + 1, retries, model, classification, last_resp.error,
            )
        if classification == "fail_fast":
            # §17.1623 — an unregistered cloud tag (a cloud role, the
            # escalation rung) is pulled by the engine and tried once more.
            if await _registered_cloud_tag(model, last_resp):
                last_resp = await _call_ollama(
                    endpoint, payload, model, _timeout_for(model),
                )
                if last_resp.success:
                    last_resp.retries = attempt
                    return last_resp
            break
        if classification == "quota":
            last_resp.retries = attempts_used
            return _note_quota_refusal(last_resp, model, fallback)
        # §17.1082 — the operator's screen went quiet for 105 s while two
        # 500s from the cloud were retried in silence; say so where they look.
        if attempt + 1 < retries:
            from app.utils.progress import turn_note
            turn_note(f"The model call to {model} failed ({_short_error(last_resp.error)}) — retrying, "
                      f"attempt {attempt + 2} of {retries}…")
        # Sleep before the next primary attempt only; no point sleeping
        # after the last attempt or right before the fallback swap.
        if attempt + 1 < retries:
            await _sleep_for_attempt(attempt)

    # Phase 2: fallback (skip if fallback == primary)
    if fallback and fallback != model:
        logger.info("Falling back from %s → %s", model, fallback)
        payload["model"] = fallback
        fb_resp = await _call_ollama(
            endpoint, payload, fallback, _timeout_for(fallback),
        )
        if not fb_resp.success and await _registered_cloud_tag(fallback, fb_resp):
            fb_resp = await _call_ollama(
                endpoint, payload, fallback, _timeout_for(fallback),
            )
        fb_resp.retries = attempts_used
        fb_resp.fallback_used = True
        if fb_resp.success:
            return fb_resp
        last_resp = fb_resp

    # All attempts exhausted
    last_resp.retries = attempts_used
    if endpoint != "/api/embed":  # §17.2095 — the embed chokepoint logs its own one line
        logger.error("All attempts exhausted for %s (fallback: %s)", model, fallback)
    return last_resp


async def _retry_provider_call(
    call: "Callable[[], Any]",  # () -> Awaitable[ModelResponse]
    *,
    model: str,
    max_retries: int | None = None,
    provider: Any = None,
    method: str | None = None,
) -> ModelResponse:
    """§17.610 — provider-agnostic retry cascade for the role-routed path.

    The legacy Ollama path gets its retry/backoff from ``_dispatch_with_retry``,
    but role-routed cloud calls (openai/anthropic) previously issued a single
    provider POST with no retry — so a transient 429/5xx/529 hard-failed the
    whole LLM call. Hosted APIs throttle MORE than a local Ollama yet had the
    LEAST resilience.

    This wraps any coroutine returning a ``ModelResponse`` in the same
    full-jitter backoff + ``_classify_failure`` branching. It does NOT do the
    ``_dispatch_with_retry`` model-swap fallback: the provider owns its own
    ``fallback`` kwarg semantics, and swapping models across providers is out
    of scope here.
    """
    # §17.2155 — retry ownership is the provider's to declare. The Ollama
    # provider's generate/chat_completion already run ``_dispatch_with_retry``
    # (retries + a local fallback); wrapping them again multiplied an Ollama
    # Cloud outage into 3x3 attempts plus three fallbacks of up to 1800 s each.
    if provider is not None and method in getattr(provider, "retries_internally", frozenset()):
        return await call()
    retries = max_retries if max_retries is not None else settings.max_retries
    retries = max(1, retries)
    last_resp = ModelResponse(model=model, success=False, error="no attempt")
    for attempt in range(retries):
        last_resp = await call()
        if last_resp.success:
            last_resp.retries = attempt
            return last_resp
        classification = _classify_failure(last_resp)
        logger.warning(
            "Provider attempt %d/%d failed for %s [%s]: %s",
            attempt + 1, retries, model, classification, last_resp.error,
        )
        # §17.2156 — a quota 429 (§17.1889) is the account's limit, not the
        # moment: no retry clears it, so it stops here like a deterministic 4xx.
        if classification in ("fail_fast", "quota"):
            last_resp.retries = attempt
            if classification == "quota":
                return _note_quota_refusal(last_resp, model, None)            # §17.2562
            return last_resp
        if attempt + 1 < retries:
            await _sleep_for_attempt(attempt)
    last_resp.retries = retries - 1
    return last_resp


# ---------------------------------------------------------------------------
# §17.2095 — the Ollama embed chokepoint: every input fits the embedder.
# ---------------------------------------------------------------------------
# Live 2026-12-01 06:00 UTC: the scheduled ingest of a public repo dropped five
# `.github/workflows/*.yml` files — /api/embed answered
# `HTTP 400 {"error":"the input length exceeds the context length"}` although
# the payload carries `truncate: true` (§17.545). Reproduced against Ollama
# 0.17.5 / nomic-embed-text (trained context 2048, Modelfile num_ctx 8192):
# Ollama's own truncate holds for ASCII text but NOT once a non-ASCII character
# (an em dash, a snowman) sits ahead of the cut — the same over-length text with
# one "—" at its head 400s, with it at its tail it truncates to 2048 tokens.
# Passing `options.num_ctx` changes nothing. So the bound is ours: each input
# is head-truncated to the embedder's reported context on the client side, and
# a context-length 400 that still comes back is answered by embedding each
# input alone and shortening the one that does not fit — an over-length input
# is embedded truncated, never dropped. The cut depends only on the input
# itself, so the caller's cache (keyed on the original text) always maps a text
# to the same embedding.

#: Characters per token the client-side bound assumes. Measured on
#: nomic-embed-text: English prose ~4.5, YAML/code ~3.5 (a public workflow
#: file: 7,197 chars = 2,048 tokens). 3 keeps typical text under the context;
#: denser text is caught by the overflow path below.
_EMBED_CHARS_PER_TOKEN = 3
#: Each retry after a context-length 400 keeps this fraction of the input.
_EMBED_SHRINK = 0.75
_EMBED_CONTEXT_OVERFLOW_RE = re.compile(r"exceeds the context length", re.I)
_EMBED_CONTEXT: dict[str, int] = {}


def _is_context_overflow(error: str | None) -> bool:
    """A 400 for an over-length input: deterministic — the same input never fits on a retry."""
    e = error or ""
    return "HTTP 400" in e and bool(_EMBED_CONTEXT_OVERFLOW_RE.search(e))


def _context_from_show(data: dict[str, Any]) -> int | None:
    """The tokens one input may hold: the model's trained context, lowered by a num_ctx its Modelfile sets."""
    trained = next(
        (int(v) for k, v in (data.get("model_info") or {}).items()
         if k.endswith(".context_length") and isinstance(v, (int, float)) and v > 0),
        None,
    )
    m = re.search(r"^\s*num_ctx\s+(\d+)\s*$", str(data.get("parameters") or ""), re.M)
    num_ctx = int(m.group(1)) if m else None
    known = [v for v in (trained, num_ctx) if v]
    return min(known) if known else None


async def _read_embed_context(model: str) -> int | None:
    """Ask Ollama (/api/show) for the embedder's context. None when it cannot be read."""
    try:
        resp = await post_to_pool("/api/show", {"model": model}, model, 30)
        if resp.status_code != 200:
            logger.info("embed_context_unread: model=%s HTTP %d", model, resp.status_code)
            return None
        return _context_from_show(resp.json())
    except Exception as exc:
        logger.info("embed_context_unread: model=%s %s", model, describe_exc(exc))
        return None


async def embed_context_tokens(model: str) -> int | None:
    """The embedder's context in tokens, read once per model (a failed reading is asked again next call)."""
    if model in _EMBED_CONTEXT:
        return _EMBED_CONTEXT[model]
    ctx = await _read_embed_context(model)
    if ctx:
        _EMBED_CONTEXT[model] = ctx
    return ctx


async def _post_embed(model: str, inputs: list[str]) -> ModelResponse:
    payload: dict[str, Any] = {
        "model": model,
        "input": inputs,
        # §17.545 — Ollama's own truncate is kept: it holds for most text and
        # costs nothing; §17.2095's client-side bound covers where it does not.
        "truncate": True,
    }
    return await _dispatch_with_retry("/api/embed", payload, model, fallback=None)


def _shorter(text: str) -> str:
    return text[: max(1, int(len(text) * _EMBED_SHRINK))]


async def _embed_one_fitting(model: str, text: str, ctx: int | None, *, refused: bool = False) -> ModelResponse:
    """Embed one input alone, keeping a shorter head of it after each context-length 400.

    ``refused``: this exact input was just refused alone — start shorter, never resend it as-is."""
    cur = _shorter(text) if refused and len(text) > 1 else text
    while True:
        resp = await _post_embed(model, [cur])
        if resp.success:
            if len(cur) < len(text):
                logger.info(
                    "embed_input_truncated: model=%s chars=%d->%d context_tokens=%s "
                    "(the embedder refused the longer head)",
                    model, len(text), len(cur), ctx,
                )
            return resp
        if not _is_context_overflow(resp.error) or len(cur) <= 1:
            return resp
        cur = _shorter(cur)


async def dispatch_embed(model: str, inputs: list[str]) -> ModelResponse:
    """§17.2095 — embed ``inputs`` on Ollama; each input is bounded to the embedder's context.

    Returns one vector per input in ``raw["embeddings"]`` on success. A failure
    is logged here, once, as a WARNING naming the error. A context-length 400 is
    never retried as-is (it is deterministic): the inputs are embedded one at a
    time and the over-length one is shortened until it fits.
    """
    ctx = await embed_context_tokens(model)
    cap = ctx * _EMBED_CHARS_PER_TOKEN if ctx else None
    sent = [t[:cap] if cap is not None and len(t) > cap else t for t in inputs]
    for orig, cut in zip(inputs, sent, strict=True):
        if len(cut) < len(orig):
            logger.debug("embed_input_bounded: model=%s chars=%d->%d context_tokens=%s",
                         model, len(orig), len(cut), ctx)
    resp = await _post_embed(model, sent)
    if resp.success or not _is_context_overflow(resp.error):
        if not resp.success:
            logger.warning("embed_failed: model=%s n_texts=%d error=%s", model, len(inputs), resp.error)
        return resp
    vectors: list[list[float]] = []
    total_ms = resp.total_duration_ms
    for text in sent:
        one = await _embed_one_fitting(model, text, ctx, refused=len(sent) == 1)
        total_ms += one.total_duration_ms
        got = ((one.raw or {}).get("embeddings") or []) if one.success else []
        if not got:
            logger.warning("embed_failed: model=%s n_texts=%d error=%s",
                           model, len(inputs), one.error or "no embedding returned")
            one.success = False
            return one
        vectors.append(got[0])
    return ModelResponse(
        model=model, success=True, provider="ollama",
        total_duration_ms=total_ms, raw={"embeddings": vectors},
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _resolve_role(role: str, overrides: dict | None) -> tuple[str, "LLMProvider"]:
    """Resolve (model_tag, provider_singleton) for a role.

    Sprint E.7 seam: imported lazily so the model_router module stays
    importable even if app.providers fails to initialize (e.g., a third-
    party SDK is missing). Lazy import also avoids the circular-import
    problem — app.providers.ollama imports model_router.
    """
    from app.config import get_model
    from app.providers import provider_for_role
    return get_model(role, overrides), provider_for_role(role, overrides)


def _reject_role_model_collision(role: str | None, model: str | None) -> None:
    if role and model:
        raise ValueError(
            "pass either role= (provider-routed) or model= (legacy direct), "
            "not both"
        )


def _format_provider_error(resp: ModelResponse, role: str) -> str:
    """Sprint G.1 — enrich a failed ModelResponse with role + provider
    context + a remediation hint matching the failure shape.

    The enriched string format is::

        [role=<role> provider=<provider>] <original error> — <hint>

    so that downstream consumers (job error_summary, OWUI SSE, logs) all
    inherit the same actionable text. Patterns recognized: 401 / 403 /
    404 / 429 / Timeout. Anything else just gets the structured prefix
    so users still see which role/provider failed.
    """
    base = (resp.error or "unknown error").strip()
    provider = resp.provider or "unknown"
    role_env = role.upper()

    hint = ""
    lower = base.lower()
    if "401" in base or "unauthorized" in lower:
        if provider == "openai":
            hint = (
                " — OPENAI_API_KEY rejected. Rotate at "
                "https://platform.openai.com/api-keys, update .env, "
                "and run 'make doctor' to verify."
            )
        elif provider == "ollama":
            hint = " — Ollama doesn't use auth; check OLLAMA_BASE_URL is reachable."
        else:
            hint = f" — rotate the {provider} API key in .env."
    elif "403" in base or "forbidden" in lower:
        hint = (
            f" — key lacks access. Check {provider} account permissions "
            f"and OPENAI_BASE_URL if pointing at a custom endpoint."
        )
    elif "404" in base or "not found" in lower or "no such model" in lower:
        hint = (
            f" — model unavailable on this provider. Set MODEL_{role_env} "
            f"in .env to a tag the provider serves "
            f"(see provider's /models endpoint)."
        )
    elif "429" in base or "rate limit" in lower or "quota" in lower:
        hint = (
            f" — {provider} rate-limit or quota exceeded. Back off, "
            f"or switch MODEL_{role_env}_PROVIDER to a different backend."
        )
    elif "529" in base or "overloaded" in lower:
        hint = (
            f" — {provider} is temporarily overloaded (retried with backoff). "
            f"Retry shortly, or switch MODEL_{role_env}_PROVIDER to a different "
            f"backend if it persists."
        )
    elif "timeout" in lower:
        if provider == "openai":
            hint = " — call exceeded OPENAI_TIMEOUT. Raise it in .env (or shrink the prompt)."
        elif provider == "ollama":
            hint = (
                " — Ollama call exceeded its timeout. Raise CLOUD_TIMEOUT "
                "(for cloud-suffixed models) or LOCAL_TIMEOUT in .env."
            )
        else:
            hint = f" — {provider} call timed out. Raise the provider's timeout setting."

    return f"[role={role} provider={provider}] {base}{hint}"


def _effective_response_schema(
    response_schema: dict | str | None,
    provider,
) -> dict | str | None:
    """§17.773 — PROVIDER-AWARE valve gate for grammar-constrained decoding.

    Returns ``response_schema`` only when BOTH the master valve
    (``structured_outputs_enabled``) is on AND ``provider`` actually enforces the
    constraint; otherwise ``None`` so the dispatch path drops it and falls back to
    the json_repair parse — byte-identical to the pre-§17.773 behavior for that
    call. This is the single chokepoint; providers trust that a non-None schema
    means "the operator enabled this AND you enforce it".

    Enforcement is read from ``provider.supports_structured_outputs``
    (True for OpenAI/Anthropic). Ollama is False by default because the
    cloud-proxied models this engine runs ignore ``format`` (live smoke), but a
    local-model deployment re-enables it via ``structured_outputs_ollama_enabled``
    — so turning the master valve on applies the constraint ONLY where it bites.
    """
    if not response_schema or not settings.structured_outputs_enabled:
        return None
    supported = getattr(provider, "supports_structured_outputs", False)
    if (
        not supported
        and getattr(provider, "name", "") == "ollama"
        and settings.structured_outputs_ollama_enabled
    ):
        supported = True
    return response_schema if supported else None


async def generate(
    prompt: str,
    model: str | None = None,
    *,
    role: str | None = None,
    overrides: dict | None = None,
    system: str | None = None,
    temperature: float = 0.7,
    max_tokens: int = 4096,
    fallback: str | None = None,
    think: bool | None = None,
    response_schema: dict | str | None = None,
    whole: bool = False,
) -> ModelResponse:
    """Generate text. ``role=`` routes via the provider abstraction.

    Pass ``role="model_general"`` (etc.) to dispatch through whichever
    provider is bound to that role in settings/overrides. Pass ``model=``
    for the legacy direct-Ollama path. The two are mutually exclusive.

    §17.683 — ``think=False`` disables a reasoning model's chain-of-thought so
    the whole num_predict budget goes to the answer (the ``thinking`` field is
    discarded on this path anyway). ``None`` leaves the model default untouched.
    Only the Ollama provider honors it; other providers ignore it via ``**opts``.

    §17.773 — ``response_schema`` (a JSON Schema ``dict`` or the string ``"json"``)
    requests grammar-constrained decoding: the backend constrains generation to
    schema-valid JSON so callers don't need post-hoc json_repair. Applied only
    when ``settings.structured_outputs_enabled`` is on AND the resolved provider
    enforces it (OpenAI/Anthropic; Ollama via ``structured_outputs_ollama_enabled``)
    — otherwise dropped, byte-identical to the legacy path. See
    ``_effective_response_schema``.

    §17.1986 — ``whole=True``: the reply is only usable whole (JSON parsed from text, code, a script). One that
    stopped at its token limit is redrawn once at a larger budget and, still cut, refused (``success=False``) —
    see ``_whole_reply``.
    """
    if whole:
        return await _whole_reply(
            lambda budget, think_=think: generate(
                prompt, model=model, role=role, overrides=overrides, system=system,
                temperature=temperature, max_tokens=budget, fallback=fallback, think=think_,
                response_schema=response_schema,
            ),
            max_tokens, where="generate", who=role or model or settings.model_general,
            policy_model=_model_for_policy(model, role, overrides),
        )
    _reject_role_model_collision(role, model)
    prompt, system = _mask(prompt), _mask(system)          # §17.2557
    _begin_trace(
        "generate", prompt=prompt, system=system,
        temperature=temperature, max_tokens=max_tokens, role=role,
    )
    await _think_policy.hydrate()   # §17.2236 — once per process
    if role:
        resolved_model, provider = _resolve_role(role, overrides)
        schema = _effective_response_schema(response_schema, provider)
        think = _think_policy.resolve(resolved_model, think)   # §17.1111
        resp = await _retry_provider_call(
            lambda: provider.generate(
                resolved_model, prompt,
                system=system, temperature=temperature, max_tokens=max_tokens,
                fallback=fallback, think=think, response_schema=schema,
            ),
            model=resolved_model, provider=provider, method="generate",
        )
        if not resp.success:
            resp.error = _format_provider_error(resp, role)
        _note_if_starved(resp, where="generate", budget=max_tokens)
        return await _record_call(resp)

    # Legacy direct path is always Ollama — gate against the ollama provider.
    from app.providers import get_provider
    schema = _effective_response_schema(response_schema, get_provider("ollama"))
    model = model or settings.model_general
    think = _think_policy.resolve(model, think)   # §17.1111
    payload: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "options": {"temperature": temperature, "num_predict": max_tokens},
    }
    if system:
        payload["system"] = system
    if think is not None:
        payload["think"] = think
    if schema:
        payload["format"] = schema
    resp = await _dispatch_with_retry("/api/generate", payload, model, fallback)
    _note_if_starved(resp, where="generate", budget=max_tokens)
    return await _record_call(resp)


def _reasoning_ate_the_budget(resp: ModelResponse, budget: int) -> bool:
    """§17.3680 — a draw that stopped at its limit having written NOTHING: a reasoning model spent the whole budget
    thinking. Live (job 62bcf026, 2026-12-26, llm_traces 19739/19740): T9's first draw used 8192 of 8192 tokens and
    returned 0 characters; §17.1986 read it as a cut answer and redrew it at 16384 -- 16384 used, 0 characters -- then
    refused it as "stopped mid-way: write it more compactly". The step's next draws, given the refusal, wrote 20,000
    characters in ~6,500 tokens. 4 of the 7 first attempts this job lost to the limit had written nothing."""
    return bool(resp.success) and not (resp.text or "").strip() and _cut_reply.reply_was_cut(resp, budget)


async def _whole_reply(draw, budget: int, *, where: str, who: str, policy_model: str = "") -> ModelResponse:
    """§17.1986 — one draw of a reply that is only usable whole. Cut at its limit (``cut_reply.reply_was_cut``),
    it is redrawn once at ``cut_reply.redraw_budget``; still cut, it is refused: ``success=False``, an error that
    says so, and ``raw["cut_at"]`` the budget it stopped at (``cut_reply.cut_at``). The text stays for a caller
    that reports what was cut; it is never handed on as a success.

    §17.2237 — a call site whose whole replies keep being cut starts at the redraw budget (``think_policy``).

    §17.3680 — a draw cut having written nothing (``_reasoning_ate_the_budget``) is redrawn at the same budget with
    reasoning off (``draw(budget, False)``, §17.876's remedy), not larger with it on; a redraw after that stays off."""
    await _think_policy.hydrate()
    budget = _think_policy.budget_for(policy_model, budget)
    resp = await draw(budget)
    think_off = False
    if _reasoning_ate_the_budget(resp, budget):
        # §17.3680 — nothing was written: the reasoning spent the budget, and a larger one is spent the same way
        logger.warning("whole_reply_reasoning_ate_budget: where=%s model/role=%s budget=%d chars=0 — redrawn with "
                       "reasoning off (§17.3680)", where, who, budget)
        resp, think_off = await draw(budget, False), True
    if not resp.success or not _cut_reply.reply_was_cut(resp, budget):
        return resp
    _think_policy.note_cut_draw(policy_model, where=where, budget=budget)
    bigger = _cut_reply.redraw_budget(budget, getattr(resp, "tokens_completion", None),
                                      settings.cut_reply_redraw_max_tokens)
    if bigger > budget:
        logger.warning("whole_reply_cut_redraw: where=%s model/role=%s budget=%d->%d chars=%d (§17.1986)",
                       where, who, budget, bigger, len(resp.text or ""))
        resp, budget = await (draw(bigger, False) if think_off else draw(bigger)), bigger
        if not think_off and _reasoning_ate_the_budget(resp, budget):
            # §17.3700 — the larger redraw of a partly written answer can be spent thinking too (live, llm_traces
            # 19756/19757: 7,420 chars cut at 8192, then 16384 used and 0 chars): once more at that size, reasoning off
            logger.warning("whole_reply_reasoning_ate_budget: where=%s model/role=%s budget=%d chars=0 on the larger "
                           "redraw — redrawn with reasoning off (§17.3700)", where, who, budget)
            resp = await draw(budget, False)
        if not resp.success or not _cut_reply.reply_was_cut(resp, budget):
            return resp
    logger.error("whole_reply_cut_refused: where=%s model/role=%s stopped at its %d-token limit, chars=%d — "
                 "refused, never used cut (§17.1986)", where, who, budget, len(resp.text or ""))
    resp.success = False
    resp.error = (f"the reply stopped at its {budget}-token limit and is incomplete — refused rather than used "
                  f"cut (§17.1986)")
    if isinstance(resp.raw, dict):
        resp.raw["cut_at"] = budget
    return resp


async def generate_json(
    prompt: str,
    schema: dict,
    *,
    model: str | None = None,
    role: str | None = None,
    overrides: dict | None = None,
    system: str | None = None,
    temperature: float = 0.7,
    max_tokens: int = 4096,
    fallback: str | None = None,
    think: bool | None = None,
    as_array: bool = False,
) -> tuple[Any, ModelResponse]:
    """§17.773 — generate JSON with grammar-constrained decoding, then parse.

    The single entry point that replaces the ``generate(...) + parse_json_object``
    pattern at call sites. It requests constrained decoding for ``schema`` (gated
    by ``settings.structured_outputs_enabled``) and parses the result through the
    shared ``llm_parsing`` chain — ``json.loads`` first, then the json_repair
    fallback. That fallback is why nothing regresses when the valve is off or a
    model ignores the grammar: the output still parses when it can.

    Returns ``(parsed, resp)``. ``parsed`` is the ``dict`` (or ``list`` when
    ``as_array=True``) or ``None`` on empty/unparseable output; ``resp`` is the
    full :class:`ModelResponse` so callers keep telemetry, error text, and the
    redraw-on-empty signal they had with the two-call pattern.

    §17.1986 — a reply that stopped at its token limit is redrawn once at a larger budget; still cut, its
    incomplete trailing list item is dropped, or ``parsed`` is ``None`` (logged) when the cut fell in a scalar —
    never the object json_repair closes around a stump. See ``app.utils.cut_reply``.
    """
    async def _draw(budget: int):
        r = await generate(
            prompt, model=model, role=role, overrides=overrides,
            system=system, temperature=temperature, max_tokens=budget,
            fallback=fallback, think=think, response_schema=schema,
        )
        if not r.success:
            return None, r
        text = r.text or ""
        return (parse_json_array(text) if as_array else parse_json_object(text)), r

    await _think_policy.hydrate()   # §17.2236 — once per process
    policy_model = _model_for_policy(model, role, overrides)
    max_tokens = _think_policy.budget_for(policy_model, max_tokens)   # §17.2237
    parsed, resp = await _draw(max_tokens)
    if parsed is None or not _cut_reply.reply_was_cut(resp, max_tokens):
        return parsed, resp
    _think_policy.note_cut_draw(policy_model, where="generate_json", budget=max_tokens)   # §17.2237
    who = role or model or settings.model_general
    bigger = _cut_reply.redraw_budget(max_tokens, getattr(resp, "tokens_completion", None),
                                      settings.cut_reply_redraw_max_tokens)
    if bigger > max_tokens:
        logger.warning(
            "structured_reply_cut_redraw: where=generate_json model/role=%s budget=%d->%d (§17.1986)",
            who, max_tokens, bigger,
        )
        parsed, resp = await _draw(bigger)
        if parsed is None or not _cut_reply.reply_was_cut(resp, bigger):
            return parsed, resp
    settled, dropped = _cut_reply.drop_cut_tail(parsed)
    if settled is not None:
        logger.warning(
            "structured_reply_cut_tail_dropped: where=generate_json model/role=%s dropped=%r (§17.1986)",
            who, str(dropped)[:160],
        )
        return settled, resp
    logger.error(
        "structured_reply_cut_refused: where=generate_json model/role=%s — the reply stopped at its token limit "
        "inside a value, nothing whole to keep (§17.1986)", who,
    )
    return None, resp


async def chat(
    messages: list[dict[str, str]],
    model: str | None = None,
    *,
    role: str | None = None,
    overrides: dict | None = None,
    temperature: float = 0.7,
    max_tokens: int = 4096,
    fallback: str | None = None,
    think: bool | None = None,
    response_schema: dict | str | None = None,
    whole: bool = False,
) -> ModelResponse:
    """Chat completion. ``role=`` routes via the provider abstraction.

    §17.876 — ``think=False`` disables a reasoning model's chain-of-thought,
    same semantics as ``generate`` (§17.683): the whole num_predict budget goes
    to the answer. ``None`` leaves the model default untouched. Only the Ollama
    provider honors it; other providers ignore it via ``**opts``.

    §17.773 — ``response_schema`` requests grammar-constrained decoding; see
    ``generate`` for semantics. Provider-aware gate: applied only when the master
    valve is on AND the resolved provider enforces schemas.

    §17.1986 — ``whole=True``: see ``generate``.
    """
    if whole:
        return await _whole_reply(
            lambda budget, think_=think: chat(
                messages, model=model, role=role, overrides=overrides, temperature=temperature,
                max_tokens=budget, fallback=fallback, think=think_, response_schema=response_schema,
            ),
            max_tokens, where="chat", who=role or model or settings.model_general,
            policy_model=_model_for_policy(model, role, overrides),
        )
    _reject_role_model_collision(role, model)
    messages = _mask_messages(messages)                    # §17.2557
    _begin_trace(
        "chat", messages=messages,
        temperature=temperature, max_tokens=max_tokens, role=role,
    )
    await _think_policy.hydrate()   # §17.2236 — once per process
    if role:
        resolved_model, provider = _resolve_role(role, overrides)
        schema = _effective_response_schema(response_schema, provider)
        think = _think_policy.resolve(resolved_model, think)   # §17.1111
        resp = await _retry_provider_call(
            lambda: provider.chat_completion(
                resolved_model, messages,
                temperature=temperature, max_tokens=max_tokens,
                fallback=fallback, think=think, response_schema=schema,
            ),
            model=resolved_model, provider=provider, method="chat_completion",
        )
        if not resp.success:
            resp.error = _format_provider_error(resp, role)
        _note_if_starved(resp, where="chat", budget=max_tokens)
        return await _record_call(resp)

    # Legacy direct path is always Ollama — gate against the ollama provider.
    from app.providers import get_provider
    schema = _effective_response_schema(response_schema, get_provider("ollama"))
    model = model or settings.model_general
    think = _think_policy.resolve(model, think)   # §17.1111
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": {"temperature": temperature, "num_predict": max_tokens},
    }
    if think is not None:
        payload["think"] = think
    if schema:
        payload["format"] = schema
    resp = await _dispatch_with_retry("/api/chat", payload, model, fallback)
    _note_if_starved(resp, where="chat", budget=max_tokens)
    return await _record_call(resp)


async def stream_chat(
    messages: list[dict[str, str]],
    *,
    role: str | None = None,
    overrides: dict | None = None,
    model: str | None = None,
    temperature: float = 0.7,
    max_tokens: int = 4096,
    stop_info: dict | None = None,
):
    """Role-routed streaming chat — yields content-delta ``str`` chunks.

    §17.1986b — ``stop_info``: filled by the provider with the stream's final stop reason (``done_reason``,
    ``eval_count``); see ``LLMProvider.stream_chat``.

    Delegates to the resolved provider's ``stream_chat`` (the unified Sprint I.1
    contract: content-only, reasoning/thinking deltas filtered). First real
    consumer of that path. Pass ``role=`` (provider-routed, the assist path) or
    ``model=`` (legacy direct). NOTE: unlike ``chat``, the stream path does NOT
    ``_record_call`` (token usage isn't available mid-stream); callers that need
    cost tracking use the non-stream ``chat`` fallback.
    """
    _reject_role_model_collision(role, model)
    messages = _mask_messages(messages)                    # §17.2557
    if role:
        resolved_model, provider = _resolve_role(role, overrides)
    else:
        from app.providers import get_provider
        resolved_model = model or settings.model_general
        from app.config import role_provider_name
        provider = get_provider(role_provider_name("model_general"))   # §17.2157
    async for chunk in provider.stream_chat(
        resolved_model, messages, temperature=temperature, max_tokens=max_tokens,
        **({"stop_info": stop_info} if stop_info is not None else {}),
    ):
        yield chunk


def _empty_draw_diag(resp) -> str:
    """§17.987 — what an EMPTY tool-call draw actually was.

    §17.986 made empty draws visible and retried; driving the live ideation
    path then showed 6 of 10 runs distilling nothing while every isolated
    replay of the same topic, route and function succeeded 5/5. The one hard
    signal was timing: live draws returned in 0.32-0.56s where a direct call
    to the same cloud model takes 1.1-2.6s. That is too fast to be a
    generation, so the question is whether the model produced nothing or was
    never really asked — and `raw` already carries the answer.

    Ollama's own counters settle it: ``eval_count`` ~0 means the model emitted
    no tokens, ``prompt_eval_count`` ~0 means it never even read the prompt
    (a cached or refused turn), and ``done_reason`` names which. Defensive on
    every field — a diagnostic must never be the thing that raises.
    """
    try:
        raw = getattr(resp, "raw", None) or {}
        bits = [
            f"provider={getattr(resp, 'provider', None)}",
            f"model={getattr(resp, 'model', None)}",
            f"elapsed_ms={getattr(resp, 'total_duration_ms', None)}",
            f"tok_prompt={getattr(resp, 'tokens_prompt', None)}",
            f"tok_completion={getattr(resp, 'tokens_completion', None)}",
            f"done_reason={raw.get('done_reason')!r}",
            f"done={raw.get('done')!r}",
        ]
        for k in ("load_duration", "prompt_eval_duration", "eval_duration"):
            v = raw.get(k)
            if isinstance(v, (int, float)):
                bits.append(f"{k}_ms={int(v / 1_000_000)}")
        msg = (raw.get("message") or {}) if isinstance(raw, dict) else {}
        tcs = msg.get("tool_calls") or []
        bits.append(f"raw_tool_calls={len(tcs)}")
        if tcs:
            fn = (tcs[0] or {}).get("function") or {}
            args = fn.get("arguments")
            bits.append(f"fn={fn.get('name')!r}")
            bits.append(f"arg_keys={sorted(args)[:6] if isinstance(args, dict) else type(args).__name__}")
        bits.append(f"content={((msg.get('content') or '')[:160])!r}")
        return " ".join(bits)
    except Exception as exc:
        return f"diag_failed={type(exc).__name__}"


async def tool_call(
    messages: list[dict[str, str]],
    tools: list[Tool],
    model: str | None = None,
    *,
    role: str | None = None,
    overrides: dict | None = None,
    temperature: float = 0.7,
    max_tokens: int = 4096,
    tool_choice: str = "auto",
    fallback: str | None = None,
    draws: int = 3,
    require_nonempty: str | None = None,
    think: bool | None = None,
) -> ModelResponse:
    """Call an LLM with native tool-calling, falling back to JSON-coaxing
    for providers that don't support native tools.

    Sprint W.6 — single public entry point so callers can replace
    ``model_router.chat() + parse_json_object()`` patterns with one call
    that returns structured arguments via ``resp.tool_calls[0].arguments``.

    Behavior:
      - role=...: dispatched through the provider abstraction.
        ``supports_native_tools=True`` → provider.tool_call().
        Otherwise → coaxing fallback (chat + JSON parse) so role-bound
        callers keep working on mixed-capability stacks.
      - model=...: legacy direct path. Goes through the registered
        ``ollama`` provider (matches generate/chat behavior).
      - Empty ``tools`` list short-circuits to chat (returns a normal
        ModelResponse with empty tool_calls). Useful as a no-op test path.

    Returns a :class:`ModelResponse`. On success with a tool invocation,
    ``tool_calls`` is populated. On the coaxing fallback, the wrapper
    synthesizes a single ToolCall (``id="coaxed_0"``) by parsing the
    response against the *first* tool's ``input_schema``. On parse
    failure, ``tool_calls`` stays empty — callers treat that as "no
    tool selected" or a soft failure.

    §17.986 — ``require_nonempty="<key>"`` widens that retry to a tool call
    whose args are well-formed but whose payload list is EMPTY (or holds no
    objects). Off by default: an empty list is a legitimate answer for some
    callers, so only the ones for which "zero items" means "the draw failed"
    opt in.

    §17.583 — built-in retry-on-empty-args. A thinking model
    (``qwen3.5:397b-cloud``) can return ``success=True`` yet no usable tool
    arguments (reasoning eats the budget; the coax parse finds no JSON). This
    re-draws up to ``draws`` times on that variance so EVERY caller reading via
    ``read_tool_args`` gets it uniformly — replacing the per-call-site
    ``llm_retry.tool_call_until_args`` wrapper. Hard failures
    (``success=False``) and the empty-``tools`` no-op path return immediately;
    pass ``draws=1`` to opt out (e.g. a router-style call where "no tool" is a
    valid answer).

    §17.1986 — a draw whose arguments were read out of reply TEXT and whose reply stopped at its token limit is
    redrawn once at a larger budget (``cut_reply_redraw_max_tokens`` caps it); still cut, the cap's
    incomplete trailing list item is dropped, or the reply is refused (``success=False``) when the cut fell in a
    scalar. See ``app.utils.cut_reply``.
    """
    messages = _mask_messages(messages)                    # §17.2557
    route = dict(model=model, role=role, overrides=overrides, temperature=temperature,
                 tool_choice=tool_choice, fallback=fallback, draws=draws,
                 require_nonempty=require_nonempty, think=think)
    await _think_policy.hydrate()   # §17.2236 — once per process
    policy_model = _model_for_policy(model, role, overrides)
    max_tokens = _think_policy.budget_for(policy_model, max_tokens)   # §17.2237
    resp = await _tool_call_draws(messages, tools, max_tokens=max_tokens, **route)
    if not _cut_structured(resp, max_tokens):
        return resp
    _think_policy.note_cut_draw(policy_model, where="tool_call", budget=max_tokens)   # §17.2237
    who = role or model or settings.model_general
    bigger = _cut_reply.redraw_budget(max_tokens, getattr(resp, "tokens_completion", None),
                                      settings.cut_reply_redraw_max_tokens)
    if bigger > max_tokens:
        logger.warning(
            "structured_reply_cut_redraw: where=tool_call tool=%s model/role=%s budget=%d->%d (§17.1986) %s",
            resp.tool_calls[0].name, who, max_tokens, bigger, _empty_draw_diag(resp),
        )
        resp = await _tool_call_draws(messages, tools, max_tokens=bigger, **route)
        if not _cut_structured(resp, bigger):
            return resp
    return _settle_cut_tool_call(resp, who=who)


def _cut_structured(resp, budget: int) -> bool:
    """§17.1986 — a successful draw whose tool arguments were read from reply text that stopped at its limit."""
    calls = getattr(resp, "tool_calls", None) or []
    return bool(
        getattr(resp, "success", False) and calls
        and getattr(calls[0], "id", None) in _cut_reply.TEXT_READ_CALL_IDS
        and isinstance(getattr(calls[0], "arguments", None), dict)
        and _cut_reply.reply_was_cut(resp, budget)
    )


def _settle_cut_tool_call(resp, *, who: str) -> ModelResponse:
    """§17.1986 — a reply still cut after its redraw: keep what was written whole, never the stump."""
    call = resp.tool_calls[0]
    settled, dropped = _cut_reply.drop_cut_tail(call.arguments)
    if settled is not None:
        logger.warning(
            "structured_reply_cut_tail_dropped: where=tool_call tool=%s model/role=%s dropped=%r (§17.1986)",
            call.name, who, str(dropped)[:160],
        )
        resp.tool_calls = [ToolCall(id=call.id, name=call.name, arguments=settled)] + list(resp.tool_calls[1:])
        return resp
    logger.error(
        "structured_reply_cut_refused: where=tool_call tool=%s model/role=%s — the reply stopped at its token "
        "limit inside a value, nothing whole to keep (§17.1986) %s", call.name, who, _empty_draw_diag(resp),
    )
    resp.success = False
    resp.tool_calls = []
    resp.error = (
        f"structured reply for {call.name!r} was cut at its token limit (done_reason=length) and redrawn, "
        f"still cut — refused rather than repaired into a stump (§17.1986)"
    )
    return resp


async def _tool_call_draws(
    messages: list[dict[str, str]],
    tools: list[Tool],
    model: str | None = None,
    *,
    role: str | None,
    overrides: dict | None,
    temperature: float,
    max_tokens: int,
    tool_choice: str,
    fallback: str | None,
    draws: int,
    require_nonempty: str | None,
    think: bool | None,
) -> ModelResponse:
    """The §17.583 draw loop of ``tool_call`` at one budget (see its docstring)."""
    resp = None
    attempts = max(1, draws)
    # §17.1056 — a caller may switch reasoning off from the FIRST draw (a
    # classification needs none); the §17.1053 starved-draw rescue only
    # engages when the caller left it open.
    # §17.1111 — a model this process has already seen starve its budget on
    # reasoning gets think=False on the FIRST draw (the rescue below only
    # helps after a wasted one). Explicit think= is never overridden.
    think = _think_policy.resolve(_model_for_policy(model, role, overrides), think)
    for d in range(attempts):
        resp = await _tool_call_once(
            messages, tools, model,
            role=role, overrides=overrides,
            temperature=temperature, max_tokens=max_tokens,
            tool_choice=tool_choice, fallback=fallback, think=think,
        )
        # Only re-draw the "success but no usable tool args" variance. Hard
        # failures and the empty-tools short-circuit are returned as-is.
        if not tools or not resp.success:
            return resp
        _args = read_tool_args(resp)
        _usable = _args is not None
        # §17.986 — ``require_nonempty`` extends the §17.583 redraw one level
        # deeper: a tool call carrying ``{"entries": []}`` has perfectly good
        # args, so the check above returned it on the FIRST draw and the caller
        # got nothing. Measured on the live ideation path, same idea and box
        # minutes apart: one run distilled 0 entries in 0.59s, the next 4 in
        # 1.28s. Not an inert stage — an intermittent empty draw that silently
        # zeroed research for that job. Opt-in, because for some callers an
        # empty list is a legitimate answer ("no options", "nothing stale").
        if _usable and require_nonempty:
            _val = _args.get(require_nonempty)
            _usable = isinstance(_val, list) and any(
                isinstance(x, dict) for x in _val)
        if _usable:
            return resp
        # §17.987 — the redraw warning said an empty draw HAPPENED but not what
        # it WAS, which is the difference between "the model produced nothing"
        # and "the model was never really asked". Log the evidence on every
        # empty draw, including the last one (which previously returned mute).
        logger.warning(
            "tool_call_empty_redraw: model/role=%s draw=%d/%d (%s, "
            "§17.583/§17.986) %s",
            role or model or settings.model_general, d + 1, attempts,
            f"empty {require_nonempty!r} payload" if require_nonempty
            and _args is not None else "no tool args",
            _empty_draw_diag(resp),
        )
        # §17.1053 — a STARVED draw (done_reason='length', no content, no tool
        # call) is a thinking model that spent the whole num_predict budget on
        # reasoning; re-drawing identically just starves again. Live 2026-09-13
        # 20:24: /decide (deepseek-v4-pro:cloud, 768 tokens) — three draws,
        # each 768 completion tokens and '' content, then the fallback
        # decision. `generate` has had this rescue since §17.876
        # (`llm_think_off_rescue`); tool_call did not. Remaining draws run with
        # think=False so the budget goes to the answer.
        if _think_policy.is_starved(resp):   # §17.2236 — the same test the call log records
            _think_policy.note_starved_draw(
                getattr(resp, "model", "") or _model_for_policy(model, role, overrides),
                where="tool_call", budget=max_tokens,
            )
        if think is None and _draw_starved(resp):
            think = False
            logger.warning(
                "tool_call_think_off_rescue: model/role=%s draw=%d/%d starved "
                "(done_reason='length', empty) — remaining draws with think=False "
                "(§17.1053)",
                role or model or settings.model_general, d + 1, attempts,
            )
    if resp is None:                                    # §17.3327 — attempts >= 1, so the loop ran at least once
        raise RuntimeError("no model call was made (attempts < 1)")
    return resp


def _model_for_policy(model: str | None, role: str | None, overrides: dict | None) -> str:
    """§17.1111 — the model name the think policy keys on, resolved the way the
    dispatch will resolve it. Fail-soft: an unresolvable role falls back to the
    role name itself (the policy then simply never matches)."""
    try:
        if role:
            return _resolve_role(role, overrides)[0]
        return model or settings.model_general
    except Exception:
        return model or role or settings.model_general


def _note_if_starved(resp, *, where: str, budget: int | None) -> None:
    """§17.1111 — record a starved generate/chat draw with the policy (the
    rescues in llm_retry handle THIS call; the policy handles the next one)."""
    from app.utils.best_effort import best_effort
    with best_effort("think_policy_note_starved_failed", where=where):   # §17.3290 — the policy's hint only
        if resp is not None and resp.success and _think_policy.is_starved(resp):
            _think_policy.note_starved_draw(getattr(resp, "model", ""), where=where, budget=budget)


def _draw_starved(resp) -> bool:
    """§17.1053 — the draw hit the token limit with nothing usable: no tool
    call and empty content. Defensive on every field."""
    try:
        raw = getattr(resp, "raw", None) or {}
        if not isinstance(raw, dict) or raw.get("done_reason") != "length":
            return False
        msg = raw.get("message") or {}
        if msg.get("tool_calls"):
            return False
        return not (msg.get("content") or "").strip() and not (
            getattr(resp, "text", "") or "").strip()
    except Exception:
        return False


async def _tool_call_once(
    messages: list[dict[str, str]],
    tools: list[Tool],
    model: str | None = None,
    *,
    role: str | None = None,
    overrides: dict | None = None,
    temperature: float = 0.7,
    max_tokens: int = 4096,
    tool_choice: str = "auto",
    fallback: str | None = None,
    think: bool | None = None,
) -> ModelResponse:
    """One tool-call draw (native-first-then-coax + telemetry). See ``tool_call``
    for the retry wrapper (§17.583). ``think`` (§17.1053) is forwarded only to
    providers that understand it (Ollama's reasoning toggle)."""
    _reject_role_model_collision(role, model)
    _begin_trace(
        "tool_call", messages=messages,
        temperature=temperature, max_tokens=max_tokens, role=role,
    )

    if role:
        resolved_model, provider = _resolve_role(role, overrides)
        if (
            getattr(provider, "supports_native_tools", False)
            and not _model_lacks_native_tools(resolved_model)
        ):
            resp = await _native_first_then_coax(
                provider, resolved_model, messages, tools,
                temperature=temperature, max_tokens=max_tokens,
                tool_choice=tool_choice, role=role, fallback=fallback,
                think=think,
            )
            return await _record_call(resp)
        coaxed = await _tool_call_via_coaxing(
            provider, resolved_model, messages, tools,
            temperature=temperature, max_tokens=max_tokens,
            role=role, fallback=fallback, think=think,
        )
        return await _record_call(coaxed)

    # Legacy direct-model path → go through the ollama provider's tool_call.
    model = model or settings.model_general
    from app.providers import get_provider
    provider = get_provider("ollama")
    if (
        getattr(provider, "supports_native_tools", False)
        and not _model_lacks_native_tools(model)
    ):
        resp = await _native_first_then_coax(
            provider, model, messages, tools,
            temperature=temperature, max_tokens=max_tokens,
            tool_choice=tool_choice, role=None, fallback=fallback,
            think=think,
        )
        return await _record_call(resp)
    coaxed = await _tool_call_via_coaxing(
        provider, model, messages, tools,
        temperature=temperature, max_tokens=max_tokens,
        role=None, fallback=fallback, think=think,
    )
    return await _record_call(coaxed)


def _think_opts(provider, think: bool | None) -> dict:
    """§17.1053 — the reasoning toggle is an Ollama request field; every other
    provider either strips it (§17.854) or would reject it, so only Ollama
    receives it."""
    if think is None or getattr(provider, "name", "") != "ollama":
        return {}
    return {"think": think}


async def _native_first_then_coax(
    provider,
    model: str,
    messages: list[dict[str, str]],
    tools: list[Tool],
    *,
    temperature: float,
    max_tokens: int,
    tool_choice: str,
    role: str | None,
    fallback: str | None,
    think: bool | None = None,
) -> ModelResponse:
    """§17.548 — native-first tool call with a coaxing fallback.

    Tries the provider's native ``tool_call``. If the model succeeds but emits
    NO ``tool_calls`` (it answered in prose — common when the prompt doesn't
    compel the tool, and this Ollama ignores ``tool_choice`` so we can't force
    it), fall back to the JSON-coaxing path and parse the structured output
    from content. Tool-capable models that DO call the tool keep the clean,
    single-call native path; everything else still gets structured output.
    """
    resp = await _retry_provider_call(
        lambda: provider.tool_call(
            model, messages, tools,
            temperature=temperature, max_tokens=max_tokens, tool_choice=tool_choice,
            **_think_opts(provider, think),
        ),
        model=model, provider=provider, method="tool_call",
    )
    if tools and resp.success and not resp.tool_calls and (written := _tool_call_in_text(resp.text, tools)):
        resp.tool_calls = [written]                         # §17.1827 — the model wrote the call as text
        return resp
    if tools and resp.success and not resp.tool_calls:
        logger.info(
            "tool_call_native_empty_coax_fallback: model=%s role=%s "
            "(native returned no tool_calls; retrying via coaxing)",
            model, role,
        )
        # §17.610 (audit #29) — the native call above is a real billable request.
        # Record its cost/latency before the coax fallback, else it's lost from
        # llm_call_logs (the caller only records the returned coax response).
        await _record_call(resp)
        # §17.2236 — a native draw that STARVED (reasoning ate the budget) is not a model that answered in prose:
        # the coax draw at the same budget with the same reasoning starves again. Live 2026-12-04..05 the
        # citation checker paid two starved draws (25-50 s each) per call before the draw loop's rescue; the
        # coax draw now runs with thinking off unless the caller chose it.
        if _think_policy.is_starved(resp):
            _think_policy.note_starved_draw(model, where="tool_call_native", budget=max_tokens)
            if think is None:
                think = False
                logger.warning(
                    "tool_call_native_starved_coax_think_off: model=%s role=%s budget=%d — the coax draw runs "
                    "with think=False (§17.2236)", model, role, max_tokens,
                )
        return await _tool_call_via_coaxing(
            provider, model, messages, tools,
            temperature=temperature, max_tokens=max_tokens,
            role=role, fallback=fallback, think=think,
        )
    if not resp.success and role:
        resp.error = _format_provider_error(resp, role)
    return resp


async def _tool_call_via_coaxing(
    provider,
    model: str,
    messages: list[dict[str, str]],
    tools: list[Tool],
    *,
    temperature: float,
    max_tokens: int,
    role: str | None,
    fallback: str | None,
    think: bool | None = None,
) -> ModelResponse:
    """Coaxing fallback for providers without native tool support.

    Prepends a system message instructing the model to emit JSON
    matching the FIRST tool's ``input_schema``, then calls chat and
    parses the result. Multi-tool coaxing isn't expressible via a
    single prompt; callers needing that should pin a tool-capable
    provider.

    Empty ``tools`` short-circuits to a plain chat call (no schema
    injection) so the wrapper is a no-op for the empty-tools case.
    """
    if not tools:
        return await _retry_provider_call(
            lambda: provider.chat_completion(
                model, messages, temperature=temperature,
                max_tokens=max_tokens, fallback=fallback,
            ),
            model=model, provider=provider, method="chat_completion",
        )

    primary = tools[0]
    import json as _json
    schema_text = _json.dumps(primary.input_schema, indent=2)
    coaxing_system = (
        f"You must respond by calling the tool '{primary.name}'.\n"
        f"Tool description: {primary.description}\n\n"
        f"Tool input schema (JSON):\n{schema_text}\n\n"
        f"Respond with ONLY a JSON object matching the schema. "
        f"No prose, no markdown fences."
    )
    augmented = [{"role": "system", "content": coaxing_system}] + list(messages)

    # §17.547 — thinking models routed here (qwen3.5 et al.) spend tokens
    # reasoning before the JSON; floor the budget so a tight caller value
    # (e.g. research extraction's 1024) isn't consumed by reasoning alone.
    effective_max = (
        max(max_tokens, settings.tool_call_coax_min_tokens)
        if _model_lacks_native_tools(model)
        else max_tokens
    )

    resp = await _retry_provider_call(
        lambda: provider.chat_completion(
            model, augmented, temperature=temperature,
            max_tokens=effective_max, fallback=fallback,
            **_think_opts(provider, think),
        ),
        model=model, provider=provider, method="chat_completion",
    )
    if not resp.success:
        if role:
            resp.error = _format_provider_error(resp, role)
        return resp

    # §17.1824 — only an object that carries the tool's own keys is its call; a literal the reply quotes is not.
    parsed = parse_json_object_for_schema(resp.text or "", primary.input_schema)
    if isinstance(parsed, dict):
        resp.tool_calls = [ToolCall(
            id="coaxed_0",
            name=primary.name,
            arguments=parsed,
        )]
    elif written := _tool_call_in_text(resp.text, tools):
        resp.tool_calls = [written]                         # §17.1827
    return resp


def _tool_call_in_text(text: str | None, tools: list[Tool]) -> ToolCall | None:
    """§17.1827 — a call of one of ``tools`` the model wrote as text (``name(k=v, ...)``), as a ToolCall."""
    for tool in tools:
        args = parse_tool_call_text(text or "", tool.name, tool.input_schema)
        if isinstance(args, dict):
            logger.info("tool_call_written_as_text: tool=%s keys=%s", tool.name, sorted(args))
            return ToolCall(id="text_call_0", name=tool.name, arguments=args)
    return None


async def embed(
    text: str | list[str],
    model: str | None = None,
    *,
    role: str | None = None,
    overrides: dict | None = None,
) -> list[list[float]]:
    """Get embeddings. ``role=`` routes via the provider abstraction.

    Returns a list of vectors regardless of dispatch path.
    """
    _reject_role_model_collision(role, model)
    inputs = text if isinstance(text, list) else [text]
    _begin_trace("embed", messages=[{"role": "input", "content": s} for s in inputs], role=role)

    if role:
        resolved_model, provider = _resolve_role(role, overrides)
        # J.3.d — wrap provider.embed in a synthetic ModelResponse so the
        # role-path participates in cost/latency telemetry alongside the
        # legacy direct-Ollama path. Tokens are estimated from input char
        # count (OpenAI's ~4-char-per-token rule of thumb) because
        # LLMProvider.embed returns just the vector list — exact counts
        # would require widening the provider contract. For Ollama the
        # rate is 0 so the estimate doesn't affect cost; for OpenAI it
        # gives an approximate (~10%) cost reading rather than nothing.
        start = time.monotonic()
        embeddings = await provider.embed(resolved_model, inputs)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        from app.providers.base import ModelResponse
        synth = ModelResponse(
            model=resolved_model,
            success=bool(embeddings),
            total_duration_ms=elapsed_ms,
            tokens_prompt=sum(len(s) for s in inputs) // 4,
            tokens_completion=0,
            provider=provider.name,
        )
        await _record_call(synth)
        return embeddings

    model = model or settings.model_embedder_pipeline
    # §17.2095 — the one Ollama embed chokepoint: bounds each input to the
    # embedder's context and logs a failure once.
    resp = await dispatch_embed(model, inputs)
    await _record_call(resp)
    if not resp.success:
        return []
    return resp.raw.get("embeddings", [])


async def classify(
    prompt: str,
    model: str | None = None,
    *,
    role: str | None = None,
    overrides: dict | None = None,
) -> ModelResponse:
    """Lightweight classification/routing call (low temperature)."""
    _reject_role_model_collision(role, model)
    if role is None and model is None:
        # Default to the router role (preserves prior behavior of using
        # settings.model_router) — but go through the provider seam so
        # callers benefit from per-role provider routing when configured.
        role = "model_router"
    # §17.606 — model_router defaults to a thinking model (qwen3.5): num_predict
    # is a SHARED reasoning+content budget, so the old max_tokens=256 was
    # consumed by the chain-of-thought and returned empty content with no
    # retry. Route through the shared empty-guard with a generous budget so the
    # reasoning and the short classification answer can coexist (§17.465).
    from app.utils.llm_retry import generate_until_nonempty
    route_kwargs = (
        {"role": role, "overrides": overrides} if role else {"model": model}
    )
    return await generate_until_nonempty(
        generate,
        prompt,
        route_kwargs,
        system="",
        temperature=0.1,
        max_tokens=2048,
        label="classify",
    )


async def list_models() -> list[str]:
    """Return list of available Ollama models."""
    try:
        client = _get_client()
        resp = await client.get(f"{settings.ollama_base_url}/api/tags", timeout=10.0)   # §17.2561
        return [m["name"] for m in resp.json().get("models", [])]
    except Exception as e:
        logger.error("Failed to list models: %s", describe_exc(e))
        return []


async def validate_models(overrides: dict | None = None) -> Optional[list[str]]:
    """
    Check that all Ollama-routed model roles resolve to tags that exist in Ollama.
    Returns:
        list[str]: missing role=tag pairs (empty list => all present)
        None: Ollama unreachable / HTTP error / malformed response
    """
    from app.config import get_model

    OLLAMA_ROLES = [
        "model_general", "model_verifier", "model_coder",
        "model_router", "model_fallback", "model_cloud_alt",
        "model_research_extract",
        # §17.854 (audit B8) — model_triage backs the native /v1 chat surface and
        # /go synthesis; omitting it let a fresh install pass the gate then fail
        # at first triage dispatch with a much less actionable error than the 422
        # this gate exists to produce. Validated only when routed to Ollama.
        "model_triage",
    ]

    # §17.596 — only validate roles actually routed to Ollama. A role bound to
    # openai/anthropic (via overrides[f"{role}_provider"] or settings.
    # {role}_provider) resolves to a tag like gpt-4o / claude-* that will never
    # appear in Ollama's /api/tags — including it here lands it in `missing` and
    # `_require_valid_models` raises a spurious 422 that blocks core endpoints.
    # Mirrors provider_for_role()'s precedence without importing the provider
    # machinery (this module must stay importable if app.providers fails init).
    def _role_provider(role: str) -> str:
        from app.config import role_provider_name
        return role_provider_name(role, overrides)   # §17.2157 — incl. the global default

    needed = {
        role: get_model(role, overrides)
        for role in OLLAMA_ROLES
        if _role_provider(role) == "ollama"
    }

    try:
        resp = await _get_client().get(
            f"{settings.ollama_base_url}/api/tags", timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.error("validate_models: Ollama unreachable: %s", describe_exc(e))
        return None

    available = set()
    for model in data.get("models", []):
        name = model.get("name", "")
        available.add(name)
        if name.endswith(":latest"):
            available.add(name.removesuffix(":latest"))

    missing = []
    for role, tag in needed.items():
        if tag not in available and f"{tag}:latest" not in available:
            missing.append(f"{role}={tag}")

    return missing
