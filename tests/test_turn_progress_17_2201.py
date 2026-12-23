"""§17.2201 — the long awaited stages of a turn say what they are doing.

Measured on assist_turn_runs (session 613dd1df): the longest silent gap per
turn was p50 27 s / p90 49 s, after "Diagnosing the error…" (the fix's research
+ draft + regenerations), "Good progress…" (the post-incomplete continuation,
the same fix path) and the stream guide's research pre-pass. These tests drive
the PRODUCTION path — the detached driver, ``run_turn``, ``_fix_flow``,
``generate_fix``, ``_research_prepass``, ``verify_answer`` — with only the
model, the web and the DB mocked, and read the frames in the order they land
on the run row.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import assist_turn

_SID = "11111111-2222-3333-4444-555555555555"
_FAILED = "curl -L https://radarr.video/api/x -o /tmp/R.tar.gz"
_REPEAT = "## Fix\n```bash\n" + _FAILED + "\n```"
_CLEAN = "## Fix\n```bash\nls -la /tmp/R.tar.gz\n```\nThen paste what it shows."


def _fix_ctx():
    from app.modules.assist_guide import StepContext
    return StepContext(
        node_key="T16", title="Install Radarr in LXC 103", tool="Shell",
        domain=None, system_prompt="sys", base_prompt="install radarr",
        upstream_outputs={}, upstream_truncated_keys=[], grounding="",
        grounding_kind=None, assembled_prompt="## Task\ninstall radarr",
    )


def _resp(text):
    return SimpleNamespace(text=text, success=True, error=None, model="m", raw={})


def _src(q, n):
    return [{"query": q, "kind": "web", "url": f"https://docs.servarr.test/{n}", "text": f"page {n} about {q}"}]


def _research_patches():
    """The web and the KB, mocked; the query generator (a model call), mocked.
    Each search sleeps a different time so completions arrive out of order."""
    from app.modules import assist_research_lib as rl
    delays = {"radarr tarball not in gzip format": 0.03, "radarr install lxc current method": 0.01}

    async def _confirm(q, **_kw):
        await asyncio.sleep(delays.get(q, 0.0))
        return _src(q, len(q))

    async def _kb(*_a, **_kw):
        await asyncio.sleep(0.02)
        return "kb passage about radarr installs"

    return (
        patch.object(rl, "_detect_unknowns", new=AsyncMock(return_value=list(delays))),
        patch.object(rl, "_confirm_query", new=_confirm),
        patch.object(rl, "_kb_union_block", new=_kb),
        patch.object(rl.settings, "assist_research_rerank_once", True),
    )


# ── the production order test ────────────────────────────────────────────────


async def test_fix_turn_frames_land_in_order_on_the_run_row():
    """A fix turn through the detached driver: every progress line lands on the
    row between the "Diagnosing the error…" status and the answer, in the order
    it was said — even though each note is written by its own detached task and
    the fake row write makes EARLIER notes slower (without the §17.2201 chain
    they would land out of order)."""
    from app.modules import assist_agent, assist_evidence, assist_guide

    row: list[dict] = []

    async def fake_append(run_id, frames, db, stamps=None):
        for i, (n, d) in enumerate(frames):
            row.append({"e": n, "d": d, "t": (stamps or [None] * len(frames))[i], "via": "driver"})

    n_notes = {"n": 0}

    async def fake_note(run_id, text_value, *, t=None):
        n_notes["n"] += 1
        await asyncio.sleep(max(0.0, 0.02 - 0.002 * n_notes["n"]))   # earlier notes write slower
        row.append({"e": "assist_turn_status", "d": {"text": text_value}, "t": t, "via": "note"})

    async def real_fix_on_a_mocked_context(**kw):
        # run_step_fix's own job is DB assembly; the fix itself is the production generate_fix.
        return await assist_guide.generate_fix(
            ctx=_fix_ctx(), error_text=kw["error"], research=kw["research"], node_key="T16",
            failure_streak=3, failed_commands=_FAILED)

    def _session():
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=mock_session())
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    p = _research_patches()
    with p[0], p[1], p[2], p[3], \
         patch("app.database.async_session", new=_session), \
         patch.object(assist_turn, "_append_frames", new=fake_append), \
         patch.object(assist_turn, "_append_note_detached", new=fake_note), \
         patch.object(assist_evidence.settings, "assist_answer_verification_enabled", False), \
         patch.object(assist_guide.model_router, "chat",
                      new=AsyncMock(side_effect=[_resp(_REPEAT), _resp(_CLEAN)])) as chat, \
         patch("app.modules.assist_agent.ingest_turn", new=AsyncMock()), \
         patch("app.modules.assist_agent.capture_assistant_reply", new=AsyncMock()) as capture, \
         patch("app.modules.assist_decide.decide_turn",
               new=AsyncMock(return_value={"action": "fix", "confidence": "high",
                                           "node_key": "T16", "error_text": "tar: not in gzip format"})), \
         patch.object(assist_agent, "run_step_fix", new=real_fix_on_a_mocked_context):
        await assist_turn._drive_turn_run(run_id="r1", session_id=_SID, message="tar: not in gzip format",
                                          command="message", node_key="T16", history=[])

    assert chat.await_count == 2                     # draft + one regeneration — no extra model call
    texts = [(f["d"].get("text") or "") for f in row if f["e"] == "assist_turn_status"]
    i_diag = next(i for i, f in enumerate(row) if "Diagnosing the error" in (f["d"].get("text") or ""))
    i_ans = next(i for i, f in enumerate(row) if f["e"] == "assist_answer" and f["d"].get("kind") == "fix")
    notes = [f["d"]["text"] for f in row[i_diag + 1:i_ans] if f["via"] == "note"]
    # every note of this stage lands inside it, none after the answer
    assert [f for f in row[i_ans:] if f["via"] == "note"] == []
    expected_order = [
        "Working out what to look up…",
        "Researching: 2 queries — “radarr tarball not in gzip format” and 1 more…",
        "Researching: 1 of 3 searches back",
        "Researching: 2 of 3 searches back",
        "Researching: 3 of 3 searches back",
        "Research done: ",
        "Drafting the fix from ",
        "Checking the draft against what you already ran",
        "Rewriting the fix: ",
    ]
    pos = -1
    for want in expected_order:
        hit = next((k for k, t in enumerate(notes) if k > pos and t.startswith(want)), None)
        assert hit is not None, (want, notes)
        pos = hit
    rewrite = next(t for t in notes if t.startswith("Rewriting the fix: "))
    assert "it repeated a command you already ran (`curl -L https://radarr.video/api/x" in rewrite
    # the counts carry content: 2 web pages + 1 KB passage by the third search
    assert "3 of 3 searches back, 3 sources so far" in " ".join(notes)
    # stamps are monotone across BOTH writers (driver frames and detached notes)
    ts = [f["t"] for f in row if f["t"] is not None]
    assert ts == sorted(ts), ts
    # status lines never reach the durable reply
    answer = row[i_ans]["d"]["text"]
    assert answer.startswith("## Fix") and "ls -la /tmp/R.tar.gz" in answer
    assert not any(t in answer for t in texts)
    durable = capture.await_args.kwargs["content"]
    assert durable == answer and "Researching" not in durable and "Rewriting" not in durable
    assert row[-1]["e"] == "assist_turn_done"


async def test_notes_said_back_to_back_land_in_the_order_said():
    """The chain alone: three notes from deep code, the first one's write
    slowest. Without the chain the row read 3,2,1."""
    landed = []

    async def slow_first(run_id, text_value, *, t=None):
        await asyncio.sleep({"one": 0.03, "two": 0.02, "three": 0.0}[text_value])
        landed.append(text_value)

    async def fake_run_turn(**kw):
        from app.utils.progress import turn_note
        turn_note("one")
        turn_note("two")
        turn_note("three")
        yield ("assist_turn_done", {"handled": "x"})

    def _session():
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=mock_session())
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    appended_after: list[list[str]] = []

    async def fake_append(run_id, frames, db, stamps=None):
        appended_after.append(list(landed))

    with patch("app.database.async_session", new=_session), \
         patch.object(assist_turn, "run_turn", new=fake_run_turn), \
         patch.object(assist_turn, "_append_frames", new=fake_append), \
         patch.object(assist_turn, "_append_note_detached", new=slow_first):
        await assist_turn._drive_turn_run(run_id="r2", session_id=_SID, message=None,
                                          command="guide", node_key=None, history=[])
    assert landed == ["one", "two", "three"]
    # the driver's own frame (the done) was appended only after all three notes landed
    assert appended_after and appended_after[0] == ["one", "two", "three"]


# ── the guide's research pre-pass (stream path) ─────────────────────────────


async def test_stream_guide_reports_its_research_before_the_first_delta():
    from app.modules import assist_guide
    log: list[tuple[str, str]] = []

    async def _stream(*_a, **_k):
        yield "## Do this"
        yield " next"

    p = _research_patches()
    with p[0], p[1], p[2], p[3], \
         patch.object(assist_guide, "read_cached_guidance", new=AsyncMock(return_value=None)), \
         patch.object(assist_guide, "persist_guidance", new=AsyncMock()), \
         patch.object(assist_guide, "_add_blocker_research", new=AsyncMock()), \
         patch.object(assist_guide, "resolve_placeholders",
                      new=AsyncMock(side_effect=lambda **kw: (kw["text"], {}))), \
         patch.object(assist_guide.model_router, "stream_chat", new=_stream), \
         patch.object(assist_guide.model_router, "chat", new=AsyncMock(return_value=_resp("x"))):
        async for ev in assist_guide.generate_guidance_stream(
                session_id="s1", node_key="T16", ctx=_fix_ctx(), research=True, force=True,
                runner_ledger=[], db=MagicMock(), progress=lambda t: log.append(("note", t))):
            if ev.get("type") == "delta":
                log.append(("delta", ev["text"]))
    kinds = [k for k, _ in log]
    first_delta = kinds.index("delta")
    notes = [t for k, t in log[:first_delta]]
    assert notes[0] == "Working out what to look up…"
    assert sum(t.startswith("Researching: ") and "searches back" in t for t in notes) == 3
    assert notes[-1] == "Writing the walkthrough from 3 sources…"
    assert "note" not in kinds[first_delta:]          # nothing interleaves the streamed walkthrough
    assert all("Researching" not in t for k, t in log if k == "delta")


async def test_research_that_finds_nothing_says_so():
    from app.modules import assist_research_lib as rl
    lines: list[str] = []
    with patch.object(rl, "_detect_unknowns", new=AsyncMock(return_value=["q a", "q b"])), \
         patch.object(rl, "_confirm_query", new=AsyncMock(return_value=[])), \
         patch.object(rl, "_kb_union_block", new=AsyncMock(return_value="")), \
         patch.object(rl.settings, "assist_research_rerank_once", True):
        out = await rl._research_prepass(task_text="t", tool="Shell", role="r", max_queries=3,
                                         node_key="T1", domain=None, progress=lines.append)
    assert out == []
    assert lines[-1] == "Research found nothing usable for 2 queries — working from the step and your output."
    assert "Researching: 3 of 3 searches back, 0 sources so far…" in lines


async def test_a_declined_research_pass_says_only_that_it_looked():
    """A miss: no queries, no floor → one line, no counts, nothing invented."""
    from app.modules import assist_research_lib as rl
    lines: list[str] = []
    with patch.object(rl, "_detect_unknowns", new=AsyncMock(return_value=[])):
        out = await rl._research_prepass(task_text="t", tool="Shell", role="r", max_queries=3,
                                         node_key="T1", domain=None, progress=lines.append)
    assert out == [] and lines == ["Working out what to look up…"]


async def test_a_broken_progress_callback_never_breaks_the_research():
    from app.modules import assist_research_lib as rl

    def boom(_t):
        raise RuntimeError("display died")
    with patch.object(rl, "_detect_unknowns", new=AsyncMock(return_value=["q a", "q b"])), \
         patch.object(rl, "_confirm_query", new=AsyncMock(side_effect=lambda q, **k: _src(q, 1))), \
         patch.object(rl.settings, "assist_research_rerank_once", False):
        out = await rl._research_prepass(task_text="t", tool="Shell", role="r", max_queries=3,
                                         node_key="T1", domain=None, progress=boom)
    assert len(out) == 2


# ── the grounding re-draft says why ──────────────────────────────────────────


async def test_the_grounding_redraft_names_the_unbacked_value():
    from app.modules import assist_evidence as ev
    lines: list[str] = []
    regen = AsyncMock(return_value="Run `ip a` on the host and paste it.")
    with patch.object(ev.settings, "assist_answer_verification_enabled", True), \
         patch.object(ev.settings, "assist_answer_verification_regenerate", True):
        await ev.verify_answer("Point the forward at the container on port 8989.", sources=[],
                               corpus="the operator runs radarr in a container", node_key="T1",
                               label="assist_fix", regenerate=regen, progress=lines.append)
    assert regen.await_count == 1
    assert lines and lines[0].startswith("Rewriting the draft: it stated `8989`")
    assert lines[0].endswith("that no source or output of yours backs…")


async def test_a_clean_answer_is_not_redrafted_and_says_nothing():
    from app.modules import assist_evidence as ev
    lines: list[str] = []
    regen = AsyncMock()
    with patch.object(ev.settings, "assist_answer_verification_enabled", True):
        await ev.verify_answer("Run `ls -la /opt` and paste it.", sources=[], corpus="list /opt",
                               node_key="T1", regenerate=regen, progress=lines.append)
    assert regen.await_count == 0 and lines == []


def test_rewrite_lines_speak_plainly_and_carry_the_offender():
    from app.modules.assist_evidence import grounding_rewrite_line
    from app.modules.assist_guide import fix_rewrite_line
    line = fix_rewrite_line(hits=["apt install foo"], novel=["https://pkg.invented.test/x.deb"],
                            banned=[{"value": "vmbr9"}])
    assert line == ("Rewriting the fix: it repeated a command you already ran (`apt install foo`); "
                    "it used a URL no source backs (`https://pkg.invented.test/x.deb`); "
                    "it used a value you ruled out (`vmbr9`)…")
    four = fix_rewrite_line(hits=["a"], novel=["b"], banned=[{"value": "c"}], shell=[{"token": "d"}])  # noqa: S604 — a keyword named shell, not a subprocess call
    assert four.endswith("(and more)…") and four.count(";") == 2
    assert fix_rewrite_line() == "Rewriting the fix…"
    assert "integrity gate" not in line and "regenerat" not in line.lower()
    g = grounding_rewrite_line(unsupported=[{"value": "10.9.9.9"}, {"value": "v4.0.2"}], off_question=True)
    assert g == ("Rewriting the draft: it stated `10.9.9.9`, `v4.0.2` that no source or output of yours "
                 "backs; it didn't answer what you asked…")


# ── the pulse carries the stage ──────────────────────────────────────────────


def _rows_session(rows):
    def _mk():
        db = mock_session()

        async def _exec(sql, params=None):
            r = rows.pop(0) if len(rows) > 1 else rows[0]
            if isinstance(r, dict) and "frames" in r and isinstance(params, dict) and "sent" in params:
                r = {**r, "n": len(r["frames"]), "fresh": r["frames"][int(params["sent"]):]}   # §17.2530
            m = MagicMock()
            m.mappings.return_value.first.return_value = r
            return m
        db.execute = AsyncMock(side_effect=_exec)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=db)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm
    return _mk


async def test_pulse_says_what_stage_is_running_and_for_how_long(monkeypatch):
    frames = [{"e": "assist_turn_status", "d": {"text": "Diagnosing the error…"}, "t": 1000},
              {"e": "assist_turn_status", "d": {"text": "Drafting the fix from 4 sources…"}, "t": 9000}]
    clock = {"t": 1000.0}
    loop = asyncio.get_event_loop()
    monkeypatch.setattr(type(loop), "time", lambda self: clock["t"])
    rows = [{"status": "running", "frames": frames, "age_ms": 9000 + 5000 * k} for k in range(6)]
    rows.append({"status": "done", "frames": frames + [{"e": "assist_turn_done", "d": {}}], "age_ms": 40000})

    async def tick(_):
        clock["t"] += 5.0
    with patch("app.database.async_session", new=_rows_session(rows)), patch("asyncio.sleep", new=tick):
        out = [ev async for ev in assist_turn.tail_turn_run("run-s", session_id="s-1")]
    pulses = [d for n, d in out if n == "assist_turn_pulse"]
    assert pulses, [n for n, _ in out]
    p0 = pulses[0]
    # backwards compatible: the §17.1082 fields are still there
    assert {"running_s", "quiet_s"} <= set(p0)
    assert p0["stage"] == "Drafting the fix from 4 sources…"           # the LAST status line, not the first
    assert p0["stage_s"] == (p0["turn_s"] * 1000 - 9000) // 1000 or p0["stage_s"] == p0["turn_s"] - 9
    assert p0["turn_s"] >= 19 and p0["stage_s"] >= 10
    assert pulses[-1]["stage_s"] > p0["stage_s"]


async def test_pulse_on_an_unstamped_row_falls_back_to_the_tail_clock(monkeypatch):
    """A pre-§17.1109 row has no ``t`` and the fake row no age: stage_s is how
    long THIS tail has watched the stage; no turn_s is invented."""
    frames = [{"e": "assist_turn_status", "d": {"text": "Preparing the walkthrough for T3…"}},
              {"e": "assist_guide_delta", "d": {"text": "_The saved walkthrough…_"}}]
    clock = {"t": 500.0}
    loop = asyncio.get_event_loop()
    monkeypatch.setattr(type(loop), "time", lambda self: clock["t"])
    rows = [{"status": "running", "frames": frames}] * 5 + [{"status": "done", "frames": frames}]

    async def tick(_):
        clock["t"] += 5.0
    with patch("app.database.async_session", new=_rows_session(list(rows))), patch("asyncio.sleep", new=tick):
        out = [ev async for ev in assist_turn.tail_turn_run("run-u", session_id="s-1")]
    pulses = [d for n, d in out if n == "assist_turn_pulse"]
    assert pulses and "turn_s" not in pulses[0]
    assert pulses[0]["stage"] == "Preparing the walkthrough for T3…"   # a delta is not a stage
    assert pulses[0]["stage_s"] == pulses[0]["quiet_s"]


async def test_a_detached_note_carries_its_stamp_on_the_row():
    """The row write itself: ``t`` rides the frame, so a reload's pulse and the
    gap measurement can age the stage; an unstamped call keeps the old shape."""
    import json
    seen: list = []

    def _mk():
        db = mock_session()

        async def _exec(sql, params=None):
            if params and "f" in params:
                seen.append(json.loads(params["f"]))
            return MagicMock()
        db.execute = AsyncMock(side_effect=_exec)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=db)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm
    with patch("app.database.async_session", new=_mk):
        await assist_turn._append_note_detached("r", "Drafting the fix from 2 sources…", t=4321)
        await assist_turn._append_note_detached("r", "old caller")
    assert seen[0] == [{"e": "assist_turn_status", "d": {"text": "Drafting the fix from 2 sources…"}, "t": 4321}]
    assert seen[1] == [{"e": "assist_turn_status", "d": {"text": "old caller"}}]
