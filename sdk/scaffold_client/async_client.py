"""Asynchronous client for the Scaffold Engine orchestrator.

Mirrors ``Client`` (sync) for non-streaming endpoints — same resource
sub-objects, same method signatures, just ``await``-able. Adds streaming
helpers for the four SSE-based endpoints:

- ``aiter_research(topic, ...)``        → ``POST /research``
- ``aiter_research_reply(session_id, reply)`` → ``POST /research/reply``
- ``aiter_research_pdf(pdf, ...)``       → ``POST /research/pdf`` (multipart)
- ``aiter_execute_all(job_id, ...)``     → ``POST /execute/all``
- ``aiter_resume_job(job_id, ...)``      → ``POST /jobs/{job_id}/resume``

- ``aiter_research_run(run_id, ...)``   → ``GET /research/runs/{run_id}/stream``
  (tail a detached run started with ``start_research_run``)

Each yields ``{"event": str, "data": Any}`` dicts, plus ``"id"`` once the
stream sends event ids (§17.2797). Heartbeat comments (``: keepalive``) are
filtered by default; pass ``include_heartbeats=True`` to surface them.

§17.2796 — what breaking out of the ``async for`` (or a dropped connection)
does depends on the endpoint:

- ``aiter_execute_all`` / ``aiter_resume_job`` / ``aiter_research_run`` tail
  a DETACHED run (§17.1007/§17.1120): disconnecting drops this subscriber and
  the run keeps going. Re-attach with ``last_event_id=<the last event's id>``
  to resume after it; stop the run with ``cancel_job`` /
  ``cancel_research_run``.
- ``aiter_research`` / ``aiter_research_reply`` / ``aiter_research_pdf`` ARE
  the run: disconnecting finalizes the research session as ``cancelled``.
  Prefer ``start_research_run`` + ``aiter_research_run`` for long research.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, AsyncIterator, Literal

import httpx

from . import _transport
from ._async_resources import (
    AsyncAssistResource,
    AsyncDagResource,
    AsyncGtResource,
    AsyncJobsResource,
    AsyncModelsResource,
    AsyncObservabilityResource,
    AsyncPromptsResource,
    AsyncRagResource,
    AsyncResearchResource,
    AsyncScheduleResource,
    AsyncTemplatesResource,
)
from ._resources import _drop_none
from ._sse import parse_sse_lines
from ._version import __version__


class AsyncClient:
    """Async HTTP client for the Scaffold Engine API."""

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        api_key: str | None = None,
        *,
        timeout: float = 30.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        headers: dict[str, str] = {"User-Agent": f"scaffold-client/{__version__}"}
        if api_key:
            headers["X-API-Key"] = api_key
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            timeout=timeout,
            # §17.421 — a JSON API client has no reason to follow redirects, and
            # httpx does NOT strip custom headers (X-API-Key) on a cross-host
            # 3xx, so following one would leak the key to the redirect target.
            follow_redirects=False,
        )

        self.jobs = AsyncJobsResource(self)
        self.dag = AsyncDagResource(self)
        self.prompts = AsyncPromptsResource(self)
        self.gt = AsyncGtResource(self)
        self.rag = AsyncRagResource(self)
        self.schedule = AsyncScheduleResource(self)
        self.assist = AsyncAssistResource(self)
        self.research = AsyncResearchResource(self)
        self.models = AsyncModelsResource(self)
        self.observability = AsyncObservabilityResource(self)
        self.templates = AsyncTemplatesResource(self)  # §17.3050

    # ------------------------------------------------------------------
    # Generic dispatch
    # ------------------------------------------------------------------

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        """Generic dispatch. Raises ``ScaffoldError`` subclass on failure. ``idempotency_key``: see
        ``Client.request`` (§17.2911)."""
        if idempotency_key is None:
            try:
                resp = await self._http.request(method, path, params=params, json=json)
            except Exception as exc:
                raise _transport.translate_request_error(exc, url=self.base_url) from None
            _transport.raise_for_status(resp)
            return _transport.parse_body(resp)
        headers = {_transport.IDEMPOTENCY_HEADER: idempotency_key}
        attempt = 0
        while True:
            try:
                resp = await self._http.request(method, path, params=params, json=json, headers=headers)
            except Exception as exc:
                delay = _transport.idempotent_retry_delay(attempt, None)
                if delay is None:
                    raise _transport.translate_request_error(exc, url=self.base_url) from None
            else:
                delay = _transport.idempotent_retry_delay(attempt, resp)
                if delay is None:
                    _transport.raise_for_status(resp)
                    return _transport.parse_body(resp)
            await asyncio.sleep(delay)
            attempt += 1

    # ------------------------------------------------------------------
    # Top-level workflow methods (mirror Client)
    # ------------------------------------------------------------------

    async def health(self) -> dict[str, Any]:
        return await self.request("GET", "/health")

    async def status(self) -> dict[str, Any]:
        return await self.request("GET", "/status")

    async def config(self) -> dict[str, Any]:
        """``GET /config`` — see ``Client.config`` for redaction details."""
        return await self.request("GET", "/config")

    async def logs(self, job_id: str, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        return await self.request(
            "GET", f"/logs/{job_id}", params={"limit": limit, "offset": offset}
        )

    async def ideate(
        self,
        idea: str,
        *,
        domain: str | None = None,
        model: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body = _drop_none({"idea": idea, "domain": domain, "model": model})
        return await self.request("POST", "/ideate", json=body,
                                  idempotency_key=idempotency_key or _transport.new_idempotency_key())

    async def ideate_start(
        self,
        idea: str,
        *,
        domain: str | None = None,
        model: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """``POST /ideate/start`` — async kickoff: returns ``{job_id, status}``
        immediately, runs Phase 1 in the background. See the sync client for
        the rationale vs :meth:`ideate`."""
        body = _drop_none({"idea": idea, "domain": domain, "model": model})
        return await self.request("POST", "/ideate/start", json=body,
                                  idempotency_key=idempotency_key or _transport.new_idempotency_key())

    async def confirm(
        self,
        job_id: str,
        *,
        feedback: str | None = None,
        push_to_github: bool = False,
    ) -> dict[str, Any]:
        body = _drop_none({
            "job_id": job_id,
            "feedback": feedback,
            "push_to_github": push_to_github,
        })
        return await self.request("POST", "/ideate/confirm", json=body)

    async def optimize(
        self,
        prompt: str,
        *,
        model_optimizer: str | None = None,
        model_verifier: str | None = None,
        skip_verify: bool = False,
    ) -> dict[str, Any]:
        body = _drop_none({
            "prompt": prompt,
            "model_optimizer": model_optimizer,
            "model_verifier": model_verifier,
            "skip_verify": skip_verify,
        })
        return await self.request("POST", "/optimize", json=body)

    async def execute(
        self,
        job_id: str,
        *,
        skip_optimize: bool = False,
        skip_verify: bool = False,
    ) -> dict[str, Any]:
        return await self.request(
            "POST",
            "/execute",
            json={
                "job_id": job_id,
                "skip_optimize": skip_optimize,
                "skip_verify": skip_verify,
            },
        )

    async def skip(self, job_id: str, node_key: str, reason: str | None = None) -> dict[str, Any]:
        """``POST /skip`` — mark a node as ``skipped`` and unblock downstream work.

        ``reason`` (§17.2065) is recorded on the step with the caller's identity
        (§17.2797 — the sync ``Client.skip`` had it; this one did not)."""
        body: dict[str, Any] = {"job_id": job_id, "node_key": node_key}
        if reason:
            body["reason"] = reason
        return await self.request("POST", "/skip", json=body)

    async def cancel_job(self, job_id: str, *, reason: str | None = None) -> dict[str, Any]:
        """``POST /jobs/{job_id}/cancel`` — stop a job, including a detached run
        that ``aiter_execute_all`` was tailing (disconnecting does not stop it)."""
        return await self.jobs.cancel(job_id, reason=reason)

    async def start_research_run(
        self,
        topic: str,
        *,
        depth: Literal["shallow", "medium", "deep"] = "medium",
        domain: str | None = None,
    ) -> dict[str, Any]:
        """``POST /research/runs`` — start research as a DETACHED run; returns
        ``{run_id, status, topic, depth}`` at once. Tail it with
        ``aiter_research_run``; a dropped tail never cancels the run."""
        body = _drop_none({"topic": topic, "depth": depth, "domain": domain})
        return await self.request("POST", "/research/runs", json=body)

    async def start_research_reply_run(self, session_id: str, reply: str) -> dict[str, Any]:
        """``POST /research/runs/reply`` — answer an ``awaiting_reply`` session as a
        detached run (same contract as ``start_research_run``)."""
        return await self.request(
            "POST", "/research/runs/reply", json={"session_id": session_id, "reply": reply},
        )

    async def cancel_research_run(self, run_id: str) -> dict[str, Any]:
        """``POST /research/runs/{run_id}/cancel`` — stop a detached research run."""
        return await self.request("POST", f"/research/runs/{run_id}/cancel")

    # ------------------------------------------------------------------
    # SSE streaming
    # ------------------------------------------------------------------

    async def _stream(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        include_heartbeats: bool = False,
        last_event_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Open an SSE stream and yield parsed event dicts.

        §17.2797 — ``last_event_id`` is sent as the ``Last-Event-ID`` header so a
        run-broker stream resumes after that event instead of from the start.

        Errors at request time (connect/timeout) raise the usual
        ``ScaffoldError`` subclasses. Non-2xx responses are converted by
        ``_transport.raise_for_status`` after the body is read. Mid-stream
        connection errors propagate as raw httpx exceptions — the caller
        should treat ``async for`` interruption as an abnormal end.

        §17.421 — httpx's ``.stream()`` is LAZY: it returns a context manager
        and the connect happens on ``__aenter__``, NOT on the ``.stream()``
        call. So the connect/timeout translation MUST wrap the enter; the
        pre-§17.421 code wrapped the bare (never-raising) ``.stream()`` call,
        which leaked raw ``httpx.ConnectError`` / ``TimeoutException`` out of
        every streaming endpoint when the orchestrator was down.
        """
        headers = {"Last-Event-ID": last_event_id} if last_event_id else None
        stream_ctx = self._http.stream(
            method, path, params=params, json=json, files=files, data=data, headers=headers,
        )
        try:
            resp = await stream_ctx.__aenter__()
        except Exception as exc:
            raise _transport.translate_request_error(exc, url=self.base_url) from None

        try:
            if resp.status_code >= 400:
                # Drain the body so error mapping has a meaningful detail.
                await resp.aread()
                _transport.raise_for_status(resp)

            async for event in parse_sse_lines(
                resp.aiter_lines(), include_heartbeats=include_heartbeats
            ):
                yield event
        finally:
            # Always close the stream — covers normal completion, a
            # raise_for_status ScaffoldError, a mid-stream httpx error (which
            # still propagates raw, as documented), and the clean-disconnect
            # path when the consumer breaks out of the ``async for``.
            await stream_ctx.__aexit__(None, None, None)

    async def aiter_research(
        self,
        topic: str,
        *,
        depth: Literal["shallow", "medium", "deep"] = "medium",
        domain: str | None = None,
        include_heartbeats: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream ``POST /research`` — autonomous topic research.

        Yields events like ``iteration_started``, ``search_complete``,
        ``extraction_complete``, ``contradictions_detected``,
        ``ingestion_complete``, ``convergence``. Terminal events depend
        on the run; downstream code should branch on ``event["event"]``.
        """
        body = _drop_none({"topic": topic, "depth": depth, "domain": domain})
        async for event in self._stream(
            "POST", "/research", json=body, include_heartbeats=include_heartbeats,
        ):
            yield event

    async def aiter_research_reply(
        self,
        session_id: str,
        reply: str,
        *,
        include_heartbeats: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream ``POST /research/reply`` — resume a paused research session."""
        body = {"session_id": session_id, "reply": reply}
        async for event in self._stream(
            "POST", "/research/reply", json=body, include_heartbeats=include_heartbeats,
        ):
            yield event

    async def aiter_research_pdf(
        self,
        pdf: bytes | str | os.PathLike,
        *,
        extractor: Literal["auto", "pypdf", "plumber"] = "auto",
        domain: str | None = None,
        filename: str | None = None,
        include_heartbeats: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream ``POST /research/pdf`` — ingest a PDF (multipart upload)."""
        if isinstance(pdf, (str, os.PathLike)):
            path = Path(pdf)
            pdf_bytes = path.read_bytes()
            inferred_name = path.name
        else:
            pdf_bytes = pdf
            inferred_name = filename or "upload.pdf"
        files = {"file": (filename or inferred_name, pdf_bytes, "application/pdf")}
        params = _drop_none({"extractor": extractor, "domain": domain})
        async for event in self._stream(
            "POST", "/research/pdf",
            params=params, files=files,
            include_heartbeats=include_heartbeats,
        ):
            yield event

    async def aiter_execute_all(
        self,
        job_id: str,
        *,
        skip_optimize: bool = False,
        skip_verify: bool = False,
        include_heartbeats: bool = False,
        last_event_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream ``POST /execute/all`` — full topological DAG execution.

        The run is DETACHED (§17.1007): leaving the loop or losing the
        connection does not stop it (``cancel_job`` does). While it is still
        running, calling this again with ``last_event_id=<last event's "id">``
        re-attaches and resumes after that event (§17.2134/§17.2797). The
        stream's last frame is one of ``run_outcome.RUN_TERMINAL_EVENTS``."""
        body = {
            "job_id": job_id,
            "skip_optimize": skip_optimize,
            "skip_verify": skip_verify,
        }
        async for event in self._stream(
            "POST", "/execute/all", json=body, include_heartbeats=include_heartbeats,
            last_event_id=last_event_id,
        ):
            yield event

    async def aiter_resume_job(
        self,
        job_id: str,
        *,
        skip_optimize: bool = False,
        skip_verify: bool = False,
        include_heartbeats: bool = False,
        last_event_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream ``POST /jobs/{job_id}/resume`` — resume a cancelled job.

        Atomically transitions the job from ``cancelled`` back to
        ``executing`` server-side, then streams the same SSE event shape
        as ``aiter_execute_all``. Raises ``ConflictError`` if the job is
        not currently cancelled, ``NotFoundError`` if the ID is unknown.
        Detached like ``aiter_execute_all``: disconnecting does not stop it,
        and ``last_event_id`` resumes a tail after that event.
        """
        body = {
            "skip_optimize": skip_optimize,
            "skip_verify": skip_verify,
        }
        async for event in self._stream(
            "POST", f"/jobs/{job_id}/resume",
            json=body, include_heartbeats=include_heartbeats,
            last_event_id=last_event_id,
        ):
            yield event

    async def aiter_research_run(
        self,
        run_id: str,
        *,
        last_event_id: str | None = None,
        include_heartbeats: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Tail ``GET /research/runs/{run_id}/stream`` — a detached research run
        (backlog first, then live frames until it ends; a finished run replays
        once). ``last_event_id`` resumes after that event (§17.2797), so a
        dropped tail can re-attach without repeating or losing frames. Leaving
        the loop never cancels the run (``cancel_research_run`` does)."""
        async for event in self._stream(
            "GET", f"/research/runs/{run_id}/stream",
            include_heartbeats=include_heartbeats, last_event_id=last_event_id,
        ):
            yield event

    async def aiter_assist_handoff(
        self,
        session_id: str,
        node_key: str,
        *,
        mode: Literal["single", "all_remaining"] = "single",
        include_heartbeats: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream ``POST /assist/{session_id}/handoff`` — autonomous step takeover.

        ``mode='single'`` runs one node and returns control to the operator;
        ``mode='all_remaining'`` runs the rest of the DAG. Yields the same
        node-level SSE events as ``aiter_execute_all``.
        """
        body = {"node_key": node_key, "mode": mode}
        async for event in self._stream(
            "POST", f"/assist/{session_id}/handoff",
            json=body, include_heartbeats=include_heartbeats,
        ):
            yield event

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "AsyncClient":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.aclose()
