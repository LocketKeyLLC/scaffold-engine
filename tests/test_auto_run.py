"""§17.2307 — a parked hands-on step runs without asking only when its own commands prove it safe.

Live 2026-12-11: 578 Run clicks across auto-mode jobs (60 skip, 5 myself), ~95% succeeded; the 300-step
server move carries 298 decisions. The rule is structural: every stop condition below must be clear,
and the approval goes through the same resolve_decision(choice="run") the Run button calls, by "policy".
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import auto_run

pytestmark = pytest.mark.smoke


def _frame(**kw):
    f = {"kind": "run", "suggested": "run", "commands": ["pct status 111"], "verify": ["pct status 111"],
         "refused": [], "engine_fixed": [], "inputs": [], "secrets_missing": [], "not_measured": [],
         "files": [], "runner": "pve-runner", "allow": ["pct start", "mkdir -p"]}
    f.update(kw)
    return f


def test_off_never_runs():
    assert auto_run.qualifies(_frame(), "off") == (False, "the job asks before every step")


def test_reads_level_runs_a_read_only_step_and_says_why():
    ok, why = auto_run.qualifies(_frame(commands=["pct status 111", "cat /etc/hosts"]), "reads")
    assert ok, why
    assert "only read" in why


def test_reads_level_stops_for_a_write():
    ok, why = auto_run.qualifies(_frame(commands=["pct status 111", "pct start 111"]), "reads")
    assert not ok and "changes the machine" in why


def test_allowlisted_runs_a_write_the_gate_cleared():
    ok, why = auto_run.qualifies(_frame(commands=["pct start 111"]), "allowlisted")
    assert ok and "allow-list" in why


@pytest.mark.parametrize("change,stop", [
    ({"kind": "decision"}, "question"),
    ({"suggested": "myself"}, "does not suggest"),
    ({"commands": []}, "no command"),
    ({"refused": [{"command": "x", "why": "y"}]}, "refused"),
    ({"engine_fixed": ["quoted a path"]}, "corrected"),
    ({"inputs": [{"name": "HOST_IP"}]}, "values"),
    ({"secrets_missing": ["API_KEY"]}, "missing"),
    ({"not_measured": [{"what": "guest 111", "why": "stopped"}]}, "could not read guest 111"),
    ({"commands": ["rm -rf /"]}, "never-run"),
])
def test_every_stop_condition_asks_even_at_the_widest_level(change, stop):
    ok, why = auto_run.qualifies(_frame(**change), "allowlisted")
    assert not ok and stop in why, why


def test_a_step_that_failed_before_is_asked():
    ok, why = auto_run.qualifies(_frame(), "allowlisted", failed_before=True)
    assert not ok and "failed before" in why


def test_files_are_writes_at_the_reads_level():
    ok, why = auto_run.qualifies(_frame(files=[{"path": "/etc/x", "content": "y"}]), "reads")
    assert not ok and "files" in why


def test_level_for_job_overrides_default_and_rejects_junk():
    assert auto_run.level_for({"auto_run": "reads"}, default="off") == "reads"
    assert auto_run.level_for({}, default="allowlisted") == "allowlisted"
    assert auto_run.level_for({"auto_run": "everything"}, default="off") == "off"
    assert auto_run.level_for(None, default=None) in auto_run.LEVELS


def _db_ctx(metadata, failed=False):
    db = MagicMock()
    md_res = MagicMock(); md_res.scalar.return_value = metadata
    fb_res = MagicMock(); fb_res.mappings.return_value.first.return_value = {"res": "failed" if failed else None, "ev": False}
    db.execute = AsyncMock(side_effect=[md_res, fb_res])
    cm = MagicMock(); cm.__aenter__ = AsyncMock(return_value=db); cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def test_after_park_schedules_only_when_the_level_and_frame_allow():
    payload = {**_frame(), "node_key": "T4", "frame_id": "f1"}
    async def go(md, failed=False):
        with patch("app.database.async_session", return_value=_db_ctx(md, failed)), \
             patch.object(auto_run, "_approve", new=AsyncMock()) as ap:
            did = await auto_run.after_park("job-1", payload)
            await asyncio.sleep(0)
            return did, ap
    did, ap = asyncio.run(go({"auto_run": "reads"}))
    assert did and ap.await_args.args[:3] == ("job-1", "T4", "f1")
    did, ap = asyncio.run(go({"auto_run": "off"}))
    assert not did and not ap.await_count
    did, ap = asyncio.run(go({"auto_run": "reads"}, failed=True))
    assert not did and not ap.await_count


def test_after_park_ignores_a_question_frame():
    assert asyncio.run(auto_run.after_park("job-1", {"kind": "decision", "node_key": "T1"})) is False


def test_approve_resolves_the_parked_frame_by_policy_and_restarts():
    cm = _db_ctx({"auto_run": "reads"})
    with patch("app.database.async_session", return_value=cm), \
         patch("app.modules.run_broker.is_running", return_value=False), \
         patch("app.modules.run_broker.start_job") as start, \
         patch("app.modules.decision_pause.parked_frame_id", new=AsyncMock(return_value="f1")), \
         patch("app.modules.decision_pause.resolve_decision", new=AsyncMock(return_value={"outcome": "ran"})) as rd, \
         patch("app.modules.profiles.resolve_job_overrides", new=AsyncMock(return_value=None)):
        asyncio.run(auto_run._approve("job-1", "T4", "f1", "all 1 command(s) only read", _frame()))
    kw = rd.await_args.kwargs
    assert kw["choice"] == "run" and kw["by"] == auto_run.POLICY and "only read" in kw["note"]
    start.assert_called_once()


def test_approve_never_approves_a_frame_that_moved():
    cm = MagicMock(); cm.__aenter__ = AsyncMock(return_value=MagicMock()); cm.__aexit__ = AsyncMock(return_value=False)
    with patch("app.database.async_session", return_value=cm), \
         patch("app.modules.run_broker.is_running", return_value=False), \
         patch("app.modules.run_broker.start_job") as start, \
         patch("app.modules.decision_pause.parked_frame_id", new=AsyncMock(return_value="f2")), \
         patch("app.modules.decision_pause.resolve_decision", new=AsyncMock()) as rd:
        asyncio.run(auto_run._approve("job-1", "T4", "f1", "why"))
    rd.assert_not_awaited()
    start.assert_not_called()


def test_the_hook_sits_after_the_park_of_a_hands_on_step():
    import inspect
    from app.modules import execution_agent
    src = inspect.getsource(execution_agent._pause_for_decision)
    i = src.rindex("park_awaiting_decision(db, job_id, target, frame)")
    tail = src[i:]
    assert "auto_run.after_park(job_id, parked)" in tail and "target is run_node" in tail


# ── the endpoints: GET/POST /jobs/{id}/auto_run ───────────────────────────────────────────────────────

_JOB = "11111111-2222-4333-8444-555555555555"


class _DB:
    def __init__(self, status="executing", asked=None):
        self.level, self.status, self.asked, self.sql = None, status, asked, []

    async def execute(self, stmt, params=None):
        q = str(stmt); self.sql.append(q); p = params or {}
        res = MagicMock()
        if q.startswith("UPDATE jobs") and "- 'auto_run'" in q:
            self.level = None
        elif q.startswith("UPDATE jobs") and "auto_run" in q:
            self.level = p["lvl"]
        elif "AS lvl" in q:
            res.mappings.return_value.first.return_value = {"lvl": self.level, "n": 3}
        elif "awaiting_decision' AS asked" in q:
            res.mappings.return_value.first.return_value = {"status": self.status, "asked": self.asked}
        return res

    async def commit(self):
        pass


def _call(db, method, body=None):
    # a bare app with just the jobs router (the §17.2120 pattern): tests/test_auth.py reloads app.auth, so an
    # override keyed on the main app's require_api_key goes stale when the files run together
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.authz import ROLE_ADMIN, Principal, get_principal
    from app.database import get_db
    from app.routers import jobs

    app = FastAPI()
    app.include_router(jobs.router)

    async def _db():
        yield db
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_principal] = lambda: Principal(identity="operator", role=ROLE_ADMIN)
    with patch("app.routers.jobs.assert_visible", new=AsyncMock()):
        c = TestClient(app)
        return c.post(f"/jobs/{_JOB}/auto_run", json=body) if method == "post" else c.get(f"/jobs/{_JOB}/auto_run")


def test_set_level_persists_reports_and_counts_policy_approvals():
    db = _DB()
    r = _call(db, "post", {"level": "reads"})
    assert r.status_code == 200, r.text
    assert r.json() == {"job_id": _JOB, "level": "reads", "job_level": "reads", "auto_approved": 3}
    r = _call(db, "post", {"level": "default"})
    assert r.json()["job_level"] is None


def test_a_junk_level_is_refused():
    assert _call(_DB(), "post", {"level": "yolo"}).status_code == 422


def test_raising_the_level_while_parked_offers_the_parked_step_to_the_policy():
    asked = {**_frame(), "node_key": "T9", "frame_id": "f9"}
    db = _DB(status="awaiting_decision", asked=asked)
    with patch.object(auto_run, "after_park", new=AsyncMock(return_value=True)) as ap:
        r = _call(db, "post", {"level": "allowlisted"})
    assert r.status_code == 200
    ap.assert_awaited_once_with(_JOB, asked)


def test_get_reads_the_default_when_the_job_has_none():
    with patch("app.config.settings.auto_run_safe_steps", "off"):
        r = _call(_DB(), "get")
    assert r.status_code == 200 and r.json()["level"] == "off" and r.json()["job_level"] is None


def test_the_host_inventory_gap_matters_only_to_a_command_that_addresses_a_guest():
    gap = [{"what": "the host's own inventory", "why": "`pct list` / `qm list` could not be read"}]
    ok, why = auto_run.qualifies(_frame(commands=["mkdir -p /tmp/x/auto1"], not_measured=gap), "allowlisted")
    assert ok, why
    ok, why = auto_run.qualifies(_frame(commands=["pct exec 111 -- systemctl restart caddy"], not_measured=gap),
                                 "allowlisted")
    assert not ok and "inventory" in why


# ── §17.2327–2329 (review 2026-12-12: runs-2, runs-9, runs-10) ──────────────────────────────────────────────

def test_allowlisted_on_an_any_runner_runs_only_reads():
    """ANY's whole safety premise is the per-block human approval; `allowlisted` would remove it for every
    non-catastrophic write (`rm -rf /opt/x`, `pct destroy`)."""
    for allow in (["ANY"], [], None):
        ok, why = auto_run.qualifies(_frame(commands=["rm -rf /opt/x"], allow=allow), "allowlisted")
        assert not ok and "ANY" in why, allow
        ok, _ = auto_run.qualifies(_frame(commands=["pct status 111", "cat /etc/hosts"], allow=allow), "allowlisted")
        assert ok, allow
    # an explicit allow-list still clears its writes (the gate already matched them; no refusal on the frame)
    assert auto_run.qualifies(_frame(commands=["pct start 111"]), "allowlisted")[0]


def test_approve_rereads_the_level_and_stops_when_the_job_was_switched_off():
    cm = _db_ctx({"auto_run": "off"})
    with patch("app.database.async_session", return_value=cm), \
         patch("app.modules.run_broker.is_running", return_value=False), \
         patch("app.modules.run_broker.start_job") as start, \
         patch("app.modules.decision_pause.parked_frame_id", new=AsyncMock(return_value="f1")), \
         patch("app.modules.decision_pause.resolve_decision", new=AsyncMock()) as rd:
        asyncio.run(auto_run._approve("job-1", "T4", "f1", "why", _frame()))
    rd.assert_not_awaited()
    start.assert_not_called()


def test_a_scheduled_approval_is_held_until_it_finishes():
    payload = {**_frame(), "node_key": "T4", "frame_id": "f1"}

    async def go():
        gate = asyncio.Event()

        async def slow(*a, **k):
            await gate.wait()
        with patch("app.database.async_session", return_value=_db_ctx({"auto_run": "reads"})), \
             patch.object(auto_run, "_approve", new=slow):
            assert await auto_run.after_park("job-1", payload)
            held = len(auto_run._TASKS)
            gate.set()
            await asyncio.sleep(0.01)
            return held, len(auto_run._TASKS)
    held, after = asyncio.run(go())
    assert held == 1 and after == 0
