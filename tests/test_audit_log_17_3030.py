"""§17.3030–3034 — the audit log's coverage gates and the quota rules that need no database.

The coverage gate walks the LIVE app (``app.main.app``, and the mounted /v1 app) and fails on any state-changing
route that is not an ``AuditedRoute`` (and not in ``audit.UNAUDITED_ROUTES`` with a reason), and on any mount not
in ``audit.AUDITED_MOUNTS``. Each gate is shown to bite on a planted route. The DB-backed end-to-end checks live in
tests/integration/test_audit_quotas_17_3030_db.py.
"""
from __future__ import annotations

import ast
import pathlib

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from starlette.routing import Mount

from app.authz import Principal
from app.config import settings
from app.modules import audit, quotas, run_broker

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _mutating(route: APIRoute) -> set[str]:
    return set(route.methods or ()) - audit.SAFE_METHODS


def coverage_gaps(app, prefix: str = "") -> list[str]:
    """Every mutating route/mount of ``app`` (a FastAPI app or a router) that bypasses the audit log. FastAPI keeps an
    included router as ONE ``_IncludedRouter`` entry holding the router it included: walked into, with its prefix."""
    gaps: list[str] = []
    for r in app.routes:
        included = getattr(r, "original_router", None)
        if included is not None:
            ctx = getattr(r, "include_context", None)
            gaps.extend(coverage_gaps(included, prefix + (getattr(ctx, "prefix", "") or "")))
            continue
        if isinstance(r, APIRoute):
            for m in sorted(_mutating(r)):
                key = f"{m} {prefix}{r.path_format}"
                if not isinstance(r, audit.AuditedRoute) and key not in audit.UNAUDITED_ROUTES:
                    gaps.append(key)
        elif isinstance(r, Mount):
            path = prefix + r.path
            if path not in audit.AUDITED_MOUNTS:
                gaps.append(f"MOUNT {path}")
            elif isinstance(r.app, FastAPI):
                gaps.extend(coverage_gaps(r.app, path))
        elif getattr(r, "methods", None) and set(r.methods) - audit.SAFE_METHODS:
            gaps.append(f"{sorted(set(r.methods) - audit.SAFE_METHODS)} {prefix}{getattr(r, 'path', '?')} (not an APIRoute)")
    return gaps


def _live_app() -> FastAPI:
    from app.main import app
    return app


def _all_api_routes(app) -> list[APIRoute]:
    out: list[APIRoute] = []
    for r in app.routes:
        if getattr(r, "original_router", None) is not None:
            out.extend(_all_api_routes(r.original_router))
        elif isinstance(r, APIRoute):
            out.append(r)
    return out


def test_every_mutating_route_of_the_live_app_is_audited():
    app = _live_app()
    mutating = [r for r in _all_api_routes(app) if _mutating(r)]
    assert len(mutating) > 100, "the walk found the routers"          # the gate saw the real surface
    v1 = next(r for r in app.routes if isinstance(r, Mount) and r.path == "/v1")
    assert any(_mutating(r) for r in _all_api_routes(v1.app))
    assert coverage_gaps(app) == []
    assert all(reason.strip() for reason in audit.UNAUDITED_ROUTES.values())


def test_the_gate_bites_on_a_planted_unaudited_router_and_mount():
    app = _live_app()
    before = list(app.router.routes)
    plain = APIRouter()                                    # a new router that forgot route_class=AuditedRoute

    @plain.post("/__planted/{job_id}/wipe")
    async def _wipe(job_id: str) -> dict:
        return {}

    @plain.get("/__planted/read")
    async def _read() -> dict:                         # a read is not a gap
        return {}

    try:
        app.include_router(plain)
        app.mount("/__raw", FastAPI())
        gaps = coverage_gaps(app)
        assert "POST /__planted/{job_id}/wipe" in gaps
        assert "MOUNT /__raw" in gaps
        assert not any("/__planted/read" in g for g in gaps)
    finally:
        app.router.routes[:] = before
    assert coverage_gaps(app) == []


def test_mcp_read_tools_are_registered_tools_and_every_other_tool_is_audited():
    from app import mcp_server
    assert mcp_server.MCP_READ_TOOLS < set(mcp_server.TOOL_ACCESS)
    assert {"ideate", "run_job", "research"} <= set(mcp_server.TOOL_ACCESS) - mcp_server.MCP_READ_TOOLS


# ── the jobs_per_day chokepoint: every top-level INSERT INTO jobs is checked ─────────────────────────────
def unchecked_job_inserts(source: str, name: str = "<src>") -> list[str]:
    """Each ``INSERT INTO jobs`` whose enclosing function does not call ``enforce_new_job`` before it, unless the
    line just above the statement says why (``# quota: …``)."""
    tree = ast.parse(source)
    lines = source.splitlines()
    out: list[str] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        body = ast.get_source_segment(source, fn) or ""
        for node in ast.walk(fn):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "INSERT INTO jobs" in node.value:
                stmt_line = next((n.lineno for n in ast.walk(fn)
                                  if isinstance(n, ast.stmt) and n.lineno <= node.lineno
                                  and (n.end_lineno or 0) >= node.lineno and not isinstance(n, (
                                      ast.AsyncFunctionDef, ast.FunctionDef, ast.If, ast.For, ast.AsyncFor,
                                      ast.With, ast.AsyncWith, ast.Try))), node.lineno)
                above = lines[stmt_line - 2].strip() if stmt_line >= 2 else ""
                checked_before = "enforce_new_job(" in "\n".join(
                    lines[fn.lineno - 1: stmt_line - 1]) if "enforce_new_job(" in body else False
                if not checked_before and not above.startswith("# quota:"):
                    out.append(f"{name}:{node.lineno} {fn.name}")
    return out


def test_every_top_level_job_insert_checks_the_quota_first():
    found = 0
    gaps: list[str] = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        src = path.read_text()
        if "INSERT INTO jobs" not in src:
            continue
        found += src.count("INSERT INTO jobs")
        gaps += unchecked_job_inserts(src, str(path.relative_to(ROOT)))
    assert found >= 6        # idea_refinement ×2, decomposition ×2, operator_ask, sim/design_pipeline
    assert gaps == []


def test_the_insert_gate_bites():
    planted = '''
async def make_a(db):
    await db.execute(text("INSERT INTO jobs (title) VALUES ('x')"))

async def make_b(db):
    await enforce_new_job(db)
    await db.execute(text("INSERT INTO jobs (title) VALUES ('y')"))

async def make_c(db):
    await db.execute(text("INSERT INTO jobs (title) VALUES ('z')"))
    await enforce_new_job(db)          # too late: the row exists

async def make_d(db):
    # quota: a child of a counted umbrella
    await db.execute(text("INSERT INTO jobs (title) VALUES ('w')"))
'''
    gaps = unchecked_job_inserts(planted)
    assert [g.split()[-1] for g in gaps] == ["make_a", "make_c"]


# ── the event row: who/where, and never a value ─────────────────────────────────────────────────────────
def test_event_row_carries_the_principal_and_drops_secret_shaped_detail():
    p = Principal(identity="svc/u-17", role="user", key_id=9, via_service="svc", session_ref=None)
    row = audit.event_row("secret.set", principal=p, target_type="secret", target_id="DB_PASS",
                          detail={"value": "hunter2", "api_key": "k", "runner": "r1", "password_hint": "x"})
    assert (row["actor"], row["role"], row["key_id"], row["via_service"]) == ("svc/u-17", "user", 9, "svc")
    assert "hunter2" not in row["detail"] and '"k"' not in row["detail"] and "password" not in row["detail"]
    assert '"runner": "r1"' in row["detail"]
    sso_p = Principal(identity="sso:abc", role="admin", session_ref="0123456789abcdef")
    assert audit.event_row("x", principal=sso_p)["session_ref"] == "0123456789abcdef"


@pytest.mark.parametrize("code, outcome", [(200, "ok"), (204, "ok"), (302, "ok"), (401, "denied"), (403, "denied"),
                                           (404, "refused"), (409, "refused"), (422, "refused"), (429, "refused"),
                                           (500, "error"), (503, "error")])
def test_outcome_for_status(code, outcome):
    assert audit.outcome_for_status(code) == outcome


async def test_auth_failures_are_aggregated_per_address_window(monkeypatch):
    rows: list[dict] = []

    async def _sink(row):
        rows.append(row)
        return True

    monkeypatch.setattr(audit, "write_row", _sink)
    monkeypatch.setattr(settings, "audit_auth_failure_window_secs", 60)
    audit._failures.clear()

    class _Req:
        def __init__(self, ip):
            self.client = type("C", (), {"host": ip})()
            self.url = type("U", (), {"path": "/jobs"})()
            self.method = "POST"
            self.state = type("S", (), {})()

    for _ in range(5):
        audit.note_auth_failure(_Req("10.9.8.7"), "invalid_key")
    audit.note_auth_failure(_Req("10.9.8.6"), "invalid_key")
    await audit.drain()
    assert [(r["source_ip"], r["detail"]) for r in rows] == [
        ("10.9.8.7", '{"reason": "invalid_key", "count": 1}'),
        ("10.9.8.6", '{"reason": "invalid_key", "count": 1}')]
    assert audit.flush_auth_failures(force=True) == 1          # the 4 suppressed in .7's window, as one row
    await audit.drain()
    assert rows[-1]["source_ip"] == "10.9.8.7" and '"count": 4' in rows[-1]["detail"] and '"aggregated": true' in \
        rows[-1]["detail"]
    assert audit.flush_auth_failures(force=True) == 0


# ── quotas without a database ───────────────────────────────────────────────────────────────────────────
def test_limits_defaults_overrides_and_the_admin_exemption(monkeypatch):
    monkeypatch.setattr(settings, "quota_jobs_per_day", 5)
    monkeypatch.setattr(settings, "quota_llm_usd_per_day", 2.5)
    monkeypatch.setattr(settings, "quota_admin_exempt", True)
    monkeypatch.setattr(quotas, "_overrides", {"alice": {"jobs_per_day": 20.0}, "boss": {"concurrent_jobs": 1.0}})
    alice, bob = Principal("alice"), Principal("bob")
    admin, boss = Principal("admin", role="admin"), Principal("boss", role="admin")
    assert quotas.limits_for(alice)["jobs_per_day"] == 20 and quotas.limits_for(alice)["llm_usd_per_day"] == 2.5
    assert quotas.limits_for(bob)["jobs_per_day"] == 5
    assert set(quotas.limits_for(admin).values()) == {0.0}                         # exempt
    assert quotas.limits_for(boss)["concurrent_jobs"] == 1 and quotas.limits_for(boss)["jobs_per_day"] == 5
    monkeypatch.setattr(settings, "quota_admin_exempt", False)
    assert quotas.limits_for(admin)["jobs_per_day"] == 5


def test_resets_at_is_the_next_utc_day_and_month():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
    assert quotas.resets_at("day", now) == datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert quotas.resets_at("month", now) == datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert quotas.resets_at("month", datetime(2026, 2, 10, tzinfo=timezone.utc)) == datetime(2026, 3, 1,
                                                                                             tzinfo=timezone.utc)
    assert quotas.resets_at("concurrent", now) is None


async def test_concurrent_runs_quota_refuses_a_new_run_but_not_an_attach(monkeypatch):
    rows: list[dict] = []

    async def _sink(row):
        rows.append(row)
        return True

    monkeypatch.setattr(audit, "write_row", _sink)
    monkeypatch.setattr(settings, "quota_concurrent_jobs", 2)
    monkeypatch.setattr(quotas, "_overrides", {})
    started: list[str] = []

    def _fake_start(job_id, factory):                 # run_broker.start without the DAG: attach or register
        live = run_broker._runs.get(job_id)
        if live is not None and not live.done.is_set():
            return live
        run = run_broker._Run(job_id)
        run_broker._runs[job_id] = run
        started.append(job_id)
        return run

    monkeypatch.setattr(run_broker, "start", _fake_start)
    alice = Principal("alice-3033")
    token = audit.current_principal.set(alice)
    ids = ["00000000-0000-4000-8000-00000000a001", "00000000-0000-4000-8000-00000000a002",
           "00000000-0000-4000-8000-00000000a003"]
    try:
        run_broker.start_job(ids[0])
        run_broker.start_job(ids[1])
        assert run_broker.live_job_runs_by("alice-3033") == 2
        with pytest.raises(quotas.QuotaExceeded) as err:
            run_broker.start_job(ids[2])
        assert err.value.status_code == 429 and err.value.detail["limit"] == "concurrent_jobs"
        assert "You already have 2 jobs running" in err.value.detail["message"]   # §17.3186 plain words
        assert run_broker.start_job(ids[0]) is run_broker._runs[ids[0]]        # attaching to a live run: no check
        assert started == ids[:2]
        run_broker._runs[ids[0]].done.set()                                  # one finished → room again
        run_broker.start_job(ids[2])
        # another principal is not counted against alice's runs
        audit.current_principal.set(Principal("bob-3033"))
        run_broker.start_job("00000000-0000-4000-8000-00000000b001")
    finally:
        audit.current_principal.reset(token)
        for k in [*ids, "00000000-0000-4000-8000-00000000b001"]:
            run_broker._runs.pop(k, None)
    await audit.drain()
    assert [r["action"] for r in rows] == ["quota.exceeded"] and rows[0]["actor"] == "alice-3033"


def test_no_caller_in_context_is_never_limited(monkeypatch):
    monkeypatch.setattr(settings, "quota_concurrent_jobs", 1)
    assert audit.current_principal.get() is None
    quotas.enforce_run_start()          # a crash-resume / scheduler restart: no caller, no limit


def test_the_paper_labs_runtime_static_mount_is_covered_17_3049():
    """§17.3049 — the paper lab mounts /labs/paper/static at runtime; once it has, the gate must still pass."""
    from app.modules import paper_serve_static_asset_under as paper_static
    app = _live_app()
    paper_static.install(app)
    assert paper_static.is_mounted(app)
    assert coverage_gaps(app) == []
