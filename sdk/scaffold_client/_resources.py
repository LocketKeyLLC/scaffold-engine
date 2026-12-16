"""Sync resource sub-objects exposed on ``Client``.

Each resource groups endpoints under a common URL prefix. All methods
return parsed JSON and raise ``ScaffoldError`` subclasses on failure
(via ``Client.request``); request bodies and query params are built
inline from kwargs.

Async mirrors land in J.1.d under ``_async_resources.py`` with the
identical signatures.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import _transport

if TYPE_CHECKING:
    from .client import Client


def _drop_none(d: dict[str, Any]) -> dict[str, Any]:
    """Drop ``None`` values so the orchestrator sees only intended fields.

    Useful for both query params (avoid ``?status=None``) and JSON bodies
    (avoid serializing ``"depth": null`` when the user wants the default).
    """
    return {k: v for k, v in d.items() if v is not None}


class JobsResource:
    """``client.jobs.*`` — job lifecycle + execution control."""

    def __init__(self, client: "Client"):
        self._client = client

    def list(
        self,
        *,
        status: str | None = None,
        q: str | None = None,
        synthesized: bool | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        """``GET /jobs`` — paginated job list with optional filters.

        ``synthesized=True`` returns only jobs whose compiled output was
        LLM-synthesized (W.7); ``=False`` returns only heuristic /
        not-yet-compiled jobs; ``None`` (default) returns all. X.9.
        """
        params = _drop_none({
            "status": status, "q": q,
            "synthesized": synthesized,
            "limit": limit, "offset": offset,
        })
        return self._client.request("GET", "/jobs", params=params)

    def status(self, job_id: str) -> dict[str, Any]:
        """``GET /exec/status/{job_id}`` — full execution state for a single job."""
        return self._client.request("GET", f"/exec/status/{job_id}")

    def costs(self, job_id: str) -> dict[str, Any]:
        """``GET /jobs/{job_id}/costs`` — cost + latency rollup for a job.

        Returns total USD, total tokens, total LLM-call latency, the
        count of logged calls, and a per-(provider, model) breakdown
        sorted descending by cost. Sprint J.3.b. Job_ids with no
        telemetry yet return the zero shape with an empty breakdown.
        """
        return self._client.request("GET", f"/jobs/{job_id}/costs")

    def traces(
        self,
        job_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
        kind: str | None = None,
    ) -> dict[str, Any]:
        """``GET /trace/{job_id}`` — full request/response content of a job's
        LLM calls, in call order (oldest first). §17.787.

        The content sibling of :meth:`costs`: where ``costs`` returns tokens
        and USD, this returns the actual prompt/messages + system + sampling
        params sent and the response text + tool calls + error returned — the
        material for debugging or replaying a run. ``kind`` filters to one
        ``request_kind`` (``generate`` | ``chat`` | ``tool_call`` | ``embed``);
        ``limit``/``offset`` page through a long run.

        Rows exist only for calls made while the orchestrator's default-OFF
        ``trace_capture_enabled`` valve was on — the response's
        ``capture_enabled`` echoes that valve so an empty ``traces`` list can
        be read correctly (capture-off vs. no LLM calls).
        """
        params = _drop_none({"limit": limit, "offset": offset, "kind": kind})
        return self._client.request("GET", f"/trace/{job_id}", params=params)

    def set_synthesis_override(
        self, job_id: str, override: bool | None,
    ) -> dict[str, Any]:
        """``PATCH /jobs/{job_id}/synthesis`` — per-job W.7 synthesis opt-in.

        ``True`` forces synthesis on for this job; ``False`` forces it off;
        ``None`` clears the override (job inherits ``settings.compile_
        synthesis_enabled``). X.6. Returns ``{job_id, override}``.
        """
        return self._client.request(
            "PATCH", f"/jobs/{job_id}/synthesis",
            json={"override": override},
        )

    def delete(self, job_id: str) -> dict[str, Any]:
        """``DELETE /jobs/{job_id}`` — hard delete; cascades to dag_nodes / logs."""
        return self._client.request("DELETE", f"/jobs/{job_id}")

    def cancel(self, job_id: str, *, reason: str | None = None) -> dict[str, Any]:
        """``POST /jobs/{job_id}/cancel`` (§17.322) — stop a non-terminal job,
        including a detached /execute/all run (§17.1007: disconnecting does not
        stop it). 409 → ``ConflictError`` when the job already completed or failed."""
        return self._client.request(
            "POST", f"/jobs/{job_id}/cancel", json={"reason": reason} if reason else None,
        )

    def update(self, job_id: str, *, title: str) -> dict[str, Any]:
        """``PATCH /jobs/{job_id}`` — rename a job (title only for now)."""
        return self._client.request("PATCH", f"/jobs/{job_id}", json={"title": title})

    def cleanup(self) -> dict[str, Any]:
        """``POST /jobs/cleanup`` — sweep stale jobs (admin operation)."""
        return self._client.request("POST", "/jobs/cleanup")

    def retry(self, job_id: str, node_key: str) -> dict[str, Any]:
        """``POST /exec/retry`` — reset a failed node back to ``pending``."""
        return self._client.request(
            "POST", "/exec/retry", json={"job_id": job_id, "node_key": node_key}
        )


class DagResource:
    """``client.dag.*`` — DAG inspection + (re)generation."""

    def __init__(self, client: "Client"):
        self._client = client

    def get(self, job_id: str) -> dict[str, Any]:
        """``GET /dag/{job_id}`` — DAG nodes + job status for a job."""
        return self._client.request("GET", f"/dag/{job_id}")

    def create(self, job_id: str, *, model: str | None = None) -> dict[str, Any]:
        """``POST /dag`` — generate a fresh DAG from the refined idea brief."""
        return self._client.request(
            "POST", "/dag", json=_drop_none({"job_id": job_id, "model": model})
        )


class PromptsResource:
    """``client.prompts.*`` — per-node prompt read/edit + revision history."""

    def __init__(self, client: "Client"):
        self._client = client

    def list(self, job_id: str) -> dict[str, Any]:
        """``GET /prompts/{job_id}`` — every node's current prompt for a job."""
        return self._client.request("GET", f"/prompts/{job_id}")

    def get(self, job_id: str, node_key: str) -> dict[str, Any]:
        """``GET /prompts/{job_id}/{node_key}`` — a single node's full prompt."""
        return self._client.request("GET", f"/prompts/{job_id}/{node_key}")

    def history(self, job_id: str, node_key: str) -> dict[str, Any]:
        """``GET /prompts/{job_id}/{node_key}/history`` — full revision chain."""
        return self._client.request("GET", f"/prompts/{job_id}/{node_key}/history")

    def update(self, job_id: str, node_key: str, prompt: str) -> dict[str, Any]:
        """``POST /prompts/{job_id}/{node_key}`` — set the node's prompt."""
        return self._client.request(
            "POST", f"/prompts/{job_id}/{node_key}", json={"prompt": prompt}
        )


class GtResource:
    """``client.gt.*`` — ground-truth corpus extraction + browsing + search."""

    def __init__(self, client: "Client"):
        self._client = client

    def create(
        self,
        topic: str,
        *,
        queries: list[str] | None = None,
        push_to_github: bool = False,
        target_file: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """``POST /gt`` — extract ground truths via SearXNG + LLM distillation."""
        body = _drop_none({
            "topic": topic,
            "queries": queries,
            "push_to_github": push_to_github,
            "target_file": target_file,
            "model": model,
        })
        return self._client.request("POST", "/gt", json=body)

    def list(
        self,
        *,
        page: int = 1,
        per_page: int = 20,
        include_history: bool = False,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """``GET /gt/list`` — paginated TOON entries; optional domain filter."""
        params = _drop_none({
            "page": page,
            "per_page": per_page,
            "include_history": include_history,
            "domain": domain,
        })
        return self._client.request("GET", "/gt/list", params=params)

    def search(
        self,
        query: str,
        *,
        domain: str | None = None,
        top_k: int = 10,
        include_history: bool = False,
    ) -> dict[str, Any]:
        """``POST /gt/search`` — semantic search across TOON entries."""
        body = _drop_none({
            "query": query,
            "domain": domain,
            "top_k": top_k,
            "include_history": include_history,
        })
        return self._client.request("POST", "/gt/search", json=body)

    def detail(self, entry_id: str) -> dict[str, Any]:
        """``GET /gt/detail/{entry_id}`` — full content of one TOON entry."""
        return self._client.request("GET", f"/gt/detail/{entry_id}")

    def stats(self) -> dict[str, Any]:
        """``GET /gt/stats`` — collection summary (counts per domain, etc.)."""
        return self._client.request("GET", "/gt/stats")


class RagResource:
    """``client.rag.*`` — RAG pipeline query + dedup audit."""

    def __init__(self, client: "Client"):
        self._client = client

    def search(
        self,
        query: str,
        *,
        top_k: int = 10,
        confidence_threshold: float = 0.8,
        skip_rerank: bool = False,
        include_history: bool = False,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """``POST /rag`` — embed → vector + keyword → RRF → rerank → results."""
        body = _drop_none({
            "query": query,
            "top_k": top_k,
            "confidence_threshold": confidence_threshold,
            "skip_rerank": skip_rerank,
            "include_history": include_history,
            "domain": domain,
        })
        return self._client.request("POST", "/rag", json=body)

    def dedup(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """``GET /rag/dedup`` — paginated near-duplicate rejection log."""
        return self._client.request(
            "GET", "/rag/dedup", params={"limit": limit, "offset": offset}
        )


class ScheduleResource:
    """``client.schedule.*`` — recurring research jobs (cron-driven)."""

    def __init__(self, client: "Client"):
        self._client = client

    def list(self) -> dict[str, Any]:
        """``GET /schedule`` — every saved schedule with its next-run time."""
        return self._client.request("GET", "/schedule")

    def create(
        self,
        topic: str,
        cron_expression: str,
        *,
        depth: str = "medium",
        timezone: str = "UTC",
    ) -> dict[str, Any]:
        """``POST /schedule`` — register a recurring research job."""
        return self._client.request(
            "POST",
            "/schedule",
            json={
                "topic": topic,
                "cron_expression": cron_expression,
                "depth": depth,
                "timezone": timezone,
            },
        )

    def delete(self, schedule_id: int) -> dict[str, Any]:
        """``DELETE /schedule/{schedule_id}`` — remove a schedule."""
        return self._client.request("DELETE", f"/schedule/{schedule_id}")


class ResearchResource:
    """``client.research.*`` — manage saved research sessions.

    The SSE-streamed run-/reply-/PDF-ingest helpers stay on
    ``AsyncClient`` (``aiter_research``, ``aiter_research_reply``,
    ``aiter_research_pdf``); this resource covers the CRUD shape.
    """

    def __init__(self, client: "Client"):
        self._client = client

    def list(
        self,
        *,
        status: str | None = None,
        q: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        """``GET /research/sessions`` — paginated session list."""
        params = _drop_none({"status": status, "q": q, "limit": limit, "offset": offset})
        return self._client.request("GET", "/research/sessions", params=params)

    def find(self, q: str, *, limit: int = 25) -> dict[str, Any]:
        """Convenience: list filtered by topic substring."""
        return self.list(q=q, limit=limit)

    def rename(self, session_id: str, *, topic: str) -> dict[str, Any]:
        """``PATCH /research/sessions/{session_id}`` — set the topic."""
        return self._client.request(
            "PATCH", f"/research/sessions/{session_id}", json={"topic": topic},
        )

    def delete(self, session_id: str) -> dict[str, Any]:
        """``DELETE /research/sessions/{session_id}``. KB entries are NOT removed."""
        return self._client.request("DELETE", f"/research/sessions/{session_id}")


class ModelsResource:
    """``client.models.*`` — read-only inspection of model role assignments
    + Ollama availability.

    `set / reset / probe` are OWUI-only by U.7 design (they mutate per-pipeline
    valves which are session-scoped — to persist, edit MODEL_<role> in .env
    and restart). The read paths derive from `/config` and `/health`.
    §17.2923 — `changes` / `undo` read and reverse the engine's recorded model
    change-sets (`GET /models/changes`, `POST /models/undo`; admin keys).
    """

    def __init__(self, client: "Client"):
        self._client = client

    def list(self) -> dict[str, Any]:
        """Return only the ``model_*`` settings from ``GET /config``.

        Output shape is ``{"fields": [...], "count": <int>}`` mirroring the
        ``/config`` envelope so callers can reuse the same renderer.
        """
        cfg = self._client.request("GET", "/config")
        fields = (cfg or {}).get("fields", []) if isinstance(cfg, dict) else []
        models = [f for f in fields if isinstance(f, dict) and str(f.get("name", "")).startswith("model_")]
        return {"fields": models, "count": len(models)}

    def available(self) -> list[str]:
        """Models currently loaded on the configured Ollama instance.

        Reads ``GET /health`` (the detail needs the API key, §17.2940) and returns the
        ``checks.ollama.models_loaded`` list. Empty list if Ollama is down
        or the field is missing — callers should not rely on length to
        detect failure (use ``client.health()`` for that).
        """
        health = self._client.request("GET", "/health")
        ollama = (health or {}).get("checks", {}).get("ollama", {}) if isinstance(health, dict) else {}
        loaded = ollama.get("models_loaded") if isinstance(ollama, dict) else None
        return list(loaded) if isinstance(loaded, list) else []

    def changes(self, *, limit: int = 20) -> dict[str, Any]:
        """§17.2922 — recent engine model change-sets, newest first (``GET /models/changes``, admin).

        Each has ``id``, ``created_at``, ``actor``, ``scope``, ``undoable`` and ``changes``:
        ``{role: {"before": row | None, "after": row | None}}`` (``None`` = no override, the env default).
        """
        return self._client.request("GET", "/models/changes", params={"limit": limit})

    def undo(self, *, change_set_id: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        """§17.2921 — undo an engine model change (``POST /models/undo``, admin).

        Without ``change_set_id`` it undoes YOUR most recent model change. The engine restores each role's
        value from before that change only while every role still holds the value the change set; otherwise it
        answers 409 (raised as ``ConflictError``) naming the roles that drifted. ``dry_run=True`` returns what
        would be restored (``restore``, ``undone``) without changing anything; confirm by passing
        ``change_set_id=result["undone"]["id"]``.
        """
        body = _drop_none({"change_set_id": change_set_id, "dry_run": True if dry_run else None})
        return self._client.request("POST", "/models/undo", json=body)


class AssistResource:
    """``client.assist.*`` — Assistant Mode (human-in-the-loop) sessions.

    Mirrors ``app/routers/assist.py``. The streaming ``/handoff`` endpoint
    is intentionally not exposed on the sync client — use
    ``AsyncClient.aiter_assist_handoff`` for that one.
    """

    def __init__(self, client: "Client"):
        self._client = client

    def start(
        self,
        job_id: str,
        *,
        handoff_policy: str | None = None,
        replan_policy: str | None = None,
    ) -> dict[str, Any]:
        """``POST /assist/start`` — open an assist session for a job."""
        body = _drop_none({
            "job_id": job_id,
            "handoff_policy": handoff_policy,
            "replan_policy": replan_policy,
        })
        return self._client.request("POST", "/assist/start", json=body)

    def get(self, session_id: str) -> dict[str, Any]:
        """``GET /assist/{session_id}`` — session + step rollup."""
        return self._client.request("GET", f"/assist/{session_id}")

    def next(self, session_id: str) -> dict[str, Any]:
        """``GET /assist/{session_id}/next`` — claim next pending step."""
        return self._client.request("GET", f"/assist/{session_id}/next")

    def submit(
        self,
        session_id: str,
        node_key: str,
        *,
        output: str = "",
        evidence_kind: str = "text",
        evidence_meta: dict[str, Any] | None = None,
        action: str = "submit",
        friction_note: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """``POST /assist/{session_id}/submit`` — record evidence for a step."""
        body = _drop_none({
            "node_key": node_key,
            "output": output,
            "evidence_kind": evidence_kind,
            "evidence_meta": evidence_meta or {},
            "action": action,
            "friction_note": friction_note,
        })
        # §17.2911 — one key per submit, reused on the client's retries: the step commits once
        return self._client.request("POST", f"/assist/{session_id}/submit", json=body,
                                    idempotency_key=idempotency_key or _transport.new_idempotency_key())

    def skip(self, session_id: str, node_key: str) -> dict[str, Any]:
        """Submit with ``action='skip'`` — shorthand for the OWUI ``/assist/skip`` verb."""
        return self.submit(session_id, node_key, action="skip", evidence_kind="none")

    def pause(self, session_id: str) -> dict[str, Any]:
        """``POST /assist/{session_id}/pause``."""
        return self._client.request("POST", f"/assist/{session_id}/pause")

    def resume(self, session_id: str) -> dict[str, Any]:
        """``POST /assist/{session_id}/resume``."""
        return self._client.request("POST", f"/assist/{session_id}/resume")

    def abandon(self, session_id: str) -> dict[str, Any]:
        """``DELETE /assist/{session_id}`` — abandon the session."""
        return self._client.request("DELETE", f"/assist/{session_id}")

    def add_friction(self, session_id: str, node_key: str, note: str) -> dict[str, Any]:
        """``POST /assist/{session_id}/friction`` — append a friction note."""
        return self._client.request(
            "POST", f"/assist/{session_id}/friction",
            json={"node_key": node_key, "note": note},
        )

    def list_friction(self, session_id: str) -> dict[str, Any]:
        """``GET /assist/{session_id}/friction`` — every recorded note."""
        return self._client.request("GET", f"/assist/{session_id}/friction")


class ObservabilityResource:
    """``client.observability.*`` — operator triage on error_logs.

    Mirrors the M4 endpoints in ``app/routers/observability.py``:

    - ``recent_errors`` → ``GET /observability/errors``  (oncall view).
    - ``resolve_error`` → ``PATCH /observability/errors/{id}`` (mark
      resolved/un-resolved, optional triage note). §17.88 closes the
      §17.69-deferred operator-side surface.

    Cost / latency rollups (``GET /observability/llm`` and friends) are
    intentionally not wrapped here — operators consume them via Grafana
    against ``/metrics`` (X.26), not the SDK.
    """

    def __init__(self, client: "Client"):
        self._client = client

    def recent_errors(
        self,
        *,
        resolved: bool | None = None,
        since_minutes: int | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """``GET /observability/errors`` — recent error_log rows for triage.

        ``resolved=False`` is the canonical oncall view ("what's still
        broken"). ``since_minutes`` bounds the lookback window (max
        10080 = 7d). Sorted newest first.
        """
        params = _drop_none({
            "resolved": resolved,
            "since_minutes": since_minutes,
            "limit": limit,
        })
        return self._client.request("GET", "/observability/errors", params=params)

    def resolve_error(
        self,
        error_id: str,
        *,
        resolved: bool = True,
        resolution: str | None = None,
    ) -> dict[str, Any]:
        """``PATCH /observability/errors/{error_id}`` — flip the resolved flag.

        Default ``resolved=True`` is the common path (operator triaged
        and closed). ``resolved=False`` re-opens the row and clears
        ``resolved_at``. ``resolution`` is a free-form triage note
        (e.g. ``"fixed_by: §17.86 timeout bump"``); pass ``None`` to
        leave / clear the note.

        422 on bad UUID; 404 if the row doesn't exist.
        """
        return self._client.request(
            "PATCH", f"/observability/errors/{error_id}",
            json={"resolved": resolved, "resolution": resolution},
        )


class TemplatesResource:
    """``client.templates.*`` — §17.3050 workflow templates: save a completed run as a reusable, versioned plan,
    version it, diff two versions, run it again with new parameters and read each version's run history.

    A template is yours (or ``shared``: every caller may read and run it; only the owner or an admin changes it).
    Parameters are typed ``<NAME>`` values with defaults; a secret parameter is a NAME only — never pass its value:
    store it in the engine's secret store and the run reads it by name.
    """

    def __init__(self, client: "Client"):
        self._client = client

    def list(self, *, scope: str = "all", q: str | None = None) -> list[dict[str, Any]]:
        """``GET /templates`` — ``scope`` is ``all`` (yours + shared), ``mine`` or ``shared``."""
        return self._client.request("GET", "/templates", params=_drop_none({"scope": scope, "q": q}))

    def get(self, template_id: str) -> dict[str, Any]:
        """``GET /templates/{id}`` — the template and its versions, newest first."""
        return self._client.request("GET", f"/templates/{template_id}")

    def create(self, job_id: str, *, name: str, description: str = "", shared: bool = False) -> dict[str, Any]:
        """``POST /templates`` — save a completed job as a new template (its version 1)."""
        return self._client.request("POST", "/templates", json={
            "job_id": job_id, "name": name, "description": description, "shared": shared})

    def update(self, template_id: str, *, name: str | None = None, description: str | None = None,
               shared: bool | None = None) -> dict[str, Any]:
        """``PATCH /templates/{id}`` — rename, re-describe, share or unshare (owner or admin)."""
        return self._client.request("PATCH", f"/templates/{template_id}", json=_drop_none(
            {"name": name, "description": description, "shared": shared}))

    def delete(self, template_id: str) -> Any:
        """``DELETE /templates/{id}`` — the template and its versions (jobs it started stay)."""
        return self._client.request("DELETE", f"/templates/{template_id}")

    def version(self, template_id: str, version: int) -> dict[str, Any]:
        """``GET /templates/{id}/versions/{n}`` — nodes, edges, brief, parameters, provenance."""
        return self._client.request("GET", f"/templates/{template_id}/versions/{version}")

    def add_version(self, template_id: str, *, job_id: str | None = None, base_version: int | None = None,
                    nodes: list[dict[str, Any]] | None = None, brief: dict[str, Any] | None = None,
                    input_text: str | None = None, parameters: list[dict[str, Any]] | None = None,
                    note: str = "") -> dict[str, Any]:
        """``POST /templates/{id}/versions`` — from a later completed job (``job_id``) or an edited DAG."""
        return self._client.request("POST", f"/templates/{template_id}/versions", json=_drop_none({
            "job_id": job_id, "base_version": base_version, "nodes": nodes, "brief": brief,
            "input_text": input_text, "parameters": parameters, "note": note}))

    def diff(self, template_id: str, from_version: int, to_version: int) -> dict[str, Any]:
        """``GET /templates/{id}/diff`` — nodes / edges / parameters added, removed, changed; prompt diffs."""
        return self._client.request("GET", f"/templates/{template_id}/diff",
                                    params={"from": from_version, "to": to_version})

    def run(self, template_id: str, *, params: dict[str, str] | None = None, version: int | None = None,
            title: str | None = None) -> dict[str, Any]:
        """``POST /templates/{id}/instantiate`` — a new job at the approval gate with ``params`` bound; approve it
        (``POST /jobs/{id}/approve`` or the SPA) to run the stored plan."""
        return self._client.request("POST", f"/templates/{template_id}/instantiate", json=_drop_none({
            "params": params or {}, "version": version, "title": title}))

    def runs(self, template_id: str, *, version: int | None = None, limit: int = 50) -> dict[str, Any]:
        """``GET /templates/{id}/runs`` — per-version success rate, duration and LLM cost, and the runs."""
        return self._client.request("GET", f"/templates/{template_id}/runs",
                                    params=_drop_none({"version": version, "limit": limit}))
