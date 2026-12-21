"""§17.2197 — four defects the 2026-12-05 component research found, each pinned on the production path:

* a PRE-WRITTEN walkthrough (§17.2190) was thrown away by the commit of the step it was written during;
* the step verdict had no ``confidence``, so the evidence match's "only a confident success" gate (§17.2141) was
  inert;
* role→model learning (§17.803) counted its weekly interval from process start, so it never fired;
* most LLM calls carried no ``call_kind`` (95% of ``llm_traces``), and turn stages split one call site per step.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app.config import settings
from app.modules import assist_agent, assist_guide, assist_guide_prefetch as pf, model_role_learning as mrl
from app.utils import cost_tracking, trace_capture, turn_timing
from tests.test_assist_guide_prefetch_17_2190 import _NOTES, _T1, _ctx, _drop, _seed


# ── 1. the pre-write survives the commit it was written for ─────────────────

async def _prewrite_then_commit(extra_done: str | None = None):
    """T2 pre-written while T1 was worked on; then T1 (and optionally another step) completes."""
    from app.database import async_session
    nodes = [_T1, {"nk": "T2", "order": 2}, {"nk": "T3", "order": 3}]
    jid, sid = await _seed(nodes)
    env = {"facts": ["CT 120 is Debian 12"]}
    fp = pf.fingerprint(ctx=_ctx("T2"), node_description="install caddy", environment=env, operator_notes=_NOTES)
    async with async_session() as db:
        await assist_guide.persist_guidance(session_id=sid, node_key="T2", guidance="PRE-WRITTEN",
                                            guidance_meta={"prefetch": {"fp": fp, "after": "T1"}},
                                            status="ready", db=db)
        done = ["T1"] + ([extra_done] if extra_done else [])
        await db.execute(text(
            "UPDATE dag_nodes SET status = 'done', completed_at = now() + interval '2 seconds' "
            "WHERE job_id = :j AND node_key = ANY(:ks)"), {"j": jid, "ks": done})
        await db.commit()
    return jid, sid, env


async def _stream(sid, env):
    from app.database import async_session
    async with async_session() as db:
        return [ev async for ev in assist_guide.generate_guidance_stream(
            session_id=sid, node_key="T2", ctx=_ctx("T2"), node_description="install caddy",
            research=False, environment=env, operator_notes=list(_NOTES), db=db)]


async def test_a_prewrite_is_served_after_the_step_it_was_written_during_commits(monkeypatch):
    monkeypatch.setattr(settings, "assist_placeholder_resolver_enabled", False)
    jid, sid, env = await _prewrite_then_commit()
    calls = []

    async def fake_stream(*a, **kw):
        calls.append(1)
        yield "fresh"
    try:
        with patch.object(assist_guide.model_router, "stream_chat", fake_stream):
            out = await _stream(sid, env)
        assert [e.get("text") for e in out if e["type"] == "delta"] == ["PRE-WRITTEN"] and not calls
        assert out[-1]["cached"] is True
    finally:
        await _drop(jid)


async def test_any_other_completion_still_makes_the_prewrite_stale():
    from app.database import async_session
    jid, sid, _env = await _prewrite_then_commit(extra_done="T3")
    try:
        async with async_session() as db:
            cached = await assist_guide.read_cached_guidance(session_id=sid, node_key="T2", db=db)
            assert pf.prefetched_after(cached) == "T1"
            assert await assist_guide.cached_guidance_is_stale(
                session_id=sid, node_key="T2", generated_at=cached["_generated_at_raw"], db=db,
                prefetched_after="T1") is True
    finally:
        await _drop(jid)


async def test_an_ordinary_walkthrough_is_still_stale_after_any_commit():
    from app.database import async_session
    jid, sid, _env = await _prewrite_then_commit()
    try:
        async with async_session() as db:
            cached = await assist_guide.read_cached_guidance(session_id=sid, node_key="T2", db=db)
            assert await assist_guide.cached_guidance_is_stale(
                session_id=sid, node_key="T2", generated_at=cached["_generated_at_raw"], db=db) is True
    finally:
        await _drop(jid)


def test_prefetched_after_reads_only_a_prewrite():
    assert pf.prefetched_after({"guidance_meta": {"prefetch": {"fp": "f" * 64, "after": "T4"}}}) == "T4"
    assert pf.prefetched_after({"guidance_meta": {"prefetch": {"after": "T4"}}}) is None
    assert pf.prefetched_after({"guidance_meta": {}}) is None and pf.prefetched_after(None) is None


# ── 2. the verdict states its confidence; unstated is not confident ─────────

@pytest.mark.parametrize("given,expected", [("high", "high"), ("low", "low"), (None, "low"), ("sure", "low")])
async def test_the_verdict_carries_the_judges_confidence(given, expected):
    args = {"outcome": "succeeded", "reason": "r"} | ({"confidence": given} if given else {})
    resp = SimpleNamespace(success=True, tool_calls=[SimpleNamespace(arguments=args)])
    with patch.object(assist_guide.model_router, "tool_call", AsyncMock(return_value=resp)) as tc:
        v = await assist_guide.verify_step_success(title="Install Caddy", task_prompt="", tool="LLM", evidence="x")
    assert v["confidence"] == expected
    tool = tc.await_args.args[1][0] if len(tc.await_args.args) > 1 else tc.await_args.kwargs["tools"][0]
    assert "confidence" in tool.input_schema["required"]


@pytest.mark.parametrize("verdict,commits", [
    ({"outcome": "succeeded", "confidence": "high"}, True),
    ({"outcome": "succeeded"}, False),
    ({"outcome": "succeeded", "confidence": "low"}, False),
])
def test_only_a_stated_high_confidence_success_is_confident(verdict, commits):
    assert assist_agent._confident_success(verdict) is commits


async def test_a_goal_ledger_success_is_confident():
    """Every goal of the step carries a proof quote checked against the pastes → high."""
    ledger = {"fp": "x", "goals": ["a"], "proven": {}}
    new = {"fp": "x", "goals": ["a", "b"], "proven": {"a": "q", "b": "q"}}
    with patch("app.modules.assist_goal_ledger.merge",
               return_value=(new, {"proven_now": ["b"], "failed_now": [], "unquoted": [], "all_proven": True})):
        out = await assist_agent._apply_goal_ledger(
            {"outcome": "incomplete", "confidence": "low"}, ledger=ledger, evidence="e", title="t",
            task_prompt="", session_id="s", node_key="T1", keep=False)
    assert out["outcome"] == "succeeded" and out["confidence"] == "high"


# ── 3. role learning: due from the database, not from boot ──────────────────

async def _clear_flag():
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM system_flags WHERE key = :k"), {"k": mrl.LAST_RUN_FLAG})
        await db.commit()


async def test_role_learning_is_due_from_the_last_recorded_run(monkeypatch):
    from app.database import async_session
    monkeypatch.setattr(settings, "model_role_learning_interval_seconds", 604800)
    now = datetime.now(timezone.utc)
    await _clear_flag()
    try:
        async with async_session() as db:
            assert await mrl.due(db, now=now) is True                      # never ran
            await mrl._mark_run(db, now - timedelta(days=2))
            assert await mrl.due(db, now=now) is False                     # ran 2 days ago
            await mrl._mark_run(db, now - timedelta(days=8))
            assert await mrl.due(db, now=now) is True                      # a week has passed
    finally:
        await _clear_flag()


async def test_tick_runs_a_due_cycle_once_and_marks_it(monkeypatch):
    from app.database import async_session
    monkeypatch.setattr(settings, "model_role_learning_interval_seconds", 604800)
    await _clear_flag()
    cycle = AsyncMock(return_value={"staged": [], "skipped": []})
    try:
        with patch.object(mrl, "run_learning_cycle", cycle):
            await mrl.tick()
            await mrl.tick()                       # the hourly check again: not due
        assert cycle.await_count == 1
        async with async_session() as db:
            assert await mrl._last_run_at(db) is not None
    finally:
        await _clear_flag()


async def test_the_scheduler_asks_hourly_not_once_per_interval_from_boot(monkeypatch):
    from app import scheduler as sched_mod
    monkeypatch.setattr(settings, "model_role_learning_enabled", True)
    monkeypatch.setattr(settings, "queue_enabled", False)
    monkeypatch.setattr(settings, "alert_eval_enabled", False)
    fake = SimpleNamespace(add_job=lambda *a, **kw: added.append(kw), add_jobstore=lambda *a, **kw: None)
    added: list = []
    monkeypatch.setattr(sched_mod, "_scheduler", fake)
    sched_mod._register_observability_jobs()
    job = next(kw for kw in added if kw.get("id") == "x_model_role_learning")
    assert job["trigger"].interval.total_seconds() == mrl.CHECK_EVERY_S


# ── 4. every call is attributed; one call site is one bucket ────────────────

def test_an_explicit_tag_wins():
    with cost_tracking.call_kind("assist.fix.write"):
        assert cost_tracking.resolve_call_kind() == "assist.fix.write"


@pytest.mark.parametrize("label,expected", [
    ("Preparing the walkthrough for T6", "assist:preparing_the_walkthrough"),
    ("Preparing the walkthrough for ADD49", "assist:preparing_the_walkthrough"),
    ("Diagnosing the error", "assist:diagnosing_the_error"),
])
def test_a_turn_stage_drops_its_step_key(label, expected):
    timer = turn_timing.TurnTimer()
    timer.mark(label)
    tok = turn_timing.current_turn_timer.set(timer)
    try:
        assert cost_tracking.resolve_call_kind() == expected
    finally:
        turn_timing.current_turn_timer.reset(tok)


def test_an_untagged_call_is_named_after_the_app_function_that_made_it():
    ns = {"__name__": "app.modules.fake_planner", "resolve": cost_tracking.resolve_call_kind}
    exec("def draft_plan():\n    return resolve()\n", ns)  # noqa: S102 — defines a function inside a module-named namespace so the frame walk sees that module
    assert ns["draft_plan"]() == "auto:fake_planner.draft_plan"


async def test_the_caller_is_found_through_awaits_and_plumbing():
    plumbing = {"__name__": "app.utils.llm_retry", "resolve": cost_tracking.resolve_call_kind}
    exec("async def chat_until_nonempty():\n    return resolve()\n", plumbing)  # noqa: S102 — defines a function inside a module-named namespace so the frame walk sees that module
    caller = {"__name__": "app.modules.research_agent", "inner": plumbing["chat_until_nonempty"]}
    exec("async def _extract_entries():\n    return await inner()\n", caller)  # noqa: S102 — defines a function inside a module-named namespace so the frame walk sees that module
    assert await caller["_extract_entries"]() == "auto:research_agent._extract_entries"


async def test_tagged_stream_tags_only_inside_the_generator():
    seen = []

    @cost_tracking.tagged_stream("assist.guide.write")
    async def gen():
        for i in range(2):
            seen.append(cost_tracking.current_call_kind.get())
            yield i
            await asyncio.sleep(0)
    async for _ in gen():
        seen.append(("consumer", cost_tracking.current_call_kind.get()))
    assert seen == ["assist.guide.write", ("consumer", None), "assist.guide.write", ("consumer", None)]


def test_the_assist_core_passes_carry_stable_kinds():
    from app.modules import assist_decide, assist_research_lib
    kinds = {f.__name__: getattr(f, "__scaffold_call_kind__", None) for f in (
        assist_guide.verify_step_success, assist_guide.generate_fix, assist_guide.generate_guidance,
        assist_guide.generate_guidance_stream, assist_guide.classify_turn, assist_guide.deliberate_decision,
        assist_decide.decide_turn, assist_research_lib.research_one)}
    assert all(kinds.values()), kinds
    assert not any(any(ch.isdigit() for ch in k) for k in kinds.values())


async def test_the_trace_row_uses_the_shared_resolver(monkeypatch):
    """llm_traces read only the explicit tag; it now records what llm_call_logs records."""
    monkeypatch.setattr(settings, "trace_capture_enabled", True)
    captured = {}

    class _DB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, stmt, params=None):
            captured.update(params or {})

        async def commit(self):
            return None
    monkeypatch.setattr("app.database.async_session", lambda: _DB())
    resp = SimpleNamespace(provider="ollama", model="m", text="t", tokens_prompt=1, tokens_completion=1,
                           total_duration_ms=1, success=True, error=None, tool_calls=[])
    ns = {"__name__": "app.modules.gt_extractor", "rec": trace_capture.record_trace, "resp": resp}
    exec("async def distill():\n    await rec(resp)\n", ns)  # noqa: S102 — defines a function inside a module-named namespace so the frame walk sees that module
    await ns["distill"]()
    assert captured.get("call_kind") == "auto:gt_extractor.distill"
    json.dumps(captured, default=str)


# ── §17.2204 — the cycle can actually run in the runtime image, and a failed one retries soon ───────────────

async def test_a_cycle_where_every_role_failed_retries_in_a_day(monkeypatch):
    from app.database import async_session
    monkeypatch.setattr(settings, "model_role_learning_interval_seconds", 604800)
    await _clear_flag()
    roles = list(mrl.ROLE_TASKS)
    cycle = AsyncMock(return_value={"staged": [], "skipped": roles[:1], "failed": roles[1:]})
    try:
        with patch.object(mrl, "run_learning_cycle", cycle):
            await mrl.tick()
        now = datetime.now(timezone.utc)
        async with async_session() as db:
            assert await mrl.due(db, now=now + timedelta(hours=23)) is False
            assert await mrl.due(db, now=now + timedelta(hours=25)) is True
    finally:
        await _clear_flag()


async def test_a_cycle_with_any_scored_role_waits_the_full_interval(monkeypatch):
    from app.database import async_session
    monkeypatch.setattr(settings, "model_role_learning_interval_seconds", 604800)
    await _clear_flag()
    roles = list(mrl.ROLE_TASKS)
    cycle = AsyncMock(return_value={"staged": [], "skipped": [], "failed": roles[1:]})   # roles[0] scored
    try:
        with patch.object(mrl, "run_learning_cycle", cycle):
            await mrl.tick()
        async with async_session() as db:
            assert await mrl.due(db, now=datetime.now(timezone.utc) + timedelta(days=2)) is False
    finally:
        await _clear_flag()
