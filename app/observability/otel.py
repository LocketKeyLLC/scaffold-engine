"""Sprint X.26 — OpenTelemetry init (strictly opt-in).

The OTel SDK and its instrumentation packages are NOT imported at module
load time — they're only imported inside `init_tracing()`, which is a
no-op unless `settings.otel_enabled` is True and an OTLP HTTP endpoint
is configured. This keeps the orchestrator's import graph and memory
footprint unchanged for the default (off) case.

Endpoint env: `OTEL_OTLP_ENDPOINT` (e.g. `http://otel-collector:4318/v1/traces`).
Service name: `OTEL_SERVICE_NAME` (default `scaffold-engine`).

When enabled, three instrumentations are wired:

  * FastAPI    — request spans w/ method, route, status
  * httpx      — outbound HTTP (Ollama, SearXNG, GitHub) propagated
  * asyncpg    — DB query spans

These cover ~all hot paths without manual span code. Failures during
init log a warning and abort tracing — the orchestrator continues to
run uninstrumented rather than refusing to start.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Mapping

from app.config import settings

logger = logging.getLogger("scaffold.otel")

_initialized: bool = False
_fastapi_instrumented: bool = False


def is_initialized() -> bool:
    return _initialized


def batch_processor_kwargs() -> dict[str, int]:
    """§17.2092 — the BatchSpanProcessor's sizing from settings (see the otel_bsp_* fields for the reasons). A batch
    larger than the queue is clamped to it — the SDK refuses that pair, and the refusal would turn tracing off."""
    queue = settings.otel_bsp_max_queue_size
    return {
        "max_queue_size": queue,
        "max_export_batch_size": min(settings.otel_bsp_max_export_batch_size, queue),
        "schedule_delay_millis": settings.otel_bsp_schedule_delay_ms,
    }


#: the SDK's own header variables, most specific first (OTLP exporter spec)
_OTLP_HEADER_ENVS = ("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "OTEL_EXPORTER_OTLP_HEADERS")


def exporter_headers(environ: Mapping[str, str] | None = None) -> dict[str, str] | None:
    """§17.3070 — the headers the OTLP span exporter sends, or None to leave them to the SDK.

    With ``settings.phoenix_api_key`` set (Phoenix runs with auth on), the exporter sends ``Authorization: Bearer
    <key>``. Passing ``headers=`` makes the SDK ignore OTEL_EXPORTER_OTLP_(TRACES_)HEADERS, so those are parsed here
    and kept; an ``authorization`` header the operator set there wins over the key. Without a key this returns None
    and the SDK reads those variables itself, exactly as before. The value is never logged.
    """
    key = settings.phoenix_api_key.get_secret_value().strip()
    if not key:
        return None
    from opentelemetry.util.re import parse_env_headers

    env = os.environ if environ is None else environ
    headers: dict[str, str] = {}
    for name in _OTLP_HEADER_ENVS:
        raw = (env.get(name) or "").strip()
        if raw:
            headers = {k.lower(): v for k, v in parse_env_headers(raw, liberal=True).items()}
            break
    headers.setdefault("authorization", f"Bearer {key}")
    return headers


#: §17.2092 — one line per kind of exporter trouble per window, not one per retry.
EXPORTER_LOG_WINDOW_S: float = 60.0


def counting_batch_processor(exporter, *, window_s: float = EXPORTER_LOG_WINDOW_S, **kwargs):
    """§17.2092 — a BatchSpanProcessor that counts the spans its full queue drops and says how many.

    The SDK logs "Queue full, dropping Span." once per 20 s (its own DuplicateFilter) whatever the number dropped:
    on 2026-11-30 that one line stood for thousands of spans. This processor counts each span that arrives at a full
    queue (the SDK drops the oldest to make room) and logs one ``otel_spans_dropped`` line per ``window_s`` with the
    count, and once more at flush/shutdown. ``kwargs`` are the SDK's (``batch_processor_kwargs()``). The queue is read
    just before the SDK's emit, without its lock, so a batch the worker pops in between can make a count up to one
    batch high — an operator's number, not an audit.
    """
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    class CountingBatchSpanProcessor(BatchSpanProcessor):
        def __init__(self) -> None:
            super().__init__(exporter, **kwargs)
            self.dropped_total = 0
            self._dropped_pending = 0
            self._window_start = time.monotonic()
            self._count_lock = threading.Lock()

        def on_end(self, span) -> None:
            inner = self._batch_processor
            sampled = not span.context or span.context.trace_flags.sampled
            if sampled and len(inner._queue) >= inner._max_queue_size:
                with self._count_lock:
                    self._dropped_pending += 1
                    self.dropped_total += 1
            super().on_end(span)
            if self._dropped_pending:
                self._report(force=False)

        def _report(self, *, force: bool) -> None:
            now = time.monotonic()
            with self._count_lock:
                if not self._dropped_pending or (not force and now - self._window_start < window_s):
                    return
                dropped, self._dropped_pending = self._dropped_pending, 0
                started, self._window_start = self._window_start, now
            logger.warning(
                'event="otel_spans_dropped" dropped=%d in_last_s=%.0f total=%d max_queue_size=%d '
                "(the collector was slow or refusing; raise OTEL_BSP_MAX_QUEUE_SIZE if this recurs)",
                dropped, now - started, self.dropped_total, self._batch_processor._max_queue_size,
            )

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            flushed = super().force_flush(timeout_millis)
            self._report(force=True)
            return flushed

        def shutdown(self) -> None:
            super().shutdown()
            self._report(force=True)

    return CountingBatchSpanProcessor()


class RepeatThrottle(logging.Filter):
    """Pass the first record of each message template per ``window_s``; count the rest. The first record after a
    window carries how many were held back ("… (9 more like this in the last 60 s)").

    Keyed on the unformatted template (``record.msg``), so "retrying in 0.99s" and "retrying in 2.24s" are one kind.
    The exporter logs from its worker thread, hence the lock.
    """

    def __init__(self, window_s: float = EXPORTER_LOG_WINDOW_S, clock: Callable[[], float] = time.monotonic):
        super().__init__()
        self._window_s = window_s
        self._clock = clock
        self._lock = threading.Lock()
        self._seen: dict[tuple[str, str], list[float | int]] = {}  # key -> [window start, held back]

    def filter(self, record: logging.LogRecord) -> bool:
        key = (record.name, str(record.msg))
        now = self._clock()
        with self._lock:
            state = self._seen.get(key)
            if state is not None and now - state[0] < self._window_s:
                state[1] += 1
                return False
            held = int(state[1]) if state is not None else 0
            self._seen[key] = [now, 0]
        if held:
            record.msg = f"{record.msg} ({held} more like this in the last {self._window_s:.0f} s)"
        return True


def _exporter_loggers() -> list[logging.Logger]:
    """The loggers the installed SDK writes export trouble to, read from its own modules (a hard-coded name would go
    blind when the SDK moves the code): the OTLP HTTP exporter's (transient errors, retries, give-ups) and the batch
    processor's ("Queue full, dropping Span.")."""
    import importlib

    out: list[logging.Logger] = []
    for module_name in (
        "opentelemetry.exporter.otlp.proto.http.trace_exporter",
        "opentelemetry.exporter.otlp.common.http",
        "opentelemetry.sdk._shared_internal",
        "opentelemetry.sdk.trace.export",
    ):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        found = getattr(module, "_logger", None)
        log = found if isinstance(found, logging.Logger) else logging.getLogger(module_name)
        if log not in out:
            out.append(log)
    return out


def throttle_exporter_logs() -> list[logging.Logger]:
    """Attach one RepeatThrottle to each exporter logger (idempotent). Returns the loggers it covers."""
    loggers = _exporter_loggers()
    for log in loggers:
        if not any(isinstance(f, RepeatThrottle) for f in log.filters):
            log.addFilter(RepeatThrottle())
    return loggers


def instrument_fastapi(app) -> bool:
    """§17.438 — attach the OTel FastAPI request-span middleware.

    MUST be called at app-BUILD time (before startup): instrument_app adds a
    middleware, and Starlette raises "Cannot add middleware after an
    application has started" if called from lifespan (which is what aborted
    OTel init when Phoenix was first activated). The TracerProvider it uses is
    set later by init_tracing() in lifespan — fine, since the middleware reads
    the provider at request time. No-op unless otel_enabled; idempotent;
    never raises fatally.
    """
    global _fastapi_instrumented
    if _fastapi_instrumented:
        return True
    if not settings.otel_enabled:
        return False
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        FastAPIInstrumentor.instrument_app(app, excluded_urls="/health,/metrics")
        _fastapi_instrumented = True
        logger.info('event="otel_fastapi_instrumented"')
        return True
    except Exception as exc:
        logger.warning('event="otel_fastapi_instrument_failed" err=%s', exc)
        return False


def init_tracing(app) -> bool:
    """Initialize OTel tracing if env-configured. Returns True when wired,
    False when skipped or failed. ``app`` is the FastAPI app for the
    FastAPIInstrumentor hook.

    Idempotent: subsequent calls are no-ops.
    """
    global _initialized
    if _initialized:
        return True
    if not settings.otel_enabled:
        return False
    endpoint = (settings.otel_otlp_endpoint or "").strip()
    if not endpoint:
        logger.info(
            'event="otel_skipped" reason="no_endpoint" '
            "(set otel_otlp_endpoint to enable)",
        )
        return False

    try:
        # All imports inline so the SDK is never loaded when OTel is off.
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: F401 — the import check for the SDK
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
    except ImportError as exc:
        # OTel deps not installed → operator opted in via env but didn't
        # install the packages. Warn loudly so the misconfig is visible.
        logger.warning(
            'event="otel_init_failed" reason="import_error" err=%s '
            "(pip install -r requirements.txt to pick up opentelemetry-* deps)",
            exc,
        )
        return False

    try:
        resource = Resource.create({"service.name": settings.otel_service_name})
        provider = TracerProvider(resource=resource)
        provider.add_span_processor(
            counting_batch_processor(
                OTLPSpanExporter(endpoint=endpoint, timeout=settings.otel_export_timeout_s,
                                 headers=exporter_headers()),
                **batch_processor_kwargs(),
            )
        )
        trace.set_tracer_provider(provider)
        throttle_exporter_logs()

        # §17.438 — FastAPI request-span instrumentation is attached at
        # app-BUILD time by instrument_fastapi() (called from main.py), NOT
        # here: instrument_app adds a middleware and this runs in lifespan,
        # where Starlette rejects it. Doing it here aborted the whole init
        # (and thus the gen_ai LLM spans) when Phoenix was first activated.
        #
        # httpx + asyncpg are best-effort — we wire what's installed and
        # log per-instrumentation failures without aborting the whole init.
        # §17.277 — bumped DEBUG → WARNING. DEBUG is invisible by default;
        # a misconfigured OTEL endpoint (or a missing instrumentation
        # package) would silently lose distributed-trace coverage without
        # any operator-visible signal. WARNING surfaces it on the normal
        # log stream while still not aborting init (best-effort intact).
        try:
            from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
            HTTPXClientInstrumentor().instrument()
        except Exception as exc:
            logger.warning("otel_httpx_instrument_failed: err=%s", exc)
        try:
            from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor
            AsyncPGInstrumentor().instrument()
        except Exception as exc:
            logger.warning("otel_asyncpg_instrument_failed: err=%s", exc)

        _initialized = True
        logger.info(
            'event="otel_initialized" service=%s endpoint=%s phoenix_key=%s',
            settings.otel_service_name, endpoint, "set" if settings.phoenix_api_key.get_secret_value() else "unset",
        )
        return True
    except Exception as exc:
        logger.warning('event="otel_init_failed" err=%s', exc)
        return False
