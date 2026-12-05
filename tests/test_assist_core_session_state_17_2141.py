"""§17.2141–§17.2149 — assist session state: the side doors around the step
machine, found by the 2026-12-04 audit.

- §17.2141 the out-of-cursor evidence match commits only a confident, UNIQUE
  success, judged by the submit path's own verdict, on a dependency-ready step;
- §17.2142 ↩ Back a step is a legal FSM move and a failed reopen rolls back;
- §17.2143 every reopen keeps the §17.1056 pre-image; a denial reopen is transitive;
- §17.2144 /track's refused retire is not an "advance" and emits no commit;
- §17.2145 one running turn per session;
- §17.2146 the state-check build runs on its own DB session;
- §17.2147 turn sub-tasks die with the turn; the claim repair rolls back; the
  non-stream guide caches the GUARDED walkthrough;
- §17.2148 the tracker retire locks and refuses a non-live step;
- §17.2149 cursor moves take the session-row lock; goto is status-guarded.
"""
from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.modules import assist_agent

pytestmark = pytest.mark.asyncio


def _row(mapping=None, scalar=None, rows=None, rowcount=1, scalars=None):
    r = MagicMock()
    r.mappings.return_value.first.return_value = mapping
    r.mappings.return_value.all.return_value = rows if rows is not None else []
    r.scalar.return_value = scalar
    r.scalars.return_value.all.return_value = scalars if scalars is not None else []
    r.rowcount = rowcount
    return r


def _sql(db) -> list[str]:
    return [" ".join(str(c.args[0]).split()) for c in db.execute.await_args_list]


# ── §17.2141 — evidence match ────────────────────────────────────────────────

_CANDS = [
    {"node_key": "T5", "title": "Grow VM 106 disk scsi0 to 40G", "prompt_template": "qm resize 106 scsi0 40G",
     "node_type": "task", "tool": "shell", "metadata": {}, "current_node_key": "T9"},
    {"node_key": "T6", "title": "Confirm VM 106 scsi0 is 40G", "prompt_template": "qm config 106 | grep scsi0 40G",
     "node_type": "task", "tool": "shell", "metadata": {}, "current_node_key": "T9"},
    {"node_key": "T7", "title": "Install Caddy on CT 120", "prompt_template": "apt install caddy",
     "node_type": "task", "tool": "shell", "metadata": {}, "current_node_key": "T9"},
]
_PASTE = "root@pve:~# qm config 106 | grep scsi0\nscsi0: local-lvm:vm-106-disk-0,size=40G"


def _match_db(rows):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_row({"job_id": "j"}), _row(rows=rows)])
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    return db


async def _run_match(verdicts: dict, rows=_CANDS):
    db = _match_db(rows)
    judged: list = []

    async def _judge(*, session_id, node_key, evidence, row, db):
        judged.append((node_key, row))
        return verdicts.get(node_key, {"outcome": "unclear"})
    commit = AsyncMock(return_value=True)
    with patch.object(assist_agent, "_judge_step_evidence", side_effect=_judge), \
         patch.object(assist_agent, "_present_and_commit_step", commit), \
         patch("app.modules.assist_guide.read_cached_guidance", AsyncMock(return_value=None)):
        out = await assist_agent.match_and_commit_evidence(
            session_id="s", evidence=_PASTE, exclude_node_key="T9", db=db)
    return out, commit, judged, db


async def test_two_successes_are_ambiguous_and_commit_nothing():
    """The module docstring promises a UNIQUE success; every 'succeeded' was committed."""
    out, commit, judged, _ = await _run_match({"T5": {"outcome": "succeeded", "confidence": "high"},
                                                "T6": {"outcome": "succeeded", "confidence": "high"}})
    assert {k for k, _ in judged} >= {"T5", "T6"}
    assert out is None and not commit.await_count


async def test_a_unique_confident_success_commits_exactly_that_step():
    out, commit, _, _ = await _run_match({"T5": {"outcome": "failed"}, "T6": {"outcome": "succeeded", "confidence": "high"}})
    assert out == {"committed": [{"node_key": "T6", "title": "Confirm VM 106 scsi0 is 40G"}],
                   "considered": out["considered"]}
    assert commit.await_count == 1 and commit.await_args.kwargs["node_key"] == "T6"


@pytest.mark.parametrize("verdict", [
    {"outcome": "succeeded", "confidence": "low"},
    {"outcome": "succeeded"},   # §17.2197 — an unstated confidence is not confident
    {"outcome": "succeeded", "goal_met_via_alternative": True, "constraint": "PWM locked"},
    {"outcome": "incomplete", "confidence": "high", "grounded_by": "paste_parser"},   # §17.1159 partial run
])
async def test_an_unconfident_or_partial_verdict_does_not_commit(verdict):
    out, commit, _, _ = await _run_match({"T6": verdict})
    assert out is None and not commit.await_count


async def test_the_match_is_judged_by_the_submit_verdict_with_the_step_row():
    """Shared verdict (environment from the session metadata, node_type, tool) —
    not the old bare `verify_step_success(tool="shell")` with no environment."""
    _, _, judged, db = await _run_match({"T6": {"outcome": "succeeded"}})
    row = dict(judged[0][1])
    assert {"metadata", "node_type", "tool", "prompt_template", "title"} <= set(row)
    q = _sql(db)[1]
    assert "unnest(d.depends_on)" in q and "ud.status IN ('done', 'skipped')" in q, \
        "a step whose dependencies are not done is never a match candidate"
    assert "d.status = 'pending'" in q


async def test_judge_step_evidence_refuses_a_partial_run_before_the_model():
    """The partial-run refusal (§17.1159) lives in the SHARED verdict, so the
    match path has it too."""
    issued = "```bash\napt update\napt install -y caddy\nsystemctl enable --now caddy\n```"
    db = MagicMock()
    db.execute = AsyncMock(return_value=_row(scalars=[]))
    db.execute.return_value.scalars.return_value.all.return_value = []
    vss = AsyncMock(return_value={"outcome": "succeeded"})
    with patch("app.modules.assist_guide.read_cached_guidance", AsyncMock(return_value={"guidance": issued})), \
         patch("app.modules.assist_guide.verify_step_success", vss):
        v = await assist_agent._judge_step_evidence(
            session_id="s", node_key="T7", evidence="root@ct120:~# apt update\nHit:1 http://deb.debian.org bookworm InRelease",
            row={"title": "Install Caddy", "prompt_template": "", "tool": "shell", "node_type": "task", "metadata": {}},
            db=db)
    assert v["outcome"] == "incomplete" and v["grounded_by"] == "paste_parser"
    vss.assert_not_awaited()


async def test_present_and_commit_is_one_transaction():
    db = MagicMock()
    db.execute = AsyncMock(return_value=_row(rowcount=1))
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    sub = AsyncMock(side_effect=ValueError("boom"))
    with patch.object(assist_agent, "submit_step", sub), \
         patch("app.modules.assist_step_fsm.check", return_value=True):
        with pytest.raises(ValueError):
            await assist_agent._present_and_commit_step(session_id="s", node_key="T6", evidence="x", db=db)
    db.commit.assert_not_awaited()          # the claim was never committed on its own
    db.rollback.assert_awaited()            # …and is undone with the failed submit


# ── §17.2142 — step back ─────────────────────────────────────────────────────

async def test_step_back_reopen_is_legal_under_the_strict_fsm(monkeypatch):
    monkeypatch.setattr(settings, "assist_step_fsm_strict", True, raising=False)
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_row(), _row(scalar="committed")] + [_row()] * 12)   # session lock, prior
    db.commit = AsyncMock()
    with patch("app.modules.assist_replan.capture_preimages", AsyncMock(return_value=[])), \
         patch("app.modules.assist_replan.store_preimages", AsyncMock()):
        await assist_agent._reopen_step_mirrored(db=db, job_id="j", session_id="s", node_key="T3",
                                                 preserve_guidance=True)
    db.commit.assert_awaited()


async def test_a_failed_step_back_rolls_back_its_partial_writes():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[
        _row({"job_id": "j", "status": "active", "current_node_key": "T4"}),
        _row({"node_key": "T3", "status": "committed"}),
        _row({"title": "T3 title", "status": "done"}),
        _row(scalar="guide"),
    ] + [_row()] * 8)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    with patch.object(assist_agent, "_reopen_step_mirrored", AsyncMock(side_effect=RuntimeError("step_fsm_violation"))):
        assert await assist_agent.step_back(session_id="s", db=db) is None
    db.rollback.assert_awaited()


# ── §17.2143 — pre-images + transitive denial ───────────────────────────────

async def test_every_reopen_stores_the_pre_image():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_row(), _row(scalar="committed")] + [_row()] * 12)   # session lock, prior
    db.commit = AsyncMock()
    pre = [{"node_key": "T3", "step_status": "committed", "evidence": "VM 100 destroyed", "output_text": "VM 100 destroyed"}]
    cap = AsyncMock(return_value=pre)
    store = AsyncMock()
    with patch("app.modules.assist_replan.capture_preimages", cap), \
         patch("app.modules.assist_replan.store_preimages", store), \
         patch("app.modules.assist_step_fsm.check", return_value=True):
        await assist_agent._reopen_step_mirrored(db=db, job_id="j", session_id="s", node_key="T3",
                                                 preserve_guidance=True)
    assert cap.await_args.kwargs["node_keys"] == ["T3"]
    assert store.await_args.kwargs["preimages"] == pre
    # captured BEFORE anything is nulled
    sql = _sql(db)
    assert not any("output_text=NULL" in q for q in sql[:1])


async def test_a_denial_reopen_resets_the_done_nodes_downstream():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[
        _row(),                                    # §17.2149 session lock
        _row(scalar="committed"),                  # prior status
        _row(scalars=["T4"]),                      # done ones in the closure
        _row(rows=[]),                             # _unclaim_other_presented: none
        _row(), _row(),                            # target node + step
        _row(scalars=["T4"]),                      # downstream dag_nodes reset RETURNING
        _row(),                                    # downstream assist_steps reset
        _row(),                                    # cursor
    ])
    db.commit = AsyncMock()
    pre = [{"node_key": "T3", "step_status": "committed"}, {"node_key": "T4", "step_status": "committed"}]
    store = AsyncMock()
    with patch("app.modules.assist_replan.downstream_node_keys_many", AsyncMock(return_value=["T4", "T5"])), \
         patch("app.modules.assist_replan.capture_preimages", AsyncMock(return_value=pre)) as cap, \
         patch("app.modules.assist_replan.store_preimages", store), \
         patch("app.modules.assist_step_fsm.check", return_value=True):
        out = await assist_agent._reopen_step_mirrored(db=db, job_id="j", session_id="s", node_key="T3",
                                                       preserve_guidance=False, reset_downstream=True)
    assert out == ["T4"]
    assert cap.await_args.kwargs["node_keys"] == ["T3", "T4"]
    assert [p["node_key"] for p in store.await_args.kwargs["preimages"]] == ["T3", "T4"]
    sql = _sql(db)
    assert any("UPDATE dag_nodes SET status='pending'" in q and "ANY(:keys)" in q and "status='done'" in q for q in sql)
    assert any("UPDATE assist_steps SET status='pending'" in q and "ANY(:keys)" in q for q in sql)


async def test_reopen_denied_step_asks_for_the_transitive_reset(monkeypatch):
    monkeypatch.setattr(settings, "assist_denial_reopen_enabled", True, raising=False)
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[
        _row({"job_id": "j", "status": "active"}),
        _row({"node_key": "T3", "committed_at": "t", "age_s": 30}),
        _row(scalar=1),
        _row({"title": "T3", "output_text": "x"}),
    ])
    reopen = AsyncMock(return_value=["T4"])
    with patch("app.modules.assist_policy.looks_like_completion_denial", return_value=True), \
         patch.object(assist_agent, "_reopen_step_mirrored", reopen):
        out = await assist_agent.reopen_denied_step(session_id="s", message="no it is not done", db=db)
    assert reopen.await_args.kwargs["reset_downstream"] is True
    assert out["downstream_reopened"] == ["T4"]


# ── §17.2144 — /track ────────────────────────────────────────────────────────

async def test_track_refused_retire_is_proceed_not_advanced(monkeypatch):
    from app.routers import assist as r
    from app.modules import assist_tracker
    monkeypatch.setattr(settings, "assist_tracker_confidence", 0.5, raising=False)
    db = MagicMock()
    db.execute = AsyncMock(return_value=_row({"job_id": "j", "current_node_key": "T3"}))
    with patch.object(r.assist_agent, "get_session", AsyncMock(return_value={"status": "active"})), \
         patch.object(assist_tracker, "assess_progress", AsyncMock(return_value={
             "verdict": "advance", "confidence": 0.9, "current_step_done": True, "node_key": "T3"})), \
         patch.object(r, "_retire_step_mirrored", AsyncMock(return_value=False)), \
         patch.object(r.assist_agent, "_maybe_finalize_session", AsyncMock()) as fin:
        out = await r.assist_track("s", r.AssistInterpretInput(message="ok next step"), db=db)
    assert out["action"] == "proceed" and out["retire_vetoed_no_evidence"] == "T3"
    fin.assert_not_awaited()


async def test_turn_emits_no_committed_outcome_without_a_retire():
    from app.modules import assist_turn
    from app.sse_events import ASSIST_STEP_OUTCOME
    seen = []

    async def _cg(*a, **k):
        if False:
            yield None
    for tr in ({"action": "proceed", "retire_vetoed_no_evidence": "T3"}, {"action": "advanced"}):
        with patch("app.routers.assist.assist_track", AsyncMock(return_value=tr)), \
             patch.object(assist_turn, "_claim_and_guide", _cg):
            seen += [e async for e in assist_turn._track_then_continue("s", "next", "T3", [], MagicMock())]
    assert not [e for e in seen if e[0] == ASSIST_STEP_OUTCOME]
    with patch("app.routers.assist.assist_track", AsyncMock(return_value={"action": "advanced", "retired_prior_step": "T3"})), \
         patch.object(assist_turn, "_claim_and_guide", _cg):
        got = [e async for e in assist_turn._track_then_continue("s", "done: it works", "T3", [], MagicMock())]
    assert (ASSIST_STEP_OUTCOME, {"node_key": "T3", "status": "committed"}) in got


# ── §17.2145 — one running turn ──────────────────────────────────────────────

class _FakeSession:
    def __init__(self, results):
        self.results = results
        self.execute = AsyncMock(side_effect=results)
        self.commit = AsyncMock()
        self.rollback = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


async def test_a_second_turn_on_a_session_is_refused_with_the_live_run():
    from app.modules import assist_turn
    sess = _FakeSession([_row({"id": "run-1", "stale": False})])
    spawn = MagicMock()
    with patch("app.database.async_session", lambda: sess), \
         patch.object(asyncio, "create_task", spawn):
        with pytest.raises(assist_turn.TurnAlreadyRunning) as ei:
            await assist_turn.start_turn_run(session_id="s", message="hi", command="message",
                                             node_key=None, history=[])
    assert ei.value.run_id == "run-1"
    assert not any("INSERT" in str(c.args[0]) for c in sess.execute.await_args_list)
    spawn.assert_not_called()


async def test_a_lost_race_on_the_unique_index_is_the_same_refusal():
    from sqlalchemy.exc import IntegrityError
    from app.modules import assist_turn
    sess = _FakeSession([_row(None), IntegrityError("INSERT", {}, Exception("uq_assist_turn_runs_one_running"))])
    with patch("app.database.async_session", lambda: sess), \
         patch.object(assist_turn, "get_active_run", AsyncMock(return_value="run-2")):
        with pytest.raises(assist_turn.TurnAlreadyRunning) as ei:
            await assist_turn.start_turn_run(session_id="s", message="hi", command="message",
                                             node_key=None, history=[])
    assert ei.value.run_id == "run-2"
    sess.rollback.assert_awaited()


async def test_a_zombie_run_is_closed_not_obeyed():
    from app.modules import assist_turn
    s1 = _FakeSession([_row({"id": "old", "stale": True})])
    s2 = _FakeSession([_row(None), _row(scalar="new-run")])
    sessions = iter([s1, s2])
    sweep = AsyncMock(return_value=1)
    task = MagicMock()
    with patch("app.database.async_session", lambda: next(sessions)), \
         patch.object(assist_turn, "sweep_zombie_runs", sweep), \
         patch.object(assist_turn, "_drive_turn_run", MagicMock()), \
         patch.object(asyncio, "create_task", MagicMock(return_value=task)):
        rid = await assist_turn.start_turn_run(session_id="s", message="hi", command="message",
                                               node_key=None, history=[])
    assert rid == "new-run" and sweep.await_count == 1


async def test_the_migration_closes_duplicates_before_the_unique_index():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
           / "0011_one_running_turn.py").read_text()
    assert src.index("UPDATE assist_turn_runs") < src.index("CREATE UNIQUE INDEX")
    assert "ON assist_turn_runs (session_id) WHERE status = 'running'" in src


# ── §17.2146 / §17.2147 — state check session, sub-task cancel ───────────────

async def test_state_check_build_runs_on_its_own_session_and_dies_with_the_turn():
    from app.modules import assist_turn, assist_state_check
    turn_db = object()
    seen_db: list = []
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _build(*, db, session_id, node_key, on_progress=None):
        seen_db.append(db)
        started.set()
        try:
            await on_progress(1, 3, 2)
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    own = _FakeSession([])
    with patch.object(assist_state_check, "start_state_check", _build), \
         patch("app.database.async_session", lambda: own):
        gen = assist_turn._start_state_check("s", "T3", turn_db)
        await gen.__anext__()                  # the opening status line
        await gen.__anext__()                  # a progress frame — the build is running
        await gen.aclose()                     # the turn is torn down mid-build
        await asyncio.wait_for(cancelled.wait(), 2)
    assert seen_db and seen_db[0] is own and seen_db[0] is not turn_db


async def test_claim_repair_failure_rolls_back_the_turn_session():
    from app.modules import assist_turn
    db = MagicMock()
    db.execute = AsyncMock(return_value=_row(scalar="pending"))
    db.rollback = AsyncMock()
    with patch.object(assist_agent, "get_session", AsyncMock(return_value={"current_node_key": "T3"})), \
         patch("app.routers.assist.assist_next", AsyncMock(side_effect=RuntimeError("deadlock detected"))):
        gen = assist_turn._claim_and_guide("s", "T3", [], db, orient=False)
        with contextlib.suppress(Exception):
            await gen.__anext__()
        await gen.aclose()
    db.rollback.assert_awaited()


async def test_non_stream_guide_caches_the_guarded_walkthrough():
    from app.modules import assist_guide
    persisted = {}

    async def _persist(**kw):
        persisted.update(kw)
    ctx = MagicMock(title="Rewrite the Caddyfile", base_prompt="", tool="shell")
    with patch.object(assist_guide, "_recipe_guidance", AsyncMock(return_value=None)), \
         patch.object(assist_guide, "generate_guidance", AsyncMock(return_value={
             "guidance": "This step has been removed from the project plan.", "guidance_meta": {}, "status": "ready"})), \
         patch.object(assist_guide, "apply_post_generation_guards",
                      AsyncMock(return_value=("⚠ The plan has NOT changed.\n\nThis step has been removed…",
                                              {"false_plan_claim": True}))), \
         patch.object(assist_guide, "persist_guidance", side_effect=_persist), \
         patch("app.modules.assist_agent._fix_failure_streak", AsyncMock(return_value=(0, ""))), \
         patch("app.modules.assist_runner_lookup.recent_lookups", AsyncMock(return_value=[])), \
         patch.object(settings, "assist_placeholder_resolver_enabled", False):
        res = await assist_guide.ensure_guidance(session_id="s", node_key="ADD3", ctx=ctx, research=False,
                                                 force=True, db=MagicMock())
    assert persisted["guidance"].startswith("⚠ The plan has NOT changed.")
    assert persisted["guidance_meta"].get("false_plan_claim") is True
    assert res["guidance"] == persisted["guidance"]


# ── §17.2148 — retire ────────────────────────────────────────────────────────

@pytest.mark.parametrize("step_status,node_status", [
    ("handed_off", "running"),     # the executor owns it
    ("committed", "done"),
    ("presented", "running"),
])
async def test_retire_refuses_a_step_that_is_not_live(step_status, node_status):
    from app.routers import assist as r
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_row(), _row({"step_status": step_status, "node_status": node_status})])
    db.commit = AsyncMock()
    with patch.object(r.assist_policy, "is_completion_evidence", return_value=True):
        ok = await r._retire_step_mirrored(db=db, job_id="j", session_id="s", node_key="T3",
                                           evidence="done: output attached, it works")
    assert ok is False
    sql = _sql(db)
    assert "FOR UPDATE" in sql[0] and "assist_sessions" in sql[0]
    assert "FOR UPDATE OF s, n" in sql[1]
    assert not any(q.startswith("UPDATE") for q in sql), "nothing is written for a step that is not live"
    db.commit.assert_awaited()          # …and the locks are released at once


# ── §17.2149 — session lock + goto guard ─────────────────────────────────────

async def test_cursor_moves_take_the_session_lock_first():
    import inspect
    src = inspect.getsource(assist_agent.get_next_step)
    assert "FROM assist_sessions WHERE id = :sid FOR UPDATE" in src
    src = inspect.getsource(assist_agent.submit_step)
    assert "FOR UPDATE OF ss, s" in src
    src = inspect.getsource(assist_agent.goto_step)
    assert "FROM assist_sessions WHERE id = :sid FOR UPDATE" in src
    src = inspect.getsource(assist_agent._reopen_step_mirrored)
    assert src.index("FROM assist_sessions WHERE id = :sid FOR UPDATE") < src.index("UPDATE dag_nodes")


async def test_goto_that_loses_the_race_to_a_commit_changes_nothing():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[
        _row({"job_id": "j", "status": "active"}),
        _row({"step_status": "presented", "node_status": "pending", "title": "T5"}),
        _row(rows=[]),                       # nobody else presented
        _row(rowcount=0),                    # the guarded present matched nothing: it was committed meanwhile
    ])
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    with patch("app.modules.assist_step_fsm.check", return_value=True):
        out = await assist_agent.goto_step(session_id="s", node_key="T5", db=db)
    assert out["ok"] is False and out["reason"] == "terminal_step"
    sql = _sql(db)
    assert "AND status IN ('pending', 'presented', 'awaiting_input')" in sql[3]
    assert not any("UPDATE assist_sessions SET current_node_key" in q for q in sql)
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited()
