"""§17.771 (Phase 1) — the unified assist decision.

ONE context-rich decision per operator turn, replacing the fragmented
decision-making the §17.771 audit found: ~8 phrase-regex gates in the pipeline
(`_assist_handlers.assist_nl_turn`) + `classify_turn` + `_track_progress` +
`reroute`/`analyze_note_impact`, none of which sees what the others see, wired
in an order the code itself flags "load-bearing" three times.

`decide_turn` assembles the WHOLE situation once — the current step, the recent
dialogue, the distilled facts / environment / operator notes / whole-project
digest / running recap (via the §17.751 `assemble_generation_memory` funnel),
plus the high-precision deterministic signals the pipeline gates encode (a
pasted shell prompt, a shell error, whether the last assistant turn was a fix)
passed in as FEATURES rather than re-inferred — and emits a single structured
``Decision``:

    action        one primary route (the ASSIST_INTENTS vocabulary + add_step)
    evidence/…    the params that route carries (evidence, error_text, query, note_*)
    plan_impact   orthogonal: does this ALSO reshape the plan? none|surface|reshape
    suggestion    on a decision step: a committed leaning + why (still the operator's call)
    confidence    low|medium|high — LOW is the Phase-2 signal to fall back to the
                  deterministic cascade (the operator chose to keep it as a safety net)
    rationale     one line, for the friction-log shadow record / debugging

Phase 1 ships this behind ``settings.assist_unified_decision_enabled`` (default
OFF) in SHADOW mode: the live pipeline is unchanged; `classify_session_turn`
fires `decide_turn` as a fire-and-forget background task and logs the
Decision-vs-classifier comparison to the friction log, so we gather real-turn
parity data with zero user-facing risk. Phase 2 flips the pipeline to dispatch
on the Decision, keeping the cascade as the low-confidence/error fallback.
"""

from __future__ import annotations

import asyncio
import json
import logging

from sqlalchemy import text

from app import model_router
from app.utils.cost_tracking import tagged_calls
from app.config import settings
from app.modules import assist_guide
from app.modules import assist_policy
from app.modules.assist_guide import ASSIST_INTENTS

logger = logging.getLogger("scaffold")

# The primary-route vocabulary: the existing classifier intents plus `add_step`
# (the §17.736 "make this a proper step" route the tracker used to reach via a
# separate /track call). One action = one dispatch target in Phase 2.
DECIDE_ACTIONS = tuple(ASSIST_INTENTS) + ("add_step",)
_PLAN_IMPACTS = ("none", "surface", "reshape")
_CONFIDENCE = ("low", "medium", "high")
_NOTE_KINDS = ("addition", "constraint", "preference", "decision", "note")

# ── Deterministic signals (features fed to the model, NOT decisions) ──────────
# Mirror the pipeline's high-precision gates so the one decision reasons WITH
# them instead of the pipeline pre-empting the model. Same shapes as
# `_assist_handlers._SHELL_PROMPT_LINE_RE` / `_SHELL_ERROR_RE` and the §17.748
# fix marker, kept here so the server can compute them from (message, history).
# §17.1057 — the shell-signal regexes and `_compute_signals` live in
# assist_policy (the pure gate module): policy used to lazy-import THIS module
# for them, which is the wrong direction for a leaf and is what the
# import-linter contract caught first.
# §17.1180 — the two regexes were re-exported here and never used, purely so
# `assist_agent` could reach `_compute_signals` through this module instead of
# through assist_policy where it is defined. That caller now imports it
# directly, so the re-export is gone and the hop with it.
from app.modules.assist_policy import _compute_signals


# ── The decision prompt (built FROM the classifier prompt to avoid drift) ─────
# The routing distinctions (submit vs fix vs ask vs question vs note vs handoff)
# live in ONE place — `assist_guide._CLASSIFY_SYSTEM`. We reuse them verbatim and
# append only the NEW reasoning the unified decision adds: progress→action,
# plan_impact, the decision-step suggestion, and calibrated confidence.
_DECIDE_EXTRA = (
    "\n\nYou make the WHOLE decision for this turn in one shot — not just the "
    "route, but three more things:\n\n"
    "PROGRESS → the right action. Reconcile where the operator ACTUALLY is with "
    "the step pointer:\n"
    "- Still working this step (a question, a partial result, a refinement) → the "
    "route above (question/ask/submit/…).\n"
    "- §17.1439 They say WHERE THEY ARE now ('I'm logged in and on the router page', 'got to the settings "
    "screen') without the step's goal being done → fix, so the next instruction picks up from that screen. "
    "That is a position, not a result: NEVER submit it.\n"
    "- They report FINISHING this step — a result, 'done', 'that worked', a clean "
    "success paste with no error → submit. This RECORDS what they did as the "
    "step's output AND moves on; put their result (or a brief 'confirmed working') "
    "in `evidence`. Do NOT use advance for a completion — advance neither records "
    "nor marks the step done, so it just re-shows the same step. Use advance ONLY "
    "to move to the next step with nothing to record here (a bare 'next', or they "
    "already handled this elsewhere).\n"
    "- They've moved on to a foundational sub-task the plan has NO step for (e.g. "
    "the box has no network yet and nothing covers it), or they ask to make one → "
    "add_step.\n"
    "- Everything in the plan is done → finalize.\n\n"
    "PLAN_IMPACT (orthogonal — set it EVEN when the action is ask/question):\n"
    "- 'none' — the message is about DOING the current work: a how-to, a request "
    "for help, a clarification, a result. A REQUEST FOR HELP OR A HOW-TO IS NOT A "
    "PLAN CHANGE ('help me get the bridge up', 'how do I configure X', \"I'm stuck "
    "on Y\") → none. Err strongly toward none.\n"
    "- 'surface' — the operator states a CONCRETE fact/constraint about their REAL "
    "situation that likely invalidates a PENDING step ('I only have 2 NICs', 'this "
    "box has no IPMI') — worth surfacing for them to confirm.\n"
    "- 'reshape' — an explicit directional change ('use ZFS instead', 'scrap the "
    "VLANs, one flat network') that plainly rewrites pending steps.\n\n"
    "SUGGESTION — only when the current step IS A DECISION (a choice the operator "
    "must make) AND they haven't already chosen. Give a committed leaning and the "
    "ONE main reason, tailored to their stated environment/facts. Decisive but "
    "never final: it is their call. Omit for non-decision steps or once they've "
    "picked.\n\n"
    "CONFIDENCE — how sure you are of `action`. Use 'low' when the message is "
    "genuinely ambiguous or you're guessing; 'low' tells the caller to fall back "
    "to its deterministic routing. Be honest — a false 'high' on a wrong action is "
    "worse than an honest 'low'.\n\n"
    "RATIONALE — one short sentence explaining the call (for debugging).\n\n"
    "The SIGNALS line gives you high-precision facts already computed from the "
    "message: shell_paste (the message contains a real shell prompt line — it is "
    "the operator reporting a result), shell_error (that paste contains an error — "
    "the step is NOT done, route to fix), last_assistant_was_fix (your previous "
    "turn was a troubleshooting fix, so a paste now ANSWERS it: with shell_error "
    "route to fix; clean output that may show the step's goal met → submit, and the "
    "verifier decides — a 'not done' continues the fix). Trust these.\n\n"
    "Call record_decision exactly once."
)


#: §17.1180 — the sentence `_decide_system` strips out of another module's
#: prompt. Named here so the operation can be ASSERTED: the replace used to be
#: written inline, and `tests/test_assist_decide.py` only checked that the old
#: wording was ABSENT from the result — which is also true when the replace
#: silently matches nothing. Reword `assist_guide._CLASSIFY_SYSTEM` and the
#: strip becomes a no-op while every test stays green.
_CLASSIFY_TOOL_SENTENCE = "Call classify_turn exactly once."


def _decide_system(is_decision: bool) -> str:
    src = assist_guide._CLASSIFY_SYSTEM
    if _CLASSIFY_TOOL_SENTENCE not in src:
        # Fail loud rather than shipping a decide prompt that still tells the
        # model to call the CLASSIFIER's tool.
        raise RuntimeError(
            "assist_decide._decide_system: the sentence it strips is no longer in "
            f"assist_guide._CLASSIFY_SYSTEM ({_CLASSIFY_TOOL_SENTENCE!r}). "
            "Update _CLASSIFY_TOOL_SENTENCE to match the reworded prompt.")
    base = src.replace(_CLASSIFY_TOOL_SENTENCE, "").rstrip()
    hint = assist_guide._CLASSIFY_DECISION_HINT if is_decision else ""
    return base + hint + _DECIDE_EXTRA


_RECORD_DECISION_TOOL = model_router.Tool(
    name="record_decision",
    description=(
        "Record the single decision for this assist turn: the primary action, "
        "its parameters, whether it also changes the plan, an optional decision "
        "suggestion, your confidence, and a one-line rationale."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(DECIDE_ACTIONS),
                "description": "The one primary route for this turn.",
            },
            "evidence": {
                "type": "string",
                "description": "For submit: what the operator did/decided (their result).",
            },
            "error_text": {
                "type": "string",
                "description": "For fix: the failure / error the operator hit.",
            },
            "query": {
                "type": "string",
                "description": "For ask: the researchable question to answer.",
            },
            "note_text": {
                "type": "string",
                "description": "For note: the requirement/constraint to carry forward.",
            },
            "note_kind": {
                "type": "string",
                "enum": list(_NOTE_KINDS),
                "description": "For note: the kind of note.",
            },
            "plan_impact": {
                "type": "string",
                "enum": list(_PLAN_IMPACTS),
                "description": "Does this ALSO reshape the plan? Default none.",
            },
            "suggestion": {
                "type": "object",
                "description": "Only for an unresolved decision step.",
                "properties": {
                    "leaning": {"type": "string"},
                    "why": {"type": "string"},
                },
            },
            "confidence": {
                "type": "string",
                "enum": list(_CONFIDENCE),
                "description": "How sure you are of `action`.",
            },
            "rationale": {
                "type": "string",
                "description": "One short sentence explaining the decision.",
            },
        },
        "required": ["action", "confidence", "rationale"],
    },
)


def _fallback_decision(reason: str) -> dict:
    """Fail-soft Decision — low confidence so the caller uses its own routing."""
    return {
        "action": "question", "evidence": "", "error_text": "", "query": "",
        "note_text": "", "note_kind": "note", "plan_impact": "none",
        "suggestion": None, "confidence": "low", "rationale": reason,
        "node_key": None, "title": None, "is_decision": False,
        "signals": {}, "unavailable": True,
    }


@tagged_calls("assist.turn.decide")  # §17.2197
async def decide_turn(
    *, session_id: str, message: str, node_key: str | None = None,
    history: list[dict] | None = None, db,
) -> dict:
    """The unified assist decision. Returns a validated Decision dict.

    Fail-soft everywhere: an unresolvable session/step or any model/parse error
    returns a low-confidence `question` decision (``unavailable=True``) so a
    flaky decision never blocks the turn — the caller falls back to its
    deterministic routing exactly as it does today.
    """
    from app.modules import assist_agent

    if not (message or "").strip():
        return _fallback_decision("empty_message")

    sess = (await db.execute(
        text("""
            SELECT id, job_id, status, current_node_key, metadata, notes
              FROM assist_sessions WHERE id = :sid
        """),
        {"sid": session_id},
    )).mappings().first()
    if not sess or sess["status"] not in ("active", "paused"):
        return _fallback_decision("session_not_steppable")

    nk = node_key or sess["current_node_key"]
    if not nk:
        return _fallback_decision("no_current_step")

    try:
        node_row, ctx = await assist_agent._assemble_ctx_for_node(
            db=db, job_id=str(sess["job_id"]), node_key=nk,
        )
    except ValueError:
        return _fallback_decision("step_unresolvable")

    kind = assist_agent._collect_step_kind(node_row.get("node_type"), ctx.base_prompt)
    is_decision = kind == "decision"
    signals = _compute_signals(message, history)

    # §17.2200 — a turn whose route the deterministic overrides fix WHATEVER the model says (a shell paste
    # with an error → fix, "park this", a pure "what's next") skips the model call and the memory assembly
    # it needs. Built through the same `apply_deterministic_overrides` the post-call path uses, from the
    # same base the model-failure fallback uses, so the decision is the one the post-call override would
    # have produced (pinned over every model action by tests/test_assist_turn_decisions_17_2200.py).
    # plan_impact is 'none': an error paste, a park and an orientation ask are not plan changes.
    if settings.assist_decide_deterministic_overrides:
        _pre = assist_policy.deterministic_route(message, signals, DECIDE_ACTIONS)
        if _pre:
            d = assist_policy.apply_deterministic_overrides(
                {**_fallback_decision("pre_model"), "node_key": nk, "title": ctx.title,
                 "is_decision": is_decision, "signals": signals, "unavailable": False}, message)
            d["pre_model"] = True
            logger.info("decide_turn_pre_model session=%s action=%s reason=%s",
                        session_id, d["action"], d.get("override"))
            return d

    # The full "sees everything" bundle — the §17.751 one funnel.
    try:
        mem = await assist_agent.assemble_generation_memory(
            session_id=session_id, nk=nk, sess=dict(sess), db=db, ctx=ctx,
            history=history, title=ctx.title,
        )
        # §17.1137 (ledger D-9) — the funnel-aware renderer: under umem-inject the
        # session-memory block (system state, tool lacks, file writes, notes) —
        # the legacy env block carried none of it. Notes ride inside that block
        # then; only the legacy path renders them separately.
        env_block = "\n\n".join(assist_guide._render_memory_or_legacy(
            mem.environment, mem.operator_notes, node_key=nk))  # §17.2048 · §17.2487 the resolved step
        from app.config import settings as _settings
        notes_block = ("" if (_settings.assist_unified_memory_enabled and _settings.assist_umem_inject)
                       else assist_guide.render_operator_notes_block(mem.operator_notes))
        conversation = mem.conversation or ""
        digest = mem.job_digest or ""
    except Exception as exc:  # never let context assembly sink the decision
        logger.warning("decide_turn_context_failed session=%s err=%r", session_id, exc)
        env_block = notes_block = conversation = digest = ""

    parts = [f"Current step: {ctx.title}"]
    if kind:
        parts.append(f"(This step is a {kind} step.)")
    parts.append(f"\nWhat the step asks:\n{(ctx.base_prompt or '')[:1500]}")
    parts.append(f"\nTool for this step: {ctx.tool or 'LLM'}")
    if env_block.strip():
        parts.append(f"\n{env_block.strip()}")
    if notes_block.strip():
        parts.append(f"\n{notes_block.strip()}")
    if digest.strip():
        parts.append(f"\nProject so far:\n{digest.strip()[:2000]}")
    if conversation.strip():
        parts.append(f"\nRecent conversation:\n{conversation.strip()[:2000]}")
    parts.append(
        "\nSignals: "
        f"shell_paste={signals['shell_paste']}, "
        f"shell_error={signals['shell_error']}, "
        f"last_assistant_was_fix={signals['last_assistant_was_fix']}, "
        f"last_assistant_proposed_step={signals['last_assistant_proposed_step']}"
    )
    parts.append(f"\nOperator's message:\n{(message or '')[:2000]}")
    user = "\n".join(parts)

    messages = [
        {"role": "system", "content": _decide_system(is_decision)},
        {"role": "user", "content": user},
    ]
    # §17.771 (post-verify) — retry once on a transient no-tool-call. Live logs on
    # the P40 session showed occasional `no_tool_call` fallthroughs to the cascade
    # on large-context turns (deepseek intermittently returns success but no tool
    # call); it emits one cleanly on a retry. One extra attempt keeps those turns
    # on the unified decision instead of dropping to the phrase-gate cascade.
    # §17.873 — the deterministic overrides run on EVERY return path, most of
    # all the model-failure fallbacks. Live incident: the /decide model
    # returned no tool call on a clean shell paste; the fallback "question"
    # decision skipped the override block, so the §17.855 shell→submit gate —
    # which exists precisely to compensate for model failures — never fired,
    # and the operator's completed-step evidence earned yet another
    # walkthrough rerun. §17.812-C2's lesson, inverted: gates must not depend
    # on the classifier they compensate for SUCCEEDING either.
    def _finalize(decision: dict) -> dict:
        if settings.assist_decide_deterministic_overrides:
            before = decision["action"]
            decision = assist_policy.apply_deterministic_overrides(decision, message)
            if decision.get("override"):
                logger.info(
                    "decide_turn_override session=%s %s->%s reason=%s",
                    session_id, before, decision["action"], decision["override"],
                )
        return decision

    # §17.1072 — instructor path (trial): schema-validated retries in ONE
    # mechanism. Any failure falls through to the router loop below.
    if (settings.assist_decide_backend or "router").lower() == "instructor":
        try:
            import asyncio as _asyncio
            from app.modules.assist_decide_instructor import decide_via_instructor
            _model, _ = model_router._resolve_role(settings.assist_decide_model_role, None)
            _d, _meta = await _asyncio.to_thread(
                decide_via_instructor, messages, actions=DECIDE_ACTIONS, model=_model,
                base_url=settings.ollama_base_url.rstrip("/") + "/v1",
                max_retries=settings.assist_decide_instructor_retries)
            logger.info("decide_turn_instructor session=%s action=%s latency_ms=%s",
                        session_id, _d.get("action"), _meta.get("latency_ms"))
            return _finalize({**_d, "node_key": nk, "title": ctx.title, "is_decision": is_decision,
                              "signals": signals, "backend": "instructor"})
        except Exception as exc:
            logger.warning("decide_turn_instructor_failed session=%s err=%r (router fallback)", session_id, exc)

    resp = None
    for attempt in range(2):
        try:
            resp = await model_router.tool_call(
                messages, [_RECORD_DECISION_TOOL],
                role=settings.assist_decide_model_role,
                temperature=0.0, max_tokens=768, tool_choice="auto",
                # §17.1056 — a routing decision, not a reasoning task: with
                # thinking on, deepseek spent the whole 768-token budget on
                # chain-of-thought (three starved draws, twice, 2026-09-13)
                # and the §17.1053 rescue still cost one wasted draw first.
                think=False,
            )
        except Exception as exc:
            logger.warning(
                "decide_turn_model_failed session=%s attempt=%d err=%r",
                session_id, attempt, exc,
            )
            resp = None
            continue
        if resp.success and resp.tool_calls:
            break  # got a clean tool call
        logger.info(
            "decide_turn_no_tool_call session=%s attempt=%d (retrying)"
            if attempt == 0 else
            "decide_turn_no_tool_call session=%s attempt=%d (giving up → cascade)",
            session_id, attempt,
        )


    if resp is None:
        return _finalize({**_fallback_decision("model_error"), "node_key": nk,
                          "title": ctx.title, "is_decision": is_decision,
                          "signals": signals})
    if not resp.success or not resp.tool_calls:
        return _finalize({**_fallback_decision("no_tool_call"), "node_key": nk,
                          "title": ctx.title, "is_decision": is_decision,
                          "signals": signals})

    args = resp.tool_calls[0].arguments or {}
    action = args.get("action")
    if action not in DECIDE_ACTIONS:
        return _finalize({**_fallback_decision("bad_action"), "node_key": nk,
                          "title": ctx.title, "is_decision": is_decision,
                          "signals": signals})

    note_kind = (args.get("note_kind") or "note").strip()
    conf = (args.get("confidence") or "low").strip()
    impact = (args.get("plan_impact") or "none").strip()
    sugg = args.get("suggestion")
    if isinstance(sugg, dict):
        leaning = (sugg.get("leaning") or "").strip()
        sugg = {"leaning": leaning, "why": (sugg.get("why") or "").strip()} if leaning else None
    else:
        sugg = None
    decision = {
        "action": action,
        "evidence": (args.get("evidence") or "").strip(),
        "error_text": (args.get("error_text") or "").strip(),
        "query": (args.get("query") or "").strip(),
        "note_text": (args.get("note_text") or "").strip(),
        "note_kind": note_kind if note_kind in _NOTE_KINDS else "note",
        "plan_impact": impact if impact in _PLAN_IMPACTS else "none",
        "suggestion": sugg,
        "confidence": conf if conf in _CONFIDENCE else "low",
        "rationale": (args.get("rationale") or "").strip()[:300],
        "node_key": nk,
        "title": ctx.title,
        "is_decision": is_decision,
        "signals": signals,
        "unavailable": False,
    }
    # §17.855 (audit "policy migration") — re-apply the deterministic phrase gates
    # as a post-filter so the CONFIDENT decision honours the same high-precision
    # vetoes the client cascade only gets to apply on fall-through. §17.873 —
    # _finalize applies them on the fallback paths above too.
    return _finalize(decision)


# ── Shadow mode (Phase 1) — fire-and-forget parity capture ────────────────────
# Strong refs so tasks aren't GC'd mid-flight; tests await via drain_shadow_tasks().
_SHADOW_TASKS: set[asyncio.Task] = set()


async def drain_shadow_tasks() -> None:
    """Await all in-flight shadow decisions (test determinism)."""
    while _SHADOW_TASKS:
        await asyncio.gather(*list(_SHADOW_TASKS), return_exceptions=True)


def fire_shadow_decision(
    *, session_id: str, message: str, node_key: str | None,
    history: list[dict] | None, classifier_intent: str,
) -> None:
    """Fire-and-forget: run the unified decision on a real turn and log how it
    compares to the classifier the pipeline actually used. No-op unless the
    dedicated shadow valve is on. Never raises into the live turn.

    §17.771 (post-verify) — gated on `assist_shadow_decision_enabled` (its OWN
    valve, default off), NOT the authority valve: once the unified decision is
    live authority the shadow is redundant and must not write diagnostic friction
    notes into real operator sessions."""
    if not settings.assist_shadow_decision_enabled:
        return
    task = asyncio.create_task(
        _shadow_decide_and_log(
            session_id=session_id, message=message, node_key=node_key,
            history=history, classifier_intent=classifier_intent,
        )
    )
    _SHADOW_TASKS.add(task)
    task.add_done_callback(_SHADOW_TASKS.discard)


async def _shadow_decide_and_log(
    *, session_id: str, message: str, node_key: str | None,
    history: list[dict] | None, classifier_intent: str,
) -> None:
    """Own AsyncSession — the request session is gone by the time this runs."""
    from app.database import async_session
    try:
        async with async_session() as bg_db:
            decision = await decide_turn(
                session_id=session_id, message=message, node_key=node_key,
                history=history, db=bg_db,
            )
            if decision.get("unavailable"):
                logger.info(
                    "assist_shadow_decision session=%s UNAVAILABLE (%s)",
                    session_id, decision.get("rationale"),
                )
                return
            agree = decision["action"] == classifier_intent
            nk = decision.get("node_key")
            # §17.1180 (audit M16) — this used to ALSO call `record_friction`,
            # which UPDATEs `assist_steps.friction_note` and is surfaced to the
            # operator by `list_friction`. So the shadow wrote `[shadow §17.771]
            # …` diagnostics, including a JSON dump of the operator's own
            # message, into their real step records — the exact thing
            # `fire_shadow_decision`'s docstring gives as the REASON this
            # feature has a separate valve ("must not write diagnostic friction
            # notes into real operator sessions"). The log line already carried
            # every field but two; those two moved here and the write is gone.
            # Not redirected into session metadata either: that would be a
            # fourth unbounded appended jsonb array (audit M11).
            logger.info(
                "assist_shadow_decision session=%s node=%s agree=%s "
                "classifier=%s decide=%s conf=%s impact=%s suggest=%s: %s | msg=%s",
                session_id, nk, agree, classifier_intent, decision["action"],
                decision["confidence"], decision["plan_impact"],
                (decision.get("suggestion") or {}).get("leaning"),
                decision.get("rationale"),
                json.dumps(message[:160]),
            )
    except Exception as exc:  # shadow must never surface
        logger.warning("assist_shadow_decision_failed session=%s err=%r", session_id, exc)
