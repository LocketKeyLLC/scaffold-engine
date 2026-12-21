"""§17.2190 — the next step's walkthrough is written while the operator works on the current one.

Measured (session 613dd1df, 69 timed turns): "Preparing the walkthrough" was 39% of the operator's wait, 32 s each.
These tests hold the rules that make a pre-written walkthrough safe to serve:
  - only the step the claim will hand out next, and only when it does not depend on the step in progress;
  - one per step; never a recipe step; never while the account is at its usage limit;
  - served only while what it was written FROM is unchanged (fingerprint), else written fresh as before;
  - never overwrites a step the operator reached meanwhile.
"""
from __future__ import annotations

import asyncio
import contextvars
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from app import model_router
from app.config import settings
from app.modules import assist_guide, assist_guide_prefetch as pf
from app.modules.prompt_assembly import StepContext

pytestmark = pytest.mark.asyncio


def _ctx(nk="T3", upstream=None, base="Install Caddy on CT 120"):
    return StepContext(node_key=nk, title="Install Caddy", tool="shell", domain="net", system_prompt="sys",
                       base_prompt=base, upstream_outputs=upstream or {}, upstream_truncated_keys=[],
                       grounding="", grounding_kind=None, assembled_prompt=base)


_ENV = {"facts": ["CT 120 is Debian 12"], "profile": {"host": "pve"}, "sourced_values": [{"value": "a"}]}
_NOTES = [{"text": "use the .30 resolver"}]


# ── fingerprint ──────────────────────────────────────────────────────────────

async def test_the_fingerprint_moves_with_what_the_walkthrough_is_written_from():
    base = pf.fingerprint(ctx=_ctx(), node_description="d", environment=_ENV, operator_notes=_NOTES)
    assert base == pf.fingerprint(ctx=_ctx(), node_description="d", environment=dict(_ENV), operator_notes=list(_NOTES))
    changed = [
        pf.fingerprint(ctx=_ctx(upstream={"T2": "caddy 2.8 installed"}), node_description="d",
                       environment=_ENV, operator_notes=_NOTES),                               # an upstream result
        pf.fingerprint(ctx=_ctx(base="Install Caddy on CT 121"), node_description="d",
                       environment=_ENV, operator_notes=_NOTES),                               # the step's own text
        pf.fingerprint(ctx=_ctx(), node_description="d2", environment=_ENV, operator_notes=_NOTES),
        pf.fingerprint(ctx=_ctx(), node_description="d",
                       environment={**_ENV, "facts": _ENV["facts"] + ["CT 120 has no IPv6"]}, operator_notes=_NOTES),
        pf.fingerprint(ctx=_ctx(), node_description="d",
                       environment={**_ENV, "banned_values": ["192.168.50.1"]}, operator_notes=_NOTES),
        pf.fingerprint(ctx=_ctx(), node_description="d", environment=_ENV,
                       operator_notes=_NOTES + [{"text": "port 8443"}]),
    ]
    assert all(c != base for c in changed) and len(set(changed)) == len(changed)


async def test_sourced_values_do_not_move_it():
    """They grow with every guide; counting them would invalidate every pre-write."""
    grown = {**_ENV, "sourced_values": _ENV["sourced_values"] + [{"value": "b"}, {"value": "c"}]}
    assert pf.fingerprint(ctx=_ctx(), node_description="d", environment=_ENV, operator_notes=_NOTES) == \
        pf.fingerprint(ctx=_ctx(), node_description="d", environment=grown, operator_notes=_NOTES)


async def test_only_a_prewritten_walkthrough_is_judged_by_fingerprint():
    kw = dict(ctx=_ctx(), node_description="d", environment=_ENV, operator_notes=_NOTES)
    fp = pf.fingerprint(**kw)
    assert pf.prefetch_is_stale({"guidance_meta": {}}, **kw) is False                     # an ordinary cache
    assert pf.prefetch_is_stale({"guidance_meta": {"prefetch": {"fp": fp}}}, **kw) is False
    assert pf.prefetch_is_stale({"guidance_meta": {"prefetch": {"fp": "0" * 64}}}, **kw) is True


# ── real database: which step, and the conditional write ─────────────────────

async def _seed(nodes: list[dict], *, current="T1"):
    """A job + assist session; `nodes` = [{nk, deps, order, status_node, status_step, desc, guidance_status}]."""
    from app.database import async_session
    jid, sid = str(uuid.uuid4()), str(uuid.uuid4())
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:j, 'prefetch test', 'assisted_running')"),
                         {"j": jid})
        await db.execute(text("INSERT INTO assist_sessions (id, job_id, status, current_node_key) "
                              "VALUES (:s, :j, 'active', :c)"), {"s": sid, "j": jid, "c": current})
        for n in nodes:
            await db.execute(text(
                "INSERT INTO dag_nodes (id, job_id, node_key, title, status, depends_on, execution_order, description) "
                "VALUES (:id, :j, :nk, :nk, :st, :deps, :o, :d)"),
                {"id": str(uuid.uuid4()), "j": jid, "nk": n["nk"], "st": n.get("status_node", "pending"),
                 "deps": list(n.get("deps", [])), "o": n["order"], "d": n.get("desc", "")})
            await db.execute(text(
                "INSERT INTO assist_steps (session_id, job_id, node_key, status, guidance_status) "
                "VALUES (:s, :j, :nk, :st, :gs)"),
                {"s": sid, "j": jid, "nk": n["nk"], "st": n.get("status_step", "pending"),
                 "gs": n.get("guidance_status", "none")})
        await db.commit()
    return jid, sid


async def _drop(jid):
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM assist_sessions WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


_T1 = {"nk": "T1", "order": 1, "status_node": "running", "status_step": "presented"}


@pytest.mark.parametrize("nodes,expected", [
    # the next claim is T2, independent of T1 → pre-write T2
    ([_T1, {"nk": "T2", "order": 2}, {"nk": "T3", "order": 3}], "T2"),
    # the next claim is T2, which needs T1's result → nothing (T3 is NOT pre-written instead: it is not next)
    ([_T1, {"nk": "T2", "order": 2, "deps": ["T1"]}, {"nk": "T3", "order": 3}], None),
    # T2 waits on a step that is not done → the claim skips it → T3
    ([_T1, {"nk": "T0", "order": 0}, {"nk": "T2", "order": 2, "deps": ["T0"]}, {"nk": "T3", "order": 3}], "T0"),
    ([_T1, {"nk": "T2", "order": 2, "deps": ["T9"]}, {"nk": "T3", "order": 3}], "T3"),
    # already has a walkthrough → one per step
    ([_T1, {"nk": "T2", "order": 2, "guidance_status": "ready"}], None),
    # an engine-recipe step is guided by its recipe
    ([_T1, {"nk": "T2", "order": 2, "desc": "Install\n\n_Engine capability recipe: local_runner v1a2b #1_"}], None),
    # nothing pending
    ([_T1], None),
])
async def test_pick_next_names_the_step_the_claim_hands_out_next(nodes, expected):
    from app.database import async_session
    jid, sid = await _seed(nodes)
    try:
        async with async_session() as db:
            assert await pf.pick_next(db, session_id=sid, current_node_key="T1") == expected
    finally:
        await _drop(jid)


async def test_pick_next_agrees_with_the_real_claim_once_the_current_step_is_done():
    """Parity with get_next_step's own claim query: commit T1, claim, and the claimed step is the one picked."""
    from app.database import async_session
    from app.modules import assist_agent
    jid, sid = await _seed([_T1, {"nk": "T2", "order": 3}, {"nk": "T3", "order": 2},
                            {"nk": "T4", "order": 1, "deps": ["T8"]}])
    try:
        async with async_session() as db:
            picked = await pf.pick_next(db, session_id=sid, current_node_key="T1")
        async with async_session() as db:
            await db.execute(text("UPDATE dag_nodes SET status = 'done' WHERE job_id = :j AND node_key = 'T1'"),
                             {"j": jid})
            await db.execute(text("UPDATE assist_steps SET status = 'committed' WHERE session_id = :s "
                                  "AND node_key = 'T1'"), {"s": sid})
            await db.commit()
        async with async_session() as db:
            with patch.object(assist_agent, "_assemble_ctx_for_node",
                              new=AsyncMock(return_value=({"depends_on": []}, _ctx()))):
                claimed = await assist_agent.get_next_step(session_id=sid, db=db)
        assert picked == "T3" and (claimed or {}).get("node_key") == picked
    finally:
        await _drop(jid)


async def test_a_reached_step_keeps_the_walkthrough_it_was_shown():
    from app.database import async_session
    jid, sid = await _seed([_T1, {"nk": "T2", "order": 2, "status_step": "presented"},
                            {"nk": "T3", "order": 3}])
    try:
        async with async_session() as db:
            for nk in ("T2", "T3"):
                await assist_guide.persist_guidance(session_id=sid, node_key=nk, guidance="PRE", guidance_meta={},
                                                    status="ready", db=db, only_if_pending=True)
            rows = dict((await db.execute(text(
                "SELECT node_key, coalesce(guidance, '') FROM assist_steps WHERE session_id = :s"),
                {"s": sid})).all())
        assert rows["T2"] == "" and rows["T3"] == "PRE"
    finally:
        await _drop(jid)


# ── the whole cycle: pre-write → served on arrival, or rewritten when its inputs moved ──

def _mem(env):
    return SimpleNamespace(environment=env, verbosity="normal", job_digest="", operator_notes=list(_NOTES),
                           history=[], conversation="", recap="", project_recap="")


async def test_a_prewritten_walkthrough_is_served_on_arrival_and_rewritten_when_its_inputs_moved(monkeypatch):
    from app.database import async_session
    from app.modules import assist_agent
    monkeypatch.setattr(settings, "assist_guide_prefetch_enabled", True)
    monkeypatch.setattr(settings, "assist_placeholder_resolver_enabled", False)
    monkeypatch.setattr(model_router, "_LAST_QUOTA_HIT", 0.0)
    jid, sid = await _seed([_T1, {"nk": "T2", "order": 2, "desc": "install caddy"}])
    gen = AsyncMock(side_effect=lambda **kw: {"guidance": f"## 👉 Do this next\nwalk {kw['node_key']} #{gen.await_count}",
                                             "status": "ready", "guidance_meta": {}})
    env = {"facts": ["CT 120 is Debian 12"]}
    try:
        with patch.object(assist_agent, "_assemble_ctx_for_node",
                          new=AsyncMock(return_value=({"description": "install caddy", "domain": "net",
                                                       "node_type": "task"}, _ctx("T2")))), \
             patch.object(assist_agent, "assemble_generation_memory", new=AsyncMock(return_value=_mem(env))), \
             patch.object(assist_guide, "generate_guidance", gen):
            task = pf.schedule(session_id=sid, current_node_key="T1")
            assert task is not None
            await pf.drain()
            assert gen.await_count == 1                                   # written in the background
            async with async_session() as db:
                meta = (await db.execute(text("SELECT guidance_meta FROM assist_steps WHERE session_id = :s "
                                              "AND node_key = 'T2'"), {"s": sid})).scalar()
            assert meta["prefetch"]["after"] == "T1" and len(meta["prefetch"]["fp"]) == 64

            async def _arrive(environment):
                async with async_session() as db:
                    return await assist_guide.ensure_guidance(
                        session_id=sid, node_key="T2", ctx=_ctx("T2"), node_description="install caddy",
                        research=False, environment=environment, operator_notes=list(_NOTES), db=db)
            hit = await _arrive(env)
            assert hit.get("cached") is True and "#1" in hit["guidance"] and gen.await_count == 1   # instant
            moved = await _arrive({"facts": env["facts"] + ["CT 120 now has 2 GB RAM"]})
            assert moved.get("cached") is False and "#2" in moved["guidance"] and gen.await_count == 2
    finally:
        await _drop(jid)


async def test_no_prewrite_while_the_account_is_at_its_usage_limit(monkeypatch):
    from app.modules import assist_agent
    monkeypatch.setattr(settings, "assist_guide_prefetch_enabled", True)
    monkeypatch.setattr(model_router, "_LAST_QUOTA_HIT", time.monotonic())
    jid, sid = await _seed([_T1, {"nk": "T2", "order": 2}])
    gen = AsyncMock()
    try:
        with patch.object(assist_agent, "_assemble_ctx_for_node", new=AsyncMock()) as asm, \
             patch.object(assist_guide, "generate_guidance", gen):
            pf.schedule(session_id=sid, current_node_key="T1")
            await pf.drain()
        assert not asm.await_count and not gen.await_count
    finally:
        await _drop(jid)


async def test_the_quota_clock_is_set_by_a_usage_limit_refusal():
    """Through the router's real dispatch: a 429 naming the usage limit starts the pause; a plain 503 does not."""
    async def _refuse(error):
        async def fake_call(endpoint, payload, model, timeout):
            return model_router.ModelResponse(model=model, success=False, error=error)
        with patch.object(model_router, "_call_ollama", side_effect=fake_call), \
             patch.object(model_router, "_sleep_for_attempt", AsyncMock()):
            await model_router._dispatch_with_retry("/api/chat", {}, "deepseek-v4.1-flash:cloud",
                                                    fallback=None, max_retries=2)
    model_router._LAST_QUOTA_HIT = 0.0
    try:
        await _refuse("HTTP 503: upstream busy")
        assert model_router.quota_hit_recently(3600) is False
        await _refuse("HTTP 429: you have reached your weekly usage limit")
        assert model_router.quota_hit_recently(3600) is True and model_router.quota_hit_recently(0) is False
    finally:
        model_router._LAST_QUOTA_HIT = 0.0


async def test_the_prewrite_runs_outside_the_operators_turn_context(monkeypatch):
    """A task inheriting the turn's context would post its progress notes into a turn that already ended."""
    monkeypatch.setattr(settings, "assist_guide_prefetch_enabled", True)
    marker = contextvars.ContextVar("turn_marker", default=None)
    marker.set("operator-turn")
    seen = []

    async def _probe(sid, nk):
        seen.append(marker.get())
    with patch.object(pf, "_prefetch", _probe):
        pf.schedule(session_id=str(uuid.uuid4()), current_node_key="T1")
        await pf.drain()
    assert seen == [None]


async def test_off_by_default_in_the_unit_lane_and_one_in_flight_per_session(monkeypatch):
    assert settings.assist_guide_prefetch_enabled is False      # tests/conftest.py
    assert pf.schedule(session_id="s", current_node_key="T1") is None
    monkeypatch.setattr(settings, "assist_guide_prefetch_enabled", True)
    gate = asyncio.Event()

    async def _slow(sid, nk):
        await gate.wait()
    with patch.object(pf, "_prefetch", _slow):
        first = pf.schedule(session_id="s", current_node_key="T1")
        assert first is not None and pf.schedule(session_id="s", current_node_key="T1") is None
        gate.set()
        await pf.drain()
    assert "s" not in pf._IN_FLIGHT


async def test_the_streaming_reader_the_console_uses_obeys_the_same_fingerprint(monkeypatch):
    """The console guides through generate_guidance_stream. A matching pre-write is served as is; a moved one is
    written fresh WITHOUT the "saved walkthrough is from before your recent work" note (the operator never saw it)."""
    from app.database import async_session
    monkeypatch.setattr(settings, "assist_placeholder_resolver_enabled", False)
    jid, sid = await _seed([_T1, {"nk": "T2", "order": 2}])
    env = {"facts": ["CT 120 is Debian 12"]}
    fp = pf.fingerprint(ctx=_ctx("T2"), node_description="install caddy", environment=env, operator_notes=_NOTES)
    calls = []

    async def fake_stream(*a, **kw):
        calls.append(1)
        for chunk in ("## 👉 Do this next\n", "fresh walkthrough"):
            yield chunk
    try:
        async with async_session() as db:
            await assist_guide.persist_guidance(session_id=sid, node_key="T2", guidance="PRE-WRITTEN",
                                                guidance_meta={"prefetch": {"fp": fp, "after": "T1"}},
                                                status="ready", db=db)

        async def _stream(environment):
            async with async_session() as db:
                return [ev async for ev in assist_guide.generate_guidance_stream(
                    session_id=sid, node_key="T2", ctx=_ctx("T2"), node_description="install caddy",
                    research=False, environment=environment, operator_notes=list(_NOTES), db=db)]
        with patch.object(assist_guide.model_router, "stream_chat", fake_stream):
            hit = await _stream(env)
            assert [e.get("text") for e in hit if e["type"] == "delta"] == ["PRE-WRITTEN"] and not calls
            assert hit[-1]["type"] == "done" and hit[-1]["cached"] is True
            moved = await _stream({"facts": env["facts"] + ["CT 120 now has 2 GB RAM"]})
        text_out = "".join(e.get("text") or "" for e in moved if e["type"] in ("delta", "replace"))
        assert calls and "fresh walkthrough" in text_out and "PRE-WRITTEN" not in text_out
        assert "from before your recent" not in text_out
    finally:
        await _drop(jid)


async def test_a_prewrite_that_pinned_its_own_placeholders_is_not_stale_on_arrival(monkeypatch):
    """§17.2489 — writing the walkthrough auto-pins substitutions_by_node[nk]
    (resolve_placeholders). The fingerprint was taken BEFORE that, so every such
    pre-write was judged stale on arrival and written twice. It is re-taken
    from the environment as it stands after the write."""
    from app.database import async_session
    from app.modules import assist_agent
    monkeypatch.setattr(settings, "assist_guide_prefetch_enabled", True)
    monkeypatch.setattr(settings, "assist_placeholder_resolver_enabled", False)
    monkeypatch.setattr(model_router, "_LAST_QUOTA_HIT", 0.0)
    jid, sid = await _seed([_T1, {"nk": "T2", "order": 2, "desc": "install caddy"}])
    gen = AsyncMock(side_effect=lambda **kw: {"guidance": f"## 👉 Do this next\nwalk {kw['node_key']} #{gen.await_count}",
                                             "status": "ready", "guidance_meta": {}})
    before = {"facts": ["CT 120 is Debian 12"]}
    pinned = dict(before, substitutions_by_node={"T2": {"CADDY_IP": "10.20.0.26"}})
    try:
        with patch.object(assist_agent, "_assemble_ctx_for_node",
                          new=AsyncMock(return_value=({"description": "install caddy", "domain": "net",
                                                       "node_type": "task"}, _ctx("T2")))), \
             patch.object(assist_agent, "assemble_generation_memory",
                          new=AsyncMock(side_effect=[_mem(before), _mem(pinned)])), \
             patch.object(assist_guide, "generate_guidance", gen):
            pf.schedule(session_id=sid, current_node_key="T1")
            await pf.drain()
            assert gen.await_count == 1
            async with async_session() as db:
                hit = await assist_guide.ensure_guidance(
                    session_id=sid, node_key="T2", ctx=_ctx("T2"), node_description="install caddy",
                    research=False, environment=pinned, operator_notes=list(_NOTES), db=db)
            assert hit.get("cached") is True and gen.await_count == 1
    finally:
        await _drop(jid)
