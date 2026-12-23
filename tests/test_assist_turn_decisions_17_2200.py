"""§17.2200 — the assist turn's decision and reply logic, made cheaper where the outcome is already known.

1. A route the deterministic overrides fix whatever the model says is taken BEFORE the model call
   (`assist_policy.deterministic_route`, `assist_decide.decide_turn`) — and it is the same route the
   post-call override would have produced, for every action the model could have returned.
2. "what's next" in the spellings a phone keyboard produces goes straight to claim-and-guide; a message
   that carries a result or a real question still reaches the decision.
3. The "reply `confirm`" offer is asked when the operator claimed the step in prose, or on the step's
   second incomplete verdict in a row (once per step); otherwise a ledger step closes on "Still to show".
4. An incomplete verdict on a paste that proved a NEW goal is answered from the goal ledger — no fix pass.
5. A fix whose integrity banner says "repeats what was tried" / "re-asks for what is on file", on a step
   that has burned its fix streak, becomes a choice: different approach / park this / add a step.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.config import settings
from app.modules import assist_decide, assist_policy as P, assist_turn
from app.modules.assist_decide import DECIDE_ACTIONS
from app.modules.prompt_assembly import StepContext

_SID = "22222222-3333-4444-5555-666666666666"

# ── 1. pre-model routing ──────────────────────────────────────────────────────

_FIX_HIST = [{"role": "assistant", "kind": "fix", "content": "## Diagnosis\nthe bridge is down\n## Fix\nrun it"}]
_PROPOSED_HIST = [{"role": "assistant", "kind": "fix", "content": "## Needs its own step\nset up DNS first"}]

#: (message, history) shaped like the live corpus: error pastes, clean pastes, pastes after a fix, the
#: engine's own reply phrases, claims, hedges, position reports, pivots, how-tos and plain chat.
_REALISTIC = [
    ("root@pve:~# qm start 106\nbash: qm: command not found", None),
    ("root@pve:~# pct exec 120 -- ip addr add 10.20.30.26/24 dev eth0\nError: ipv4: Address already assigned.", None),
    ("root@host:~# systemctl restart caddy\nJob for caddy.service failed because the control process exited", None),
    ("root@pve:~# apt install foo\nE: Unable to locate package foo", _FIX_HIST),
    ("root@pve:~# git push\nfatal: could not read Username", None),
    ("root@pve:~# qm list\n 106 vm running", None),
    ("root@pve:~# pct exec 120 -- ss -tlnp\nLISTEN 0 4096 *:443", _FIX_HIST),
    ("park this", None), ("ok, park this step", None), ("please park it for now", None),
    ("whats next??", None), ("What next?", None), ("next step?", None), ("whta next", None),
    ("so what now", None), ("and now?", None),
    ("different approach", None), ("ok, try a different approach please", None),
    ("add a step for this", None), ("add them", _PROPOSED_HIST), ("make it its own step", None),
    ("i did that already", None), ("it's installed", None),
    ("i believe it is done but am unsure", None),
    ("I am on the router page now", None),
    ("can't we just use ZFS instead?", None), ("scrap the VLANs, one flat network", None),
    ("how do I configure the bridge?", None), ("help me get jellyfin running", None),
    ("i am connected via SSH! whats next?", None),
    ("it let me reserve the IP and its 10.20.30.127, whats next?", None),
    ("what's next after the reboot, do I run the installer?", None),
    ("the app only gives you the option of primary and secondary DNS", None),
    ("I prefer docker over podman", None), ("thanks", None), ("next", None),
]


def _post_call(action: str, msg: str, signals: dict) -> dict:
    return P.apply_deterministic_overrides(
        {"action": action, "signals": signals, "evidence": "", "error_text": "", "query": "",
         "note_text": "", "plan_impact": "none", "confidence": "high", "rationale": "model"}, msg)


@pytest.mark.parametrize("msg,hist", _REALISTIC)
def test_a_pre_model_route_is_what_the_post_call_override_gives_for_every_model_action(msg, hist):
    s = P._compute_signals(msg, hist)
    pre = P.deterministic_route(msg, s, DECIDE_ACTIONS)
    outs = {a: _post_call(a, msg, s)["action"] for a in DECIDE_ACTIONS}
    if pre is not None:
        assert set(outs.values()) == {pre}, (msg, outs)
    else:
        # not pre-routed ⇒ the model's answer really does matter here
        assert len(set(outs.values())) > 1, (msg, outs)


def test_the_realistic_set_exercises_both_sides():
    routed = {m: P.deterministic_route(m, P._compute_signals(m, h), DECIDE_ACTIONS) for m, h in _REALISTIC}
    hits = {m: r for m, r in routed.items() if r}
    assert {hits[m] for m in hits} == {"fix", "skip", "status"}
    assert len(hits) >= 15 and len(routed) - len(hits) >= 15
    # the shapes the model still decides: a clean paste (submit, or fix after a fix — the verifier's
    # call), an add-step request (the model's submit is left alone), a completion claim, a result + "next?"
    for m in ("root@pve:~# qm list\n 106 vm running", "add a step for this", "i did that already",
              "i am connected via SSH! whats next?", "what's next after the reboot, do I run the installer?"):
        assert routed[m] is None, m


def _ctx():
    return StepContext(
        node_key="T3", title="Install CUDA toolkit", tool="shell", domain="gpu",
        system_prompt="sys", base_prompt="Install the CUDA toolkit in the guest VM.",
        upstream_outputs={}, upstream_truncated_keys=[], grounding="",
        grounding_kind=None, assembled_prompt="ap",
    )


def _db_with_session():
    row = {"id": "S1", "job_id": "J1", "status": "active",
           "current_node_key": "T3", "metadata": {}, "notes": []}
    res = MagicMock()
    res.mappings.return_value.first.return_value = row
    db = MagicMock()
    db.execute = AsyncMock(return_value=res)
    return db


def _model_resp(action: str):
    call = MagicMock()
    call.arguments = {"action": action, "confidence": "high", "rationale": "model said so"}
    resp = MagicMock()
    resp.success = True
    resp.tool_calls = [call]
    return resp


async def _decide(msg, *, tool_call, mem=None):
    mem = mem or AsyncMock(return_value=MagicMock(environment={}, operator_notes=[], job_digest="",
                                                   conversation=""))
    with patch("app.modules.assist_agent._assemble_ctx_for_node",
               new=AsyncMock(return_value=({"node_type": "task"}, _ctx()))), \
         patch("app.modules.assist_agent._collect_step_kind", return_value=None), \
         patch("app.modules.assist_agent.assemble_generation_memory", new=mem), \
         patch.object(settings, "assist_decide_backend", "router"), \
         patch("app.modules.assist_decide.model_router.tool_call", new=tool_call):
        return await assist_decide.decide_turn(session_id="S1", message=msg, db=_db_with_session())


_KEYS = ("action", "override", "confidence", "error_text", "evidence", "park", "plan_impact", "node_key")


@pytest.mark.asyncio
@pytest.mark.parametrize("msg", [
    "root@pve:~# qm start 106\nbash: qm: command not found", "park this", "whta next?", "different approach",
])
async def test_decide_turn_skips_the_model_and_returns_the_post_call_decision(msg):
    model = AsyncMock(side_effect=AssertionError("the model must not be asked"))
    mem = AsyncMock(side_effect=AssertionError("no memory assembly for a fixed route"))
    pre = await _decide(msg, tool_call=model, mem=mem)
    model.assert_not_awaited()
    mem.assert_not_awaited()
    assert pre["pre_model"] is True and pre["unavailable"] is False
    # the production post-call path, with the pre-route switched off, for every action the model could pick
    for a in DECIDE_ACTIONS:
        with patch("app.modules.assist_policy.deterministic_route", return_value=None):
            post = await _decide(msg, tool_call=AsyncMock(return_value=_model_resp(a)))
        assert {k: post.get(k) for k in ("action", "park")} == {k: pre.get(k) for k in ("action", "park")}, a
        if post.get("override"):            # the model said something else and was overridden
            assert {k: post.get(k) for k in _KEYS} == {k: pre.get(k) for k in _KEYS}, a


@pytest.mark.asyncio
async def test_decide_turn_still_asks_the_model_when_the_route_is_not_fixed():
    model = AsyncMock(return_value=_model_resp("submit"))
    d = await _decide("root@pve:~# qm list\n 106 vm running", tool_call=model)
    model.assert_awaited()
    assert d["action"] == "submit" and not d.get("pre_model")


@pytest.mark.asyncio
async def test_the_override_valve_also_turns_the_pre_route_off():
    model = AsyncMock(return_value=_model_resp("note"))
    with patch.object(settings, "assist_decide_deterministic_overrides", False):
        d = await _decide("park this", tool_call=model)
    model.assert_awaited()
    assert d["action"] == "note"


# ── 2. "what's next" ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("msg", [
    "whats next??", "What next?", "next step?", "what now", "now what", "whta next", "wats next?",
    "what’s nxt", "ok whats next", "what is the next step?", "what comes next", "where to now?",
    "and now?", "alright what should i do now?", "whats next now?", "what's up next", "hmm, what now?",
])
def test_whats_next_matches_the_spellings_operators_type(msg):
    assert P.looks_like_whats_next(msg), msg


@pytest.mark.parametrize("msg", [
    "i am connected via SSH! whats next?",                         # a result: must reach submit
    "it let me reserve the IP and its 10.20.30.127, whats next?",  # a result
    "what's next after the reboot, do I run the installer?",       # a real question
    "done, whats next",                                            # a completion report
    "next",                                                        # the advance verb
    "what next command should i try", "what is nextcloud", "now I get an error", "now",
])
def test_whats_next_leaves_a_message_with_content_to_the_decision(msg):
    assert not P.looks_like_whats_next(msg), msg


@pytest.mark.asyncio
async def test_a_typo_whats_next_goes_straight_to_claim_and_guide():
    sess = {"current_node_key": "T1", "status": "active", "step_counts": {"committed": 2, "pending": 3}}

    async def _guide(**_kw):
        yield {"type": "delta", "text": "step text"}
        yield {"type": "done", "status": "presented"}
    decide = AsyncMock()
    with patch("app.modules.assist_agent.get_session", new=AsyncMock(return_value=sess)), \
         patch("app.modules.assist_agent.generate_step_guidance_stream", new=_guide), \
         patch("app.modules.assist_agent.ingest_turn", new=AsyncMock()), \
         patch("app.modules.assist_decide.decide_turn", new=decide):
        ev = [e async for e in assist_turn.run_turn(session_id=_SID, message="whta next?", command="message",
                                                    node_key=None, history=[], db=mock_session())]
    decide.assert_not_awaited()
    assert ev[-1][1]["handled"] == "status"


# ── 3. when the "reply `confirm`" offer is asked ──────────────────────────────

_NOTE = (
    "2026-09-11 14:55 verify-blocked (failed): public HTTPS returns 000\n"
    "2026-09-11 14:58 hit error: root@pve:~# pve-firewall status\nstatus: enabled/running\n"
    "2026-09-11 15:13 verify-blocked (incomplete): only TLS logs shown\n"
    "2026-09-11 15:15 hit error: I got the following pasted\n"
    "2026-09-11 23:00 verify-blocked (incomplete): only `tailscale ip -4` shown\n"
)


def test_trailing_incomplete_verdicts_counts_the_run_across_other_entries():
    assert P.trailing_incomplete_verdicts(_NOTE) == 2
    assert P.trailing_incomplete_verdicts(_NOTE + "2026-09-11 23:05 verify-blocked (failed): x\n") == 0
    assert P.trailing_incomplete_verdicts(
        _NOTE + "2026-09-11 23:06 verify said incomplete but the operator explicitly affirmed completion\n") == 0
    assert P.trailing_incomplete_verdicts(_NOTE + "2026-09-11 23:07 recipe-verify blocked (incomplete): y\n") == 3
    assert P.trailing_incomplete_verdicts("") == 0


@pytest.mark.parametrize("claimed,run,offered,want", [
    (True, 0, False, True), (True, 1, True, True),          # a claim is always answered
    (False, 1, False, False),                               # first incomplete: not asked
    (False, 2, False, True), (False, 3, False, True),       # second in a row: asked …
    (False, 2, True, False),                                # … once per step
])
def test_should_offer_completion_confirm(claimed, run, offered, want):
    assert P.should_offer_completion_confirm(claimed=claimed, incomplete_run=run, offered_on_step=offered) is want


@pytest.mark.asyncio
async def test_confirm_offer_state_reads_the_friction_trail_and_the_transcript():
    r1, r2 = MagicMock(), MagicMock()
    r1.scalar.return_value = _NOTE
    r2.scalar.return_value = True
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[r1, r2])
    assert await assist_turn._confirm_offer_state(_SID, "T37", db) == (2, True)
    db.execute = AsyncMock(side_effect=RuntimeError("db down"))
    assert await assist_turn._confirm_offer_state(_SID, "T37", db) == (0, False)


def _ledger():
    return {"fp": "x", "goals": ["firewall groups applied", "public HTTPS answers", "GPU visible in the guest"],
            "proven": {}}


async def _blocked_turn(msg, verdict, *, state=(0, False), history=None, fix_text="run `ss -tlnp`"):
    submit_res = {"status": "step_incomplete" if verdict.get("outcome") == "incomplete" else "verification_failed",
                  "success_verdict": verdict}
    fix = AsyncMock(return_value={"fix": fix_text})
    capture = AsyncMock()
    stage = AsyncMock()
    with patch("app.modules.assist_agent.ingest_turn", new=AsyncMock()), \
         patch("app.modules.assist_decide.decide_turn", new=AsyncMock(return_value={
             "action": "submit", "confidence": "high", "node_key": "T37", "evidence": msg})), \
         patch("app.routers.assist.assist_submit", new=AsyncMock(return_value=submit_res)), \
         patch("app.modules.assist_agent.run_step_fix", new=fix), \
         patch("app.modules.assist_agent.capture_assistant_reply", new=capture), \
         patch("app.modules.assist_notes.stage_completion_confirm", new=stage), \
         patch("app.modules.assist_turn._confirm_offer_state", new=AsyncMock(return_value=state)):
        ev = [e async for e in assist_turn.run_turn(session_id=_SID, message=msg, command="message",
                                                    node_key="T37", history=history or [], db=mock_session())]
    answers = [d["text"] for n, d in ev if n == "assist_answer"]
    return ev, answers, fix, capture, stage


_PASTE = "root@pve:~# pct exec 120 -- ss -tlnp\nLISTEN 0 4096 *:443"


@pytest.mark.asyncio
async def test_a_first_incomplete_without_a_claim_closes_on_still_to_show_not_confirm():
    v = {"outcome": "incomplete", "reason": "only the listener shown", "goal_ledger": _ledger(),
         "goals_proven_now": []}
    ev, answers, fix, _, stage = await _blocked_turn(_PASTE, v, state=(1, False))
    stage.assert_not_awaited()
    fix.assert_awaited()                                   # nothing new proven → the full fix runs
    assert not any(assist_turn.CONFIRM_OFFER_MARK in a for a in answers)
    assert answers[-1].rstrip().endswith(
        "Still to show: firewall groups applied; public HTTPS answers; GPU visible in the guest.")


@pytest.mark.asyncio
async def test_the_second_incomplete_in_a_row_asks_once():
    v = {"outcome": "incomplete", "reason": "only the listener shown"}
    _, answers, _, capture, stage = await _blocked_turn(_PASTE, v, state=(2, False))
    stage.assert_awaited()
    assert assist_turn.CONFIRM_OFFER_MARK in answers[0]
    assert any(assist_turn.CONFIRM_OFFER_MARK in (c.kwargs.get("content") or "") for c in capture.await_args_list)
    _, answers, _, _, stage = await _blocked_turn(_PASTE, v, state=(3, True))     # already asked on this step
    stage.assert_not_awaited()
    assert not any(assist_turn.CONFIRM_OFFER_MARK in a for a in answers)


@pytest.mark.asyncio
async def test_a_prose_claim_is_answered_with_the_offer_even_right_after_a_fix():
    """§17.970's shape — the claim in prose, the evidence pasted under it — gets the question on its first
    verdict, and a preceding fix does not silence it (§17.1447 covers pastes that claim nothing)."""
    msg = "i think its complete due to the following:\n" + _PASTE
    v = {"outcome": "incomplete", "reason": "only the listener shown"}
    _, answers, _, _, stage = await _blocked_turn(msg, v, state=(1, False), history=_FIX_HIST)
    stage.assert_awaited()
    assert assist_turn.CONFIRM_OFFER_MARK in answers[0]
    # …while the same paste with no claim, after a fix, is the operator answering the fix: no offer
    _, answers, _, _, stage = await _blocked_turn(_PASTE, v, state=(2, False), history=_FIX_HIST)
    stage.assert_not_awaited()


# ── 4. an incomplete verdict that made progress is answered from the ledger ───

@pytest.mark.asyncio
async def test_progress_on_a_ledger_step_is_answered_without_a_fix_pass():
    led = _ledger()
    led["proven"] = {"firewall groups applied": {"goal": "firewall groups applied", "proof": "p", "at": "t"},
                     "public https answers": {"goal": "public HTTPS answers", "proof": "p", "at": "t"}}
    v = {"outcome": "incomplete", "reason": "GPU not shown", "goal_ledger": led,
         "goals_proven_now": ["public HTTPS answers"],
         "suggestion": "Run `nvidia-smi` inside the guest and paste the output."}
    ev, answers, fix, capture, stage = await _blocked_turn(_PASTE, v, state=(1, False))
    fix.assert_not_awaited()
    stage.assert_not_awaited()
    assert ev[-1][1]["handled"] == "submit_ledger_progress"
    reply = answers[-1]
    assert "this paste proved: public HTTPS answers" in reply
    assert "Proven so far (2 of 3)" in reply and "Still to show: GPU visible in the guest." in reply
    assert "👉 **Next:** Run `nvidia-smi` inside the guest" in reply
    kept = [c.kwargs for c in capture.await_args_list if c.kwargs.get("content") == reply]
    assert kept and kept[0]["kind"] == "verify" and kept[0]["node_key"] == "T37"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["failed", "nothing_new", "no_ledger", "all_left_none"])
async def test_the_full_fix_still_runs_when_the_ledger_cannot_answer(change):
    led = _ledger()
    led["proven"] = {"firewall groups applied": {"goal": "firewall groups applied", "proof": "p", "at": "t"}}
    v = {"outcome": "incomplete", "reason": "r", "goal_ledger": led,
         "goals_proven_now": ["firewall groups applied"], "suggestion": "s"}
    if change == "failed":
        v["outcome"] = "failed"
    elif change == "nothing_new":
        v["goals_proven_now"] = []
    elif change == "no_ledger":
        v.pop("goal_ledger")
    else:                                   # every goal proven — the ledger turns that into a success upstream
        led["proven"] = {g.lower(): {"goal": g} for g in led["goals"]}
    _, _, fix, _, _ = await _blocked_turn(_PASTE, v)
    fix.assert_awaited()


@pytest.mark.asyncio
async def test_the_verdict_names_only_goals_this_paste_newly_proved():
    from app.modules import assist_agent, assist_goal_ledger as gl
    title, task = "Validate", "check it all"
    before = {"fp": gl.fingerprint(title, task), "goals": ["firewall on", "https answers", "gpu visible"],
              "proven": {"firewall on": {"goal": "firewall on", "proof": "status: enabled", "at": "t"}}}
    paste = "status: enabled/running\nHTTP/2 200 from the public name"
    verdict = {"outcome": "incomplete", "reason": "gpu not shown", "goals": [
        {"goal": "firewall on", "status": "proven", "proof": "status: enabled/running"},
        {"goal": "https answers", "status": "proven", "proof": "HTTP/2 200 from the public name"},
        {"goal": "gpu visible", "status": "not_shown"}]}
    out = await assist_agent._apply_goal_ledger(verdict, ledger=before, evidence=paste, title=title,
                                                task_prompt=task, session_id=_SID, node_key="T37", keep=False)
    assert out["goals_proven_now"] == ["https answers"]          # the re-shown firewall is not progress
    assert gl.missing(out["goal_ledger"]) == ["gpu visible"]


# ── 5. going round in circles ─────────────────────────────────────────────────

_REPEAT_META = {"repeat_violations": ["pct exec 120 -- cat /etc/resolv.conf", "qm agent 106 ping"],
                "redundant_discovery_violations": [{"command": "pct config 120", "kind": "redundant"},
                                                   {"command": "ip a", "kind": "redundant"}]}
_BANNERED = "⚠️ **Check before you run this:** this fix repeats something already tried…\n\n```\nqm agent 106 ping\n```"


async def _fix_flow(meta, *, streak, last="", circles_ok=True):
    capture = AsyncMock()
    with patch("app.modules.assist_agent.run_step_fix",
               new=AsyncMock(return_value={"fix": _BANNERED, "guidance_meta": meta})), \
         patch("app.modules.assist_agent._fix_failure_streak", new=AsyncMock(return_value=(streak, ""))), \
         patch("app.modules.assist_guest_reach.check_and_act", new=AsyncMock(return_value=None)), \
         patch("app.modules.assist_turn._last_reply_on_step", new=AsyncMock(return_value=last)), \
         patch("app.modules.assist_agent.capture_assistant_reply", new=capture), \
         patch.object(settings, "assist_state_check_enabled", False):
        ev = [e async for e in assist_turn._fix_flow(_SID, "T37", "it failed", [], mock_session(),
                                                      status_text="…", circles_ok=circles_ok)]
    return [d for n, d in ev if n == "assist_answer"], capture


@pytest.mark.asyncio
async def test_a_repeat_banner_on_a_streak_becomes_the_choice():
    answers, capture = await _fix_flow(_REPEAT_META, streak=settings.assist_fix_streak_threshold)
    assert len(answers) == 1 and answers[0]["kind"] == "ask"
    text = answers[0]["text"]
    assert assist_turn.CIRCLES_MARK in text and "Check before you run this" not in text
    assert "`pct exec 120 -- cat /etc/resolv.conf`" in text and "`pct config 120`" in text
    # the three ways on, each a phrase the engine routes deterministically
    assert "reply **different approach**" in text and "reply **park this**" in text
    assert "reply **unpark T37**" in text and "reply **add a step to**" in text
    assert P.looks_like_different_approach("different approach")
    from app.modules.assist_park import is_park_request
    assert is_park_request("park this") and P.looks_like_add_step_request("add a step to fix DNS in the container")
    assert capture.await_args.kwargs["kind"] == "ask" and capture.await_args.kwargs["content"] == text


@pytest.mark.asyncio
@pytest.mark.parametrize("meta", [
    {"repeat_violations": ["qm agent 106 ping"]},
    {"redundant_discovery_violations": [{"command": "pct config 120", "kind": "redundant"}]},
])
async def test_either_class_alone_is_enough(meta):
    answers, _ = await _fix_flow(meta, streak=settings.assist_fix_streak_threshold + 1)
    assert assist_turn.CIRCLES_MARK in answers[0]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["below_streak", "other_class", "dead_channel", "after_the_choice",
                                  "different_approach_answer", "clean_fix"])
async def test_the_fix_is_sent_as_before_otherwise(case):
    meta, streak, last, ok = _REPEAT_META, settings.assist_fix_streak_threshold, "", True
    if case == "below_streak":
        streak = settings.assist_fix_streak_threshold - 1
    elif case == "other_class":
        meta = {"novel_url_violations": ["https://mirror.invalid/x"], "repeat_violations": []}
    elif case == "dead_channel":
        meta = {"redundant_discovery_violations": [{"command": "qm guest exec 106 -- ls", "kind": "dead_channel"}]}
    elif case == "after_the_choice":
        last = f"🔁 **{assist_turn.CIRCLES_MARK} T37.** After 3 fixes…"
    elif case == "different_approach_answer":
        ok = False
    else:
        meta = {}
    answers, _ = await _fix_flow(meta, streak=streak, last=last, circles_ok=ok)
    assert answers[-1]["kind"] == "fix" and answers[-1]["text"].startswith("⚠️ **Check before you run this")


def test_different_approach_routes_to_fix_whatever_the_model_said():
    for a in DECIDE_ACTIONS:
        d = _post_call(a, "ok, try a different approach please", {})
        assert d["action"] == "fix", a
    assert not P.looks_like_different_approach("the different approach failed too")


@pytest.mark.asyncio
async def test_the_different_approach_fix_is_told_what_was_asked_and_never_answers_with_the_choice():
    seen = {}

    async def _fix(**kw):
        seen.update(kw)
        return {"fix": _BANNERED, "guidance_meta": _REPEAT_META}
    with patch("app.modules.assist_agent.ingest_turn", new=AsyncMock()), \
         patch("app.modules.assist_decide.decide_turn", new=AsyncMock(return_value=_post_call(
             "question", "different approach", {}) | {"node_key": "T37"})), \
         patch("app.modules.assist_agent.run_step_fix", new=_fix), \
         patch("app.modules.assist_agent._fix_failure_streak", new=AsyncMock(return_value=(5, ""))), \
         patch("app.modules.assist_guest_reach.check_and_act", new=AsyncMock(return_value=None)), \
         patch("app.modules.assist_turn._stuck_signal", new=AsyncMock(return_value=(None, None))), \
         patch("app.modules.assist_agent.capture_assistant_reply", new=AsyncMock()), \
         patch.object(settings, "assist_state_check_enabled", False):
        ev = [e async for e in assist_turn.run_turn(session_id=_SID, message="different approach",
                                                    command="message", node_key="T37", history=[],
                                                    db=mock_session())]
    assert "DIFFERENT APPROACH" in seen["error"]
    answers = [d for n, d in ev if n == "assist_answer"]
    assert answers[-1]["kind"] == "fix" and not any(assist_turn.CIRCLES_MARK in a["text"] for a in answers)
