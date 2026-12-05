"""Sprint J.3.a — cost + latency telemetry foundation.

Two responsibilities live in this module:

1. **ContextVars for job/node association.** Every `model_router.{generate,
   chat, embed, classify, tool_call}` call lands in `record_llm_call`, which
   stamps the resulting `llm_call_logs` row with whatever job/node context
   was active. Callers that own a long-running job (`execute_next_node`,
   `refine_idea`, `_run_with_session_lifecycle`) set the ContextVars on
   entry; off-job calls (`validate_models`, standalone `/optimize`) leave
   them unset and the row gets a NULL job_id — still tracked, just
   ungrouped.

2. **`record_llm_call(resp)`** — async fire-and-forget hook. Reads the
   ContextVars, computes cost via the `model_costs` table (Ollama / unknown
   provider falls through to 0), and INSERTs an `llm_call_logs` row. Wrapped
   in try/except so telemetry never breaks the call path. The DB write
   uses a **dedicated short-lived session** so it can't conflict with the
   caller's session-lifetime policy (e.g. ``execute_next_node`` holds NO
   session open across LLM calls; this helper opens its own).

The module-private ``_telemetry_enabled`` flag flips off in tests when the
``llm_call_logs`` table isn't present (e.g. test environments that skip
the migration); production paths run with telemetry on by default.
"""
from __future__ import annotations

import logging
import re
import sys
import functools
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional

from sqlalchemy import text

logger = logging.getLogger("scaffold.cost_tracking")

# ContextVars carry job/node identity across the async boundary into
# `record_llm_call` without requiring every model_router call site to
# thread them as kwargs. See the module docstring for which entry
# points set these.
current_job_id: ContextVar[Optional[str]] = ContextVar(
    "scaffold_current_job_id", default=None,
)
current_node_id: ContextVar[Optional[str]] = ContextVar(
    "scaffold_current_node_id", default=None,
)
# §17.90 — call_kind categorizes the LLM call for the cost rollup
# (e.g. "synthesis" for the W.7 compile-time polish pass). NULL by
# default; callers wrap their LLM call in ``call_kind("synthesis")``
# to tag it. Other categories may follow but each must be explicit —
# leaving it unset is the right answer for the generic execution path.
current_call_kind: ContextVar[Optional[str]] = ContextVar(
    "scaffold_current_call_kind", default=None,
)


@contextmanager
def call_kind(kind: str) -> Iterator[None]:
    """Tag every LLM call inside the ``with`` block with ``kind``.

    Uses ContextVar.set/reset so nested scopes (and concurrent asyncio
    tasks under the same event loop) don't leak across each other —
    same semantics as the existing ``current_job_id`` / ``current_node_id``
    contract. Designed for short-lived wrapping; for long-running setters
    (e.g. an entry-point that lives for an entire job), use
    ``current_call_kind.set(...)`` directly without resetting.
    """
    token = current_call_kind.set(kind)
    try:
        yield
    finally:
        current_call_kind.reset(token)


def tagged_calls(kind: str):
    """Tag every LLM call made inside an async function with ``kind``.

    §17.1179 (audit M17/M18) — `call_kind` had exactly ONE call site in the
    codebase (`execution_compile`'s "synthesis"); everything else fell through
    to `turn_timing.default_call_kind()`, which slugifies the OPERATOR-FACING
    STATUS LINE. Measured on this database: 34.7 hours of inference across
    19,171 calls carried `call_kind IS NULL` (every background pass, because
    they run outside a turn timer), and the 668 calls that were labelled split
    one call site across 30 buckets — `assist:preparing_the_walkthrough_for_t6`
    and `…_for_add49` are the same code. So the cost of the six-pass submit
    fan-out (M17) and the ~15-call state check (M18) could not be attributed at
    all, and nothing could be bounded that could not first be measured.

    A decorator rather than eight `with` blocks at eight call sites: the tag
    belongs to the pass, and sibling call sites drift.
    """
    def decorate(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            with call_kind(kind):
                return await fn(*args, **kwargs)
        wrapper.__scaffold_call_kind__ = kind
        return wrapper
    return decorate


def tagged_stream(kind: str):
    """``tagged_calls`` for an async GENERATOR (§17.2197): the tag is set around each step of the generator
    only, so it never leaks into the consumer's code between yields."""
    def decorate(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            agen = fn(*args, **kwargs)
            try:
                while True:
                    with call_kind(kind):
                        try:
                            item = await agen.__anext__()
                        except StopAsyncIteration:
                            return
                    yield item
            finally:
                await agen.aclose()
        wrapper.__scaffold_call_kind__ = kind
        return wrapper
    return decorate


#: §17.2197 — frames that are plumbing between a caller and the model, never the caller itself.
_PLUMBING_PREFIXES = ("app.model_router", "app.utils.", "app.providers", "app.observability", "asyncio",
                      "contextlib", "functools", "tenacity", "anyio")
#: a step key inside an operator-facing stage label ("…_for_t6", "…_for_add49") — one call site, one bucket.
_STEP_KEY_RE = re.compile(r"_(?:for|on|of)_(?:t|add|ask|rd)\d+[a-z]?\b|_(?:t|add)\d+\b")


def _caller_kind() -> Optional[str]:
    """``auto:<module>.<function>`` for the first frame outside the model plumbing, or None."""
    f = sys._getframe(2)
    while f is not None:
        mod = f.f_globals.get("__name__", "") or ""
        if mod.startswith("app.") and not mod.startswith(_PLUMBING_PREFIXES):
            short = mod.removeprefix("app.modules.").removeprefix("app.")
            return f"auto:{short}.{f.f_code.co_name}"[:96]
        f = f.f_back
    return None


def resolve_call_kind() -> Optional[str]:
    """§17.2197 — THE call_kind of the call being recorded; both recorders (llm_call_logs, llm_traces) use it.

    An explicit tag wins; inside an assist turn, the stage (with its step key removed, so one call site is one
    bucket); otherwise the calling function. Before, llm_traces read only the explicit tag: 2,343 of 2,475 rows
    (95%) had none, and the turn stages split one call site across a bucket per step."""
    kind = current_call_kind.get()
    if kind:
        return kind
    try:
        from app.utils import turn_timing
        staged = turn_timing.default_call_kind()
    except Exception:
        staged = None
    if staged:
        return _STEP_KEY_RE.sub("", staged)
    try:
        return _caller_kind()
    except Exception:
        return None


#: §17.2159 — a dated snapshot id the hosted APIs echo back
#: (``gpt-4o-2024-08-06``, ``claude-sonnet-4-5-20250929``). The seeded rate is
#: keyed on the undated alias, so an exact-only lookup priced every call $0.
_DATED_SUFFIX_RE = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")

#: (provider, model) pairs already warned about pricing at $0 (one WARNING each).
_ZERO_COST_WARNED: set[tuple[str, str]] = set()


async def _lookup_rate(db, provider: str, model: str) -> tuple[float, float]:
    """Return ``(input_per_1m_usd, output_per_1m_usd)`` for the given
    provider/model. Missing row → (0, 0) so unknown providers and local
    Ollama models surface as zero cost without seed updates.

    §17.2159 — an exact miss on a dated snapshot id retries the undated alias.
    """
    rate = await _lookup_rate_exact(db, provider, model)
    if rate is None and model and _DATED_SUFFIX_RE.search(model):
        rate = await _lookup_rate_exact(db, provider, _DATED_SUFFIX_RE.sub("", model))
    return rate or (0.0, 0.0)


async def _lookup_rate_exact(db, provider: str, model: str) -> tuple[float, float] | None:
    if not provider or not model:
        return None
    try:
        row = await db.execute(
            text(
                "SELECT input_per_1m_usd, output_per_1m_usd "
                "FROM model_costs "
                "WHERE provider = :p AND model = :m"
            ),
            {"p": provider, "m": model},
        )
        rec = row.first()
    except Exception:
        return None
    if rec is None:
        return None
    return float(rec[0] or 0.0), float(rec[1] or 0.0)


async def compute_cost_usd(
    db,
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> float:
    """Compute total USD cost for one LLM call.

    Formula: ``(prompt_tokens × input_rate + completion_tokens × output_rate) / 1_000_000``.
    Missing rate row → 0. Negative or zero token counts → 0 (defensive
    against partial provider responses).
    """
    if prompt_tokens <= 0 and completion_tokens <= 0:
        return 0.0
    in_rate, out_rate = await _lookup_rate(db, provider, model)
    if in_rate == 0.0 and out_rate == 0.0:
        # §17.2159 — a hosted call priced at $0 makes cost_budget_usd blind;
        # say so once per model instead of silently recording nothing.
        if provider and provider != "ollama" and (provider, model) not in _ZERO_COST_WARNED:
            _ZERO_COST_WARNED.add((provider, model))
            logger.warning(
                "llm_cost_unpriced provider=%s model=%s -- no model_costs row; "
                "this call (and cost_budget_usd) counts $0 until one is added",
                provider, model,
            )
        return 0.0
    pt = max(0, prompt_tokens)
    ct = max(0, completion_tokens)
    return (pt * in_rate + ct * out_rate) / 1_000_000.0


async def record_llm_call(resp) -> None:
    """Insert one ``llm_call_logs`` row for a completed LLM call.

    ``resp`` is a ``ModelResponse``-shaped object (carries provider,
    model, tokens_prompt, tokens_completion, total_duration_ms, success).
    Runs in its own short-lived async session so it can't deadlock
    against a caller that's already holding a session open.

    Failures swallowed at WARNING — telemetry must never break the
    LLM call path. If the ``llm_call_logs`` table is missing (test env
    without the J.3 migration), the warning fires once and subsequent
    calls silently skip.
    """
    try:
        # Defer the import so module-level loading order doesn't matter
        # (model_router is imported very early; cost_tracking sits below
        # the model_router boundary). Same pattern as `app.modules`
        # callers that lazy-import `app.model_router`.
        from app.database import async_session
    except Exception:
        return  # database wiring unavailable — silently skip

    provider = (getattr(resp, "provider", "") or "").strip()
    model = (getattr(resp, "model", "") or "").strip()
    prompt_tokens = int(getattr(resp, "tokens_prompt", 0) or 0)
    completion_tokens = int(getattr(resp, "tokens_completion", 0) or 0)
    latency_ms = int(getattr(resp, "total_duration_ms", 0) or 0)
    success = bool(getattr(resp, "success", False))
    # §17.1139 (ledger L-7) — keep WHY it failed: the provider's/driver's text,
    # bounded. A zero-latency `success=false` row was unclassifiable before.
    error = None if success else (str(getattr(resp, "error", "") or "")[:300] or None)

    job_id = current_job_id.get()
    node_id = current_node_id.get()
    # §17.1109 (ledger L-1) — accrue latency to the active assist turn's stage. §17.2197 — the kind comes from
    # the one resolver both recorders share. Fail-soft like everything else here.
    kind = resolve_call_kind()
    try:
        from app.utils import turn_timing
        turn_timing.note_llm_call(latency_ms)
    except Exception:
        pass

    try:
        async with async_session() as db:
            cost = await compute_cost_usd(
                db, provider, model, prompt_tokens, completion_tokens,
            )
            await db.execute(
                text(
                    "INSERT INTO llm_call_logs ("
                    "  job_id, node_id, provider, model, "
                    "  prompt_tokens, completion_tokens, latency_ms, "
                    "  cost_usd, success, call_kind, error"
                    ") VALUES ("
                    "  :job_id, :node_id, :provider, :model, "
                    "  :prompt_tokens, :completion_tokens, :latency_ms, "
                    "  :cost_usd, :success, :call_kind, :error"
                    ")"
                ),
                {
                    "job_id": job_id,
                    "node_id": node_id,
                    "provider": provider or "unknown",
                    "model": model or "unknown",
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "latency_ms": latency_ms,
                    "cost_usd": cost,
                    "success": success,
                    "call_kind": kind,
                    "error": error,
                },
            )
            await db.commit()
    except Exception as exc:
        # Cost-tracking failures must never break the LLM call path.
        # Warning so silent breakage shows up in logs but doesn't bubble.
        logger.warning(
            "record_llm_call_failed: provider=%s model=%s error=%s",
            provider, model, exc,
        )

    # Sprint X.26 — Prometheus mirror. Runs after the DB insert so a
    # failed insert still produces a metric (the operator sees the
    # "DB sink down" symptom in the metric stream too).
    try:
        from app.observability import metrics as _metrics
        _metrics.record_llm_call(
            provider=provider, model=model,
            success=success, latency_ms=latency_ms,
        )
    except Exception:
        logger.debug("record_llm_call_metrics_failed", exc_info=True)
