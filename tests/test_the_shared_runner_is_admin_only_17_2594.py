"""§17.2594 / §17.2595 — the engine's shared runner (the operator's machine) runs only for an admin, and a `run`
approval must name the frame it approves.

§17.2124 made POST /assist/{sid}/run admin-only; the sibling surfaces that reach the same runner — POST
/jobs/{id}/decide with ``choice=run`` on a parked hands-on step, POST /jobs/{id}/auto_run, POST
/jobs/{id}/keep_checking(/run) — only checked that the caller OWNED the job. The check now lives at the
chokepoint every Run answer reaches (``decision_pause.resolve_decision``), fails closed for a caller that names no
principal, and an AST inventory over app/routers fails CI when a new route reaches the runner without the guard.
"""
from __future__ import annotations

import ast
import asyncio
import pathlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.authz import ADMIN_PRINCIPAL, Principal
from app.modules import decision_pause as dp
from app.schemas import AutoRunInput, DecideInput, KeepCheckingInput

JOB = "4c1f9a2e-7b3d-4e5f-9a61-0d2c8b7e5f13"
ALICE = Principal(identity="alice", role="user", key_id=7)
FRAME = {"kind": "run", "node_key": "T3", "frame_id": "f00dfeedf00dfeed", "commands": ["uptime"],
         "depends_on": [], "title": "check the host"}


def _db_parked(frame: dict) -> MagicMock:
    """A session whose job row is parked on ``frame`` (the shape park_awaiting_decision writes)."""
    res = MagicMock()
    res.mappings.return_value.first.return_value = {"status": dp.STATUS, "metadata": {"awaiting_decision": frame}}
    db = MagicMock()
    db.execute = AsyncMock(return_value=res)
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    return db


# ── the chokepoint ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("principal", [ALICE, None], ids=["user-key", "no-principal"])
def test_a_run_answer_from_a_non_admin_runs_nothing(principal):
    from app.modules import supervised_runs
    rr = AsyncMock(return_value={"outcome": "ran", "node_status": "done"})
    db = _db_parked(FRAME)
    with patch.object(supervised_runs, "resolve_run", rr):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(dp.resolve_decision(db, JOB, "T3", choice=" Run ", principal=principal))
    assert exc.value.status_code == 403 and "shared runner" in exc.value.detail
    rr.assert_not_awaited()
    db.rollback.assert_awaited()            # the FOR UPDATE lock is released, nothing recorded
    db.commit.assert_not_awaited()


def test_an_admin_run_reaches_the_runner_and_a_users_skip_still_works():
    from app.modules import supervised_runs
    rr = AsyncMock(return_value={"outcome": "ran", "node_status": "done"})
    with patch.object(supervised_runs, "resolve_run", rr), patch.object(dp, "transition", AsyncMock()):
        out = asyncio.run(dp.resolve_decision(_db_parked(FRAME), JOB, "T3", choice="run", principal=ADMIN_PRINCIPAL))
        assert out["outcome"] == "ran" and rr.await_args.args[3] == "run"
        # skip / myself never execute anything: the owner (a user key) may still give them
        for choice in ("skip", "myself"):
            rr.reset_mock()
            rr.return_value = {"outcome": "skipped" if choice == "skip" else "runbook", "node_status": "done"}
            asyncio.run(dp.resolve_decision(_db_parked(FRAME), JOB, "T3", choice=choice, principal=ALICE))
            assert rr.await_args.args[3] == choice


def test_the_auto_run_policy_answers_as_the_admin():
    src = pathlib.Path(dp.__file__).with_name("auto_run.py").read_text(encoding="utf-8")
    i = src.index("async def _approve(")
    assert "principal=ADMIN_PRINCIPAL" in src[i:i + 2500]


# ── the routes ──────────────────────────────────────────────────────────────
def _decide(body: DecideInput, principal: Principal, *, kind: str = "run", current: str = "f00dfeedf00dfeed"):
    import app.routers.jobs as jr
    from app.modules import supervised_runs
    rr = AsyncMock(return_value={"outcome": "ran", "node_status": "done"})
    with patch.object(jr, "assert_visible", AsyncMock()), \
         patch.object(jr.decision_pause, "withdrawn_frame", AsyncMock(return_value=None)), \
         patch.object(jr.decision_pause, "parked_frame_id", AsyncMock(return_value=current)), \
         patch.object(jr.decision_pause, "parked_kind", AsyncMock(return_value=kind)), \
         patch.object(supervised_runs, "resolve_run", rr), \
         patch.object(dp, "transition", AsyncMock()), \
         patch.object(jr.run_broker, "start_job", MagicMock()):
        try:
            out = asyncio.run(jr.decide_endpoint(JOB, body, db=_db_parked({**FRAME, "kind": kind}),
                                                 principal=principal))
        except HTTPException as e:
            return e, rr
    return out, rr


def test_decide_run_is_admin_only():
    err, rr = _decide(DecideInput(node_key="T3", choice="run", frame_id="f00dfeedf00dfeed"), ALICE)
    assert isinstance(err, HTTPException) and err.status_code == 403
    rr.assert_not_awaited()
    ok, rr = _decide(DecideInput(node_key="T3", choice="run", frame_id="f00dfeedf00dfeed"), ADMIN_PRINCIPAL)
    assert not isinstance(ok, HTTPException) and ok.outcome == "ran"
    rr.assert_awaited_once()


def test_a_run_without_its_frame_id_is_428_and_runs_nothing():
    err, rr = _decide(DecideInput(node_key="T3", choice="run"), ADMIN_PRINCIPAL)
    assert isinstance(err, HTTPException) and err.status_code == 428
    assert err.detail["frame_id"] == "f00dfeedf00dfeed"          # the id to read and send back
    rr.assert_not_awaited()
    # not a run approval, or nothing a frame names: no frame_id needed
    for body, kind in ((DecideInput(node_key="T3", choice="skip"), "run"),
                       (DecideInput(node_key="T3", delegate=True), "run"),
                       (DecideInput(node_key="T3", choice="run"), "question")):
        out, _ = _decide(body, ADMIN_PRINCIPAL, kind=kind)
        assert not (isinstance(out, HTTPException) and out.status_code == 428), (body, kind)


def _job_route(fn, *args, principal):
    import app.routers.jobs as jr
    from app.modules import auto_run, keep_checking
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock())
    db.commit = AsyncMock()
    with patch.object(jr, "assert_visible", AsyncMock()), \
         patch.object(jr, "_auto_run_state", AsyncMock(return_value="state")), \
         patch.object(jr, "_keep_checking_state", AsyncMock(return_value="state")), \
         patch.object(auto_run, "after_park", AsyncMock()), \
         patch.object(keep_checking, "run_checks", AsyncMock()) as rc:
        try:
            return asyncio.run(getattr(jr, fn)(JOB, *args, db=db, principal=principal)), rc
        except HTTPException as e:
            return e, rc


@pytest.mark.parametrize("level,blocked", [("reads", True), ("allowlisted", True), ("off", False), ("default", False)])
def test_auto_run_levels_that_run_are_admin_only(level, blocked):
    out, _ = _job_route("set_auto_run", AutoRunInput(level=level), principal=ALICE)
    assert (isinstance(out, HTTPException) and out.status_code == 403) is blocked
    out, _ = _job_route("set_auto_run", AutoRunInput(level=level), principal=ADMIN_PRINCIPAL)
    assert out == "state"


def test_keep_checking_runs_and_schedules_are_admin_only():
    out, rc = _job_route("run_keep_checking", principal=ALICE)
    assert isinstance(out, HTTPException) and out.status_code == 403
    rc.assert_not_awaited()
    out, rc = _job_route("run_keep_checking", principal=ADMIN_PRINCIPAL)
    assert out == "state" and rc.await_count == 1
    out, _ = _job_route("set_keep_checking", KeepCheckingInput(every_hours=24), principal=ALICE)
    assert isinstance(out, HTTPException) and out.status_code == 403
    out, _ = _job_route("set_keep_checking", KeepCheckingInput(every_hours=0), principal=ALICE)
    assert out == "state"                                       # stopping a schedule runs nothing


def test_assist_run_is_admin_only():
    from app.routers import assist
    with pytest.raises(HTTPException) as exc:
        asyncio.run(assist.assist_run_block("2f0c4d8e-1a3b-4c5d-8e9f-0a1b2c3d4e5f", MagicMock(), MagicMock(),
                                            db=MagicMock(), principal=ALICE))
    assert exc.value.status_code == 403


# ── the inventory: a route that reaches the runner carries the guard ──────────
#: calls that make the shared runner execute (now or on a schedule)
RUNNER_REACH = {"resolve_decision", "run_checks", "run_block", "call_tool", "after_park", "resolve_run"}
GUARDS = {"require_runner_operator", "require_admin_for", "require_admin"}
ROUTERS = pathlib.Path(dp.__file__).parents[1] / "routers"


def _route_functions(tree: ast.Module):
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in
                ("get", "post", "put", "patch", "delete") for d in node.decorator_list):
            yield node


def _call_name(c: ast.Call) -> str:
    f = c.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def _admin_dependency(call: ast.Call) -> bool:
    """``dependencies=[Depends(require_admin)]`` on an APIRouter(...) or a route decorator."""
    return any(k.arg == "dependencies" and "require_admin" in ast.unparse(k.value) for k in call.keywords)


def unguarded_runner_routes(sources: dict[str, str]) -> list[str]:
    bad = []
    for name, src in sources.items():
        tree = ast.parse(src)
        if any(isinstance(c, ast.Call) and _call_name(c) == "APIRouter" and _admin_dependency(c)
               for c in ast.walk(tree)):
            continue                                            # the whole router is admin-only
        for fn in _route_functions(tree):
            if any(isinstance(d, ast.Call) and _admin_dependency(d) for d in fn.decorator_list):
                continue
            calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
            reach = [c for c in calls if _call_name(c) in RUNNER_REACH]
            if not reach:
                continue
            guarded = any(_call_name(c) in GUARDS for c in calls)
            via_chokepoint = all(_call_name(c) == "resolve_decision" and any(k.arg == "principal" for k in c.keywords)
                                 for c in reach)
            if not (guarded or via_chokepoint):
                bad.append(f"{name}:{fn.name}")
    return bad


def test_every_runner_reaching_route_is_guarded():
    sources = {p.name: p.read_text(encoding="utf-8") for p in sorted(ROUTERS.glob("*.py"))}
    assert unguarded_runner_routes(sources) == []


def test_the_inventory_bites():
    jobs_src = (ROUTERS / "jobs.py").read_text(encoding="utf-8")
    # the pre-§17.2594 shapes: decide without the principal, keep_checking/run without the guard
    regressed = jobs_src.replace("verdict=body.verdict, principal=principal,", "verdict=body.verdict,") \
        .replace("    await assert_visible(db, principal, str(job_id), detail=f\"Job {job_id} not found\")\n"
                 "    require_runner_operator(principal)\n",
                 "    await assert_visible(db, principal, str(job_id), detail=f\"Job {job_id} not found\")\n")
    assert regressed != jobs_src
    bad = unguarded_runner_routes({"jobs.py": regressed, "machines.py": (ROUTERS / "machines.py").read_text()})
    assert "jobs.py:decide_endpoint" in bad and "jobs.py:run_keep_checking" in bad
    assert not any(b.startswith("machines.py") for b in bad)   # an admin-only router is a correct miss
