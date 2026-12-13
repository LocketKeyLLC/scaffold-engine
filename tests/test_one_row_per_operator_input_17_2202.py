"""§17.2202 — one row per operator input; rapid duplicate sends follow the first turn.

Live (2026-12-05, assist_turns, read-only): 151 back-to-back message→submit copies, 8 message→note, 9
submit→submit (the §17.878 must-claim retry) — the turn loop captured the operator's text as `message`, then the
/submit or /note endpoint captured the SAME text again. A turn now re-labels its own message row instead.

Real database: the capture funnel, the turn loop and every reader below run against Postgres.
"""
from __future__ import annotations

import contextlib
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

PASTE = "root@pve:~# pct exec 111 -- systemctl is-active caddy\nactive"


async def _seed():
    from app.database import async_session
    jid, sid = str(uuid.uuid4()), str(uuid.uuid4())
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:j, 'capture test', 'assisted_running')"),
                         {"j": jid})
        await db.execute(text("INSERT INTO assist_sessions (id, job_id, status, current_node_key) "
                              "VALUES (:s, :j, 'active', 'T1')"), {"s": sid, "j": jid})
        for i, nk in enumerate(("T1", "T2")):
            await db.execute(text(
                "INSERT INTO dag_nodes (id, job_id, node_key, title, status, depends_on, execution_order) "
                "VALUES (:id, :j, :nk, :t, 'pending', '{}', :o)"),
                {"id": str(uuid.uuid4()), "j": jid, "nk": nk, "t": f"Start caddy {nk}", "o": i})
            await db.execute(text("INSERT INTO assist_steps (session_id, job_id, node_key, status) "
                                  "VALUES (:s, :j, :nk, :st)"),
                             {"s": sid, "j": jid, "nk": nk, "st": "presented" if nk == "T1" else "pending"})
        await db.commit()
    return jid, sid


async def _drop(jid):
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM assist_turns WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM assist_sessions WHERE job_id = :j"), {"j": jid})
        await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
        await db.commit()


async def _operator_rows(sid):
    from app.database import async_session
    async with async_session() as db:
        return [dict(r) for r in (await db.execute(text(
            "SELECT id, kind, content, evidence_kind, node_key FROM assist_turns "
            "WHERE session_id = :s AND role = 'operator' ORDER BY id"), {"s": sid})).mappings().all()]


@pytest.fixture
async def session_ids():
    jid, sid = await _seed()
    try:
        yield jid, sid
    finally:
        await _drop(jid)


@pytest.fixture(autouse=True)
def _capture_on(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "assist_unified_memory_enabled", True)
    monkeypatch.setattr(settings, "assist_umem_capture", True)
    # the derive is a background model call — not what these tests are about
    monkeypatch.setattr("app.modules.assist_agent.schedule_derive_turn_memory", lambda **k: None)


async def _noop_gen(*a, **k):
    if False:
        yield None


def _submit_stubs(es):
    """assist_submit's model-backed collaborators; the capture (ingest_turn) and the DB stay real."""
    from app.config import settings
    from app.modules import assist_agent, assist_turn
    for p in (
        patch.object(settings, "assist_decision_deliberation_enabled", False),
        patch.object(settings, "assist_capture_facts_enabled", False),
        patch.object(settings, "assist_verify_on_submit", False),
        patch.object(settings, "assist_learn_substitutions", False),
        patch.object(settings, "assist_evidence_step_match_enabled", False),
        patch.object(settings, "assist_commit_reconcile_enabled", False),   # a background model call
        patch.object(assist_agent, "capture_execution_context", AsyncMock(return_value=None)),
        patch.object(assist_agent, "submit_step", AsyncMock(return_value={"status": "committed"})),
        patch.object(assist_turn, "_claim_and_guide", _noop_gen),
        patch.object(assist_turn, "_reconcile_plan", _noop_gen, create=True),
        patch("app.modules.assist_decide.decide_turn",
              AsyncMock(return_value={"action": "submit", "confidence": "high", "plan_impact": "none"})),
    ):
        es.enter_context(p)


async def _turn(sid, message, node_key="T1"):
    from app.database import async_session
    from app.modules import assist_turn
    async with async_session() as db:
        return [e async for e in assist_turn.run_turn(
            session_id=sid, message=message, command="message", node_key=node_key, history=[], db=db)]


# ── 1. the turn that submits ends with ONE operator row, carrying the submit ──

async def test_a_turn_that_submits_leaves_one_operator_row_with_the_submit_kind(session_ids):
    _, sid = session_ids
    with contextlib.ExitStack() as es:
        _submit_stubs(es)
        evs = await _turn(sid, PASTE)
    assert any(e[0] == "assist_step_outcome" for e in evs), [e[0] for e in evs]
    rows = await _operator_rows(sid)
    assert [(r["kind"], r["content"]) for r in rows] == [("submit", PASTE)]
    assert rows[0]["evidence_kind"] == "text" and rows[0]["node_key"] == "T1"


async def test_the_same_text_sent_as_two_turns_stays_two_rows(session_ids):
    """The correct miss: two deliberate sends of one text are two inputs (each turn has its own message row)."""
    _, sid = session_ids
    with contextlib.ExitStack() as es:
        _submit_stubs(es)
        await _turn(sid, PASTE)
        await _turn(sid, PASTE)
    assert [r["kind"] for r in await _operator_rows(sid)] == ["submit", "submit"]


async def test_a_submit_after_the_turn_ended_on_the_same_session_is_a_new_row(session_ids):
    """run_turn forgets its message row when the turn ends."""
    from app.database import async_session
    from app.modules import assist_turn
    from app.modules.assist_turns import ingest_turn
    _, sid = session_ids
    with contextlib.ExitStack() as es:
        _submit_stubs(es)
        async with async_session() as db:
            [e async for e in assist_turn.run_turn(session_id=sid, message=PASTE, command="message",
                                                   node_key="T1", history=[], db=db)]
            await ingest_turn(session_id=sid, role="operator", kind="submit", content=PASTE, node_key="T1", db=db)
    assert [r["kind"] for r in await _operator_rows(sid)] == ["submit", "submit"]


# ── 2. the capture funnel: merge, retry, note, skip, standalone ──────────────

async def test_the_must_claim_retry_and_a_note_relabel_not_copy(session_ids):
    from app.database import async_session
    from app.modules.assist_turns import ingest_turn
    _, sid = session_ids
    async with async_session() as db:
        assert await ingest_turn(session_id=sid, role="operator", kind="message", content=PASTE,
                                 node_key="T1", db=db, turn_message=True)
        for _ in range(2):        # §17.878: /submit, 409 must_claim_first, /submit again
            assert await ingest_turn(session_id=sid, role="operator", kind="submit", content=PASTE,
                                     node_key="T1", evidence_kind="command_output", db=db)
        assert await ingest_turn(session_id=sid, role="operator", kind="message", content="caddy is CT 120, not 121",
                                 node_key="T1", db=db, turn_message=True)
        assert await ingest_turn(session_id=sid, role="operator", kind="note", content="caddy is CT 120, not 121",
                                 node_key="T1", db=db)
    rows = await _operator_rows(sid)
    assert [(r["kind"], r["evidence_kind"]) for r in rows] == [("submit", "command_output"), ("note", None)]


async def test_what_is_not_this_turns_message_still_inserts(session_ids):
    from app.database import async_session
    from app.modules.assist_turns import clear_turn_capture, ingest_turn
    _, sid = session_ids
    async with async_session() as db:
        await ingest_turn(session_id=sid, role="operator", kind="message", content="skip", node_key="T1",
                          db=db, turn_message=True)
        # a skip is never merged (history/recap drop kind='skip' rows — the words would vanish)
        await ingest_turn(session_id=sid, role="operator", kind="skip", content="skip", node_key="T1", db=db)
        await ingest_turn(session_id=sid, role="operator", kind="message", content=PASTE, node_key="T1",
                          db=db, turn_message=True)
        # different words (the engine-composed confirm text) → its own row
        await ingest_turn(session_id=sid, role="operator", kind="submit", node_key="T1", db=db,
                          content=f"Operator confirmed this step is complete: {PASTE}")
        clear_turn_capture(db)    # the turn ended
        await ingest_turn(session_id=sid, role="operator", kind="submit", content=PASTE, node_key="T1", db=db)
    async with async_session() as db:   # a standalone /submit (CLI/API): its own request, its own session
        await ingest_turn(session_id=sid, role="operator", kind="submit", content=PASTE, node_key="T1", db=db)
    assert [r["kind"] for r in await _operator_rows(sid)] == [
        "message", "skip", "message", "submit", "submit", "submit"]


async def test_another_sessions_capture_is_never_relabelled(session_ids):
    from app.database import async_session
    from app.modules.assist_turns import ingest_turn
    jid2, sid2 = await _seed()
    try:
        _, sid = session_ids
        async with async_session() as db:
            await ingest_turn(session_id=sid, role="operator", kind="message", content=PASTE, node_key="T1",
                              db=db, turn_message=True)
            await ingest_turn(session_id=sid2, role="operator", kind="submit", content=PASTE, node_key="T1", db=db)
        assert [r["kind"] for r in await _operator_rows(sid)] == ["message"]
        assert [r["kind"] for r in await _operator_rows(sid2)] == ["submit"]
    finally:
        await _drop(jid2)


# ── 3. every reader returns the same for a submit, legacy pair vs one row ────

async def _write(sid, jid, rows):
    from app.database import async_session
    async with async_session() as db:
        for role, kind, content, ek in rows:
            await db.execute(text(
                "INSERT INTO assist_turns (session_id, job_id, node_key, role, kind, content, evidence_kind, "
                "created_at) VALUES (:s, :j, 'T1', :r, :k, :c, :ek, clock_timestamp())"),
                {"s": sid, "j": jid, "r": role, "k": kind, "c": content, "ek": ek})
        await db.commit()


FIX = "**Restart it:**\n```\npct exec 111 -- systemctl restart caddy\n```"
DONE = "done — it is running now and the page loads"


FAIL = "it fails: Job for caddy.service failed"
CANT = "can't do that on this box"
STATUS = "root@pve:~# pct status 120\nstatus: stopped"
ERR = "root@pve:~# pct start 121\nstartup for container '121' failed"


def _legacy():
    """Pre-§17.2202 rows: every routed message written twice."""
    return [("operator", "message", FAIL, None), ("operator", "submit", FAIL, "text"),
            ("operator", "message", CANT, None), ("operator", "note", CANT, None),
            ("operator", "message", STATUS, None), ("operator", "note", STATUS, None),
            ("operator", "message", ERR, None), ("operator", "note", ERR, None),
            ("assistant", "fix", FIX, None),
            ("operator", "message", DONE, None), ("operator", "submit", DONE, "text")]


def _merged():
    """The same conversation as §17.2202 writes it: one row per input."""
    return [("operator", "submit", FAIL, "text"), ("operator", "note", CANT, None),
            ("operator", "note", STATUS, None), ("operator", "note", ERR, None),
            ("assistant", "fix", FIX, None),
            ("operator", "submit", DONE, "text")]


async def _read_all(sid):
    from app.database import async_session
    from app.modules import assist_turn, plan_reconcile
    from app.modules.assist_runner_lookup import recent_lookups
    from app.modules.assist_turns import history_from_turns, list_turns, recent_operator_words
    async with async_session() as db:
        turns = await list_turns(session_id=sid, db=db)
        hist = await history_from_turns(session_id=sid, db=db)
        words = await recent_operator_words(session_id=sid, node_key="T1", limit=10, db=db)
        adv = await assist_turn._recent_advance_message(sid, "T1", db)
        fixctx = await plan_reconcile._fix_context(db=db, session_id=sid, node_key="T1")
        stuck, _prev = await assist_turn._stuck_signal(sid, "T1", CANT, db)
        lookups = await recent_lookups(db, sid)
    return {
        "turns": [(t["role"], t["kind"], t["content"], t["evidence_kind"]) for t in turns],
        "history": hist, "words": words, "advance": adv,
        "fix_failing": fixctx and fixctx["failing"], "stuck": stuck and stuck["kind"],
        "lookups": [(x["command"], x["output"], x["by"]) for x in lookups],
    }


async def test_every_reader_reads_one_row_as_it_read_the_legacy_pair(session_ids):
    jid, sid = session_ids
    jid2, sid2 = await _seed()
    try:
        await _write(sid, jid, _legacy())
        await _write(sid2, jid2, _merged())
        old, new = await _read_all(sid), await _read_all(sid2)
        assert new == old
        # and what they read is the conversation, once each (non-vacuous)
        assert [t[1] for t in new["turns"]] == ["submit", "note", "note", "note", "fix", "submit"]
        assert new["words"] == [DONE, ERR, STATUS, CANT, FAIL]
        assert new["advance"] == DONE
        assert FAIL in new["fix_failing"] and ERR in new["fix_failing"]   # a routed note's failure counts too
        assert new["stuck"] == "repeat"    # the note row still counts as something they said before
        assert ("pct status 120", "status: stopped", "operator") in new["lookups"]
    finally:
        await _drop(jid2)


async def test_the_denial_reopen_counts_one_input_per_row(session_ids):
    """`kind <> 'submit'` would drop a submitted message entirely now; the count collapses legacy pairs."""
    import datetime as dt
    from app.database import async_session
    from app.modules.assist_turns import operator_inputs_since
    jid, sid = session_ids
    jid2, sid2 = await _seed()
    try:
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)
        await _write(sid, jid, _legacy())
        await _write(sid2, jid2, _merged())
        counts = []
        for s in (sid, sid2):
            async with async_session() as db:
                counts.append(await operator_inputs_since(session_id=s, since=since, db=db))
        assert counts == [5, 5]
    finally:
        await _drop(jid2)


# ── 4. a rapid duplicate send follows the turn its first copy started ────────

async def _post_message(sid, message, *, start, command="message"):
    """Drive the production POST /assist/{sid}/message handler; returns (run_id tailed, body)."""
    from unittest.mock import MagicMock
    from app.modules import assist_agent, assist_turn
    from app.routers import assist as assist_router
    tailed = {}

    async def _tail(run_id, *, session_id, after=0):   # §17.2735 — the route tails with frame ids
        tailed["run_id"] = run_id
        yield (f"{run_id}:1", "assist_turn_done", {"handled": "x"})

    req = MagicMock()
    req.base_url = "http://engine.test/"
    req.is_disconnected = AsyncMock(return_value=False)
    with patch.object(assist_agent, "get_session", AsyncMock(return_value={"status": "active"})), \
         patch("app.modules.engine_setup.remember_engine_url", AsyncMock()), \
         patch.object(assist_turn, "start_turn_run", start), \
         patch.object(assist_turn, "tail_turn_run_ids", _tail):
        resp = await assist_router.assist_message(
            sid, assist_router.AssistMessageInput(message=message, command=command), req, db=MagicMock())
        chunks = [c if isinstance(c, str) else c.decode() async for c in resp.body_iterator]
    return tailed.get("run_id"), "".join(chunks)


def _starter():
    from app.modules import assist_turn
    n = {"i": 0}

    async def _start(*, session_id, message, command, node_key, history):
        n["i"] += 1
        rid = f"run-{n['i']}"
        assist_turn.note_turn_started(session_id, rid, message, command)   # what the real start does
        return rid
    return AsyncMock(side_effect=_start)


async def test_the_same_text_seconds_later_follows_the_first_run():
    start = _starter()
    r1, _ = await _post_message("s-1", "is caddy running?", start=start)
    r2, body = await _post_message("s-1", "  is caddy   running? ", start=start)   # whitespace is not a new message
    assert (r1, r2) == ("run-1", "run-1") and start.await_count == 1
    assert "following the turn it already started" in body


async def test_a_different_text_a_command_or_another_session_starts_its_own_turn():
    start = _starter()
    await _post_message("s-1", "is caddy running?", start=start)
    assert (await _post_message("s-1", "is nginx running?", start=start))[0] == "run-2"
    assert (await _post_message("s-2", "is nginx running?", start=start))[0] == "run-3"
    assert (await _post_message("s-2", None, start=start, command="guide"))[0] == "run-4"
    assert (await _post_message("s-2", None, start=start, command="guide"))[0] == "run-5"


async def test_the_same_text_after_the_window_is_a_deliberate_resend():
    """The correct miss: live message→message repeats were 129 s – 1 h apart — each a real resend."""
    from app.modules import assist_turn
    start = _starter()
    await _post_message("s-1", "is caddy running?", start=start)
    rid, key, t0 = assist_turn._RECENT_SENDS["s-1"]
    assist_turn._RECENT_SENDS["s-1"] = (rid, key, t0 - assist_turn._DUPLICATE_SEND_WINDOW_S - 1)
    assert (await _post_message("s-1", "is caddy running?", start=start))[0] == "run-2"


async def test_a_live_run_of_the_same_text_is_followed_a_different_one_is_still_409():
    from fastapi import HTTPException
    from app.modules import assist_turn
    assist_turn.note_turn_started("s-1", "run-live", "is caddy running?", "message")
    refuse = AsyncMock(side_effect=assist_turn.TurnAlreadyRunning("run-live"))
    with patch.object(assist_turn, "_DUPLICATE_SEND_WINDOW_S", 0.0):   # long past the window, still live
        assert (await _post_message("s-1", "is caddy running?", start=refuse))[0] == "run-live"
        with pytest.raises(HTTPException) as ei:
            await _post_message("s-1", "something else", start=refuse)
    assert ei.value.status_code == 409 and ei.value.detail["run_id"] == "run-live"
