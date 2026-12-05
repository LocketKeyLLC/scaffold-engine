"""§17.2199 — the Follow view's /steps payload carries what the engine kept and showed nobody.

* ``parked`` ({reason, at} | null) — §17.2196 parks a step as a skip with ``evidence_meta.parked``; the rail
  drew it as a plain skip, with no reason and no way back but typing.
* ``goals`` — §17.2193's per-step goal ledger, as a checklist, ONLY while it still matches the step's text.
* ``expected_wait`` — per-kind median turn time over recent finished turns, for the status line's
  "usually about a minute for a paste" (fail-soft to the measured default).

Driven through the production route function on the real (lane) database.
"""
from __future__ import annotations

import json
import uuid
from unittest.mock import MagicMock

from sqlalchemy import text

from app.modules import assist_goal_ledger as gl
from app.modules import assist_wait

TITLE = "Validate entire build"
TASK = "Check the firewall groups, the GPU in the AI VM, and that the control panel answers on 3001."
GPU_PASTE = "GPU 0: Tesla P40 (UUID: GPU-00000000-1111-2222-3333-444444444444)\n"
GOALS = [
    {"goal": "Firewall security groups exist", "status": "not_shown"},
    {"goal": "GPU visible in the AI VM", "status": "proven", "proof": "GPU 0: Tesla P40"},
    {"goal": "Control panel answers on 3001", "status": "not_shown"},
]
REASON = "the router app only lets me set DNS servers"


async def _seed():
    from app.database import async_session
    jid, sid = str(uuid.uuid4()), str(uuid.uuid4())
    ledger, _ = gl.merge(None, GOALS, evidence=GPU_PASTE, title=TITLE, task_prompt=TASK)
    stale, _ = gl.merge(None, GOALS, evidence=GPU_PASTE, title="Some older text", task_prompt=TASK)
    # (node_key, title, prompt, step_status, evidence_meta, goal_ledger)
    rows = [
        ("T36", "Forward port 443", "", "skipped", {"parked": {"reason": REASON}}, {}),
        ("T35", "Install Caddy", "", "skipped", {"by": "human"}, {}),                 # a plain skip
        ("T38", "Open the panel", "", "pending", {"parked": {"reason": "old"}}, {}),  # unparked since
        ("T37", TITLE, TASK, "presented", {}, ledger),
        ("T39", TITLE, TASK + " Also DNS.", "pending", {}, stale),                      # re-planned text
    ]
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:j, 'follow test', 'assisted_running')"),
                         {"j": jid})
        await db.execute(text("INSERT INTO assist_sessions (id, job_id, status, current_node_key) "
                              "VALUES (:s, :j, 'active', 'T37')"), {"s": sid, "j": jid})
        for i, (nk, title, prompt, ss, meta, led) in enumerate(rows):
            await db.execute(text(
                "INSERT INTO dag_nodes (id, job_id, node_key, title, prompt_template, status, execution_order) "
                "VALUES (:id, :j, :nk, :t, :p, 'pending', :o)"),
                {"id": str(uuid.uuid4()), "j": jid, "nk": nk, "t": title, "p": prompt, "o": i})
            await db.execute(text(
                "INSERT INTO assist_steps (session_id, job_id, node_key, status, evidence_meta, goal_ledger, committed_at) "
                "VALUES (:s, :j, :nk, :st, CAST(:m AS jsonb), CAST(:l AS jsonb), "
                "        CASE WHEN :st = 'skipped' THEN NOW() END)"),
                {"s": sid, "j": jid, "nk": nk, "st": ss, "m": json.dumps(meta), "l": json.dumps(led)})
        await db.commit()
    return jid, sid


async def _drop(jid):
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM assist_sessions WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


async def test_the_steps_payload_carries_parked_and_current_goals():
    from app.database import async_session
    from app.routers.assist import assist_list_steps
    jid, sid = await _seed()
    try:
        async with async_session() as db:
            res = await assist_list_steps(sid, db=db)
        by = {s["node_key"]: s for s in res["steps"]}
        # parked: only the skip that carries the reason, and only while it is still skipped
        assert by["T36"]["parked"]["reason"] == REASON and by["T36"]["parked"]["at"]
        assert by["T35"]["parked"] is None
        assert by["T38"]["parked"] is None
        # goals: the current ledger as a checklist, the proof quoted; a re-planned step's ledger is not shown
        g = by["T37"]["goals"]
        assert g["total"] == 3 and g["proven_count"] == 1
        assert [i["goal"] for i in g["items"]] == [x["goal"] for x in GOALS]
        gpu = g["items"][1]
        assert gpu["proven"] and gpu["proof"] == "GPU 0: Tesla P40" and gpu["at"]
        assert not g["items"][0]["proven"] and g["items"][0]["proof"] is None
        assert by["T39"]["goals"] is None
        assert all(by[k]["goals"] is None for k in ("T35", "T36", "T38"))
        assert set(res["expected_wait"]) >= {"p50_ms", "runs", "default_ms", "source"}
    finally:
        await _drop(jid)


async def test_expected_wait_reads_recent_finished_runs():
    """A routed kind's median comes from the runs' own timings; an unfinished run does not count."""
    from app.database import async_session
    from app.routers.assist import _expected_wait
    jid, sid = await _seed()
    kind = f"zz_kind_{uuid.uuid4().hex[:8]}"       # a made-up routed action no other test writes
    try:
        async with async_session() as db:
            for ms, status in ((20000, "done"), (40000, "done"), (90000, "done"), (5000, "running")):
                await db.execute(text(
                    "INSERT INTO assist_turn_runs (session_id, status, frames, timings) "
                    "VALUES (:s, :st, CAST(:f AS jsonb), CAST(:t AS jsonb))"),
                    {"s": sid, "st": status,
                     "f": json.dumps([{"e": "assist_turn_done", "d": {"handled": kind}}]),
                     "t": json.dumps({"total_ms": ms, "annotations": {"action": kind}})})
            await db.commit()
            ew = await _expected_wait(db)
        assert ew["p50_ms"][kind] == 40000 and ew["runs"][kind] == 3
        assert ew["source"] == "measured" and "message" in ew["p50_ms"]
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM assist_turn_runs WHERE session_id = :s"), {"s": sid})
            await db.commit()
        await _drop(jid)


async def test_expected_wait_fails_soft():
    from app.routers.assist import _expected_wait
    db = MagicMock()
    db.begin_nested = MagicMock(side_effect=RuntimeError("db gone"))
    db.execute = MagicMock(side_effect=RuntimeError("db gone"))
    assert await _expected_wait(db) == assist_wait.default()


# ── the pure fold ────────────────────────────────────────────────────────────

def test_run_key_prefers_the_routed_action_then_the_command():
    assert assist_wait.run_key({"annotations": {"action": "submit"}}, "submit+lookup") == "submit"
    assert assist_wait.run_key({"annotations": {}}, "guide+helper_refresh") == "guide"
    assert assist_wait.run_key(None, "verify_state") == "verify_state"
    assert assist_wait.run_key({}, None) == ""


def test_expected_wait_medians_need_enough_runs():
    rows = ([({"total_ms": ms, "annotations": {"action": "submit"}}, "submit") for ms in (50000, 60000, 70000, 52000)]
            + [({"total_ms": ms}, "guide") for ms in (30000, 32000, 31000)]
            + [({"total_ms": 140000}, "verify_state"), ({"total_ms": 0}, "guide"), ({"total_ms": "x"}, "guide")])
    ew = assist_wait.expected_wait(rows)
    assert ew["p50_ms"] == {"submit": 56000, "guide": 31000, "message": 56000}
    assert "verify_state" not in ew["p50_ms"]                         # one run is an anecdote
    assert ew["runs"] == {"submit": 4, "guide": 3, "message": 4}
    assert ew["source"] == "measured" and ew["default_ms"] == 51000   # median of the 8 timed runs
    few = assist_wait.expected_wait([({"total_ms": 1000}, "guide")])
    assert few == {"p50_ms": {}, "runs": {}, "default_ms": assist_wait.DEFAULT_MS, "source": "default"}
