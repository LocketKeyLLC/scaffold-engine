"""§17.820 (plan 5.9) — pure-API guard tests relocated from the /web suites.

Neither of these ever touched /web routes — they lived in test_web_ui.py by
historical accident and were the ONLY coverage of these guards:
  - POST /execute/all rejects a non-UUID job_id with a clean 400 BEFORE
    streaming (§17.470 — a raw asyncpg DataError would otherwise leak into an
    execution_failed SSE event).
  - GET /jobs validates limit/offset bounds (422).
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.auth import require_api_key
from app.main import app


@pytest.fixture
def client():
    app.dependency_overrides[require_api_key] = lambda: "test"
    try:
        with TestClient(app, follow_redirects=False) as tc:
            yield tc
    finally:
        app.dependency_overrides.pop(require_api_key, None)


class TestExecuteAllJobIdGuard:
    """§17.470 — /execute/all must reject a non-UUID job_id with a clean 400
    *before* streaming. Without the guard the id reaches the first asyncpg query
    inside execute_all_nodes and its raw DataError leaks to the client as an
    execution_failed SSE event (info disclosure). Mirrors exec_status's guard."""

    def test_rejects_non_uuid(self, client):
        resp = client.post("/execute/all", json={"job_id": "not-a-uuid"})
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid job_id format"

    def test_well_formed_uuid_passes_guard(self, client, monkeypatch):
        """A syntactically-valid UUID clears the guard and reaches streaming.

        Both downstream dependencies are stubbed so this asserts the guard in
        isolation with NO live services: ``_require_valid_models`` (which would
        otherwise 503 against an unreachable Ollama — CI has none) and the
        executor generator itself."""
        async def _models_ok(overrides=None):
            return None  # no-op: the endpoint ignores the return, only the raise matters
        async def _fake_gen(job_id, model_overrides=None):
            yield 'event: pipeline_complete\ndata: {}\n\n'
        monkeypatch.setattr(
            "app.routers.workflow._require_valid_models", _models_ok,
        )
        monkeypatch.setattr(
            "app.modules.execution_agent.execute_all_nodes", _fake_gen,
        )
        resp = client.post(
            "/execute/all",
            json={"job_id": "00000000-0000-0000-0000-000000000000"},
        )
        assert resp.status_code == 200
        assert "pipeline_complete" in resp.text


class TestJobsListParamGuards:
    def test_rejects_bad_limit(self, client):
        resp = client.get("/jobs?limit=999")
        assert resp.status_code == 422

    def test_rejects_negative_offset(self, client):
        resp = client.get("/jobs?offset=-1")
        assert resp.status_code == 422


class TestAdvanceEndpoint:
    """§17.855 (audit F6) — POST /jobs/{id}/advance is the server-side auto-chain
    (research+compile → plan → optional execute) so CLI/SDK/curl get the macro
    the OWUI pipeline composed client-side."""

    def test_rejects_non_uuid(self, client):
        # §17.1131 — the path type rejects it before the handler (422), so the
        # handler's own 400 guard is now unreachable for path params.
        resp = client.post("/jobs/not-a-uuid/advance", json={})
        assert resp.status_code == 422
        assert "pattern" in resp.text

    def _wire(self, monkeypatch, *, research, dag, execute_gen=None, persisted=0):
        class _Count:
            def scalar(self_): return persisted

        class _DB:
            async def execute(self_, stmt, params=None):
                assert "FROM dag_nodes" in str(stmt), str(stmt)
                return _Count()

        class _CM:
            async def __aenter__(self_): return _DB()
            async def __aexit__(self_, *a): return False
        async def _models_ok(overrides=None): return None
        async def _overrides(job_id, mo): return mo or {}
        async def _visible(*a, **k): return None
        async def _research(job_id, db, **k): return research
        async def _dag(job_id, db, **k): return dag
        monkeypatch.setattr("app.routers.workflow.async_session", lambda: _CM())
        monkeypatch.setattr("app.routers.workflow.assert_visible", _visible)
        monkeypatch.setattr("app.routers.workflow.resolve_job_overrides", _overrides)
        monkeypatch.setattr("app.routers.workflow._require_valid_models", _models_ok)
        monkeypatch.setattr("app.routers.workflow.research_and_compile", _research)
        monkeypatch.setattr("app.routers.workflow._generate_dag", _dag)
        if execute_gen is not None:
            monkeypatch.setattr("app.modules.execution_agent.execute_all_nodes", execute_gen)

    _UUID = "00000000-0000-0000-0000-000000000000"

    def test_plan_only_emits_phases_and_complete(self, client, monkeypatch):
        # §17.2282 — generate_dag's REAL success shape: ``task_count`` (planner tasks), no ``node_count``. The old
        # mock returned ``{"node_count": 3}``, a shape production never returns, and hid a null count.
        self._wire(monkeypatch, research={"ok": True},
                   dag={"job_id": self._UUID, "status": "executing", "task_count": 12}, persisted=20)
        resp = client.post(f"/jobs/{self._UUID}/advance", json={"execute": False})
        assert resp.status_code == 200
        assert '"phase": "research"' in resp.text
        assert '"phase": "planning"' in resp.text
        assert "advance_complete" in resp.text and '"node_count": 20' in resp.text
        assert "pipeline_complete" not in resp.text  # no execution

    def test_execute_streams_the_run(self, client, monkeypatch):
        async def _exec(job_id, model_overrides=None):
            yield "event: pipeline_complete\ndata: {}\n\n"
        self._wire(monkeypatch, research={"ok": True}, dag={"status": "executing", "task_count": 1},
                   execute_gen=_exec, persisted=1)
        resp = client.post(f"/jobs/{self._UUID}/advance", json={"execute": True})
        assert resp.status_code == 200
        assert "pipeline_complete" in resp.text
        assert "advance_complete" not in resp.text  # execution replaces the terminal

    def test_a_dropped_client_does_not_stop_the_chain(self, monkeypatch):
        """§17.2605 — the chain is detached: the subscriber goes away mid-research and the chain still plans."""
        import asyncio
        from types import SimpleNamespace
        from app.modules import run_broker
        from app.routers import workflow as wf
        planned = []
        self._wire(monkeypatch, research={"ok": True}, dag={"task_count": 1}, persisted=1)

        async def main():
            release = asyncio.Event()

            async def _research(job_id, db, **k):
                await release.wait()
                return {"ok": True}

            async def _dag(job_id, db, **k):
                planned.append(job_id)
                return {"task_count": 1}
            monkeypatch.setattr(wf, "research_and_compile", _research)
            monkeypatch.setattr(wf, "_generate_dag", _dag)
            req = SimpleNamespace(headers={})
            resp = await wf.advance_job_endpoint(self._UUID, wf.AdvanceInput(execute=False), req,
                                                 principal=SimpleNamespace(is_admin=True, identity="admin"))
            body = resp.body_iterator
            first = await body.__anext__()
            assert '"phase": "research"' in first
            await body.aclose()                        # the client drops while research runs
            release.set()
            run = run_broker.get_run(wf.advance_key(self._UUID))
            if run is not None:
                await asyncio.wait_for(run.done.wait(), 5)
        asyncio.run(main())
        assert planned == [self._UUID]

    def test_research_error_stops_the_chain(self, client, monkeypatch):
        self._wire(monkeypatch,
                   research={"error": "brief missing", "http_status": 409},
                   dag={"node_count": 3})
        resp = client.post(f"/jobs/{self._UUID}/advance", json={})
        assert resp.status_code == 200  # SSE stream; error is an event
        assert '"phase": "research"' in resp.text
        assert "brief missing" in resp.text
        assert '"phase": "planning"' not in resp.text  # never reached planning


class TestThePublishedBoundIsTheCheck:
    """§17.2606 — GET /jobs published limit<=500 and 422'd above 100 (and /rag/dedup, /research/sessions the
    same): a spec-driven client sending a value the contract allows was refused. The bound in the OpenAPI
    document is now the only check: its maximum is accepted, one more is refused."""

    ROUTES = [("/jobs", "limit"), ("/rag/dedup", "limit"), ("/research/sessions", "limit"),
              ("/schedule", "limit")]

    @pytest.mark.parametrize("path,param", ROUTES)
    def test_the_advertised_maximum_is_accepted(self, client, path, param):
        spec = app.openapi()["paths"][path]["get"]["parameters"]
        top = next(p for p in spec if p["name"] == param)["schema"]["maximum"]
        assert client.get(f"{path}?{param}={top}").status_code == 200
        assert client.get(f"{path}?{param}={top + 1}").status_code == 422
