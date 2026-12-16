"""Synchronous client for the Scaffold Engine orchestrator.

The top-level workflow methods (``ideate``, ``confirm``, ``execute``,
``optimize``, ``skip``, ``health``, ``status``) live directly on
``Client``. Larger groupings live on resource sub-objects:
``client.jobs``, ``client.dag``, ``client.prompts``, ``client.gt``,
``client.rag``, ``client.schedule``, ``client.assist``,
``client.research``, ``client.models``, ``client.observability``.

SSE-streamed endpoints (``/research``, ``/execute/all``, ``/research/reply``,
``/research/pdf``) are served by ``AsyncClient`` only — see ``async_client``.
"""
from __future__ import annotations

import time
from typing import Any

import httpx

from . import _transport
from ._resources import (
    AssistResource,
    DagResource,
    GtResource,
    JobsResource,
    ModelsResource,
    ObservabilityResource,
    PromptsResource,
    RagResource,
    ResearchResource,
    ScheduleResource,
    TemplatesResource,
    _drop_none,
)
from ._version import __version__


class Client:
    """Sync HTTP client for the Scaffold Engine API.

    Pre-injects ``X-API-Key`` when a key is configured. Network errors and
    non-2xx responses raise specific ``ScaffoldError`` subclasses; the
    base class catches them all.
    """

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
        self._http = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=timeout,
            # §17.421 — a JSON API client has no reason to follow redirects, and
            # httpx does NOT strip custom headers (X-API-Key) on a cross-host
            # 3xx, so following one would leak the key to the redirect target.
            follow_redirects=False,
        )

        # Resource sub-objects — instantiated once per Client so callers can
        # rely on identity (``c.jobs is c.jobs``) when stashing references.
        self.jobs = JobsResource(self)
        self.dag = DagResource(self)
        self.prompts = PromptsResource(self)
        self.gt = GtResource(self)
        self.rag = RagResource(self)
        self.schedule = ScheduleResource(self)
        self.assist = AssistResource(self)
        self.research = ResearchResource(self)
        self.models = ModelsResource(self)
        self.observability = ObservabilityResource(self)
        self.templates = TemplatesResource(self)  # §17.3050

    # ------------------------------------------------------------------
    # Generic dispatch — typed methods delegate to this.
    # ------------------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        """Generic dispatch. Raises ``ScaffoldError`` subclass on failure.

        §17.2911 — with ``idempotency_key`` the request carries ``Idempotency-Key`` and is retried (same key) on a
        transport failure or a 409 + Retry-After, up to ``_transport.IDEMPOTENT_ATTEMPTS``; the orchestrator runs
        the action once and answers a repeat with the stored response."""
        if idempotency_key is None:
            try:
                resp = self._http.request(method, path, params=params, json=json)
            except Exception as exc:
                raise _transport.translate_request_error(exc, url=self.base_url) from None
            _transport.raise_for_status(resp)
            return _transport.parse_body(resp)
        headers = {_transport.IDEMPOTENCY_HEADER: idempotency_key}
        attempt = 0
        while True:
            try:
                resp = self._http.request(method, path, params=params, json=json, headers=headers)
            except Exception as exc:
                delay = _transport.idempotent_retry_delay(attempt, None)
                if delay is None:
                    raise _transport.translate_request_error(exc, url=self.base_url) from None
            else:
                delay = _transport.idempotent_retry_delay(attempt, resp)
                if delay is None:
                    _transport.raise_for_status(resp)
                    return _transport.parse_body(resp)
            time.sleep(delay)
            attempt += 1

    # ------------------------------------------------------------------
    # Top-level workflow methods.
    # ------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """``GET /health`` — concurrent dep probe (Postgres, Milvus, Redis, Ollama).

        Safe to call without an API key, but then only ``status`` comes back (``detail: "liveness"``,
        empty ``checks``); the per-dependency detail needs the key (§17.2940).
        """
        return self.request("GET", "/health")

    def status(self) -> dict[str, Any]:
        """``GET /status`` — counts of jobs in each lifecycle state plus recents."""
        return self.request("GET", "/status")

    def config(self) -> dict[str, Any]:
        """``GET /config`` — every Settings field with current value, default,
        and is_default flag. Sensitive fields (``*_key``, ``*_secret``,
        SecretStr-typed) are redacted server-side to ``(set)`` / ``(unset)``.
        """
        return self.request("GET", "/config")

    def logs(self, job_id: str, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """``GET /logs/{job_id}`` — paginated execution logs for one job."""
        return self.request(
            "GET", f"/logs/{job_id}", params={"limit": limit, "offset": offset}
        )

    def ideate(
        self,
        idea: str,
        *,
        domain: str | None = None,
        model: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """``POST /ideate`` — Phase 1: refine + assess feasibility, halt for confirmation."""
        body = _drop_none({"idea": idea, "domain": domain, "model": model})
        return self.request("POST", "/ideate", json=body,
                            idempotency_key=idempotency_key or _transport.new_idempotency_key())

    def ideate_start(
        self,
        idea: str,
        *,
        domain: str | None = None,
        model: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """``POST /ideate/start`` — async kickoff: returns ``{job_id, status}``
        immediately and runs Phase 1 refinement in the background. Use when you
        want the job id up front (e.g. to redirect to a detail/status view)
        rather than blocking for the full refined brief like :meth:`ideate`."""
        body = _drop_none({"idea": idea, "domain": domain, "model": model})
        return self.request("POST", "/ideate/start", json=body,
                            idempotency_key=idempotency_key or _transport.new_idempotency_key())

    def confirm(
        self,
        job_id: str,
        *,
        feedback: str | None = None,
        push_to_github: bool = False,
    ) -> dict[str, Any]:
        """``POST /ideate/confirm`` — Phase 2: research → ingest → compile workflow.

        Long-running. Tune ``timeout`` on the ``Client`` constructor before
        calling — the orchestrator can take minutes against a cold corpus.
        """
        body = _drop_none({
            "job_id": job_id,
            "feedback": feedback,
            "push_to_github": push_to_github,
        })
        return self.request("POST", "/ideate/confirm", json=body)

    def optimize(
        self,
        prompt: str,
        *,
        model_optimizer: str | None = None,
        model_verifier: str | None = None,
        skip_verify: bool = False,
    ) -> dict[str, Any]:
        """``POST /optimize`` — strip → optimize → verify pipeline for a prompt."""
        body = _drop_none({
            "prompt": prompt,
            "model_optimizer": model_optimizer,
            "model_verifier": model_verifier,
            "skip_verify": skip_verify,
        })
        return self.request("POST", "/optimize", json=body)

    def execute(
        self,
        job_id: str,
        *,
        skip_optimize: bool = False,
        skip_verify: bool = False,
    ) -> dict[str, Any]:
        """``POST /execute`` — execute the next ready DAG node for a job.

        Single-step. For full topological execution use ``AsyncClient.aiter_execute_all``
        (J.1.d) which streams SSE progress events.
        """
        return self.request(
            "POST",
            "/execute",
            json={
                "job_id": job_id,
                "skip_optimize": skip_optimize,
                "skip_verify": skip_verify,
            },
        )

    def skip(self, job_id: str, node_key: str, reason: str | None = None) -> dict[str, Any]:
        """``POST /skip`` — mark a node as ``skipped`` and unblock downstream work.

        ``reason`` (§17.2065) is recorded on the step with the caller's identity."""
        body: dict[str, Any] = {"job_id": job_id, "node_key": node_key}
        if reason:
            body["reason"] = reason
        return self.request("POST", "/skip", json=body)

    # ------------------------------------------------------------------
    # Lifecycle.
    # ------------------------------------------------------------------

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()
