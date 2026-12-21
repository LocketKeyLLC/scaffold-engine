"""§17.2120–§17.2129 — HTTP ownership + request handling, audit 2026-12-04.

With MULTI_USER_ENABLED a ``role=user`` key is a real principal; these are
the routes where such a key reached another owner's rows (or engine-global
state), plus the request-handling holes around them. Unit level: direct
handler calls with fake sessions, and tiny FastAPI apps for the
dependency/middleware wiring (matching test_nodes_router_authz.py).
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.authz import ADMIN_PRINCIPAL, Principal, get_principal
from app.database import get_db

JOB = "11111111-1111-1111-1111-111111111111"
SID = "22222222-2222-2222-2222-222222222222"
RID = "33333333-3333-3333-3333-333333333333"
ALICE = Principal(identity="alice", role="user", key_id=7)


def _owner_db(owner_row):
    """execute() → result whose .first() is ``owner_row`` (a 1-tuple or None)."""
    result = MagicMock()
    result.first = MagicMock(return_value=owner_row)
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    return db


def _app_with(router, principal: Principal, db=None) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_principal] = lambda: principal

    async def _db():
        yield db if db is not None else _owner_db(None)
    app.dependency_overrides[get_db] = _db
    return TestClient(app)


# ── §17.2120 — cancel checks the owner BEFORE stopping the run ───────────────
async def test_a_non_owner_cancel_stops_nothing():
    from app.routers import jobs
    broker_cancel = AsyncMock()
    with patch("app.modules.run_broker.cancel", broker_cancel), \
         patch.object(jobs, "cancel_active_job", AsyncMock()) as flip:
        with pytest.raises(HTTPException) as exc:
            await jobs.cancel_job_endpoint(JOB, db=_owner_db(("bob",)), principal=ALICE)
    assert exc.value.status_code == 404
    broker_cancel.assert_not_awaited()          # bob's run keeps running
    flip.assert_not_awaited()


async def test_the_owner_cancel_still_stops_the_run():
    from app.routers import jobs
    broker_cancel = AsyncMock()
    outcome = {"outcome": "cancelled", "status_before": "running", "status_after": "cancelled"}
    with patch("app.modules.run_broker.cancel", broker_cancel), \
         patch.object(jobs, "cancel_active_job", AsyncMock(return_value=outcome)):
        out = await jobs.cancel_job_endpoint(JOB, db=_owner_db(("alice",)), principal=ALICE)
    assert out.cancelled is True
    assert [c.args for c in broker_cancel.await_args_list] == [
        (f"advance:{JOB}",), (JOB,), (f"assist_handoff:{JOB}",)]   # §17.2605 · §17.2495 the assist handoff run


# ── §17.2121 — observability: traces owner-only, rollups scoped, errors admin ─
async def test_a_trace_is_the_owners_only():
    from app.routers import observability as obs
    with patch.object(obs.observability_rollups, "get_job_traces", AsyncMock()) as read:
        with pytest.raises(HTTPException) as exc:
            await obs.job_traces_endpoint(JOB, limit=50, offset=0, kind=None,
                                          db=_owner_db(("bob",)), principal=ALICE)
    assert exc.value.status_code == 404
    read.assert_not_awaited()


def _sql_capture_db(rows=()):
    calls = []

    async def _exec(stmt, params=None):
        calls.append((str(stmt), dict(params or {})))
        r = MagicMock()
        r.mappings.return_value.all.return_value = list(rows)
        r.mappings.return_value.first.return_value = None
        return r
    db = MagicMock()
    db.execute = AsyncMock(side_effect=_exec)
    return db, calls


@pytest.mark.parametrize("fn,kwargs", [
    ("llm_rollup", {"window_minutes": 60}),
    ("recent_jobs_costs", {"window_minutes": 60}),
    ("quality_rollup", {"window_minutes": 60}),
])
async def test_a_user_rollup_counts_only_its_own_jobs(fn, kwargs):
    from app.modules import observability_rollups as ro
    db, calls = _sql_capture_db()
    await getattr(ro, fn)(db=db, principal=ALICE, **kwargs)
    assert calls and all("principal_owner" in p and p["principal_owner"] == "alice" for _, p in calls), calls
    assert all("owner = :principal_owner" in s for s, _ in calls), calls
    # admin and in-process system callers (principal=None) stay unscoped
    for who in (ADMIN_PRINCIPAL, None):
        db, calls = _sql_capture_db()
        await getattr(ro, fn)(db=db, principal=who, **kwargs)
        assert not any("principal_owner" in s or "principal_owner" in p for s, p in calls), calls


@pytest.mark.parametrize("module,method,path", [
    ("observability", "get", "/observability/errors"),
    ("observability", "patch", f"/observability/errors/{RID}"),
    ("alerts", "get", "/observability/alerts"),
    ("profiles", "post", "/config/profile"),
    ("profiles", "delete", "/config/profile"),
    ("model_proposals", "post", "/models/proposals/5/accept"),
    ("model_proposals", "post", "/models/proposals/5/dismiss"),
])
def test_engine_wide_reads_and_writes_are_admin_only(module, method, path):
    """§17.2121/§17.2123 — raw error rows, system alerts, the global profile
    and role-swap proposals: a user key gets 403 before any handler runs."""
    import importlib
    mod = importlib.import_module(f"app.routers.{module}")
    body = {"resolved": True} if "errors/" in path else {"name": "quick"}
    with _app_with(mod.router, ALICE) as c:
        r = c.request(method.upper(), path, json=body if method in ("post", "patch") else None)
    assert r.status_code == 403, (path, r.status_code, r.text)


def test_the_error_row_is_redacted_at_write_time():
    """§17.2121 — error_logs kept the raw message on the premise the reader
    was admin-only; the row is now redacted like the wire and the journal."""
    from app.middleware import error_logging as el
    captured = {}

    class _S:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, stmt, params):
            captured.update(params)

        async def commit(self):
            pass

    app = FastAPI()
    app.add_middleware(el.ErrorLoggingMiddleware)
    secret = "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"

    @app.get("/boom")
    async def boom():
        raise RuntimeError(f"upstream said Authorization: Bearer {secret} api_key={secret}")

    with patch.object(el, "async_session", lambda: _S()):
        r = TestClient(app, raise_server_exceptions=False).get("/boom")
    assert r.status_code == 500
    assert captured, "no error_logs row was written"
    assert secret not in captured["error_message"], captured["error_message"]
    assert secret not in captured["stack_trace"]
    assert "RuntimeError" in captured["error_message"]      # still useful to read


# ── §17.2122 — /prompts reuses the node-CRUD ownership guard ─────────────────
@pytest.mark.parametrize("call", ["list", "detail", "history", "update"])
async def test_a_user_cannot_read_or_rewrite_another_owners_prompt(call):
    from app.routers import prompts as pr
    db = _owner_db(("bob",))
    mocks = {n: AsyncMock(return_value={}) for n in ("list_prompts", "get_prompt", "get_history", "update_prompt")}
    with patch.multiple(pr, **mocks):
        with pytest.raises(HTTPException) as exc:
            if call == "list":
                await pr.prompts_list(JOB, db=db, principal=ALICE)
            elif call == "detail":
                await pr.prompts_detail(JOB, "T1", db=db, principal=ALICE)
            elif call == "history":
                await pr.prompts_history(JOB, "T1", db=db, principal=ALICE)
            else:
                await pr.prompts_update(JOB, "T1", SimpleNamespace(prompt="pwned"), db=db, principal=ALICE)
    assert exc.value.status_code == 404
    assert not any(m.await_count for m in mocks.values())   # never read, never written


# ── §17.2124 — /gt push is admin-only and stays inside knowledge/ ────────────
def test_gt_target_file_shape():
    from app.modules.gt_extractor import valid_target_file
    assert valid_target_file("knowledge/rag-systems.toon")
    assert valid_target_file("knowledge/llm_research2.toon")
    for bad in (".github/workflows/a.yml", "knowledge/../x.toon", "../knowledge/x.toon",
                "/knowledge/x.toon", "knowledge/sub/x.toon", "knowledge/x.toon.yml",
                "knowledge/x.yml", "", "knowledge/.toon"):
        assert not valid_target_file(bad), bad


def test_a_user_key_cannot_push_to_github_or_aim_the_file():
    from app.routers import gt
    with patch.object(gt, "extract_ground_truths", AsyncMock(return_value={})) as ex, \
         patch.object(gt, "_require_valid_models", AsyncMock()):
        with _app_with(gt.router, ALICE) as c:
            push = c.post("/gt", json={"topic": "x", "push_to_github": True})
            aim = c.post("/gt", json={"topic": "x", "target_file": ".github/workflows/a.yml"})
            ok = c.post("/gt", json={"topic": "x"})
    assert push.status_code == 403 and aim.status_code == 422 and ok.status_code == 200
    assert ex.await_count == 1


async def test_confirm_and_approve_refuse_a_user_keys_github_push():
    """§17.2124 — the same push rides /ideate/confirm and /jobs/{id}/approve;
    a user key gets 403 before anything is read or run. Without the push flag
    the routes are unchanged (owner check, then the chain)."""
    from app.routers import workflow as wf
    db = _owner_db(("alice",))
    with patch.object(wf, "research_and_compile", AsyncMock()) as rc:
        with pytest.raises(HTTPException) as exc:
            await wf.ideate_confirm_endpoint(
                SimpleNamespace(job_id=JOB, push_to_github=True, model_overrides=None, feedback=None),
                db=db, principal=ALICE)
    assert exc.value.status_code == 403 and "GitHub" in exc.value.detail
    rc.assert_not_awaited()
    db.execute.assert_not_awaited()
    with patch("app.modules.advance_chain.start_advance_chain", AsyncMock()) as chain:
        with pytest.raises(HTTPException) as exc:
            await wf.approve_job_endpoint(
                JOB, SimpleNamespace(push_to_github=True, model_overrides=None, feedback=None,
                                     assist=False, execute=False),
                principal=ALICE)
    assert exc.value.status_code == 403
    chain.assert_not_awaited()


def test_require_admin_for_bites_only_when_asked():
    from app.authz import require_admin_for
    require_admin_for(ALICE, False, "x")                 # option not asked → no-op
    require_admin_for(ADMIN_PRINCIPAL, True, "x")        # admin → allowed
    with pytest.raises(HTTPException) as exc:
        require_admin_for(ALICE, True, "push to GitHub")
    assert exc.value.status_code == 403 and exc.value.detail.endswith("push to GitHub")


async def test_a_user_key_cannot_run_a_block_on_the_shared_runner():
    """§17.2124 — owning the session is not enough: the runner is the
    operator's machine. 403 with a clear reason, before the runner is looked up."""
    from app.routers import assist
    with patch("app.modules.assist_local_runner.runner_spec", AsyncMock()) as spec, \
         patch.object(assist.assist_agent, "get_session", AsyncMock(return_value={"status": "active"})):
        with pytest.raises(HTTPException) as exc:
            await assist.assist_run_block(SID, SimpleNamespace(block="ls", node_key=None, history=[]),
                                          request=MagicMock(), db=_owner_db(None), principal=ALICE)
    assert exc.value.status_code == 403 and "local runner" in exc.value.detail
    spec.assert_not_awaited()


async def test_the_push_itself_refuses_a_path_outside_knowledge():
    """The write end of the gate: even an admin caller (or a future in-process
    one) cannot aim the push at a workflow file — refused before any request."""
    from app.modules import gt_extractor as gx
    with patch.object(gx, "get_github_client") as client:
        out = await gx.push_to_github(["row"], ".github/workflows/a.yml", "t")
    assert out["pushed"] is False and out["category"] == "config"
    client.assert_not_called()


# ── §17.2125 — login throttle: reserved before await, per address, off-loop ──
def _req(ip):
    return SimpleNamespace(client=SimpleNamespace(host=ip))


def _settings_with_key(key):
    s = MagicMock()
    s.scaffold_api_key.get_secret_value.return_value = key
    return s


def _slow_account_db(acct):
    async def _exec(*a, **k):
        await asyncio.sleep(0.01)        # the await the old check raced across
        r = MagicMock()
        r.scalar.return_value = acct
        return r
    db = MagicMock()
    db.execute = AsyncMock(side_effect=_exec)
    return db


@pytest.fixture
def _fresh_throttle():
    from app.routers import operator_account as oa
    oa._throttle_reset()
    yield oa
    oa._throttle_reset()


async def test_concurrent_wrong_logins_get_the_remaining_slots_not_n_guesses(_fresh_throttle):
    oa = _fresh_throttle
    acct = {"display_name": "A", "password_hash": oa.hash_password("pw123456")}
    with patch.object(oa, "settings", _settings_with_key("sk-live")):
        outs = await asyncio.gather(*[
            oa.login(body=oa.LoginRequest(password=f"bad{i}"), request=_req("198.51.100.9"),
                     db=_slow_account_db(acct))
            for i in range(20)
        ], return_exceptions=True)
    codes = sorted(e.status_code for e in outs)
    guesses = codes.count(401)
    assert guesses <= oa._GLOBAL_MAX_INFLIGHT and guesses <= oa._LOCK_AFTER, codes
    assert codes.count(429) == 20 - guesses, codes


async def test_one_address_locked_out_does_not_lock_the_operator(_fresh_throttle):
    oa = _fresh_throttle
    acct = {"display_name": "A", "password_hash": oa.hash_password("pw123456")}
    with patch.object(oa, "settings", _settings_with_key("sk-live")):
        for _ in range(oa._LOCK_AFTER):
            with pytest.raises(HTTPException) as e:
                await oa.login(body=oa.LoginRequest(password="bad"), request=_req("203.0.113.66"),
                               db=_slow_account_db(acct))
            assert e.value.status_code == 401
        with pytest.raises(HTTPException) as e:
            await oa.login(body=oa.LoginRequest(password="pw123456"), request=_req("203.0.113.66"),
                           db=_slow_account_db(acct))
        assert e.value.status_code == 429                       # the attacker's address is locked
        out = await oa.login(body=oa.LoginRequest(password="pw123456"), request=_req("192.168.50.20"),
                             db=_slow_account_db(acct))
    assert out["api_key"] == "sk-live"                          # the operator's is not


async def test_a_global_ceiling_bounds_many_addresses(_fresh_throttle):
    oa = _fresh_throttle
    acct = {"display_name": "A", "password_hash": "scrypt$x"}
    with patch.object(oa, "settings", _settings_with_key("sk-live")), \
         patch.object(oa, "verify_password", lambda *a: False):
        codes = []
        for i in range(oa._GLOBAL_MAX_FAILS + 5):
            try:
                await oa.login(body=oa.LoginRequest(password="bad"), request=_req(f"10.9.{i // 200}.{i % 200}"),
                               db=_slow_account_db(acct))
            except HTTPException as e:
                codes.append(e.status_code)
    assert codes.count(401) == oa._GLOBAL_MAX_FAILS and codes[-1] == 429, codes


async def test_scrypt_runs_off_the_event_loop(_fresh_throttle):
    oa = _fresh_throttle
    acct = {"display_name": "A", "password_hash": oa.hash_password("pw123456")}
    seen = {}
    real = oa.verify_password

    def _spy(pw, stored):
        seen["thread"] = threading.get_ident()
        return real(pw, stored)
    with patch.object(oa, "settings", _settings_with_key("sk-live")), \
         patch.object(oa, "verify_password", _spy):
        await oa.login(body=oa.LoginRequest(password="pw123456"), request=_req("192.168.50.20"),
                       db=_slow_account_db(acct))
    assert seen["thread"] != threading.get_ident()


# ── §17.2127 — streams do not pin the request session ───────────────────────
def _db_scope(fn) -> str | None:
    import inspect
    return getattr(inspect.signature(fn).parameters["db"].default, "scope", None)


@pytest.mark.parametrize("path,method", [
    ("/assist/{session_id}/message", "POST"),
    ("/assist/{session_id}/message/{run_id}/tail", "GET"),
    ("/assist/{session_id}/guide/stream", "POST"),
])
def test_a_streaming_route_releases_its_session_before_the_stream(path, method):
    """Depends(get_db, scope="function") closes the session when the handler
    returns — before the StreamingResponse body runs for minutes."""
    from app.routers import assist
    route = next(r for r in assist.router.routes if r.path == path and method in r.methods)
    assert _db_scope(route.endpoint) == "function", path


#: §17.2599 — streaming routes whose stream legitimately reads the request session (it is handed `db`), so the
#: session must live as long as the stream. Every other streaming route closes its session first.
STREAM_HOLDS_THE_SESSION = {
    ("design.py", "post_advance"): "advance_design_stage(job_id, stage, db=db) runs the stage on this session",
    ("assist.py", "assist_handoff"): "assist_agent.handoff_step(..., db=db) streams on this session",
}


def _streaming_routes():
    import ast
    import pathlib
    routers = pathlib.Path(__file__).resolve().parents[1] / "app" / "routers"
    for p in sorted(routers.glob("*.py")):
        for fn in ast.parse(p.read_text(encoding="utf-8")).body:
            if isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)) and any(
                    isinstance(c, ast.Call) and ast.unparse(c.func).endswith("StreamingResponse")
                    for c in ast.walk(fn)):
                yield p.name, fn


def _db_default(fn) -> str | None:
    import ast
    args = fn.args.args
    for a, d in zip(args[len(args) - len(fn.args.defaults):], fn.args.defaults, strict=True):
        if a.arg == "db":
            return ast.unparse(d)
    for a, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=True):
        if a.arg == "db" and d is not None:
            return ast.unparse(d)
    return None


def test_every_streaming_route_releases_its_session_or_says_why_not():
    """§17.2599 — the §17.2127 rule for EVERY StreamingResponse route, not only the three assist ones: POST
    /jobs/{id}/resume held a pooled connection idle in transaction for the whole re-attached run."""
    found, bad = set(), []
    for name, fn in _streaming_routes():
        found.add((name, fn.name))
        dflt = _db_default(fn)
        if dflt is None or "scope='function'" in dflt or (name, fn.name) in STREAM_HOLDS_THE_SESSION:
            continue
        bad.append(f"{name}:{fn.name} db={dflt}")
    assert ("jobs.py", "resume_job_endpoint") in found and len(found) >= 10      # the scan sees the routes
    assert bad == []
    assert set(STREAM_HOLDS_THE_SESSION) <= found                                  # no stale exemption


# ── §17.2126 — a turn run is tailed only through its own session ────────────
async def test_the_tail_query_is_keyed_on_the_session_too():
    from app.modules import assist_turn
    seen = []

    class _S:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, stmt, params):
            seen.append((str(stmt), params))
            r = MagicMock()
            r.mappings.return_value.first.return_value = None    # another session's run: not found
            return r
    with patch("app.database.async_session", lambda: _S()):
        out = [ev async for ev in assist_turn.tail_turn_run(RID, session_id=SID)]
    assert out[-1][0] == "error"
    assert "session_id = :sid" in seen[0][0] and seen[0][1] == {"rid": RID, "sid": SID, "sent": 0}


async def test_the_tail_route_404s_a_run_of_another_session():
    from app.routers import assist
    sess_row = MagicMock()
    db = _owner_db(None)                                  # SELECT 1 … AND session_id → no row
    with patch.object(assist.assist_agent, "get_session", AsyncMock(return_value={"status": "active"})):
        with pytest.raises(HTTPException) as exc:
            await assist.assist_message_tail(SID, RID, request=sess_row, db=db)
    assert exc.value.status_code == 404
    sql, params = str(db.execute.await_args[0][0]), db.execute.await_args[0][1]
    assert "session_id = :sid" in sql and params == {"rid": RID, "sid": SID}


# ── §17.2128 — the chat map GET/DELETE check the owner the PUT does ─────────
async def test_a_user_cannot_read_another_owners_chat_map():
    from app.routers import assist
    with patch.object(assist.assist_session_map, "recall",
                      AsyncMock(return_value={"session_id": SID, "last_node_key": "T1"})):
        with pytest.raises(HTTPException) as exc:
            await assist.assist_chatmap_get("chat-1", db=_owner_db(("bob",)), principal=ALICE)
    assert exc.value.status_code == 404


async def test_a_user_cannot_clear_another_owners_chat_map():
    from app.routers import assist
    forget = AsyncMock()
    with patch.object(assist.assist_session_map, "recall",
                      AsyncMock(return_value={"session_id": SID})), \
         patch.object(assist.assist_session_map, "forget", forget):
        with pytest.raises(HTTPException) as exc:
            await assist.assist_chatmap_delete("chat-1", db=_owner_db(("bob",)), principal=ALICE)
    assert exc.value.status_code == 404
    forget.assert_not_awaited()


async def test_the_owner_still_reads_its_chat_map():
    from app.routers import assist
    with patch.object(assist.assist_session_map, "recall",
                      AsyncMock(return_value={"session_id": SID, "last_node_key": "T1"})):
        out = await assist.assist_chatmap_get("chat-1", db=_owner_db(("alice",)), principal=ALICE)
    assert out["session_id"] == SID


# ── §17.2129 — setup runner, spec stages, docs, body cap ────────────────────
async def test_a_user_key_sees_whether_a_runner_exists_but_not_where():
    from app.routers import setup
    spec = SimpleNamespace(name="pve-runner", endpoint="http://192.168.50.10:8765/mcp")
    with patch("app.modules.assist_local_runner.runner_spec", AsyncMock(return_value=spec)), \
         patch("app.modules.assist_supervised.write_policy",
               AsyncMock(return_value={"allow": ["qm set"], "sudo": True})), \
         patch("app.config.settings.mcp_tool_enabled", True):
        user = await setup.runner_status(db=MagicMock(), principal=ALICE)
        admin = await setup.runner_status(db=MagicMock(), principal=ADMIN_PRINCIPAL)
    assert user["connected"] is True
    assert user["writes"] == {"enabled": False, "allow": [], "sudo": False}   # /run is admin-only
    assert user["endpoint"] is None and user["name"] is None
    assert admin["endpoint"] == spec.endpoint and admin["writes"]["allow"] == ["qm set"]


async def test_a_user_key_sees_the_recipes_but_not_the_machine_behind_them():
    """§17.2597 — GET /setup/recipes carried the runner's name, endpoint and secret names in status_detail and the
    admin's walkthrough job id; a user key now gets the catalog and the status word only."""
    from app.routers import setup
    live = [
        {"id": "local_runner", "title": "Local runner", "summary": "s", "why_off": "w", "effort": "e",
         "requires": [], "status": "in_progress",
         "status_detail": "a walkthrough is open (job 0a1b2c3d…, running). registered by the assist as "
                          "'lab-runner' at http://10.99.0.7:8765/mcp", "job_id": JOB, "job_status": "running"},
        {"id": "runner_secrets", "title": "Secrets", "summary": "s2", "why_off": "w2", "effort": "e2",
         "requires": ["local_runner"], "status": "on", "status_detail": "the runner can supply $LAB_TOKEN",
         "job_id": None, "job_status": None, "new_field": "x"},
    ]
    with patch("app.modules.engine_setup.list_recipes", AsyncMock(return_value=live)):
        user = (await setup.list_setup_recipes(db=MagicMock(), principal=ALICE))["recipes"]
        admin = (await setup.list_setup_recipes(db=MagicMock(), principal=ADMIN_PRINCIPAL))["recipes"]
    assert admin == live
    assert [r["status"] for r in user] == ["in_progress", "on"]
    for r in user:
        assert r["status_detail"] == "" and r["job_id"] is None and r["job_status"] is None
        assert "new_field" not in r                       # allow-list: a new field is admin-only until listed
    blob = repr(user)
    assert "10.99.0.7" not in blob and "lab-runner" not in blob and "LAB_TOKEN" not in blob and JOB not in blob


async def test_write_prefixes_reads_only_the_callers_plan():
    from app.routers import setup
    with patch("app.modules.supervised_runs.write_prefixes_for_job", AsyncMock(return_value=[])) as wp:
        with pytest.raises(HTTPException) as exc:
            await setup.runner_write_prefixes(job_id=JOB, db=_owner_db(("bob",)), principal=ALICE)
        assert exc.value.status_code == 404 and wp.await_count == 0
        with patch("app.modules.engine_setup.open_plan_job", AsyncMock(return_value=None)) as opj:
            await setup.runner_write_prefixes(job_id=None, db=MagicMock(), principal=ALICE)
        assert opj.await_args.kwargs == {"owner": "alice"}


@pytest.mark.parametrize("router_name,path", [
    ("sizing_router", f"/topology-selections/{RID}/size"),
    ("report_router", f"/device-sizings/{RID}/report"),
    ("digital_report_router", f"/digital-sizings/{RID}/report"),
])
def test_a_spec_stage_row_is_its_jobs_owners_only(router_name, path):
    from app.routers import specs
    with _app_with(getattr(specs, router_name), ALICE, db=_owner_db(("bob",))) as c:
        r = c.post(path) if path.endswith("/size") else c.get(path)
    assert r.status_code == 404, (path, r.status_code, r.text)


def test_the_sizing_loop_bounds_are_part_of_the_contract():
    """§17.2598 — POST /topology-selections/{id}/size took any max_iterations/candidate_idx; the published bounds
    now refuse an unbounded ask with 422 before anything runs, and pass an in-range one through."""
    from app.routers import specs
    sized = AsyncMock(side_effect=RuntimeError("stop after the call"))
    with patch.object(specs, "_fetch_design_kind_for_selection", AsyncMock(return_value="analog_circuit")), \
         patch.object(specs, "size_device", sized), \
         _app_with(specs.sizing_router, ADMIN_PRINCIPAL, db=_owner_db(("admin",))) as c:
        for q in ("max_iterations=100000", "max_iterations=0", "candidate_idx=-1", "candidate_idx=100000"):
            r = c.post(f"/topology-selections/{RID}/size?{q}")
            assert r.status_code == 422, (q, r.status_code, r.text)
        assert sized.await_count == 0
        try:
            c.post(f"/topology-selections/{RID}/size?max_iterations=2&candidate_idx=1")
        except RuntimeError:
            pass
    assert sized.await_args.kwargs["max_iterations"] == 2 and sized.await_args.kwargs["candidate_idx"] == 1


def test_the_api_map_is_not_served_without_a_key():
    from app.config import settings
    from app.main import app
    c = TestClient(app)
    for p in ("/docs", "/redoc"):
        assert c.get(p).status_code == 404, p
    assert c.get("/openapi.json").status_code == 401
    key = settings.scaffold_api_key.get_secret_value()
    if key:
        r = c.get("/openapi.json", headers={"X-API-Key": key})
        assert r.status_code == 200 and "/jobs/{job_id}/cancel" in r.json()["paths"]


def _capped_app():
    from app.middleware.body_size_limit import BodySizeLimitMiddleware
    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware)

    @app.post("/echo")
    async def echo(body: dict):
        return body
    return app


def test_a_chunked_body_over_the_cap_is_refused():
    """No Content-Length (chunked transfer) used to skip the cap entirely."""
    from app.middleware import body_size_limit as bsl

    def _chunks():
        yield b'{"k": "'
        for _ in range(20):
            yield b"x" * 100
        yield b'"}'
    with patch.object(bsl.settings, "max_request_body_bytes", 500):
        r = TestClient(_capped_app()).post("/echo", content=_chunks(),
                                           headers={"Content-Type": "application/json"})
    assert r.status_code == 413, (r.status_code, r.text)
    assert "exceeds" in r.json()["detail"]


def test_a_chunked_body_under_the_cap_passes():
    from app.middleware import body_size_limit as bsl

    def _chunks():
        yield b'{"k": '
        yield b'"v"}'
    with patch.object(bsl.settings, "max_request_body_bytes", 500):
        r = TestClient(_capped_app()).post("/echo", content=_chunks(),
                                           headers={"Content-Type": "application/json"})
    assert r.status_code == 200 and r.json() == {"k": "v"}


def test_the_route_classifier_message_is_bounded():
    from pydantic import ValidationError

    from app.routers.route import RouteInput
    from app.schemas import MAX_QUERY_LEN
    RouteInput(message="x" * MAX_QUERY_LEN)
    with pytest.raises(ValidationError):
        RouteInput(message="x" * (MAX_QUERY_LEN + 1))


def test_the_assist_router_guard_holds_a_function_scoped_session():
    from app.routers import assist
    assert _db_scope(assist._require_assist_session_visible) == "function"


def test_a_function_scoped_session_closes_before_the_stream_body_runs():
    """The FastAPI behaviour the fix relies on, shown end to end."""
    from starlette.responses import StreamingResponse
    events = []

    async def _db():
        events.append("open")
        yield "db"
        events.append("closed")

    app = FastAPI()

    @app.get("/s")
    async def s(db=Depends(_db, scope="function")):
        async def gen():
            events.append("streaming")
            yield b"x"
        return StreamingResponse(gen())
    assert TestClient(app).get("/s").status_code == 200
    assert events == ["open", "closed", "streaming"], events


async def test_the_open_plan_job_lookup_scopes_to_an_owner():
    from app.modules import engine_setup as es
    db = _owner_db(None)
    r = MagicMock()
    r.first.return_value = None
    db.execute = AsyncMock(return_value=r)
    await es.open_plan_job(db, owner="alice")
    sql, params = str(db.execute.await_args[0][0]), db.execute.await_args[0][1]
    assert "j.owner = CAST(:owner AS TEXT)" in sql and params == {"owner": "alice"}
    await es.open_plan_job(db)
    assert db.execute.await_args[0][1] == {"owner": None}
