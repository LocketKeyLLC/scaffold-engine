"""Scaffold Engine — Performance logging middleware.

Logs the wall-clock duration of every HTTP request. Emits both
duration_ms (int) and duration_s (float) so percentile aggregation
across log stores stays straightforward. Read-only SPA polls (/health,
/work, /jobs, /status, /auth/account/status) are gated to DEBUG when 2xx and
fast (§17.2096), INFO when slow or 4xx, WARNING on 5xx.

History note: this module also used to expose ``log_model_call()``,
which persisted per-LLM-call metrics to a ``performance_logs`` table.
J.3.a (migration 030) replaced that path with ``_record_call`` writing
to ``llm_call_logs``; the helper became dead code immediately and the
table accumulated nothing thereafter. Both were dropped by X.22 +
migration 031.
"""
from __future__ import annotations

import logging
import time

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import StreamingResponse

logger = logging.getLogger("scaffold.perf")

# /health polling: log at DEBUG when duration is below threshold, INFO above.
# §17.2096 — widened from /health alone to every read-only path an open SPA tab
# polls. Measured on the laptop engine (2026-12-01, 24 h): /work and /jobs ~7,731
# each, /status 2,577 — ~19,000 http_request_completed lines a day from one idle
# tab. A routine poll (2xx, fast) logs at DEBUG; a slow one at INFO, a 4xx at
# INFO and a 5xx at WARNING, so what is worth reading still is. Exact paths only:
# /jobs/{id}/... and every write keep their INFO line.
_POLL_PATHS = frozenset({"/health", "/work", "/jobs", "/status", "/auth/account/status"})
# 200 ms: the polls answer in 7–16 ms warm (/health ~43 ms); 10x that is a
# request worth a line, well under the SPA's own 4–15 s poll interval.
_POLL_SLOW_MS = 200


def poll_log_level(method: str, path: str, status: int, elapsed_ms: int) -> int:
    """§17.2096 — the level an access line logs at."""
    if status >= 500:
        return logging.WARNING if path in _POLL_PATHS else logging.INFO
    if (method == "GET" and path in _POLL_PATHS and 200 <= status < 300
            and elapsed_ms < _POLL_SLOW_MS):
        return logging.DEBUG
    return logging.INFO


# ---------------------------------------------------------------------------
# HTTP request timing middleware
# ---------------------------------------------------------------------------
class PerformanceMiddleware(BaseHTTPMiddleware):
    """Log wall-clock duration of every HTTP request."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint,
    ) -> Response:
        start = time.monotonic()
        response = await call_next(request)
        elapsed_s = time.monotonic() - start
        elapsed_ms = int(elapsed_s * 1000)

        path = request.url.path
        # §17.2096 — routine polls at DEBUG; slow / failed polls and everything else at INFO+.
        level = poll_log_level(request.method, path, response.status_code, elapsed_ms)

        logger.log(
            level,
            "http_request_completed: method=%s path=%s status=%d "
            "duration_ms=%d duration_s=%.3f",
            request.method, path,
            response.status_code, elapsed_ms, elapsed_s,
        )
        # Sprint X.26 — record into Prometheus. Use the matched route's
        # path template when available so per-id paths (/jobs/{id}/...)
        # don't explode label cardinality.
        # §17.411 — unrouted requests (404s before route resolution) have no
        # route in scope. Bucket them under a single "__unmatched__" sentinel
        # rather than the literal URL, so a path fuzzer/scanner hitting many
        # distinct unmatched paths can't blow up http_requests_total label
        # cardinality (and the Prometheus scrape memory). The literal path is
        # still in the structured perf log line above for per-request detail.
        try:
            from app.observability import metrics as _metrics
            route = request.scope.get("route")
            template = getattr(route, "path", None) or "__unmatched__"
            _metrics.record_http_request(
                method=request.method,
                path_template=template,
                status=response.status_code,
                duration_s=elapsed_s,
            )
        except Exception:
            logger.debug("perf_metrics_record_failed", exc_info=True)
        # Streaming responses have already emitted headers when call_next
        # returns; mutating ``response.headers`` here is a silent no-op for
        # the wire. Skip the header set so the intent is clear.
        if not isinstance(response, StreamingResponse):
            response.headers["X-Request-Duration-Ms"] = str(elapsed_ms)
        return response
