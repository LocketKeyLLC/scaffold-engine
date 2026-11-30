"""§17.2090 — a "are the keys stored?" frame parked before §17.2083 is redrawn on the engine's own reading.

Live (job 5b4880c0 T10, 2026-11-30): §17.2083 made the question a read of the secret store by name, but a job parked
BEFORE that deploy kept its old frame -- the vouch options ("Both are stored now" ...), no `kind`, no `names` -- and
it was redrawn only when some secret it is about happened to be stored (`recheck_secret_waits(db, name)`). The
operator saw a question the engine answers. Boot now re-reads every such wait (`reread_secret_waits_on_startup`):
some names missing -> the block naming exactly them; all stored -> resolved on the reading and the run restarted.
GET /jobs/{id} -- what the SPA reads -- serves the stored frame as it is (a view must not mutate), so the redraw is
what the operator sees. Names only: no value is read, here or in the fake store.

The frame below has the live frame's SHAPE (keys, option count, vouch wording); every name and id is made up.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from app.modules import decision_pause as dp
from app.modules import secret_questions as sq

_JOB = "00000000-0000-0000-0000-0000000020b0"
_OTHER = "00000000-0000-0000-0000-0000000020b1"
_NAMES = ["PAPERDESK_KEY_ID", "PAPERDESK_SECRET_KEY"]
_TEXT = ("The operator stores the keys only they hold on the engine's Machines page → Secrets, under the UPPER_SNAKE "
         "names this job's code reads; the engine never asks for a value in a step. Answer when they are stored. "
         "The names: `PAPERDESK_KEY_ID`, `PAPERDESK_SECRET_KEY`.")
#: parked by pre-§17.2083 code: model-framed vouch options, no kind / names / missing
_LEGACY = {
    "node_key": "T10", "title": "Are the end-to-end paper trade keys stored in the engine's secrets?",
    "description": _TEXT, "prompt_template": _TEXT, "detail": _TEXT, "tool": "", "frame_id": "",
    "asked_at": "2026-11-22T00:09:19+00:00", "depends_on": ["T9", "DELIVER"], "framed": True,
    "question": "Are `PAPERDESK_KEY_ID` and `PAPERDESK_SECRET_KEY` both stored on the engine's Machines page → Secrets?",
    "options": [
        {"label": "Both are stored now", "fit": "You have already pasted both keys.", "tradeoff": "You vouch for it."},
        {"label": "Not yet — I'll store them before the next step", "fit": "Not on the engine yet.",
         "tradeoff": "The plan pauses here."},
        {"label": "Stored, but I want to verify the names first", "fit": "Unsure of the names.",
         "tradeoff": "A round trip."},
    ],
    "suggested": "Both are stored now", "why": "Confirming unblocks every downstream call.",
}
_CHOICE = {"node_key": "T12", "title": "Which strategy should the lab trade first?", "framed": True,
           "options": [{"label": "momentum"}, {"label": "insider-follow"}], "suggested": "momentum"}
_TS = datetime(2026, 11, 22, tzinfo=timezone.utc)


class _DB:
    """Answers by the SQL it is given; APPLIES the frame redraw to its jobs, so a later read sees what was written."""

    def __init__(self, *, stored=(), jobs=None):
        self.stored, self.jobs = set(stored), copy.deepcopy(jobs or {})
        self.writes: list[tuple[str, dict]] = []
        self.secret_sql: list[str] = []
        self.commit, self.rollback = AsyncMock(), AsyncMock()

    async def execute(self, stmt, params=None):
        sql, p = str(stmt), dict(params or {})
        res = MagicMock()
        res.rowcount = 1
        if "runner_secrets" in sql:
            self.secret_sql.append(sql)
            res.all.return_value = [(n,) for n in p.get("ns") or [] if n in self.stored]
        elif "FOR UPDATE" in sql:
            res.mappings.return_value.first.return_value = self.jobs.get(p.get("jid"))
        elif "FROM jobs WHERE status" in sql:
            res.mappings.return_value.all.return_value = [
                {"id": j, "asked": v["metadata"].get("awaiting_decision")} for j, v in self.jobs.items()
                if v["status"] == p.get("st")]
        elif "FROM jobs j" in sql:                                   # GET /jobs/{id}
            j = self.jobs.get(p.get("id"))
            res.mappings.return_value.first.return_value = None if j is None else {
                "id": p["id"], "title": "Paper-trading lab", "status": j["status"], "input_text": "",
                "refined_brief": None, "research_data": None, "deliverable_kind": None, "has_compiled_output": False,
                "created_at": _TS, "updated_at": _TS, "completed_at": None, "parent_job_id": None,
                "component_index": None, "metadata": json.dumps(j["metadata"]), "node_count": 12}
        else:
            self.writes.append((sql, p))
            if "jsonb_set(metadata, '{awaiting_decision}'" in sql:
                j = self.jobs[p["jid"]]
                if j["status"] == p["st"] and j["metadata"]["awaiting_decision"]["node_key"] == p["nk"]:
                    j["metadata"]["awaiting_decision"].update(json.loads(p["patch"]))
        return res


def _parked(frame, status="awaiting_decision"):
    return {"status": status, "metadata": {"awaiting_decision": copy.deepcopy(frame)}}


def _no_code():
    return patch.object(sq, "names_the_code_reads", AsyncMock(return_value=[]))


def _redraws(db):
    return [p for s, p in db.writes if "jsonb_set(metadata, '{awaiting_decision}'" in s]


async def _reread(db):
    with _no_code(), patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)) as tr:
        resumed = await dp.recheck_secret_waits(db, None)
    return resumed, tr


async def test_a_legacy_vouch_with_both_names_missing_is_redrawn_as_the_block_naming_both():
    db = _DB(jobs={_JOB: _parked(_LEGACY)})
    resumed, tr = await _reread(db)
    assert resumed == [] and tr.await_count == 0
    assert len(_redraws(db)) == 1
    now = db.jobs[_JOB]["metadata"]["awaiting_decision"]
    assert now["kind"] == sq.KIND and now["names"] == _NAMES and now["missing"] == _NAMES
    assert all(n in now["question"] for n in _NAMES) and "Machines page → Secrets" in now["question"]
    assert [o["label"] for o in now["options"]] == [sq.CHECK_AGAIN]          # no vouch option survives
    assert now["suggested"] == "" and now["why"] == "" and now["framed"] is False
    assert "Both are stored now" not in json.dumps(now)
    assert now["node_key"] == "T10" and now["depends_on"] == ["T9", "DELIVER"]  # what it is about is kept
    assert not [w for w in db.writes if "SET status = 'done'" in w[0]]
    # by NAME: the store is read for names only
    assert db.secret_sql and all(s.lstrip().startswith("SELECT name") and "value" not in s for s in db.secret_sql)


async def test_with_one_name_stored_the_block_names_only_the_other():
    db = _DB(stored=["PAPERDESK_KEY_ID"], jobs={_JOB: _parked(_LEGACY)})
    resumed, _ = await _reread(db)
    assert resumed == []
    now = db.jobs[_JOB]["metadata"]["awaiting_decision"]
    assert now["missing"] == ["PAPERDESK_SECRET_KEY"] and now["names"] == _NAMES
    assert "PAPERDESK_SECRET_KEY" in now["question"] and "PAPERDESK_KEY_ID" not in now["question"]
    assert "already stored: PAPERDESK_KEY_ID" in now["detail"]


async def test_with_both_names_stored_it_resolves_on_the_reading():
    db = _DB(stored=_NAMES, jobs={_JOB: _parked(_LEGACY)})
    resumed, tr = await _reread(db)
    assert resumed == [_JOB]
    assert tr.await_args.kwargs["to"] == "executing"
    done = [p for s, p in db.writes if "SET status = 'done'" in s]
    assert len(done) == 1 and done[0]["nk"] == "T10" and "Met on the engine's own reading" in done[0]["out"]
    assert any("- 'awaiting_decision'" in s for s, _ in db.writes)
    assert _redraws(db) == []


async def test_a_decision_not_about_secrets_is_untouched_and_the_store_not_read():
    db = _DB(stored=_NAMES, jobs={_OTHER: _parked(_CHOICE)})
    resumed, tr = await _reread(db)
    assert resumed == [] and tr.await_count == 0
    assert db.writes == [] and db.secret_sql == []
    assert db.jobs[_OTHER]["metadata"]["awaiting_decision"] == _CHOICE


async def test_a_block_already_naming_what_is_missing_is_not_rewritten():
    block = {**_LEGACY, **sq.block_frame(_LEGACY, {
        "names": _NAMES, "missing": ["PAPERDESK_SECRET_KEY"], "stored": ["PAPERDESK_KEY_ID"]})}
    db = _DB(stored=["PAPERDESK_KEY_ID"], jobs={_JOB: _parked(block)})
    await _reread(db)
    assert _redraws(db) == []


async def test_a_store_still_only_rereads_the_waits_about_that_name():
    db = _DB(jobs={_JOB: _parked(_LEGACY)})
    with _no_code(), patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)):
        await dp.recheck_secret_waits(db, "SOME_OTHER_TOKEN")
    assert db.writes == [] and db.jobs[_JOB]["metadata"]["awaiting_decision"]["options"] == _LEGACY["options"]


# ── the chokepoint: boot ──────────────────────────────────────────────────────────────────────────────

class _Session:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


async def test_boot_rereads_every_wait_and_restarts_the_ones_it_resolves():
    db = _DB(stored=_NAMES, jobs={_JOB: _parked(_LEGACY), _OTHER: _parked(_CHOICE)})
    started = []
    with _no_code(), patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)), \
            patch("app.database.async_session", lambda: _Session(db)), \
            patch("app.modules.profiles.resolve_job_overrides", AsyncMock(return_value=None)), \
            patch("app.modules.run_broker.start", lambda j, f: started.append(j)):
        resumed = await dp.reread_secret_waits_on_startup()
    assert resumed == [_JOB] and started == [_JOB]


async def test_boot_never_stops_on_a_failed_reread():
    class _Boom:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *a):
            return False
    with patch("app.database.async_session", lambda: _Boom()):
        assert await dp.reread_secret_waits_on_startup() == []


def test_the_lifespan_rereads_the_waits_after_settling_interrupted_runs():
    import inspect

    from app import main
    src = inspect.getsource(main.lifespan)
    assert "reread_secret_waits_on_startup()" in src
    assert src.index("settle_interrupted_runs()") < src.index("reread_secret_waits_on_startup()")


def test_the_secrets_save_route_and_boot_restart_through_one_copy():
    import inspect

    from app.routers import machines
    src = inspect.getsource(machines.put_secret)
    assert "recheck_secret_waits(db, name)" in src and "restart_cleared(" in src and "run_broker" not in src


# ── the operator's surface: what GET /jobs/{id} (the SPA's read) returns ──────────────────────────────

def _get_job(db, job_id):
    from fastapi.testclient import TestClient

    from app.auth import require_api_key
    from app.authz import ROLE_ADMIN, Principal, get_principal
    from app.database import get_db
    from app.main import app

    async def _db():
        yield db
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_api_key] = lambda: "test"
    app.dependency_overrides[get_principal] = lambda: Principal(identity="operator", role=ROLE_ADMIN)
    try:
        return TestClient(app).get(f"/jobs/{job_id}")
    finally:
        for dep in (get_db, require_api_key, get_principal):
            app.dependency_overrides.pop(dep, None)


async def test_the_spa_reads_the_block_after_the_reread_and_the_vouch_before():
    db = _DB(stored=["PAPERDESK_KEY_ID"], jobs={_JOB: _parked(_LEGACY)})
    before = _get_job(db, _JOB)
    assert before.status_code == 200
    asked = before.json()["metadata"]["awaiting_decision"]
    assert "kind" not in asked and asked["suggested"] == "Both are stored now"     # the defect, as served
    assert db.writes == []                                                         # the read wrote nothing
    await _reread(db)
    after = _get_job(db, _JOB)
    assert after.status_code == 200
    asked = after.json()["metadata"]["awaiting_decision"]
    print("GET /jobs/{id} metadata.awaiting_decision after the boot re-read:\n" + json.dumps(
        {k: asked[k] for k in ("node_key", "kind", "names", "missing", "question", "options", "suggested")},
        indent=1, ensure_ascii=False))
    assert asked["kind"] == "secrets" and asked["missing"] == ["PAPERDESK_SECRET_KEY"]
    assert [o["label"] for o in asked["options"]] == ["Check again"] and asked["suggested"] == ""
    assert "PAPERDESK_SECRET_KEY" in asked["question"] and "PAPERDESK_KEY_ID" not in asked["question"]
