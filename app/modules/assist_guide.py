"""Assist Mode guidance layer (§17.486).

When a human claims a DAG step in Assist Mode, the engine should walk them
through *how to do it* — copy-paste terminal commands for shell/codegen work,
numbered step-by-step instructions for non-coding work — rather than handing
them the raw LLM ``prompt_template`` (an execution hint written for a model)
and saying "paste your output."

This module is the generator. It is pure logic + DB persistence; it does no
HTTP and owns no session lifecycle (that stays in ``assist_agent``). The
flow per step:

    1. (optional) research pre-pass — ask the model what facts a human would
       need to look up (versions, current flags, exact package names), then
       confirm each via the existing SearXNG / Milvus grounding and cite them.
    2. generate the walkthrough with a human-facing system prompt selected by
       the node's tool (shell → runbook, codegen → code+run, else → steps).
    3. persist the result on the owning ``assist_steps`` row so a re-view does
       not re-spend an LLM call. ``/assist guide`` regenerates with ``force``.

Why reuse rather than reinvent: the autonomous executor already has a
copy-paste runbook system prompt (``prompt_assembly.EXECUTION_SYSTEM_RUNBOOK``)
and grounding helpers (``execution_agent._searxng_search`` / ``_milvus_search``)
— this module composes them for the human-in-the-loop path. The generation
goes through ``chat_until_nonempty`` because the cloud thinking models can
return ``success=True`` with empty content when reasoning eats the token
budget (§17.465); a generous ``max_tokens`` plus retry-on-empty avoids it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import text

from app import model_router
from app.config import settings
from app.modules.prompt_assembly import (
    EXECUTION_SYSTEM_RUNBOOK,
    StepContext,
)
from app.utils.llm_retry import chat_until_nonempty
from app.utils.tool_call_args import read_tool_args

from app.utils.cost_tracking import tagged_calls, tagged_stream
from app.utils.progress import ProgressFn, plural, progress_or_note  # §17.2201

logger = logging.getLogger("scaffold.assist_guide")

# §17.1178 — the pure draft checks now live in `assist_draft`; re-exported
# here so every existing caller, test and source-scanning gate keeps working
# (the §17.856 pattern, which is what made that split survivable).
from app.modules.assist_draft import (  # noqa: E402,F401
    _ACCEPTANCE_RE,
    _BLOCKING_VERBS,
    _CONSUMING_MARKERS,
    _CRITERIA_STOPWORDS,
    _CT_CMD_RE,
    _CT_FACT_RE,
    _DEDUPE_MIN_BYTES,
    _DONE_WHEN_RE,
    _FORWARD_LOOKING_RE,
    _GENERIC_DONE_RE,
    _GUEST_BANNER_RE,
    _GUEST_LOOKBEHIND,
    _HEREDOC_START_RE,
    _HISTORY_EVENT_TRIGGER,
    _IN_GUEST_MARKER_RE,
    _LIFECYCLE_RE,
    _LOCAL_HOST_RE,
    _LOCATION_BANNER_RE,
    _NEXT_ACTION_SECTION_RE,
    _NONTERMINATING_FIXES,
    _NO_ACTION_RE,
    _PAGER_FIXES,
    _PASTE_SAFE_BYTES,
    _PLAN_MUTATION_CLAIM_RE,
    _PRIVILEGED_GUEST_RE,
    _REMOTE_TARGET_RE,
    _REPL_VERBS,
    _ROOT_HOST_BANNER_RE,
    _ROOT_SHELL_RE,
    _RUNNER_PREFIX_RE,
    _STEP_ACTIONS,
    _SUDO_IN_CMD_RE,
    _VERSIONISH_RE,
    _VM_CMD_RE,
    _VM_FACT_RE,
    _WRITE_PATH_RE,
    _append_form,
    _at_command_position,
    _block_runs_on_root_host,
    _blocking_program,
    _command_corpus,
    _command_lines_only,
    _criteria_terms,
    _dquote_continuation_lines,
    _effective_verb,
    _escape_expansions,
    _heredoc_write_parts,
    _history_scannable_lines,
    _is_lifecycle_command,
    _is_readonly_command,
    _kind_word,
    _line_has_history_event,
    _normalized_commands,
    _primary_action_corpus,
    _repeats_in_primary_action,
    _strip_sudo_in_fences,
    _text_without_heredoc_bodies,
    _url_skeleton,
    _verify_command_for,
    banned_values_warning,
    claims_plan_mutation,
    concludes_no_action_required,
    dedupe_repeated_file_writes,
    extract_acceptance_criteria,
    extract_done_criterion,
    find_banned_values,
    find_goal_drift,
    find_guess_before_look,
    find_history_expansion_hazards,
    find_nonterminating_commands,
    find_novel_urls,
    find_presupposed_completion,
    find_repeated_failed,
    find_resource_kind_violations,
    find_unavailable_tools,
    has_done_criterion,
    operator_is_root,
    repair_console_commands,
    repair_history_expansion,
    repair_nonterminating_commands,
    repair_unavailable_tools,
    repair_unescaped_expansions,
    resource_kind_warning,
    resource_kinds_from_facts,
    runs_on_another_host,
    split_large_paste_blocks,
    unavailable_tools_note,
)



def _build_guide_system(ctx, verbosity, *, is_decision: bool) -> str:
    """Assemble the guidance system prompt: base-for-tool + every directive.

    §17.1011 — this stack existed VERBATIM at two call sites (the non-stream
    guide and the stream guide, which is the SPA path the operator actually
    uses). That duplication is the shape behind §17.854, §17.975, §17.976 and
    §17.984, where a directive added to one path silently did not apply on the
    other; §17.976's note records the stream path having generated walkthroughs
    with a grounding the non-stream path had. Adding a directive here now
    reaches both paths by construction rather than by remembering.
    """
    system = apply_verbosity(
        guide_system_for_tool(ctx.tool, is_decision=is_decision), verbosity
    )
    system = apply_next_callout(  # §17.741 — lead with the immediate action
        system, is_decision=is_decision,
        enabled=settings.assist_next_callout_enabled,
    )
    system = apply_single_action(  # §17.1011 — one action, one place, no phases
        system, is_decision=is_decision,
        enabled=settings.assist_single_action_enabled,
        max_steps=settings.assist_single_action_max_steps,
    )
    system = apply_done_criterion(  # §17.932 — and say when the step is FINISHED
        system, is_decision=is_decision,
        enabled=settings.assist_done_criterion_enabled,
    )
    system = apply_plan_authority(system)  # §17.937 — never narrate a plan change
    system = apply_problem_solving(  # §17.742 — don't thrash on tangled steps
        system, enabled=settings.assist_problem_solving_enabled,
    )
    system = apply_ground_or_ask(  # §17.756 — placeholder + ask, never guess a value
        system, is_decision=is_decision,
        enabled=settings.assist_ground_or_ask_enabled,
    )
    system = apply_screen_grounding(  # §17.758 — confirm the on-screen state first
        system, is_decision=is_decision,
        enabled=settings.assist_screen_grounding_enabled,
    )
    system = apply_location_callout(  # §17.852 — say WHERE, announce switches
        system, is_decision=is_decision,
        enabled=settings.assist_location_callout_enabled,
    )
    return system


# §17.855 — human-facing prompts moved to app/modules/assist_prompts.py;
# re-exported here so assist_guide.<NAME> and the tests keep resolving.
from app.modules.assist_prompts import (
    _AUDIENCE_FRAMING,
    _PACING_FRAMING,
    _TARGET_SAFETY_FRAMING,
    _RUNBOOK_HUMAN_FRAMING,
    _HEADING_META_RULE,
    GUIDE_SYSTEM_CODEGEN,
    GUIDE_SYSTEM_NONCODE,
    GUIDE_SYSTEM_DECISION,
    GUIDE_SYSTEM_FIX,
    _FIX_USER_TRAILER,
    _GUIDE_USER_TRAILER,
    _GUIDE_DECISION_TRAILER,
)
# §17.771 (deferred, now done) — render-path suggestion validation. A DECISION
# step's first-view walkthrough MUST carry a recommendation; the audit found the
# model can silently drop the "## My suggestion" section with nothing catching it
# (the commit path is now decisive; this makes the render path so too). Present
# = a suggestion/recommendation heading OR a clear lean phrase; absent → enforce.
_SUGGESTION_HEADING_RE = re.compile(
    r"(?im)^\s{0,3}#{1,6}\s*(?:my\s+)?(?:suggestion|recommendation)\b"
)
_SUGGESTION_LEAN_RE = re.compile(
    r"(?i)\b(?:i'?d\s+(?:lean|go\s+with|recommend|suggest|pick|choose)|"
    r"my\s+recommendation\b|i\s+(?:recommend|suggest)\b|i'?d\s+go\b)"
)


def _has_decision_suggestion(text: str) -> bool:
    """True when a decision walkthrough already carries a recommendation — a
    ``## My suggestion``/``## Recommendation`` heading OR a clear lean phrase."""
    t = text or ""
    return bool(_SUGGESTION_HEADING_RE.search(t) or _SUGGESTION_LEAN_RE.search(t))


_DECISION_SUGGESTION_SYSTEM = (
    "You are a hands-on co-pilot. The operator is on a DECISION step and you were "
    "shown the options already laid out for them. Recommend exactly ONE of those "
    "options and the single main reason it fits THIS operator's system and goal. "
    "It is a suggestion they can reject — decisive, but their call. Pick from the "
    "options given; do not invent a new one. Call recommend_option once."
)

# ── §17.851 — code-enforced placeholder resolution ─────────────────────────
# The §17.850 prompt rules alone did NOT stick (live evidence: the facts held
# "https://192.168.50.156:8006" verbatim and the walkthrough still emitted
# <PROXMOX_HOST_IP>) — the §17.668 lesson again: LLMs ignore prompt rules, so
# enforce in code. After generation: Layer 1 substitutes pinned values
# deterministically; Layer 2 maps leftovers against the facts ledger via one
# small tool-call (known value / suggested free-choice name / unknown);
# resolved values are AUTO-PINNED so the next run is Layer-1 deterministic and
# the operator sees + can edit them in the Pinned values panel. Fail-soft at
# every stage: worst case the original text ships unchanged.







_DECISION_SUGGESTION_TOOL = model_router.Tool(
    name="recommend_option",
    description=(
        "Recommend ONE of the options presented for the operator's decision, with "
        "the single main reason it fits their situation."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "leaning": {
                "type": "string",
                "description": "Short label of the recommended option (one of those shown).",
            },
            "why": {
                "type": "string",
                "description": "The ONE main reason it fits, tailored to their system/goal.",
            },
        },
        "required": ["leaning", "why"],
    },
)


async def _generate_decision_suggestion(
    *, title: str, task_prompt: str, options_text: str,
    environment: Optional[dict], role: str,
    operator_notes: Optional[list[dict]] = None,
) -> str:
    """Generate ONLY the ``## My suggestion`` block for a decision whose
    walkthrough omitted it, tailored to the options already produced + the
    operator's system. Returns the markdown block, or "" on any failure (the
    caller then ships the un-enforced walkthrough — fail-soft)."""
    # §17.1137 (ledger D-9) — the SAME memory the walkthrough saw: under
    # ASSIST_UMEM_INJECT this is render_session_memory (system state, tool
    # lacks, file writes, notes); the legacy env block carried none of them,
    # so the enforced "My suggestion" was recommending against a system it
    # had not been shown.
    env = "\n\n".join(_render_memory_or_legacy(environment, operator_notes))
    user = (
        f"Decision: {title}\n\nWhat to decide:\n{(task_prompt or '')[:1000]}\n\n"
        + (f"{env.strip()}\n\n" if env.strip() else "")
        + f"The options presented to the operator:\n{(options_text or '')[:2000]}\n\n"
        "Recommend ONE of these and the single main reason. Call recommend_option."
    )
    try:
        resp = await model_router.tool_call(
            [
                {"role": "system", "content": _DECISION_SUGGESTION_SYSTEM},
                {"role": "user", "content": user},
            ],
            [_DECISION_SUGGESTION_TOOL],
            role=role,
            temperature=0.2,
            max_tokens=256,
            tool_choice="auto",
        )
    except Exception as exc:  # never block the walkthrough on the follow-up call
        logger.warning("assist_decision_suggestion_failed: %s", exc)
        return ""
    if not resp.success or not resp.tool_calls:
        return ""
    args = resp.tool_calls[0].arguments or {}
    leaning = (args.get("leaning") or "").strip()
    if not leaning:
        return ""
    why = (args.get("why") or "").strip().rstrip(". ").strip()
    if why:
        return f"## My suggestion\nI'd lean **{leaning}** — {why}. But it's your call."
    return f"## My suggestion\nI'd lean **{leaning}** — but it's your call."



# §17.856 — the system-prompt directive appliers moved to
# app/modules/assist_directives.py; re-exported here so assist_guide.<NAME> and
# the tests keep resolving. (Private *_DIRECTIVE/_FRAMING constants are re-exported
# too — tests/test_assist_guide.py reads assist_guide._PROBLEM_SOLVING_FRAMING /
# ._NEXT_CALLOUT_DIRECTIVE.)
from app.modules.assist_directives import (
    VERBOSITY_LEVELS,
    apply_verbosity,
    guide_system_for_tool,
    apply_problem_solving,
    apply_done_criterion,
    apply_single_action,  # §17.1011
    apply_next_callout,
    apply_plan_authority,
    apply_ground_or_ask,
    apply_screen_grounding,
    apply_location_callout,
    apply_interactive_prompt,  # §17.958
    apply_interface_fidelity,  # §17.959
    apply_truncated_paste,  # §17.962
    apply_file_mismatch,  # §17.965
    apply_contract_conflict,  # §17.968
    apply_recommendation,  # §17.903
    promote_inline_commands,  # §17.897
    strip_operator_meta_preamble,  # §17.908
    _PROBLEM_SOLVING_FRAMING,
    _NEXT_CALLOUT_DIRECTIVE,
    _GROUND_OR_ASK_DIRECTIVE,
    _SCREEN_GROUNDING_DIRECTIVE,
    _LOCATION_CALLOUT_DIRECTIVE,
    _SINGLE_ACTION_DIRECTIVE,  # §17.1011
)

# §17.856 — the block renderers moved to app/modules/assist_render.py;
# re-exported so assist_guide.<NAME> and the external callers keep resolving.
from app.modules.assist_inventory import topology_of as _topology_of
from app.modules.assist_render import (
    render_environment_block,
    render_research_grounding,  # §17.975
    render_facts_block,
    render_operator_notes_block,
    _operator_reset_intent,
    render_session_memory,
    _render_memory_or_legacy,
    render_conversation_block,
    render_step_recap_block,
    render_project_recap_block,
    _recap_add,
    parse_recap,
    render_status_panel,
    _RESET_INTENT_PATTERNS,
    _RECAP_LABELS,
)

# §17.856 — placeholder resolution moved to app/modules/assist_placeholders.py;
# re-exported so assist_guide.<NAME> keeps resolving.
from app.modules.assist_placeholders import (
    resolve_placeholders,
    find_placeholders,
    extract_substitutions,
    _PLACEHOLDER_TOKEN_RE,
    _UNSAFE_RESOLVER_VALUE_RE,
    _PLACEHOLDER_RESOLVER_TOOL,
    _PLACEHOLDER_RESOLVER_SYSTEM,
    _PLACEHOLDER_RE,
    _LEARN_SUBS_TOOL,
)

# §17.856 — the research subsystem moved to app/modules/assist_research_lib.py;
# re-exported so assist_guide.<NAME> and external callers keep resolving.
from app.modules.step_sources import keep_and_recall  # §17.1437
from app.modules import assist_guide_prefetch as _prefetch  # §17.2190 — the pre-written next walkthrough
from app.modules.assist_research_lib import (
    _is_useful_grounding,
    _detect_unknowns,
    _searxng_structured,
    _deep_web_sources,
    _confirm_query,
    _research_prepass,
    _render_research_block,
    research_one,
    _focus_web_query,
    _RESEARCH_SYNTH_SYSTEM,
    _FOCUS_QUERY_SYSTEM,
    _EMPTY_MARKERS,
    _FAILURE_PREFIXES,
    _FLAG_UNKNOWNS_TOOL,
    no_sources_note,  # §17.2203
    start_research_report,  # §17.2203
)
from app.utils.savepoint import savepoint


# ── Research pre-pass (confirm unknowns) ──────────────────────────────────




























_FACTS_SWEEP_SYSTEM = (
    "You maintain a system-state ledger for a hands-on build. The operator has "
    "just declared a RESET / REBUILD — they are erasing or starting over a part of "
    "the system. Some recorded facts now describe the ABANDONED thing (the machine "
    "being destroyed and its problems, config that was wiped, guest-OS state that "
    "no longer exists) and must be RETRACTED so they stop misleading later steps. "
    "OTHER facts are DURABLE and must be KEPT: physical hardware, the host / "
    "hypervisor configuration, network and storage infrastructure that survives the "
    "rebuild, and any fact about the NEW system being built. Call "
    "report_superseded_facts with the indices of ONLY the superseded "
    "(abandoned-system) facts. Be precise and conservative: when unsure whether a "
    "fact survives the rebuild, KEEP it (do not retract). Never retract a fact "
    "about the host, the network/bridge, storage, or the new build."
)

_REPORT_SUPERSEDED_TOOL = model_router.Tool(
    name="report_superseded_facts",
    description=(
        "Report which recorded facts describe the ABANDONED system the operator's "
        "reset/rebuild supersedes, so they can be retracted from the ledger."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "superseded_indices": {
                "type": "array",
                "items": {"type": "integer"},
                "description": (
                    "The 0-based indices of facts that describe the abandoned "
                    "system (empty if none are superseded)."
                ),
            },
            "reason": {"type": "string", "description": "One short sentence."},
        },
        "required": ["superseded_indices"],
    },
)


@tagged_calls("assist.memory.classify_superseded_facts")
async def classify_superseded_facts(
    *, note_text: str, facts: list[str], role: str = "model_general",
) -> list[int]:
    """§17.755 — given a reset/rebuild note and the numbered facts ledger, return
    the indices of facts that describe the ABANDONED system (to retract). Durable
    host/network/storage/new-build facts are kept. Fail-soft → [] (retract nothing)
    so a flaky classifier never nukes the ledger."""
    facts = [str(f).strip() for f in (facts or []) if str(f).strip()]
    if not facts:
        return []
    numbered = "\n".join(f"{i}. {f}" for i, f in enumerate(facts))
    try:
        resp = await model_router.tool_call(
            messages=[
                {"role": "system", "content": _FACTS_SWEEP_SYSTEM},
                {"role": "user", "content": (
                    f"The operator just declared a reset/rebuild:\n"
                    f"\"{(note_text or '').strip()[:1500]}\"\n\n"
                    f"Currently recorded system facts (numbered):\n{numbered[:9000]}\n\n"
                    "Call report_superseded_facts with the indices of the "
                    "abandoned-system facts."
                )},
            ],
            tools=[_REPORT_SUPERSEDED_TOOL],
            role=role,
            temperature=0.0,
            tool_choice="auto",
            # §17.583/727 — thinking model reasons before the tool call; a big
            # numbered-facts ledger needs a generous budget or it returns empty args.
            max_tokens=8192,
        )
    except Exception as exc:
        logger.warning("assist_facts_sweep_classify_failed: %s", exc)
        return []
    args = read_tool_args(resp)
    idxs = (args or {}).get("superseded_indices") or []
    return sorted({i for i in idxs if isinstance(i, int) and 0 <= i < len(facts)})


_DURABLE_FACTS_SYSTEM = (
    "You maintain a SHARED infrastructure ledger for a multi-component build on ONE "
    "physical system (e.g. a homelab: several VMs/services on one Proxmox host). "
    "Given ONE component's observed facts, return the indices of facts that are "
    "DURABLE, cross-cutting INFRASTRUCTURE that OTHER components on the same system "
    "would reuse: physical hardware (CPU, RAM, disks, storage controllers, GPUs, "
    "PCI devices), host network topology (bridges, physical NICs, subnets, "
    "gateways, NAT, DNS, the host's own IP), storage (pools, volumes, filesystems, "
    "datastores), and host access (hypervisor URL, how to log in, versions). "
    "EXCLUDE: transient states (a link/device currently up or down, 'currently at "
    "screen X', a boot loop, an in-progress error, a value being waited on), and "
    "facts specific to ONE component's own workload (a particular VM's guest-OS "
    "state, one service's internal config) that a sibling would not reuse. When "
    "unsure whether a fact is durable SHARED infrastructure, EXCLUDE it — the goal "
    "is a clean shared baseline, not completeness."
)

_REPORT_DURABLE_TOOL = model_router.Tool(
    name="report_durable_facts",
    description=(
        "Report which of a component's facts are durable, cross-cutting "
        "infrastructure that sibling components on the same physical system reuse."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "durable_indices": {
                "type": "array",
                "items": {"type": "integer"},
                "description": (
                    "0-based indices of the durable shared-infrastructure facts "
                    "(empty if none qualify)."
                ),
            },
            "reason": {"type": "string", "description": "One short sentence."},
        },
        "required": ["durable_indices"],
    },
)


async def classify_durable_facts(
    *, facts: list[str], role: str = "model_general",
) -> list[int] | None:
    """§17.759 — given a component's facts, return the indices of the DURABLE,
    cross-cutting infrastructure facts (shared host/network/storage/hardware) that
    sibling components should inherit — excluding transient states and
    component-specific detail. Returns ``None`` on a model/parse FAILURE (so the
    caller falls back to sharing all facts, the §17.757 behavior) vs ``[]`` when
    the model genuinely found no durable facts."""
    facts = [str(f).strip() for f in (facts or []) if str(f).strip()]
    if not facts:
        return []
    numbered = "\n".join(f"{i}. {f}" for i, f in enumerate(facts))
    try:
        resp = await model_router.tool_call(
            messages=[
                {"role": "system", "content": _DURABLE_FACTS_SYSTEM},
                {"role": "user", "content": (
                    f"A component's observed system facts (numbered):\n{numbered[:9000]}\n\n"
                    "Call report_durable_facts with the indices of the durable "
                    "shared-infrastructure facts."
                )},
            ],
            tools=[_REPORT_DURABLE_TOOL],
            role=role,
            temperature=0.0,
            tool_choice="auto",
            # §17.583/727 — a thinking model (model_general) reasons before the tool
            # call; a big numbered-facts prompt needs a generous budget or it returns
            # EMPTY tool args (observed: 40 facts at 2048 → no args → None).
            max_tokens=8192,
        )
    except Exception as exc:
        logger.warning("assist_durable_facts_classify_failed: %s", exc)
        return None
    args = read_tool_args(resp)
    if not args or "durable_indices" not in args:
        return None
    idxs = args.get("durable_indices") or []
    return sorted({i for i in idxs if isinstance(i, int) and 0 <= i < len(facts)})








# ── Success verification (§17.487 — did the submitted step actually work?) ─

_JUDGE_OUTCOME_TOOL = model_router.Tool(
    name="judge_step_outcome",
    description=(
        "Judge, from the operator's pasted evidence, whether THIS step's actual "
        "goal (the Task title) was achieved. Four outcomes:\n"
        "- 'succeeded': the evidence shows the step's DELIVERABLE is done (e.g. "
        "for 'Install the OS', a login prompt / `lsb_release` from inside the "
        "installed system; for 'Configure X', the applied config confirmed).\n"
        "- 'failed': a clear failure signal — error, traceback, non-zero exit, "
        "'command not found', 'permission denied', 'No such file'.\n"
        "- 'incomplete': the evidence shows the operator did SETUP or an EARLIER "
        "phase of this step but NOT the step's actual deliverable — e.g. 'Install "
        "the OS' but the evidence only downloads the installer ISO or sits at the "
        "boot/installer menu; 'Install the driver' but the evidence is the same "
        "download / a boot screen. Use this when the goal is affirmatively NOT "
        "reached yet — NOT for a valid alternative that DOES meet the goal when a "
        "hardware/software constraint rules out the literally-named method (that "
        "is 'succeeded').\n"
        "- 'unclear': you genuinely can't tell. \n"
        "Be conservative about 'incomplete' and 'failed': if the deliverable "
        "MIGHT be present, or you can't tell, use 'unclear' (not 'incomplete'). "
        "Judge against the TASK TITLE's goal, not merely 'is there an error'."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "outcome": {"type": "string",
                        "enum": ["succeeded", "failed", "incomplete", "unclear"]},
            "reason": {"type": "string", "description": "One sentence, citing the signal."},
            # §17.2197 — the evidence match (§17.2141) commits a step on its own only on a HIGH-confidence
            # success; without this field every verdict counted as high.
            "confidence": {"type": "string", "enum": ["high", "low"],
                           "description": (
                               "'high' only when the pasted output itself shows the outcome beyond doubt; "
                               "'low' when you inferred it, the paste is partial, or it could be read "
                               "another way.")},
            "suggestion": {"type": "string",
                           "description": "If failed/incomplete: the concrete next move to finish the step."},
            "goal_met_via_alternative": {
                "type": "boolean",
                "description": (
                    "True ONLY when outcome='succeeded' AND the operator met the "
                    "step's GOAL via a DIFFERENT method than the task literally "
                    "named, because a hardware/software CONSTRAINT made the named "
                    "method impossible (e.g. the board's chip locks PWM to "
                    "automatic, so manual fan curves aren't possible, but "
                    "automatic control keeps temps safe). False for a "
                    "straightforward success done the planned way."),
            },
            # §17.2193 — per-goal statuses for THIS paste, folded into the step's goal ledger.
            "goals": {
                "type": "array",
                "description": (
                    "Each of the step's separate goals with its status in THIS paste. 'proven' needs "
                    "`proof`: the exact line(s) of the paste that show it."),
                "items": {
                    "type": "object",
                    "properties": {
                        "goal": {"type": "string"},
                        "status": {"type": "string", "enum": ["proven", "failed", "not_shown"]},
                        "proof": {"type": "string"},
                    },
                    "required": ["goal", "status"],
                },
            },
            "constraint": {
                "type": "string",
                "description": (
                    "If goal_met_via_alternative: the specific constraint that "
                    "ruled out the named method AND how the goal was met instead, "
                    "as one durable sentence the plan should carry forward (e.g. "
                    "'This board's NCT7904D locks pwm_enable to automatic, so "
                    "manual fan curves aren't possible; fan control is automatic "
                    "only and holds temps in range'). Empty otherwise."),
            },
        },
        "required": ["outcome", "reason", "confidence"],
    },
)


async def _sandbox_codegen_check(evidence: str) -> Optional[dict]:
    """§17.491 — run pasted codegen evidence in the scaffold-coderunner sandbox.

    Reuses the executor's `codegen_exec_smoke` classifier (pass | skip | fail).
    Returns ``{verdict, reason}`` or None on any error (fail-soft → the caller
    falls back to the LLM verdict).
    """
    try:
        from app.sandbox.codegen_check import codegen_exec_smoke
        chk = await codegen_exec_smoke(evidence)
        return {"verdict": chk.verdict, "reason": chk.reason}
    except Exception as exc:
        logger.warning("assist_sandbox_check_failed: %s", exc)
        return None


# §17.688 — a DECISION node's deliverable is a CHOICE, not a finished artifact.
# The default verifier judged an operator's decision ("3 vlans", "option a")
# against the node's concrete-artifact task text ("Produce a table: VLAN ID,
# subnet/CIDR, DHCP scope, isolation rules") and returned 'failed' → the user
# who correctly answered the framed question got "⚠️ This may have failed." A
# decision step is judged on whether a clear, on-topic choice was made; the
# concrete artifact is applied by later implementer steps (e.g. T2 "Define VLAN
# plan" decides → T12 "Create VLAN interfaces" / T17 "Configure switch" apply).
_VERIFY_DECISION_SYSTEM = (
    "You verify whether a human operator MADE THE DECISION a planning step asked "
    "of them, from what they wrote. This step's deliverable is a CHOICE or a "
    "stated direction — NOT a finished artifact, command output, or a fully "
    "specified table/config. The concrete implementation (exact IDs, subnets, "
    "commands, config values) is produced by LATER steps that apply this "
    "decision. Return 'succeeded' when the operator expressed a clear, on-topic "
    "choice or direction for THIS decision (picked an option, stated a "
    "count/approach, or gave a constraint that settles it). Return 'failed' ONLY "
    "if the message is empty, off-topic, or explicitly refuses to decide. Return "
    "'unclear' only if you genuinely cannot tell. NEVER return 'failed' merely "
    "because the operator did not reproduce the full concrete artifact named in "
    "the task — for a decision step that is expected and correct."
)


@tagged_calls("assist.verify.judge_step")  # §17.2197
async def verify_step_success(
    *, title: str, task_prompt: str, tool: str, evidence: str,
    paste_pairs: str = "",  # §17.1159 — the paste parsed into command → output pairs (deterministic)
    run_report: str = "",   # §17.1159 — which issued commands ran / were skipped (deterministic)
    environment: Optional[dict] = None, is_decision: bool = False,
    done_criteria: str = "",  # §17.1100 — the walkthrough's own "Done when" bar
    node_key: Optional[str] = None,  # §17.2048 — scopes the file ledger to this step
    goals_block: str = "",  # §17.2193 — the step's goal ledger, or the ask to name its goals
    check_step: bool = False,  # §17.2194 — judge the checks shown, never refuse for edits
) -> dict:
    """Judge whether pasted evidence indicates the step worked. Fail-soft.

    Returns ``{outcome, reason, suggestion, grounded_by}``. On any model/parse
    failure returns ``outcome='unclear'`` so verification never blocks a submit
    it couldn't assess.

    §17.491 — for ``codegen`` steps with the sandbox enabled, the pasted code is
    RUN first: a definite runtime error (`fail`) authoritatively overrides to
    ``failed`` and skips the LLM call; ``pass``/``skip`` fall through to the LLM
    (which judges task-fit — "it runs" is necessary, not sufficient).
    """
    role = settings.assist_guide_model_role

    # Sandbox pre-check (codegen only, sandbox on). Deterministic ground truth.
    # A decision step produces no code, so the sandbox path never applies.
    sandbox: Optional[dict] = None
    if (not is_decision) and (tool or "").lower() == "codegen" \
            and settings.codegen_execution_check_enabled \
            and (settings.coderunner_url or "").strip():
        sandbox = await _sandbox_codegen_check(evidence)
        if sandbox and sandbox["verdict"] == "fail":
            return {
                "outcome": "failed",
                "reason": sandbox["reason"],
                "suggestion": "Fix the runtime error and resubmit — `/assist fix <the error>` can help.",
                "grounded_by": "sandbox",
            }

    # §17.710b — verify grounds on the unified memory (facts help judge against
    # the real system) or the legacy env block, per the valve. No notes here.
    env_block = "\n\n".join(_render_memory_or_legacy(environment, None, node_key=node_key))
    if is_decision:  # §17.688 — judge the CHOICE, not the downstream artifact
        system = _VERIFY_DECISION_SYSTEM
        user = (
            f"Decision step: {title}\n\n"
            "What this decision is ultimately about (context — NOT a checklist the "
            "operator's answer must fully satisfy; later steps apply the concrete "
            f"details):\n{task_prompt}\n\n"
            + (f"{env_block}\n\n" if env_block else "")
            + f"Operator's decision / message for this step:\n{tail_keep(evidence)}\n\n"
            "Judge whether they made a clear, on-topic decision. Call judge_step_outcome."
        )
    else:
        system = (
            "You verify whether a human operator's step achieved ITS GOAL, from "
            "the output they pasted. Judge against the step's Task title and its "
            "underlying GOAL — not a literal method checklist, and not merely 'is "
            "there an error'. §17.731: if the evidence shows only SETUP or an "
            "earlier phase (e.g. the installer downloaded / the boot menu shown, "
            "but the OS not actually installed), the step is 'incomplete', not "
            "'succeeded'.\n"
            "§17.771 — CREDIT A VALID ALTERNATIVE: return 'succeeded' when the "
            "evidence shows the step's GOAL is met, EVEN IF via a different method "
            "than the task literally names — ESPECIALLY when the evidence also "
            "shows the operator hit a genuine hardware/software CONSTRAINT that "
            "makes the named method impossible (e.g. the task says 'manual PWM fan "
            "control via fancontrol' but the board's sensor chip locks PWM to "
            "automatic, and the evidence shows temperatures held safe under load). "
            "Do NOT return 'incomplete' merely because the exact named tool/method "
            "wasn't used, when the outcome the step exists for is demonstrably "
            "achieved. 'incomplete' is for when the GOAL ITSELF is not yet reached, "
            "NOT for a valid alternative path to the same goal.\n"
            "Stay conservative: 'failed' only on a clear failure signal; "
            "'incomplete' only when the goal is affirmatively NOT reached yet; "
            "'unclear' when you genuinely can't tell (do NOT guess 'incomplete' out "
            "of caution)."
        )
        # §17.1100 — judge against the SAME finish line the operator was given.
        # Without it the verifier re-derives its own, stricter bar and returns
        # "I couldn't verify" on evidence that meets the stated done-when.
        criteria_block = (
            "The operator was told this step is DONE WHEN — judge the evidence "
            f"against THIS bar, and return 'succeeded' when the evidence meets it:\n{done_criteria.strip()}\n\n"
            if (done_criteria or "").strip() else ""
        )
        # §17.1159 — the parsed pairs lead: each command with ITS output, so
        # the judge never attributes an error to the wrong command or reads a
        # heredoc body as a symptom. The raw tail stays as the reference copy.
        pairs_block = (
            "The paste, parsed into what was typed and what each command printed "
            "(authoritative — judge outputs against the command that produced them):\n"
            f"{paste_pairs}\n\n" if (paste_pairs or "").strip() else "")
        report_block = (f"Which of the issued commands ran: {run_report}\n\n" if (run_report or "").strip() else "")
        if check_step:  # §17.2194
            from app.modules.assist_check_step import VERIFY_RULE
            system = system + "\n" + VERIFY_RULE
        user = (
            f"Task (this step's goal): {title}\n\n{task_prompt}\n\n"
            + (f"{env_block}\n\n" if env_block else "")
            + criteria_block
            + (f"{goals_block.strip()}\n\n" if (goals_block or "").strip() else "")
            + pairs_block + report_block
            + f"Operator's pasted evidence / output for this step (raw):\n{tail_keep(evidence, 2500 if paste_pairs else 6000)}\n\n"
            "Does the evidence show THIS step's goal was achieved? Call judge_step_outcome."
        )
    try:
        resp = await model_router.tool_call(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            [_JUDGE_OUTCOME_TOOL],
            role=role,
            temperature=0.1,
            max_tokens=2048 if (goals_block or "").strip() else 1024,  # §17.2193 — room for per-goal quotes
            tool_choice="auto",
        )
    except Exception as exc:
        logger.warning("assist_verify_step_failed: %s", exc)
        return {"outcome": "unclear", "reason": "verification unavailable",
                "suggestion": "", "grounded_by": "model"}
    if not resp.success or not resp.tool_calls:
        return {"outcome": "unclear", "reason": "verification unavailable",
                "suggestion": "", "grounded_by": "model"}
    args = resp.tool_calls[0].arguments or {}
    outcome = args.get("outcome")
    if outcome not in ("succeeded", "failed", "incomplete", "unclear"):
        outcome = "unclear"
    reason = (args.get("reason") or "").strip()
    # §17.491 — the code ran cleanly in the sandbox; the LLM judged task-fit.
    # Record that the success is sandbox-backed, not just a text judgment.
    grounded_by = "model"
    if sandbox and sandbox["verdict"] == "pass":
        grounded_by = "sandbox+model"
        if outcome == "succeeded":
            reason = (reason + " (code executed cleanly in the sandbox)").strip()
    # §17.771 — the constraint-adaptation signal (only meaningful on 'succeeded').
    via_alt = bool(args.get("goal_met_via_alternative")) and outcome == "succeeded"
    constraint = (args.get("constraint") or "").strip() if via_alt else ""
    _conf = str(args.get("confidence") or "").strip().lower()
    return {
        "outcome": outcome,
        "reason": reason,
        # §17.2197 — a missing or unknown confidence is LOW: only a stated "high" lets a success commit unasked.
        "confidence": _conf if _conf in ("high", "low") else "low",
        "suggestion": (args.get("suggestion") or "").strip(),
        "grounded_by": grounded_by,
        "goal_met_via_alternative": via_alt and bool(constraint),
        "constraint": constraint,
        "goals": [g for g in (args.get("goals") or []) if isinstance(g, dict)][:24],  # §17.2193
    }


# ── Multi-turn decision deliberation (§17.689) ─────────────────────────────
# A decision node whose deliverable is a CONCRETE artifact (a VLAN table, a
# partition layout, a config set) is assembled ACROSS turns rather than
# committed on the operator's first partial answer. Each decision turn either
# proposes a specific artifact to confirm/adjust (needs_input) or, once the
# operator has confirmed / the choices fully determine it, emits the complete
# artifact to record (resolved). A simple binary decision resolves in one turn.

_DELIBERATE_TOOL = model_router.Tool(
    name="resolve_or_continue",
    description=(
        "Report whether the operator's decision is now fully settled (resolved) "
        "or needs another round (needs_input), with the operator-facing message "
        "and, when resolved, the concrete decision to record for later steps."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["needs_input", "resolved"]},
            "message": {
                "type": "string",
                "description": (
                    "Markdown shown to the operator. For needs_input: a SPECIFIC "
                    "concrete proposal they can accept or adjust, then one short "
                    "line inviting them to confirm or say what to change. For "
                    "resolved: a brief confirmation of what was decided."
                ),
            },
            "decision_record": {
                "type": "string",
                "description": (
                    "REQUIRED when resolved: the COMPLETE, self-contained concrete "
                    "artifact to persist as this step's output (e.g. the full table "
                    "with every field). Later steps build directly from this. Leave "
                    "empty for needs_input."
                ),
            },
        },
        "required": ["status", "message"],
    },
)

_DELIBERATE_SYSTEM_DECISION = """You help a human operator finalize ONE decision step whose deliverable is a CONCRETE artifact (a table / list / plan / config with specific values). You are given the step's task, the project context, and the conversation so far (including any proposal you already made). Call resolve_or_continue exactly once.

Choose the outcome:

- status="resolved" when the operator's choices now fully determine the concrete deliverable, OR the operator has CONFIRMED a proposal you made (e.g. "looks good", "yes", "go with that", "that works"). Emit `decision_record` = the COMPLETE concrete artifact, assembled from what the operator chose — every row/field the task asks for, self-contained, ready for later steps to build from.

- status="needs_input" when more is needed to make the deliverable concrete. In `message`, make a DECISIVE recommendation: lead with the ONE option you recommend and the single main reason it fits THIS operator's system and goal, then PROPOSE the specific, ready-to-use default that reflects it (real, usable values — take concrete values from the operator environment when given; use a clearly-labeled <PLACEHOLDER> ONLY for something only the operator can supply, e.g. their exact ISP-facing IP). Do not dump a neutral menu of equal options and ask them to pick — commit to a recommendation and let them override it. Frame it as your recommendation, not a settled fact ("I'd go with X — reason. Sound good, or change it?"). If a FOUNDATIONAL choice is still open, recommend one (with the real alternatives named) — do NOT fabricate past a choice the operator has not made.

Rules:
- Resolve as soon as the operator confirms — never force an extra round once they've said yes.
- When a Research section is present, GROUND the recommendation and any versions/package names/flags in it — prefer its current, system-specific facts over anything from memory (§17.729 currency). Do NOT copy the research depth into the message; the operator needs the recommendation, not the sources.
- Do NOT pre-assume a count, topology, or set the operator has not agreed to.
- GROUND on the observed system facts + project context above. NEVER assume the system is fresh, empty, or new: if the facts describe an EXISTING system, decide for THAT system; if a needed detail was not captured or a check was inconclusive (a command errored / returned empty), treat it as UNKNOWN and ask — do NOT invent a "fresh install" assumption to fill the gap. EXCEPTION (§17.714): if the session memory says the operator has CHANGED DIRECTION / chosen to reinstall or rebuild, follow THAT decision — a fresh start is then what they asked for, not an assumption; treat the earlier "observed facts" as describing the abandoned system.
- Never invent values the operator must own (real public IPs, ISP specifics) — use sensible, clearly-labeled defaults they can change.
- Keep `message` tight and skimmable. No preamble, no emoji, no completion checkmarks."""

# §17.690 — the SAME across-turns machinery for a GATHER step: one whose task
# asks the operator to PROVIDE several specific pieces of information (e.g.
# "Operator provides: exact model, disk inventory, GPU(s), NIC models"). The
# operator commonly supplies these ONE PORTION AT A TIME; the step used to
# commit on the first portion (the reported bug — disk inventory pasted, step
# committed with model/GPU/NIC still missing). Now it accumulates across turns
# and only resolves once every requested item is present.
_DELIBERATE_SYSTEM_GATHER = """You help a human operator complete ONE step whose deliverable is SPECIFIC INFORMATION they provide — the task lists exactly which items. You are given the step's task, the project context, and the conversation so far (which may already contain items the operator supplied in EARLIER turns). Call resolve_or_continue exactly once.

The operator often provides the requested items ONE PIECE AT A TIME across several messages. Your job is to accumulate them and know when the set is complete.

Choose the outcome:

- status="resolved" when EVERY item the task asks for has now been provided across the whole conversation (an item the operator marks as absent or unknown — "no GPU", "not sure of the NIC model", "N/A" — COUNTS as provided; do not block on it). Emit `decision_record` = the COMPLETE, self-contained record of ALL the gathered information, every requested item labeled, assembled from the entire conversation — ready for later steps to build from.

- status="needs_input" when one or more requested items are STILL missing. In `message`: briefly acknowledge what you have CAPTURED so far, then clearly list ONLY the specific items still MISSING, and invite the operator to provide the rest. They may answer a piece at a time.

Rules:
- Track the WHOLE conversation: information given in earlier turns still counts — NEVER re-ask for something already provided, and never discard earlier pieces.
- GROUND on the observed system facts + project context above — a fact captured from an earlier step (e.g. the audit) COUNTS as provided; do not re-ask for it, and never assume a fresh/empty system to skip an item.
- Resolve as soon as the full set is present (or explicitly marked absent/unknown) — do not force extra rounds.
- Do NOT invent or assume values the operator must supply — ask for them.
- Keep `message` tight and skimmable. No preamble, no emoji, no completion checkmarks."""

_DELIBERATE_SYSTEMS = {
    "decision": _DELIBERATE_SYSTEM_DECISION,
    "gather": _DELIBERATE_SYSTEM_GATHER,
}


@tagged_calls("assist.decision.deliberate")  # §17.2197
async def deliberate_decision(
    *,
    title: str,
    task_prompt: str,
    environment: Optional[dict] = None,
    job_digest: Optional[str] = None,
    operator_notes: Optional[list[dict]] = None,
    conversation: Optional[str] = None,
    latest_message: str,
    kind: str = "decision",
    research_block: str = "",
) -> dict:
    """§17.689/§17.690 — one turn of a COLLECT step's deliberation.

    ``kind='decision'`` — the deliverable is a choice / concrete artifact the
    operator decides (§17.689). ``kind='gather'`` — the deliverable is specific
    information the operator supplies, often one portion at a time (§17.690).
    Both accumulate across turns and commit only when complete.

    Returns ``{status: 'needs_input'|'resolved'|'error', message, decision_record}``.
    Fail-soft: any model/parse failure returns ``status='error'`` so the caller
    can fall back to the plain single-turn commit rather than trapping the
    operator in a broken loop.
    """
    role = settings.assist_guide_model_role
    system = _DELIBERATE_SYSTEMS.get(kind, _DELIBERATE_SYSTEM_DECISION)
    lead = (
        f"Gather step: {title}\n\n"
        f"The information this step must collect from the operator:\n{task_prompt}"
        if kind == "gather" else
        f"Decision step: {title}\n\n"
        f"What this step must ultimately produce (the concrete deliverable):\n{task_prompt}"
    )
    parts = [lead]
    if job_digest and job_digest.strip():
        parts.append(job_digest.strip())
    # §17.710b — unified session memory (or legacy env + notes) per the valve.
    parts.extend(_render_memory_or_legacy(environment, operator_notes))
    # §17.771 (Phase 3) — evidence-backed commit: current, system-specific facts
    # so the recommendation isn't drawn from stale model memory (the audit's
    # "commit path has zero fresh research" gap). Decision kind only; "" no-ops.
    if research_block and research_block.strip():
        parts.append(research_block.strip())
    if conversation and conversation.strip():
        parts.append(conversation.strip())
    parts.append(f"## Operator's latest message\n{(latest_message or '').strip()}")
    parts.append(
        "Decide whether this step is now resolved (complete) or needs another "
        "round, and call resolve_or_continue."
    )
    user = "\n\n".join(parts)
    try:
        resp = await model_router.tool_call(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            [_DELIBERATE_TOOL],
            role=role,
            temperature=0.2,
            max_tokens=settings.assist_guide_max_tokens,
            tool_choice="auto",
        )
    except Exception as exc:  # network / provider error — fall back to plain commit
        logger.warning("assist_deliberate_decision_failed: %s", exc)
        return {"status": "error", "message": "", "decision_record": ""}
    args = None
    if resp and resp.success and resp.tool_calls:
        args = resp.tool_calls[0].arguments or {}
    if not args:
        logger.warning("assist_deliberate_decision_unparsed title=%r", title)
        return {"status": "error", "message": "", "decision_record": ""}
    status = args.get("status")
    if status not in ("needs_input", "resolved"):
        return {"status": "error", "message": "", "decision_record": ""}
    return {
        "status": status,
        "message": (args.get("message") or "").strip(),
        "decision_record": (args.get("decision_record") or "").strip(),
    }


# ── Natural-language turn classification (§17.626) ─────────────────────────
# When a chat has an ACTIVE assist session, plain text is an intent, not a new
# idea. This classifier maps the message to one of the assist verbs so the
# operator drives the flow by talking. Obvious verbs are matched deterministically
# in the pipeline (no LLM); this handles the substantive/ambiguous messages —
# principally telling "I did it, here's the output" (submit) from "how do I do
# this?" (question) from "it broke with X" (fix), using the current step as context.

ASSIST_INTENTS = (
    "advance", "skip", "submit", "fix", "finalize", "pause",
    "handoff", "status", "explain_plan", "set_env", "set_verbosity",
    "ask", "question", "note",
)

_CLASSIFY_TURN_TOOL = model_router.Tool(
    name="classify_turn",
    description=(
        "Classify what the operator wants to do next in an interactive, "
        "step-by-step assist session. They are currently on ONE specific step "
        "(given). Choose exactly one intent."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "intent": {
                "type": "string",
                "enum": list(ASSIST_INTENTS),
                "description": (
                    "advance = move on to the next step ('next', 'ok what's next', 'move on'). "
                    "skip = skip/pass on the current step. "
                    "submit = they DID the step or are reporting the result / pasting output / "
                    "stating the decision they made — record it and continue. "
                    "fix = they hit an error or something isn't working and want help recovering. "
                    "finalize = finish the whole job and see the compiled result ('show me the result', 'we're all done'). "
                    "pause = stop for now. "
                    "handoff = they want the ENGINE to do this step (or the rest) automatically for them "
                    "('you do it', 'run it for me', 'just handle the rest', 'automate this'). "
                    "status = they want their progress / where they are ('where am I', 'how many left', 'status'). "
                    "explain_plan = they want the whole plan / all the steps / the big picture ('what's the overall plan', 'show me all the steps'). "
                    "set_env = they're telling you about their machine/environment ('I'm on Ubuntu 24.04 with apt', 'my host IP is 10.0.0.5', 'I use bash'). "
                    "set_verbosity = they want more or less detail in the instructions ('explain more', 'be more detailed', 'just give me the commands', 'too verbose'). "
                    "ask = they want a real ANSWER or hands-on HELP with a task — not a re-rendering of the current step. Covers (a) a factual lookup ('what is X', 'latest version', 'is X safe', comparisons), (b) a project/design/planning question about their setup or another part of the plan ('which of my two machines should host WireGuard', 'how should the VLANs be laid out', 'do I need X for Y'), AND (c) a PRACTICAL HOW-TO they need help accomplishing — 'how do I connect the Proxmox server to my laptop', 'how do I set up X', 'help me get Y talking to Z', 'how to configure/connect/install W'. In every case a researched, project-aware answer with the actual steps helps more than re-showing the current step. If they want to DO something, need help, or want a real answer, it is ask — PIVOT and help them, even when it's a sub-task or a task other than the current step. "
                    "question = they want to clarify or ADJUST the WORDING of the CURRENT step as shown — what a part of it means, redo THIS step for a different OS, more detail on one bullet. Use this ONLY when they're asking about the step's own instructions in front of them. A how-to, a request for help DOING something, or a question about the wider project / a different task is ask, NOT question. Do NOT default here for how-to or help requests. "
                    "note = they are RECORDING a new requirement, constraint, preference, or decision to remember for the rest of the project — not asking a question and not reporting they did the current step ('also, I want a DMZ', 'remember I only have 2 NICs', 'note: everything must survive a reboot', 'from now on use 10.x addresses', 'add a backup step later'). These are additions to keep, not the current step's evidence. When in doubt between note and submit: if it states a fact/wish to carry FORWARD rather than the OUTCOME of the current step, it is note."
                ),
            },
            "evidence": {
                "type": "string",
                "description": (
                    "When intent=submit: the operator's result to record for the "
                    "step (their pasted output, or a short restatement of the "
                    "decision/action they reported). Omit otherwise."
                ),
            },
            "error_text": {
                "type": "string",
                "description": (
                    "When intent=fix: the error or problem they described, as "
                    "concretely as they gave it. Omit otherwise."
                ),
            },
            "query": {
                "type": "string",
                "description": (
                    "When intent=ask: the factual question to research, phrased "
                    "as a clear standalone query. Omit otherwise."
                ),
            },
            "note_text": {
                "type": "string",
                "description": (
                    "When intent=note: the requirement / constraint / preference "
                    "/ decision to remember, as a short standalone statement "
                    "(e.g. 'wants a DMZ segment', 'only 2 physical NICs "
                    "available', 'all VMs must survive a host reboot'). Omit otherwise."
                ),
            },
            "note_kind": {
                "type": "string",
                "enum": ["addition", "constraint", "preference", "decision", "note"],
                "description": (
                    "When intent=note: how to tag it — addition (a new thing to "
                    "include), constraint (a hard limit), preference (a soft "
                    "want), decision (a choice already made), or note (generic). "
                    "Omit otherwise."
                ),
            },
        },
        "required": ["intent"],
    },
)

_CLASSIFY_SYSTEM = (
    "You route messages in a hands-on assist session where a human operator is "
    "working through a plan ONE step at a time, with the engine as co-pilot. "
    "Given the current step and the operator's message, decide what they want.\n\n"
    "Key distinctions:\n"
    "- STATES a result/decision ('I picked ZFS', 'done, 0 errors', pasted output) → submit\n"
    "- reports a FAILURE ('it errored with…', 'not working', 'command not found') → fix\n"
    "- wants the ENGINE to do the work ('you do this', 'run it for me', 'handle the rest') → handoff\n"
    "- wants an ANSWER or HANDS-ON HELP with a task → ask. This covers a factual "
    "lookup ('difference between ZFS and LVM', 'latest Proxmox version', 'is ZFS "
    "safe on non-ECC'), a project/design question about THEIR setup or another part "
    "of the plan ('which of my two machines should host WireGuard', 'how should I "
    "lay out the VLANs', 'do I need a separate NIC'), AND a practical HOW-TO they "
    "need help doing ('how do I connect the Proxmox server to my laptop', 'how do I "
    "set up X', 'help me get Y talking to Z', 'how to configure/connect/install "
    "W'). If they want a real answer or help DOING something, it is ask — PIVOT and "
    "help, even for a sub-task or a task other than the current step.\n"
    "- wants to CLARIFY/ADJUST the WORDING of the CURRENT step as shown ('what does "
    "part 2 mean', 'redo this one for macOS', 'more detail on the third bullet') → "
    "question. ONLY when they're asking about the step's own instructions in front "
    "of them. A how-to, a request for help, or a question about a different task is "
    "ask, NOT question — do not default here for how-to/help.\n"
    "- tells you about their MACHINE ('I'm on Ubuntu 24.04', 'IP is 10.0.0.5') → set_env\n"
    "- RECORDS a new requirement/constraint/preference/decision to carry forward "
    "for the rest of the project, not tied to finishing the current step ('also I "
    "want a DMZ', 'remember I only have 2 NICs', 'from now on use 10.x') → note. "
    "Distinguish from submit: note carries a fact/wish FORWARD; submit reports the "
    "current step's OUTCOME.\n"
    "Call classify_turn exactly once."
)


_CLASSIFY_DECISION_HINT = (
    "\n\nTHIS STEP IS A DECISION (its deliverable is a CHOICE the operator "
    "makes). Treat the operator MAKING or CONFIRMING that choice as submit: "
    "picking an option, stating a count / approach / value ('3 vlans', 'go with "
    "ZFS'), OR confirming a proposal you offered ('looks good', 'yes', 'that "
    "works', 'go with that', 'perfect') → submit. Only route to ask when they "
    "want a real answer to a QUESTION (e.g. 'what's the difference between the "
    "options', 'what do you recommend and why') rather than stating their pick."
)


@tagged_calls("assist.turn.classify")  # §17.2197
async def classify_turn(
    *, message: str, title: str, task_prompt: str, tool: str,
    role: str | None = None, conversation: str | None = None,
    is_decision: bool = False,
) -> dict:
    """Classify an operator's plain-language turn into an assist intent.

    Returns ``{"intent": <one of ASSIST_INTENTS>, "evidence": str,
    "error_text": str, "query": str}``. Fail-soft: on any model/parse error
    returns ``intent='question'`` so a flaky classifier degrades to the guide/
    refine behavior rather than misfiring a submit/skip/handoff.

    §17.689 — ``is_decision`` biases a made/confirmed CHOICE toward ``submit`` so
    it reaches the server-side decision-deliberation path (which assembles the
    concrete artifact across turns) instead of being read as a bare question.

    §17.687 — ``conversation`` (the recent back-and-forth) lets the classifier
    resolve a message whose intent depends on what was JUST said ("yes, that
    one", "tell me more about the program you suggested") — anaphora it cannot
    read from the current step alone."""
    role = role or settings.assist_classify_model_role
    fallback = {"intent": "question", "evidence": "", "error_text": "", "query": "",
                "note_text": "", "note_kind": "note"}
    convo_block = (
        f"{conversation.strip()}\n\n" if (conversation or "").strip() else ""
    )
    user = (
        f"Current step: {title}\n\n"
        f"What the step asks:\n{(task_prompt or '')[:1500]}\n\n"
        f"Tool for this step: {tool or 'LLM'}\n\n"
        f"{convo_block}"
        f"Operator's message:\n{message[:2000]}\n\n"
        "Call classify_turn."
    )
    system = _CLASSIFY_SYSTEM + (_CLASSIFY_DECISION_HINT if is_decision else "")
    try:
        resp = await model_router.tool_call(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            [_CLASSIFY_TURN_TOOL],
            role=role,
            temperature=0.0,
            max_tokens=512,
            tool_choice="auto",
        )
    except Exception as exc:  # network / provider error — never block the turn
        logger.warning("assist_classify_turn_failed: %s", exc)
        return fallback
    if not resp.success or not resp.tool_calls:
        return fallback
    args = resp.tool_calls[0].arguments or {}
    intent = args.get("intent")
    if intent not in ASSIST_INTENTS:
        return fallback
    note_kind = (args.get("note_kind") or "note").strip()
    return {
        "intent": intent,
        "evidence": (args.get("evidence") or "").strip(),
        "error_text": (args.get("error_text") or "").strip(),
        "query": (args.get("query") or "").strip(),
        "note_text": (args.get("note_text") or "").strip(),
        "note_kind": note_kind if note_kind in
        ("addition", "constraint", "preference", "decision", "note") else "note",
    }


# ── Auto-learn substitutions (§17.490 — concrete values from evidence) ─────








# ── Session facts ledger (§17.709 — durable observed system state) ──────────

_RECORD_FACTS_TOOL = model_router.Tool(
    name="record_facts",
    description=(
        "Record durable FACTS about the operator's ACTUAL system, observed in "
        "the command output they pasted, that LATER steps must know."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "facts": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Short, standalone factual statements about the operator's "
                    "REAL system — e.g. 'Existing Proxmox VE 9.2.6 (not a fresh "
                    "install)', 'Network: vmbr0 = 192.168.50.156/24, gw "
                    "192.168.50.1', 'Two ZFS pools: rpool, tank'. Rules: (1) only "
                    "state what the output actually shows; NEVER guess. (2) If a "
                    "command ERRORED or returned empty because a service was down "
                    "(e.g. 'Connection refused', 'command not found'), record that "
                    "the state is UNKNOWN/unverified — do NOT record 'none' or "
                    "'fresh' from a failed check. (3) Prefer facts about existing "
                    "software/versions, users, VMs/containers, storage/pools, and "
                    "network config. Return [] if the output shows nothing durable."
                ),
            },
            "superseded_facts": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "§17.725 — KNOWN facts (from the provided list) that this "
                    "output DIRECTLY CONTRADICTS, echoed VERBATIM, character for "
                    "character. Only a real conflict counts (the output shows the "
                    "opposite / a different value for the same thing). A "
                    "refinement, an addition, or a fact the output is silent on "
                    "is NOT superseded. Return [] when unsure."
                ),
            },
        },
        "required": ["facts"],
    },
)

_FACTS_SYSTEM = (
    "You extract durable facts about a human operator's ACTUAL system AND what "
    "they are BUILDING from the command output they pasted, so later steps ground "
    "on reality instead of assuming. Report only what the output shows; never "
    "guess.\n"
    "CAPTURE, specifically:\n"
    "- The BUILD SPEC the operator just created or configured — the concrete "
    "values that define their setup: names (VM/container/host/service names), "
    "resource allocations (RAM, cores, disk sizes), storage/pool choices, network "
    "(bridges, NICs, IPs, gateways, DNS), device assignments (PCI passthrough IDs, "
    "GPUs), OS/image/ISO and version choices, ports, users. E.g. a `qm create` "
    "that succeeds is the fact 'VM 100 (AI-VM) created: 4GB RAM, 2 cores, q35/OVMF, "
    "32G disk on local-lvm, NIC e1000 on DeFruscioBridge, ISO ubuntu-26.04, agent "
    "on'. These are the MOST important facts to keep — they are the operator's "
    "personal build.\n"
    "- Observed system STATE and blockers (what exists, what failed).\n"
    "PARTIAL ERRORS: a trailing or single error does NOT invalidate the parts that "
    "SUCCEEDED — capture the successful configuration AND, separately, record the "
    "error as its own fact (e.g. 'the `qm create` ran but `-bash: scsi0: command "
    "not found` — the boot-order `;` was unescaped so --agent/--boot may be "
    "incomplete'). Only treat an aspect as UNKNOWN when the check for THAT aspect "
    "errored or was blank — never infer a 'fresh'/'empty' system from a failure.\n"
    "If a KNOWN fact list is provided and this output directly contradicts one of "
    "those facts, echo that known fact VERBATIM in superseded_facts so the ledger "
    "can retract it — but only for a real conflict, never for an addition or "
    "refinement. Call record_facts exactly once."
)


def _match_superseded(raw: object, known_facts: list[str] | None) -> list[str]:
    """§17.725 — filter a model's ``superseded_facts`` echo down to entries that
    actually exist in the known ledger (normalized case/whitespace match),
    returning the LEDGER's spelling so retraction is an exact removal. A cap of
    5 bounds the damage a hallucinating model could do in one call."""
    if not raw or not isinstance(raw, list) or not known_facts:
        return []
    by_norm = {str(k).strip().lower(): str(k) for k in known_facts}
    out: list[str] = []
    for s in raw:
        hit = by_norm.get(str(s).strip().lower())
        if hit and hit not in out:
            out.append(hit)
        if len(out) >= 5:
            break
    return out


def _facts_evidence_view(evidence: str) -> str:
    """§17.1159 — the scribe reads command → output PAIRS when the paste has
    prompts (a typed command is not a fact about the system; its output is),
    the raw tail otherwise."""
    try:
        from app.modules import assist_paste as _ap
        p = _ap.parse_paste(evidence)
        if p.entries:
            return ("(parsed: each command, then what it printed — distil facts from the OUTPUTS)\n"
                    + _ap.render_pairs(p, max_chars=5500))
    except Exception as exc:   # §17.3290 — the raw tail is the documented fallback
        from app.utils.best_effort import note_swallowed
        note_swallowed("assist_facts_paste_unparsed", exc, log=logger)
    return tail_keep(evidence)


@tagged_calls("assist.memory.distill_facts")
async def distill_facts(
    *, evidence: str, title: str = "", task_prompt: str = "",
    known_facts: list[str] | None = None, role: str = "model_general",
) -> dict:
    """§17.709 — distill durable facts about the operator's real system from
    their pasted evidence: ``{"facts": [str], "superseded": [str]}``.
    Reasoning/extraction task → ``model_general`` (NOT the verifier; cf.
    §17.677). Fail-soft → empty dict shape. Bounds each fact's length so a
    runaway model can't bloat the ledger. §17.725: when ``known_facts`` is
    given, the model may echo (verbatim) the known facts this output directly
    contradicts; ``superseded`` returns only echoes that match the ledger."""
    empty = {"facts": [], "superseded": []}
    if not (evidence or "").strip():
        return empty
    known_block = ""
    if known_facts:
        known_block = (
            "KNOWN FACTS (already in the ledger — do not repeat; if this output "
            "DIRECTLY CONTRADICTS one, echo it verbatim in superseded_facts):\n"
            + "\n".join(f"- {k}" for k in known_facts) + "\n\n"
        )
    user_msg = (
        (f"STEP: {title}\n" if title else "")
        + (f"TASK: {task_prompt}\n\n" if task_prompt else "\n")
        + known_block
        + f"Operator output:\n{_facts_evidence_view(evidence)}\n\nCall record_facts."
    )
    # §17.749 — model_general (deepseek-v4-pro) is a THINKING model: at
    # max_tokens=1024 it spends the whole budget reasoning and returns an EMPTY
    # tool call (§17.465/583/727), so fact capture intermittently recorded
    # NOTHING — a rich `qm create` submit distilled to zero facts, and the
    # operator's build spec never reached the ledger. Give it the 8192 floor
    # big-prompt tool calls need, and RE-DRAW when the model fails to call the
    # tool at all (an empty-content flake) rather than losing the facts silently.
    args = None
    for _draw in range(3):
        try:
            resp = await model_router.tool_call(
                messages=[
                    {"role": "system", "content": _FACTS_SYSTEM},
                    {"role": "user", "content": user_msg},
                ],
                tools=[_RECORD_FACTS_TOOL],
                role=role,
                temperature=0.0,
                tool_choice="auto",
                max_tokens=8192,
            )
        except Exception as exc:
            logger.warning("assist_distill_facts_failed: %s", exc)
            return empty
        args = read_tool_args(resp)
        if args is not None:  # the model made the tool call (facts may be [])
            break
        logger.info("assist_distill_facts_empty_redraw draw=%d/3", _draw + 1)
    raw = (args or {}).get("facts") or []
    if not isinstance(raw, list):
        return empty
    out: list[str] = []
    for f in raw:
        t = str(f).strip()
        if t:
            out.append(t[:300])
    return {
        "facts": out,
        "superseded": _match_superseded((args or {}).get("superseded_facts"), known_facts),
    }


# ── Per-step progress recap (§17.738 — stay coherent over a long step) ──────

_STEP_RECAP_SYSTEM = (
    "You keep a running recap of ONE step of a hands-on build, so the assistant "
    "and the operator don't lose the thread over a long back-and-forth. You are "
    "given the step's goal and the full transcript of work on it (operator "
    "messages + the assistant's replies). Write a SHORT recap with these labels, "
    "omitting any that are empty:\n"
    "GOAL: one line — what this step must achieve (its done-condition).\n"
    "DONE: sub-tasks already resolved in this step (bullet fragments).\n"
    "OPEN: what's still blocking / not yet working (bullet fragments) — be "
    "specific about the CURRENT blocker.\n"
    "CONSTRAINTS: hard limits on HOW we can proceed that later steps MUST respect "
    "— e.g. no copy-paste in this console, the guest agent is unavailable, "
    "GUI-only, offline-only, a login the operator doesn't have — PLUS approaches "
    "already tried and RULED OUT (don't retry them). One short fragment each; "
    "omit if there are none.\n"
    "NEXT: one line — the single most immediate action to take now, stated as an "
    "OBJECTIVE in plain words: WHAT to achieve and WHY, NOT the specific command "
    "to run. Describe the goal of the action (e.g. 'change VM 100's network card "
    "to the Intel E1000 model so the installer detects it, then restart the "
    "installer'), never a literal shell command line (do NOT write 'run "
    "`qm set …`'). A later step chooses the easiest TOOL for this objective — "
    "often a GUI — so the recap must stay tool-neutral and not bias it toward the "
    "CLI. Omit only if the step is fully done.\n"
    "CONTEXT: key state that's easy to lose — especially WHICH machine the next "
    "commands run on (host vs the VM/guest), IPs, filenames, and values already "
    "chosen.\n"
    "You may also be given the operator's recorded CONSTRAINTS/DECISIONS and "
    "observed system FACTS (from earlier steps / the durable ledger). Fold a hard "
    "limit or ruled-out approach into CONSTRAINTS, and durable system state (build "
    "spec, versions, IPs, what already exists) into CONTEXT — even if this step's "
    "transcript did not repeat it. But DONE/OPEN/NEXT still come ONLY from the "
    "transcript: a stated constraint or a system fact is NOT completed work, so "
    "never turn one into a DONE item or invent progress from it.\n"
    "Ground in the transcript (plus those recorded constraints/facts); never invent "
    "progress. Be terse (a compact status board, not prose). For OPEN and NEXT, "
    "describe blockers and "
    "objectives in tool-neutral plain words — the exact shell commands live in "
    "the transcript, not here; do NOT copy command lines into the recap (that "
    "would wrongly anchor the next answer to the CLI when a GUI is easier). If "
    "almost nothing has happened yet, a one-line GOAL is enough."
)


async def summarize_step_progress(
    *, title: str, transcript: str, role: str = "model_general",
    facts_block: str = "", notes_block: str = "",
) -> str:
    """§17.738 — a compact running recap of one step from its full transcript,
    so fix/guide/research stay on-thread over a long troubleshooting marathon
    (the 6-turn window loses it). Reasoning task → ``model_general``. Fail-soft
    → "" so callers thread it unconditionally.

    §17.752 — ``facts_block``/``notes_block`` (the durable ledgers) let the recap
    ground its CONSTRAINTS/CONTEXT in what the operator stated on EARLIER steps and
    in observed system facts, not just this node's transcript; DONE/OPEN/NEXT stay
    transcript-derived (see ``_STEP_RECAP_SYSTEM``)."""
    if not (transcript or "").strip():
        return ""
    ledger = ""
    if (notes_block or "").strip():
        ledger += f"\nOperator's recorded constraints/decisions:\n{notes_block.strip()}\n"
    if (facts_block or "").strip():
        ledger += f"\n{facts_block.strip()}\n"
    try:
        resp = await chat_until_nonempty(
            model_router.chat,
            [
                {"role": "system", "content": _STEP_RECAP_SYSTEM},
                {"role": "user", "content": (
                    f"Step goal: {title}\n"
                    f"{ledger}\n"
                    f"Transcript of work on this step (oldest first):\n{transcript[:12000]}\n\n"
                    "Write the recap."
                )},
            ],
            {"role": role},
            temperature=0.1,
            max_tokens=2048,   # thinking model clears reasoning before the recap
            draws=2,
            label="assist_step_recap",
            think_off_rescue=True,  # §17.876
        )
    except Exception as exc:
        logger.warning("assist_summarize_step_progress_failed: %s", exc)
        return ""
    if resp and resp.success:
        return (resp.text or "").strip()[:2000]
    return ""




# ── §17.753 — the cross-step "living project recap" (§17.679) ───────────────
# The per-step recap above keeps ONE step coherent; the job digest (§17.650) dumps
# raw done-node outputs. This distills a compact, EVOLVING whole-project state board
# so guidance/pivot on step N reason with the arc — what earlier steps decided, what
# remains, cross-step constraints — instead of a single-node view or a raw dump.

_PROJECT_RECAP_SYSTEM = (
    "You keep a running recap of a WHOLE multi-step build, so the assistant and the "
    "operator never lose the arc across steps. You are given the project goal, the "
    "list of plan steps with their status (done / in-progress / pending / skipped) "
    "and a short summary of what each DONE step produced, plus the operator's "
    "recorded decisions/constraints and observed system facts. Write a SHORT "
    "whole-project state board with these labels, omitting any that are empty:\n"
    "GOAL: one line — the overall deliverable.\n"
    "DONE: what has been ACCOMPLISHED across steps, phase-level (not raw output) — "
    "bullet fragments.\n"
    "IN PROGRESS: the step(s) currently being worked, one fragment each.\n"
    "REMAINING: what still lies ahead, terse — the shape of the rest, not every "
    "step verbatim.\n"
    "DECISIONS: choices already locked in that later steps must stay consistent "
    "with (from the operator's decisions + what done steps established) — bullet "
    "fragments.\n"
    "CONSTRAINTS: hard limits that span the project (from the operator's stated "
    "constraints / preferences / ruled-out approaches). One fragment each.\n"
    "SYSTEM: durable facts about the operator's ACTUAL system (build spec, versions, "
    "hosts/IPs, what already exists) — ground on these; never assume a fresh/empty "
    "system.\n"
    "Ground ONLY in the given step statuses, done-step summaries, and the operator's "
    "decisions/constraints/facts; NEVER invent completion — a step is DONE only if "
    "its status says so. Be terse (a status board, not prose). Stay tool-neutral: "
    "describe WHAT each step achieved, not the specific commands. If almost nothing "
    "has happened yet, a one-line GOAL is enough."
)


async def summarize_project_progress(
    *, goal: str, nodes_block: str, facts_block: str = "", notes_block: str = "",
    role: str = "model_general",
) -> str:
    """§17.753 — a compact running recap of the WHOLE project from its step
    statuses + done-step summaries + the durable ledgers. Reasoning task →
    ``model_general``. Fail-soft → "" so callers thread it unconditionally."""
    if not (nodes_block or "").strip():
        return ""
    ledger = ""
    if (notes_block or "").strip():
        ledger += f"\nOperator's recorded decisions/constraints:\n{notes_block.strip()}\n"
    if (facts_block or "").strip():
        ledger += f"\n{facts_block.strip()}\n"
    try:
        resp = await chat_until_nonempty(
            model_router.chat,
            [
                {"role": "system", "content": _PROJECT_RECAP_SYSTEM},
                {"role": "user", "content": (
                    f"Project goal: {goal or '(untitled)'}\n"
                    f"{ledger}\n"
                    f"Plan steps (status + what each DONE step produced):\n{nodes_block[:12000]}\n\n"
                    "Write the whole-project state board."
                )},
            ],
            {"role": role},
            temperature=0.1,
            max_tokens=2048,   # thinking model clears reasoning before the board
            draws=2,
            label="assist_project_recap",
            think_off_rescue=True,  # §17.876
        )
    except Exception as exc:
        logger.warning("assist_summarize_project_progress_failed: %s", exc)
        return ""
    if resp and resp.success:
        return (resp.text or "").strip()[:2500]
    return ""




# ── Operator-facing status panel + "do this next" callout (§17.741) ─────────
# The §17.738 recap above already distills a compact GOAL/DONE/OPEN/NEXT/CONTEXT
# status board — but only into the MODEL's prompt. These helpers turn it into a
# visible "📍 Where we are" panel the operator sees above each walkthrough, so a
# long problem-solving step reads as tracked rather than lost, and mandate a
# leading "👉 Do this next" section so the single immediate action draws the eye.









# ── Draft an inserted step (§17.736 — turn a foundational gap into a step) ──

_DRAFT_STEP_TOOL = model_router.Tool(
    name="draft_step",
    description=(
        "Draft ONE new plan step from the operator's request to add work the "
        "plan doesn't cover (e.g. a setup task a later step depends on)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": (
                    "A short imperative step title, e.g. 'Configure the VM's "
                    "network for internet access'. No numbering."
                ),
            },
            "description": {
                "type": "string",
                "description": (
                    "1-3 sentences stating the step's concrete GOAL and how it's "
                    "confirmed done (the deliverable), grounded in the project "
                    "context. No command list — the walkthrough is generated "
                    "separately."
                ),
            },
        },
        "required": ["title", "description"],
    },
)

_DRAFT_STEP_SYSTEM = (
    "You turn an operator's request into ONE concrete plan step for a "
    "human-in-the-loop build. Use the project context (its hosts, addresses, "
    "decisions) so the step is specific to THIS system, not generic. The step "
    "should be the smallest coherent unit that resolves the operator's need "
    "(e.g. 'Configure the VM's network for internet access', with a clear "
    "done-condition like 'the VM can ping an external host'). Call draft_step "
    "exactly once."
)


_DRAFT_STEPS_TOOL = model_router.Tool(
    name="draft_steps",
    description=(
        "Draft the new plan step(s) the operator asked to add: one step per "
        "distinct task, in the order they should be done. Usually ONE step; "
        "several only when the proposal names several distinct fixes."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "minItems": 1,
                "maxItems": 4,
                "items": {
                    "type": "object",
                    "properties": {
                        "title": _DRAFT_STEP_TOOL.input_schema["properties"]["title"],
                        "description": _DRAFT_STEP_TOOL.input_schema["properties"]["description"],
                    },
                    "required": ["title", "description"],
                },
            },
        },
        "required": ["steps"],
    },
)

_DRAFT_STEPS_SYSTEM = (
    "You turn an operator's request into concrete plan step(s) for a "
    "human-in-the-loop build. Use the project context (its hosts, addresses, "
    "decisions) so each step is specific to THIS system, not generic. Each step "
    "is the smallest coherent unit that resolves one need, with a clear "
    "done-condition (e.g. 'Configure the VM's network for internet access' — "
    "done when the VM can ping an external host).\n\n"
    "When an ENGINE PROPOSAL is supplied, it is the engine's own previous "
    "answer, whose '## Needs its own step' section proposed the work. If the "
    "operator's request is a bare reference ('add a step for this', 'add "
    "them'), draft EXACTLY the proposed work: one step per distinct item the "
    "proposal names (its diagnosis / summary supplies the specifics — hosts, "
    "container IDs, file paths, the failing thing), in the order they should "
    "be done, and nothing else. If the operator names a specific task, draft "
    "that task (the proposal is context only). A title must name the work "
    "itself — never echo the request phrase. Call draft_steps exactly once."
)

_NEEDS_OWN_STEP_HEADING_RE = re.compile(r"(?im)^\s*#{2,4}\s*needs\s+its\s+own\s+step\b[^\n]*$")
_NEXT_HEADING_RE = re.compile(r"(?m)^\s*#{1,4}\s+\S")
_PROPOSAL_ITEM_RE = re.compile(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+(.+?)\s*$")


def extract_needs_own_step(content: str) -> str | None:
    """§17.1053 — the body of an answer's `## Needs its own step` section (the
    §17.736 proposal the engine makes in a fix), or None when there is none."""
    if not content:
        return None
    m = _NEEDS_OWN_STEP_HEADING_RE.search(content)
    if not m:
        return None
    rest = content[m.end():]
    n = _NEXT_HEADING_RE.search(rest)
    body = (rest[: n.start()] if n else rest).strip()
    return body or None


def proposal_excerpt(content: str, *, limit: int = 3500) -> str:
    """§17.1053 — the engine's previous answer, bounded for the drafter, always
    keeping its `## Needs its own step` section whole: that section often
    refers back to items enumerated earlier in the answer ("each of these
    three failures"), so the drafter needs both."""
    c = (content or "").strip()
    if len(c) <= limit:
        return c
    section = extract_needs_own_step(c) or ""
    head = c[: max(400, limit - len(section) - 40)]
    return f"{head}\n\n[…]\n\n## Needs its own step\n{section}".strip()


# A title that is ABOUT adding a step rather than naming work — the proposal's
# own instruction sentence ("…needs a dedicated fix step. Reply 'add a step for
# this'…") must never become a node title any more than the phrase itself.
_META_TITLE_RE = re.compile(
    r"\breply\b|\bthe engine will\b|\bneeds?\s+(?:its\s+own|a\s+dedicated|a\s+separate|a\s+proper)\s+(?:fix\s+)?step",
    re.I,
)


def _items(text_: str, *, bold_only: bool = False) -> list[dict]:
    out: list[dict] = []
    for m in _PROPOSAL_ITEM_RE.finditer(text_ or ""):
        raw = m.group(1).strip()
        if bold_only and not raw.startswith("**"):
            continue
        line = re.sub(r"[*`_]+", "", raw).strip()
        if not line:
            continue
        title = re.split(r"\s+[—–-]\s+|:\s+", line, maxsplit=1)[0].strip()
        if len(title) < 4 or _META_TITLE_RE.search(title):
            continue
        out.append({"title": title[:120], "description": line[:600]})
        if len(out) >= 4:
            break
    return out


def _steps_from_proposal_text(section: str, whole: str | None = None) -> list[dict]:
    """Deterministic fallback when the drafter is unavailable: one step per
    bullet / numbered item of the proposal section; else the bold-led items
    the answer enumerated elsewhere ("1. **GPU driver mismatch** in VM 110 —
    …", which the section refers back to); else the section's first sentence
    when it names work rather than instructing the operator."""
    out = _items(section)
    if out:
        return out
    if whole:
        out = _items(whole, bold_only=True)
        if out:
            return out
    flat = re.sub(r"[*`_]+", "", (section or "")).strip()
    first = re.split(r"(?<=[.!?])\s+", flat, maxsplit=1)[0].strip() if flat else ""
    if len(first) >= 4 and not _META_TITLE_RE.search(first):
        return [{"title": first[:120], "description": flat[:600]}]
    return []


def _clean_drafted(raw, *, request: str) -> list[dict]:
    """Normalise a draft_steps / draft_step tool payload to a list, dropping
    any step whose title is itself an add-step phrase (the ADD6 shape) or
    empty — the output-side gate of §17.1053."""
    from app.modules import assist_policy
    items: list = []
    if isinstance(raw, dict):
        if isinstance(raw.get("steps"), list):
            items = raw["steps"]
        elif raw.get("title"):
            items = [raw]
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()[:120]
        desc = str(it.get("description") or "").strip()[:600]
        if len(title) < 4 or assist_policy.is_bare_add_step_request(title) \
                or _META_TITLE_RE.search(title):
            logger.warning("assist_draft_step_dropped_bare_title title=%r request=%r",
                           title, (request or "")[:80])
            continue
        out.append({"title": title, "description": desc or title})
        if len(out) >= 4:
            break
    return out


async def draft_steps(
    *, request: str, job_context: str | None = None, proposal: str | None = None,
    role: str = "model_general",
) -> list[dict]:
    """§17.736/§17.1053 — draft ``[{title, description}, …]`` for the step(s)
    the operator asked to add.

    ``proposal`` is the engine's previous answer when the operator is accepting
    a step it proposed (`## Needs its own step`). The live defect this closes:
    ``draft_step`` saw only the operator's words, so "add a step for this" —
    the exact phrase the engine tells operators to reply — drafted a step
    titled "add a step for this" (ADD6, 2026-09-11), and a proposal naming
    three fixes (T37, 2026-09-13) told the operator to repeat the phrase three
    times. Fail-soft on the model: falls back to the proposal's own items, then
    to the request text; a BARE request with no proposal yields [] — the
    caller refuses to insert a placeholder.
    """
    from app.modules import assist_policy
    req = (request or "").strip()
    prop = (proposal or "").strip()
    bare = assist_policy.is_bare_add_step_request(req)
    if not req and not prop:
        return []
    if bare and not prop:
        return []

    def _fallback() -> list[dict]:
        if prop:
            section = extract_needs_own_step(prop) or prop
            got = _steps_from_proposal_text(section, prop)
            if got:
                return _clean_drafted({"steps": got}, request=req)
        if req and not bare:
            return [{"title": req[:80], "description": req[:400]}]
        return []

    user_parts: list[str] = []
    if (job_context or "").strip():
        user_parts.append(job_context.strip())
    if prop:
        user_parts.append(
            "ENGINE PROPOSAL (the engine's previous answer; its '## Needs its own "
            "step' section names the work to add):\n" + proposal_excerpt(prop)
        )
    user_parts.append(
        "Operator's request for the new step(s):\n"
        + (req[:1000] if req else "(accepted the proposal)")
        + ("\n(This is a bare reference — draft exactly the proposed step(s).)"
           if bare else "")
        + "\n\nCall draft_steps."
    )
    try:
        resp = await model_router.tool_call(
            messages=[
                {"role": "system", "content": _DRAFT_STEPS_SYSTEM},
                {"role": "user", "content": "\n\n".join(user_parts)},
            ],
            tools=[_DRAFT_STEPS_TOOL],
            role=role,
            temperature=0.1,
            tool_choice="auto",
            max_tokens=1536,
            require_nonempty="steps",
        )
    except Exception as exc:
        logger.warning("assist_draft_step_failed: %s", exc)
        return _fallback()
    steps = _clean_drafted(read_tool_args(resp) or {}, request=req)
    return steps or _fallback()


async def draft_step(
    *, request: str, job_context: str | None = None, role: str = "model_general",
) -> dict:
    """§17.736 — draft ``{title, description}`` for ONE step from an explicit
    request. Thin wrapper over ``draft_steps`` kept for callers that want a
    single step; fail-soft to a title/description derived from the raw request
    so the insert still succeeds."""
    req = (request or "").strip()
    fallback = {
        "title": (req[:80] or "Additional setup step"),
        "description": req[:400] or "Operator-requested step added mid-assist.",
    }
    if not req:
        return fallback
    steps = await draft_steps(request=req, job_context=job_context, role=role)
    return steps[0] if steps else fallback


# ── Ledger consolidation (§17.727 — merge redundant same-truth facts) ───────

_CONSOLIDATE_TOOL = model_router.Tool(
    name="propose_fact_merges",
    description=(
        "Propose merges of REDUNDANT facts in a system-state ledger: groups of "
        "entries that state the same truth about the same subject, each with "
        "one replacement sentence carrying ALL their distinct details."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "merges": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "replaces": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": (
                                "Indices (from the numbered list) of 2 or more "
                                "facts that state the SAME truth about the SAME "
                                "subject. Never group facts about different "
                                "subjects, and never group facts that add "
                                "distinct information unless the replacement "
                                "sentence carries every detail."
                            ),
                        },
                        "text": {
                            "type": "string",
                            "description": (
                                "ONE replacement sentence containing ALL the "
                                "distinct details from the group — nothing "
                                "dropped, nothing invented."
                            ),
                        },
                    },
                    "required": ["replaces", "text"],
                },
                "description": (
                    "Only clearly-redundant groups. A fact that is unsure, "
                    "unique, or only loosely related stays UNGROUPED (omit it "
                    "entirely — ungrouped facts are kept as-is). Return [] when "
                    "nothing is clearly redundant."
                ),
            }
        },
        "required": ["merges"],
    },
)

_CONSOLIDATE_SYSTEM = (
    "You tidy a ledger of observed facts about a human operator's real system. "
    "Multiple entries often state the SAME truth with different wording or "
    "detail level (e.g. the same storage pool described three ways). Propose "
    "merge groups: each group lists the indices of clearly-redundant entries "
    "plus ONE replacement sentence that preserves EVERY distinct detail from "
    "the group (sizes, versions, addresses, names, states). Rules: never merge "
    "entries about different subjects; never drop a detail; never invent one; "
    "an entry you are not sure about stays ungrouped (it is kept as-is). "
    "Conflicting entries are NOT redundant — leave conflicts ungrouped. Call "
    "propose_fact_merges exactly once."
)


@tagged_calls("assist.memory.consolidate_facts")
async def consolidate_facts(
    facts: list[str], *, role: str = "model_general",
) -> list[dict]:
    """§17.727 — propose merges of redundant ledger facts. Returns validated
    groups ``[{"replaces": [fact-text, …], "text": merged}]`` (indices resolved
    to the ledger's texts so the caller can apply by VALUE, robust to a ledger
    that changed while the model was thinking). Validation is strict — out-of-
    range/duplicate indices dropped, groups need ≥2 distinct members, no fact
    in two groups, replacement text bounded — and fail-soft → []."""
    if not facts or len(facts) < 2:
        return []
    numbered = "\n".join(f"[{i}] {f}" for i, f in enumerate(facts))
    try:
        resp = await model_router.tool_call(
            messages=[
                {"role": "system", "content": _CONSOLIDATE_SYSTEM},
                {"role": "user", "content": (
                    f"Ledger:\n{numbered}\n\nCall propose_fact_merges."
                )},
            ],
            tools=[_CONSOLIDATE_TOOL],
            role=role,
            temperature=0.0,
            tool_choice="auto",
            # A thinking model_general spends output tokens on reasoning BEFORE
            # the tool call, and a 37-fact ledger is a big prompt — 2048 starved
            # every draw into tool_call_empty_redraw (same pitfall as §17.583 /
            # the qwen3.5 empty-content lesson). Be generous here; this call is
            # rare (debounced, threshold-gated).
            max_tokens=8192,
        )
    except Exception as exc:
        logger.warning("assist_consolidate_facts_failed: %s", exc)
        return []
    args = read_tool_args(resp)
    raw = (args or {}).get("merges") or []
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    used: set[int] = set()
    for m in raw:
        if not isinstance(m, dict):
            continue
        text_ = str(m.get("text") or "").strip()
        if not text_:
            continue
        idxs: list[int] = []
        for i in (m.get("replaces") or []):
            try:
                i = int(i)
            except (TypeError, ValueError):
                continue
            if 0 <= i < len(facts) and i not in used and i not in idxs:
                idxs.append(i)
        if len(idxs) < 2:
            continue  # a "merge" of one is a rewrite — not allowed
        if len(text_) > 600:
            # A replacement that long can't be truncated without losing the
            # details it exists to preserve — skip the group (originals kept).
            continue
        used.update(idxs)
        out.append({"replaces": [facts[i] for i in idxs], "text": text_})
    return out


# ── Unconditional per-turn derive (§17.715 — review + log EVERY message) ────

_RECORD_TURN_MEMORY_TOOL = model_router.Tool(
    name="record_turn_memory",
    description=(
        "Log any DURABLE, plan-relevant information the operator stated in this "
        "one message, so later steps retain it. Two buckets: plan notes and "
        "system facts."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "notes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": ["decision", "constraint", "addition", "preference"],
                            "description": (
                                "decision = a choice/change of direction that "
                                "reshapes the plan ('let's do a fresh install "
                                "instead', 'drop the VPN'); constraint = a hard "
                                "limit ('only 2 NICs', 'must stay under $50'); "
                                "addition = a NEW requirement to fold in ('also add "
                                "a Palworld server'); preference = a soft "
                                "leaning ('I'd rather use WireGuard')."
                            ),
                        },
                        "text": {
                            "type": "string",
                            "description": (
                                "One self-contained sentence stating the note in "
                                "the third person ('Operator has decided to …'). "
                                "Standalone — do not reference 'this' or 'that'."
                            ),
                        },
                    },
                    "required": ["kind", "text"],
                },
                "description": (
                    "Plan-affecting statements the operator made THIS message. "
                    "Empty unless they actually decided/constrained/added/preferred "
                    "something new."
                ),
            },
            "facts": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Durable facts about the operator's REAL system stated in this "
                    "message (e.g. 'Router is a UniFi UDM at 192.168.50.1'). Only "
                    "what they actually said; never guess."
                ),
            },
            "superseded_facts": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "§17.725 — entries from ALREADY KNOWN FACTS that this message "
                    "DIRECTLY CONTRADICTS, echoed VERBATIM, character for "
                    "character. Only a real conflict counts (the operator states "
                    "the opposite / corrects the value). A refinement, an "
                    "addition, or a fact the message is silent on is NOT "
                    "superseded. Return [] when unsure."
                ),
            },
            "execution_context": {
                "type": "object",
                "properties": {
                    "user": {"type": "string", "description": "Shell user, e.g. 'root'."},
                    "host": {"type": "string", "description": "Hostname, e.g. 'DeFruscio-HomeLab'."},
                },
                "description": (
                    "Set ONLY when the operator states, in prose, the shell "
                    "user@host they are NOW running commands on / logged into — "
                    "e.g. 'I'm on root@DeFruscio-HomeLab now', 'switched to "
                    "root@pve2'. This changes where later steps run. OMIT for a "
                    "passing mention, an email address, an example, or the host of "
                    "some OTHER machine they are not operating from. Requires BOTH "
                    "user and host; omit the whole object if either is unclear."
                ),
            },
        },
        "required": ["notes", "facts"],
    },
)

_TURN_MEMORY_SYSTEM = (
    "You are a memory scribe for a human-in-the-loop build session. Read ONE "
    "operator message and extract only DURABLE, plan-relevant information worth "
    "carrying into later steps: decisions / changes of direction, hard "
    "constraints, new requirements, stated preferences (as notes), and concrete "
    "facts about their real system (as facts). Be conservative and precise:\n"
    "- Return EMPTY notes and facts for a PURE question, request for help, "
    "acknowledgement ('ok', 'thanks'), small talk, or a refinement that does not "
    "change the plan.\n"
    "- A question can still CARRY durable information — when the operator states "
    "or corrects the state of their system inside a question (\"no, i am "
    "currently installing it, and have three options — which do I choose?\"), "
    "record that stated/corrected state as a fact even though the message asks "
    "something. Only the pure ask itself is not memory.\n"
    "- Do NOT restate anything already listed under ALREADY KNOWN — only NEW "
    "information the operator added in this message.\n"
    "- If the message DIRECTLY CONTRADICTS one of the ALREADY KNOWN FACTS (the "
    "operator states the opposite or corrects the value), echo that known fact "
    "verbatim in superseded_facts so the ledger can retract it. Only a real "
    "conflict — never an addition or refinement.\n"
    "- When the message is a SCREEN or PAGE the operator is looking at (a "
    "router's web page, an app screen, an installer, a web console) rather "
    "than command output, record as facts WHAT THAT SURFACE OFFERS and what "
    "it DOES NOT — above all where it sends the operator for a setting "
    "(\"the device's web page shows status only and says to use the vendor's "
    "phone app to change its settings\"). Where a setting lives is durable; a "
    "page that only reports status is a fact about the system.\n"
    "- Never guess or infer beyond what the message says.\n"
    "Call record_turn_memory exactly once."
)

# §17.1087 — the focused second pass for a screen paste whose first pass
# yielded no surface fact (live: a router's status page was pasted; the scribe
# kept the WAN address and the model number and dropped "download the app to
# change settings" — the one line that decided the next four turns).
_SURFACE_PASS_SUFFIX = (
    "\n\nThis message is a SCREEN the operator is looking at, not command output. "  # noqa: S105 — prompt text ('PASS' suffix), not a credential
    "Record, as facts: (1) which surface it is and where (URL, address or app "
    "name); (2) the settings and actions it OFFERS; (3) the settings it does NOT "
    "offer and where it sends the operator for them instead. Quote the surface's "
    "own words for (3). Return at least one fact unless the screen truly says nothing."
)


@tagged_calls("assist.memory.distill_turn_memory")
async def distill_turn_memory(
    *, message: str, known_notes: list[str] | None = None,
    known_facts: list[str] | None = None, role: str = "model_general",
    surface_pass: bool = False,
) -> dict:
    """§17.715 — extract durable, plan-relevant memory from ONE operator message:
    ``{"notes": [{"kind","text"}], "facts": [str]}``. This is the unconditional
    review the trigger-gated pivot/note/facts paths miss. Reasoning/extraction →
    ``model_general`` (cf. §17.677). Conservative (empty for questions / chit-
    chat / step-refinements). ``known_*`` are folded into the prompt so the model
    does not restate standing memory. Fail-soft → ``{"notes": [], "facts": []}``."""
    empty = {"notes": [], "facts": [], "superseded": []}
    if not (message or "").strip():
        return empty
    known_lines = ""
    if known_notes:
        known_lines += "ALREADY KNOWN NOTES (do not repeat):\n" + "\n".join(
            f"- {k}" for k in known_notes
        ) + "\n\n"
    if known_facts:
        # §17.725 — facts listed separately so a contradiction can be echoed
        # verbatim into superseded_facts for retraction.
        known_lines += (
            "ALREADY KNOWN FACTS (do not repeat; if this message DIRECTLY "
            "CONTRADICTS one, echo it verbatim in superseded_facts):\n"
            + "\n".join(f"- {k}" for k in known_facts) + "\n\n"
        )
    try:
        resp = await model_router.tool_call(
            messages=[
                {"role": "system", "content": _TURN_MEMORY_SYSTEM + (_SURFACE_PASS_SUFFIX if surface_pass else "")},
                {"role": "user", "content": (
                    known_lines
                    + f"Operator message:\n{message[:4000]}\n\nCall record_turn_memory."
                )},
            ],
            tools=[_RECORD_TURN_MEMORY_TOOL],
            role=role,
            temperature=0.0,
            tool_choice="auto",
            max_tokens=1024,
        )
    except Exception as exc:
        logger.warning("assist_distill_turn_memory_failed: %s", exc)
        return empty
    args = read_tool_args(resp)
    if not args:
        return empty
    notes_out: list[dict] = []
    for n in (args.get("notes") or []):
        if not isinstance(n, dict):
            continue
        t = str(n.get("text") or "").strip()
        k = str(n.get("kind") or "").strip().lower()
        if t and k in ("decision", "constraint", "addition", "preference"):
            notes_out.append({"kind": k, "text": t[:400]})
    facts_out: list[str] = []
    for f in (args.get("facts") or []):
        t = str(f).strip()
        if t:
            facts_out.append(t[:300])
    out = {
        "notes": notes_out,
        "facts": facts_out,
        # §17.725 — known facts this message directly contradicts (verbatim
        # ledger spellings only), for retraction at fold time.
        "superseded": _match_superseded(args.get("superseded_facts"), known_facts),
    }
    # §17.716 — an explicit prose statement of the operator's current shell host
    # (what the anchored prompt-line sensor can't see). Only when BOTH parts are
    # present; the caller re-validates + applies under the §17.703 retention rules.
    ec = args.get("execution_context")
    if isinstance(ec, dict):
        u, h = str(ec.get("user") or "").strip(), str(ec.get("host") or "").strip()
        if u and h:
            out["execution_context"] = {"user": u, "host": h}
    return out


# ── Grounding gate (§17.710c — warn when a result contradicts memory) ───────

_RECORD_GROUNDING_TOOL = model_router.Tool(
    name="record_grounding",
    description=(
        "Report whether the operator's step result CONTRADICTS what's already "
        "known about their system (the session memory)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "contradicts": {
                "type": "boolean",
                "description": (
                    "True ONLY if the result states or assumes something that "
                    "conflicts with a KNOWN fact — e.g. it assumes a fresh/empty "
                    "system when memory says an existing one, or names a value "
                    "that conflicts with a provided value. Adding NEW information, "
                    "normal progress, or anything memory doesn't speak to is NOT "
                    "a contradiction."
                ),
            },
            "reason": {
                "type": "string",
                "description": "One short sentence naming the conflict. Omit if not contradicts.",
            },
        },
        "required": ["contradicts"],
    },
)

_GROUNDING_SYSTEM = (
    "You check whether a human operator's step result is CONSISTENT with what is "
    "already known about their system. You are given the session memory (observed "
    "facts, provided values, notes) and the operator's result for this step. Flag "
    "a contradiction ONLY when the result conflicts with a known fact — most "
    "often assuming a fresh/empty system when memory shows an existing one. Be "
    "conservative: adding new info or anything memory is silent on is NOT a "
    "contradiction; default to contradicts=false when unsure. §17.714: if the "
    "memory says the operator has CHANGED DIRECTION / chosen to reinstall or "
    "rebuild, a result that assumes a fresh system is CONSISTENT, not a "
    "contradiction. Call record_grounding once."
)


@tagged_calls("assist.verify.check_grounding")
async def check_grounding(
    *, evidence: str, environment: dict | None,
    operator_notes: list[dict] | None = None, role: str = "model_general",
) -> dict:
    """§17.710c — warn-only grounding check. Does ``evidence`` contradict the
    session memory? Returns ``{contradicts: bool, reason: str}``. A reasoning
    task → ``model_general`` (not the verifier; cf. §17.677). Fail-soft →
    ``{contradicts: False}``; no-op (same) when there's no memory to check
    against."""
    memory = render_session_memory(environment, operator_notes)
    if not memory or not (evidence or "").strip():
        return {"contradicts": False}
    try:
        resp = await model_router.tool_call(
            messages=[
                {"role": "system", "content": _GROUNDING_SYSTEM},
                {"role": "user", "content": (
                    f"{memory}\n\n## Operator's result for this step\n"
                    f"{tail_keep(evidence)}\n\nCall record_grounding."
                )},
            ],
            tools=[_RECORD_GROUNDING_TOOL],
            role=role,
            temperature=0.0,
            tool_choice="auto",
            max_tokens=1024,
        )
    except Exception as exc:
        logger.warning("assist_grounding_check_failed: %s", exc)
        return {"contradicts": False}
    args = read_tool_args(resp)
    if not args or "contradicts" not in args:
        return {"contradicts": False}
    return {
        "contradicts": bool(args.get("contradicts")),
        "reason": (args.get("reason") or "").strip(),
    }


# ── Destructive-command safety gate (§17.492) ──────────────────────────────

# High-confidence, command-context-anchored patterns only — a destructive
# verb in prose ("this removes the file") must NOT trip the gate; only an
# actual command form does. (compiled regex, human-readable why).
#
# §17.644 — two groups. COMMAND patterns anchor to the START of the command
# (via re.match after the prompt/sudo/env prefix is stripped): a real command
# leads with its tool name, so `parted /dev/sdb` fires but the prose/heading
# lines "Create a single partition with parted", "1. Open parted…", "4. Exit
# parted:" do NOT. The pre-§17.644 patterns used `\b<tool>\b` (word anywhere),
# so a bare mention of parted/fdisk/mkfs/dd/etc. in a sentence tripped the
# banner — crying wolf on nearly every shell step, which blunts the real
# warning (the §17.613 lesson, generalized from `rm` to every command verb).
# CONTENT patterns are not command-led (redirects, SQL, fork bomb), so they
# stay search-anywhere.
_DESTRUCTIVE_CMD_PATTERNS: list[tuple[re.Pattern, str]] = [
    # §17.613 (audit #7) — require an actual dash-flag bearing r/f/R. The old
    # pattern needed no leading dash, so `rm file.conf` and even the safe
    # `rm -i file` tripped the gate — crying wolf trains operators to ignore it.
    (re.compile(r"rm\s+(-\S*\s+)*-\S*[rfR]"), "recursive/forced file deletion (rm -rf)"),
    (re.compile(r"dd\s+(if|of)="), "raw disk write (dd)"),
    (re.compile(r"mkfs(\.\w+)?\b"), "format filesystem (mkfs)"),
    (re.compile(r"wipefs\b"), "wipe filesystem signatures (wipefs)"),
    (re.compile(r"shred\b"), "secure file wipe (shred)"),
    (re.compile(r"(fdisk|parted|sgdisk)\b"), "partition-table edit"),
    (re.compile(r"chmod\s+-R\s+0?777\b"), "world-writable recursive chmod"),
    (re.compile(r"git\s+(reset\s+--hard|clean\s+-[a-zA-Z]*f|push\s+(-f|--force))"),
     "destructive git (hard reset / force push / clean -f)"),
    (re.compile(r"docker\s+(system\s+prune|volume\s+(rm|prune)|rm\s+-f)"), "docker resource removal"),
    (re.compile(r"kubectl\s+delete\b"), "kubectl delete"),
]
_DESTRUCTIVE_CONTENT_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"--no-preserve-root"), "rm targeting / (--no-preserve-root)"),
    (re.compile(r">\s*/dev/(sd|nvme|vd|hd|mmcblk)"), "overwrite a block device"),
    (re.compile(r"\b(DROP\s+(TABLE|DATABASE|SCHEMA)|TRUNCATE(\s+TABLE)?)\b", re.IGNORECASE),
     "destructive SQL (DROP/TRUNCATE)"),
    (re.compile(r"\bDELETE\s+FROM\b(?!.*\bWHERE\b)", re.IGNORECASE), "unfiltered SQL DELETE (no WHERE)"),
    (re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"), "fork bomb"),
]

# Leading prefixes that precede the actual command verb (so `sudo parted …` and
# `FOO=bar dd …` still anchor on parted/dd). Stripped before the CMD match.
_CMD_PREFIX_RE = re.compile(r"^(sudo\s+|doas\s+|[A-Za-z_][A-Za-z0-9_]*=\S*\s+)+")


def scan_destructive(text: str) -> list[dict]:
    """Deterministic scan for high-confidence destructive commands.

    Returns ``[{line, why}]`` (deduped by line; line truncated). Strips leading
    prompt/fence chars so ``$ rm -rf x`` matches. No LLM. Best-effort — this
    informs the operator, it does not block.

    §17.644 — command patterns anchor to the start of the command (after any
    prompt/`sudo`/env-var prefix) so a destructive verb appearing mid-sentence
    in prose or a numbered heading does not trip the banner.
    """
    if not text:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip().lstrip("$#>` ").strip()
        if not line or line in seen:
            continue
        matched: Optional[str] = None
        # Command-led: strip sudo/doas/env prefixes, then require the tool at
        # the start (re.match anchors at position 0).
        cmd_line = _CMD_PREFIX_RE.sub("", line)
        for rx, why in _DESTRUCTIVE_CMD_PATTERNS:
            if rx.match(cmd_line):
                matched = why
                break
        # Content-led: high-confidence tokens that aren't command-first.
        if matched is None:
            for rx, why in _DESTRUCTIVE_CONTENT_PATTERNS:
                if rx.search(line):
                    matched = why
                    break
        if matched is not None:
            out.append({"line": line[:200], "why": matched})
            seen.add(line)
    return out


# ── Generation ───────────────────────────────────────────────────────────


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# §17.923 — a VM/noVNC console is a KEYBOARD, not a terminal with a clipboard.
# The operator reported it directly: "within the console copy and paste is not
# possible". Every long one-liner the engine emits for a console is transcribed
# by hand, and a typo in a 90-character `&&` chain fails opaquely. Shared by the
# guide AND fix prompts — it was added to the guide only, and the very next live
# fix emitted an 88-character double-chained apt command for a console.
_CONSOLE_TYPING_RULE = (
    "## Console commands must be TYPED, not pasted\n"
    "Anything the operator runs in a VM/noVNC console is typed by hand — that "
    "console has NO copy-paste. For any command in a console context:\n"
    "- keep it SHORT and on ONE line; never chain with `&&` or `;` when separate "
    "steps will do — each step is separately verifiable and separately "
    "re-typeable;\n"
    "- prefer the shortest form that works (`ip a` over `ip addr show | grep "
    "inet`), and avoid long paths, long flags and quoting the operator must "
    "reproduce exactly;\n"
    "- say \"type this\", never \"paste this\" or \"copy this\";\n"
    "- if something genuinely long is unavoidable, say so and offer a way around "
    "it (SSH in from the host and paste there, or write it to a file);\n"
    "- a console guest is an ORDINARY USER: privileged commands there need "
    "`sudo`. Only the Proxmox HOST shell is root.\n"
    "Commands on the HOST shell are pasteable as normal — this applies to the "
    "console only."
)


def _build_guide_user_prompt(
    ctx: StepContext, node_description: Optional[str],
    sources: list[dict], refine_hint: Optional[str],
    environment: Optional[dict] = None,
    job_digest: Optional[str] = None,
    operator_notes: Optional[list[dict]] = None,
    is_decision: bool = False,
    conversation: Optional[str] = None,
    runner_ledger: Optional[list[dict]] = None,  # §17.1166 — what is already on file
) -> str:
    """Compose the user message: the same upstream-last task the executor
    would see, plus the operator environment, a project-wide digest of work
    already completed on the job (§17.650), the operator's captured notes &
    additions (§17.654), the recent conversation (§17.687), a confirmed-research
    block, and a human-walkthrough trailer (a decision-framing trailer when the
    node is a decision).
    """
    # §17.917 — AN OPEN STEP'S GOAL IS NOT YET ACHIEVED. Definitionally true —
    # a step being guided is pending/presented, never committed — and nothing in
    # the prompt said it. Live (session 613dd1df, turn 1445): "Guide me" on
    # ADD5 "Install Ubuntu Server 22.04 on VM 106" returned an entirely
    # POST-INSTALL walkthrough (correct the boot order, detach the ISO, "wait
    # for the login prompt … `palworld-server login:`"). The operator, who had
    # been unable to install the OS for three days, was handed instructions for
    # a machine that had already booted one.
    #
    # It reached that from CONFIGURATION (§17.914's block showed a disk and a
    # boot order) while §17.714's reset branch had demoted the facts saying the
    # install was HUNG to "earlier observations … most will not hold". Both
    # halves are addressed where they live; this is the invariant that makes
    # the class impossible: the walkthrough for a step may not presuppose the
    # step's own outcome.
    parts: list[str] = [ctx.assembled_prompt]
    parts.append(
        "## This step is NOT done — and its current state may be AMBIGUOUS\n"
        f"The goal — \"{(ctx.title or 'this step').strip()}\" — has NOT been "
        "achieved; that is why the operator is on it. But earlier attempts may "
        "have left the system PARTLY changed, so configuration values in this "
        "prompt can look like success without being it: a disk existing is not "
        "an OS installed on it, and a boot order pointing at a disk says nothing "
        "about what is on that disk.\n"
        "Therefore:\n"
        "1. If the prompt does not TELL you the current state, the FIRST action "
        "must be one that REVEALS it — and say plainly what each possible "
        "outcome means.\n"
        "2. Then handle BOTH outcomes. Never write a walkthrough whose steps "
        "only make sense if the work already succeeded (logging in with "
        "credentials they may never have created, verifying a service that may "
        "never have been installed, or tidying up afterwards).\n"
        "3. Never state as fact that the step, or any part of it, has already "
        "been completed, run, or performed."
    )
    # §17.923 — a VM/noVNC console is a KEYBOARD, not a terminal emulator with a
    # clipboard. The operator reported it directly: "within the console copy and
    # paste is not possible". Every long one-liner the engine emits for a
    # console is therefore transcribed by hand, character by character, and a
    # single typo in a 90-character `&&` chain fails opaquely.
    parts.append(_CONSOLE_TYPING_RULE)


    if node_description and node_description.strip() and node_description.strip() not in ctx.assembled_prompt:
        parts.append(f"Task description: {node_description.strip()}")
    if job_digest and job_digest.strip():
        parts.append(job_digest.strip())
    # §17.710b — one injection path (unified session memory) or the legacy
    # env + notes blocks, per the assist_umem_inject valve.
    # §17.2048 — the file ledger scoped to THIS step (ctx.node_key).
    parts.extend(_render_memory_or_legacy(environment, operator_notes,
                                          node_key=getattr(ctx, "node_key", None)))
    if conversation and conversation.strip():  # §17.687 — recent back-and-forth
        parts.append(conversation.strip())
    # §17.1166 — the look-ups the runner (or the operator) already ran, so the
    # walkthrough has the answers instead of asking for them.
    try:
        from app.modules.assist_runner_lookup import runner_ledger_block
        _led = runner_ledger_block(runner_ledger)
        if _led:
            parts.append(_led)
    except Exception as exc:
        logger.warning("runner_ledger_block_failed err=%r", exc)
    research_block = _render_research_block(sources)
    if research_block:
        parts.append(research_block)
    parts.append(_GUIDE_DECISION_TRAILER if is_decision else _GUIDE_USER_TRAILER)
    if refine_hint and refine_hint.strip():
        parts.append(
            f"Operator refinement — apply this to the walkthrough: {refine_hint.strip()}"
        )
    return "\n\n".join(parts)


@tagged_calls("assist.guide.write")  # §17.2197
async def generate_guidance(
    *,
    ctx: StepContext,
    failed_commands: str = "",
    node_description: Optional[str] = None,
    research: bool,
    refine_hint: Optional[str] = None,
    node_key: str,
    domain: Optional[str] = None,
    environment: Optional[dict] = None,
    verbosity: str = "normal",
    job_digest: Optional[str] = None,
    operator_notes: Optional[list[dict]] = None,
    is_decision: bool = False,
    conversation: Optional[str] = None,
    operator_conversation: Optional[str] = None,  # §17.1029 — operator-authored dialogue only
    flagged: Optional[set] = None,  # §17.1029 — values earlier replies flagged
    runner_ledger: Optional[list[dict]] = None,  # §17.1166 — already run this session
    session_id: Optional[str] = None,  # §17.1437 — the step's kept sources
    db=None,
    progress: Optional[ProgressFn] = None,  # §17.2201 — parity with the stream guide
) -> dict:
    """Generate (do not persist) the human walkthrough for one step.

    Returns ``{"guidance": str, "guidance_meta": dict, "status": str}``.
    ``status`` is ``"ready"`` when non-empty content was produced, else
    ``"failed"`` — never raises for an LLM/research failure (the caller shows
    a graceful fallback to the raw prompt).
    """
    role = settings.assist_guide_model_role

    sources: list[dict] = []
    _research_rep = start_research_report() if research else None  # §17.2203
    if research:
        sources = await _research_prepass(
            task_text=ctx.base_prompt,
            tool=ctx.tool,
            role=role,
            max_queries=settings.assist_guide_max_research_queries,
            node_key=node_key,
            domain=domain,
            deep=_is_ui_walkthrough(ctx),                     # §17.1436 — parity with the stream guide
            # §17.771 (Phase 3) — ground the option research in the operator's
            # actual system so a DECISION step's options are system-specific, not
            # a generic textbook list. render_environment_block folds in the
            # §17.709 facts ledger; "" when unknown (fail-soft, generic queries).
            environment_block=render_research_grounding(
                environment, operator_notes),  # §17.975 · §17.1018 hardware
            # §17.912 — the guide path is the one that loses retrieval when the
            # query generator declines on a confident-sounding step.
            floor_when_empty=True,
            progress=progress,  # §17.2201 — parity with the stream guide
        )
        await _add_blocker_research(
            sources, environment=environment, operator_notes=operator_notes,
            ctx=ctx, node_key=node_key, domain=domain,
            node_description=node_description,  # §17.1440
        )
        # §17.1437 — parity with the stream guide.
        sources = await keep_and_recall(db, session_id=session_id, node_key=node_key, sources=sources)
        progress_or_note(progress)(f"Writing the walkthrough from {plural(len(sources), 'source')}…")   # §17.2201

    system = _build_guide_system(ctx, verbosity, is_decision=is_decision)
    user = _build_guide_user_prompt(
        ctx, node_description, sources, refine_hint, environment=environment,
        job_digest=job_digest, operator_notes=operator_notes, is_decision=is_decision,
        conversation=conversation, runner_ledger=runner_ledger,
    )

    gen_messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    resp = await chat_until_nonempty(
        model_router.chat,
        gen_messages,
        {"role": role},
        temperature=0.3,
        max_tokens=settings.assist_guide_max_tokens,
        draws=3,
        label="assist_guide",
        think_off_rescue=True,  # §17.876
    )

    text_out = (resp.text or "").strip() if (resp and resp.success) else ""
    _sourced_meta_guide: list[dict] = []  # §17.1030
    # §17.893 — banned-value enforcement: redraw once with the violation named;
    # a still-dirty draft gets the visible flag below.
    # §17.1098 — single-action + coherence enforcement (non-stream): regenerate
    # once or clip to the first action; the durable text carries the result.
    # §17.2482 — every post-draft gate (coherence, banned values, resource
    # kind, presupposed completion) runs through ONE pipeline shared with the
    # stream generator, so the two paths cannot drift again (the stream used to
    # skip resource-kind enforcement and the presupposed-completion gate).
    text_out, _draft_meta, _ = await apply_draft_gates(
        text_out=text_out, messages=gen_messages, role=role, label="assist_guide",
        environment=environment, title=ctx.title, node_key=node_key, stream=False)
    banned_meta: list[dict] = _draft_meta["banned_value_violations"]
    reskind_meta: list[dict] = _draft_meta["resource_kind_violations"]  # §17.898
    async def _post_enforce(txt: str) -> tuple[str, bool]:
        """The integrity flag and the decision-suggestion block. Run on the
        draft, and again on a grounding-regenerated replacement (§17.2482 —
        verify_answer's candidate used to replace the text WITH these lost)."""
        enforced = False
        if txt:
            warn = guide_integrity_warning(txt, user, failed_commands, runner_ledger)
            if warn:
                logger.warning("assist_guide_integrity_flag node_key=%s", node_key)
                txt += warn
        if (is_decision and txt
                and settings.assist_decision_suggestion_enforce
                and not _has_decision_suggestion(txt)):
            block = await _generate_decision_suggestion(
                title=ctx.title, task_prompt=ctx.base_prompt, options_text=txt,
                environment=environment, role=role, operator_notes=operator_notes,  # §17.1137
            )
            if block:
                txt = f"{txt}\n\n{block}"
                enforced = True
                logger.info("assist_decision_suggestion_enforced node_key=%s", node_key)
        return txt, enforced

    text_out, suggestion_enforced = await _post_enforce(text_out)
    # §17.1029 — VERIFY the walkthrough against its grounding. This lifts the
    # §17.1027 exemption, after measuring: on 43 stored walkthroughs the check
    # flags LAN addresses absent from the facts, unsourced install URLs and a
    # stale release number — values an operator should confirm — and its two
    # false-positive classes (templated URLs, documentation-range addresses)
    # are now excluded. Provenance is the prompt minus the engine's own
    # earlier replies, plus the operator's half of the dialogue (§17.1028).
    if text_out:
        _conv = (conversation or "").strip()
        _provenance = "\n\n".join([
            user.replace(_conv, "") if _conv else user, operator_conversation or ""])
        _trusted = "\n".join([ctx.base_prompt or "", node_description or "",
                              _render_research_block(sources)])

        async def _regen_guide(notice: str) -> str:
            r = await chat_until_nonempty(
                model_router.chat,
                [{"role": "system", "content": system},
                 {"role": "user", "content": user + notice}],
                {"role": role}, temperature=0.3,
                max_tokens=settings.assist_guide_max_tokens, draws=2,
                label="assist_guide_grounding_regen", think_off_rescue=True,
            )
            cand = (r.text or "").strip() if (r and r.success) else ""
            # §17.2482 — the same acceptance test generate_fix's _regen_grounded
            # applies: a candidate that trips ANY draft gate (presupposed,
            # banned value, resource kind, coherence) is not better.
            _hits = draft_candidate_hits(cand, environment=environment, title=ctx.title)
            if cand and _hits:
                logger.info("assist_guide_grounding_regen_rejected node_key=%s gates=%s", node_key, _hits)
                return ""
            return cand

        from app.modules.assist_evidence import (
            ledger_text as _ledger_text, owned_hosts as _owned_hosts,
            sourced_values_from_environment, verify_answer)
        text_out, _vreport_guide = await verify_answer(
            text_out, sources=sources, corpus=_provenance, need=None,
            node_key=node_key, label="assist_guide", regenerate=_regen_guide,
            trusted=_trusted, flagged=flagged,
            sourced=sourced_values_from_environment(environment),  # §17.1030
            owned_hosts=_owned_hosts(environment, operator_notes),  # §17.1032
            confirmed=_ledger_text(environment, operator_notes),  # §17.1034
            topology=_topology_of(environment),  # §17.1083b
            prerequisite_env=environment,  # §17.1091
        )
        _sourced_meta_guide = list(_vreport_guide.get("sourced_now") or [])
        if _vreport_guide.get("regenerated"):
            # §17.2482 — the replacement lacks the flag/suggestion appended above.
            text_out, _enf2 = await _post_enforce(text_out)
            suggestion_enforced = suggestion_enforced or _enf2
    # §17.897 — every command the operator is handed must be copy-pasteable,
    # whichever path produced it. The fenced-block mandate is a prompt rule and
    # prompt rules get ignored; only a fenced block gets a ⧉ copy button.
    # §17.913 — make it runnable on the box the operator actually has.
    text_out, _tool_notes = repair_unavailable_tools(text_out, environment)
    # §17.924 — console blocks are typed by hand: unchain them.
    text_out, _console_notes = repair_console_commands(text_out)
    # §17.957 — a `!` in the block is an event designator to an interactive bash.
    text_out, _histfix_notes = repair_history_expansion(text_out)
    # §17.960 — and it would expand `$…`/backticks straight into the file.
    text_out, _escape_notes = repair_unescaped_expansions(text_out)
    # §17.964 — every command must return the operator to a prompt.
    text_out, _term_notes = repair_nonterminating_commands(text_out)
    # §17.966 — one copy of a file per reply, before it gets chunked.
    text_out, _dedupe_notes = dedupe_repeated_file_writes(text_out)
    # §17.963 — chunk last, so the pieces account for every rewrite above.
    text_out, _chunk_notes = split_large_paste_blocks(text_out)
    _tool_notes = (list(_tool_notes) + list(_console_notes)
                   + list(_histfix_notes) + list(_escape_notes)
                   + list(_term_notes) + list(_dedupe_notes)
                   + list(_chunk_notes))
    text_out = strip_operator_meta_preamble(text_out)  # §17.908
    text_out = promote_inline_commands(text_out)
    text_out += unavailable_tools_note(_tool_notes)  # §17.913
    # §17.2203 — a walkthrough written with no source says so, in one line.
    _no_src = no_sources_note(sources, _research_rep, what="walkthrough") if text_out else ""
    text_out += _no_src
    status = "ready" if text_out else "failed"
    meta: dict[str, Any] = {
        "model": getattr(resp, "model", "") if resp else "",
        "tool": ctx.tool,
        "research_sources": [{"query": s["query"], "kind": s["kind"]} for s in sources],
        "no_sources": bool(_no_src),  # §17.2203
        "refine_hint": refine_hint,
        "suggestion_enforced": suggestion_enforced,
        "status": status,
        "generated_at": _utcnow_iso(),
        # §17.492 — destructive-command safety gate.
        "destructive": scan_destructive(text_out) if settings.assist_destructive_scan else [],
        # §17.893 — banned values that survived the redraw (visibly flagged).
        "banned_value_violations": banned_meta,
        # §17.898 — wrong-resource-type commands that survived the redraw.
        "resource_kind_violations": reskind_meta,
        "sourced_values": _sourced_meta_guide,  # §17.1030
    }
    if status == "failed":
        meta["error"] = (getattr(resp, "error", None) if resp else None) or "empty model output"
        logger.warning(
            "assist_guide_generation_empty node_key=%s tool=%s error=%s",
            node_key, ctx.tool, meta["error"],
        )
    return {"guidance": text_out, "guidance_meta": meta, "status": status}



def tail_keep(text_: str, cap: int = 6000) -> str:
    """§17.886 (audit #5) — the ONE evidence-truncation rule: keep the TAIL.
    Outcomes, tracebacks, and final states live at the END of pasted output;
    head-keep at these sites made the verifier judge download noise and miss
    the 'Installation complete' (or the closing traceback) entirely."""
    t = text_ or ""
    if len(t) <= cap:
        return t
    return "(earlier output truncated)\n…" + t[-cap:]


















# §17.956 — a heredoc body is the CONTENT of a file, not a list of commands.
#
# Live, session 613dd1df/T33 (2026-09-06 15:21-15:28), three consecutive fixes:
#
#   ⚠️ Caution: this fix repeats something already tried on this step that did
#   not resolve it (`'ai-vm': 110`; `'jellyfin': 101,`)
#
# Those are lines of a JavaScript object literal inside
# `cat > server.js <<'EOF' … EOF`. `_command_corpus` indexed every mutating
# line of a fenced block individually (§17.906, correctly — that is what made
# the gate work at all), and a file's contents came along with the commands.
# The operator was told three times running to distrust a correct file and
# "reply 'different approach'" while trying to write it.
#
# §17.954 does not help here: the heredoc IS the immediate action.







# §17.906 — a shell metacharacter sitting INSIDE an unquoted argument value.
# Live (T23, turns 1334-1337): the engine emitted
#   qm set 106 --boot order=scsi0;net0;cdrom
# The shell split that at each `;`, so Proxmox saw only `order=scsi0` and bash
# then tried to run `net0` and `cdrom` as commands. The engine's next turn
# diagnosed it as the OPERATOR's typo ("you used semicolons"), and its
# "correction" (commas) was also wrong — three turns burned on a defect the
# engine had authored itself. This is pure syntax, so it is decidable here
# rather than left to a prompt rule.
#
# Only an INTERNAL metachar counts: `order=scsi0;net0` is broken, while a
# TRAILING one (`FOO=1; echo $FOO`) is an ordinary command separator, and a
# bare `&&`/`|` token carries no `=` and is never examined.
_QUOTED_SPAN_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
_INTERNAL_METACHAR_RE = re.compile(r"(?<!\\)[;&|][^\s;&|]")


def find_shell_unsafe_commands(text_out: str) -> list[dict]:
    """Fenced command lines whose unquoted `--flag=value` token carries a shell
    metacharacter the shell will act on. Returns ``[{line, token}]``."""
    hits: list[dict] = []
    seen: set[str] = set()
    for block in re.findall(r"```[a-z]*\n(.*?)```", text_out or "", re.S):
        for raw in (block or "").splitlines():
            ln = raw.strip()
            if not ln or ln.startswith("#"):
                continue
            # Quoted spans are safe by construction — blank them before tokenizing.
            bare = _QUOTED_SPAN_RE.sub(" ", ln)
            for tok in bare.split():
                if "=" not in tok:
                    continue
                value = tok.split("=", 1)[1]
                if _INTERNAL_METACHAR_RE.search(value):
                    norm = " ".join(ln.split())
                    if norm not in seen:
                        seen.add(norm)
                        hits.append({"line": norm, "token": tok})
                    break
    return hits


# §17.907 — the METHOD failure behind the live boot-order cycle. Across turns
# 1333-1341 the engine prescribed five state-CHANGING commands in a row —
# `--boot order=scsi0;net0;cdrom`, then `,`-separated, then `order=cdrom`, then
# `order=ide2`, then attaching ide2 — and never once ran `qm config 106`, whose
# output names the actual boot order and the actual attached devices, i.e. the
# answer. The engine had a shell (through the operator) and never LOOKED.
#
# §17.906 stops it re-prescribing what already failed; that leaves it free to
# guess something NEW every turn, which is the same disease. This gate closes
# the loop: once a step has burned the escalation threshold in fixes, the
# engine has PROVED it does not know the current state, so the next thing it
# hands over must be a command that PRINTS that state — not another change.
# §17.908 — the draft calls a value fake while the facts ledger records it as
# REAL. Live (T23, turn 1377), in one message:
#   "The previous command failed because it contained a placeholder
#    (`ubuntu-22.04.3-live-server-amd64.iso`) instead of the actual filename.
#    The computer tried to find a file literally named
#    `ubuntu-22.04.3-live-server-amd64.iso`, which does not exist."
#   …and the command it then prescribed used that exact string.
# The facts ledger, written from the operator's own `pvesm list` output, said:
#   "The following ISOs are available on local storage:
#    ubuntu-22.04.3-live-server-amd64.iso and ubuntu-26.04-live-server-amd64.iso"
# So it disowned a confirmed fact, and contradicted itself inside one turn.
# Sentence boundaries are useless here: the values themselves contain dots
# (`ubuntu-22.04.3-live-server-amd64.iso`), so a `[^.!?]*` sentence regex stops
# INSIDE the filename and finds nothing. Match the claim word, then look for
# backticked values in a character window around it.
_FAKE_VALUE_CLAIM_RE = re.compile(
    r"\b(?:placeholder|does\s+not\s+exist|doesn't\s+exist|never\s+existed|"
    r"not\s+the\s+actual|example\s+(?:file)?name|dummy|made[\s-]up|fictitious)\b",
    re.IGNORECASE,
)
_BACKTICKED_RE = re.compile(r"`([^`\n]{3,120})`")
_CLAIM_WINDOW = 220


# §17.1123 — a fact that itself records the value as absent / failing: a draft
# saying the same thing AGREES with the ledger, it does not contradict it.
_NEGATIVE_FACT_RE = re.compile(
    r"\b(?:does\s+not\s+exist|doesn't\s+exist|do\s+not\s+exist|not\s+exist|is\s+missing|missing\b|"
    r"no\s+such\s+file|not\s+found|not\s+present|is\s+absent|isn't\s+(?:there|present)|"
    r"fails?\b|failed\b|cannot\s+load|could\s+not)",
    re.IGNORECASE,
)
# "If the command says `X` does not exist…" / "the error `… does not exist`":
# quoted or conditional text about a value is not the draft's own claim.
_QUOTED_OR_CONDITIONAL_RE = re.compile(
    r"\b(?:if|when|unless|says?|said|reports?|returns?|prints?|shows?|error|message|output|"
    r"complains?|warning)\b",
    re.IGNORECASE,
)
_SUBJECT_BEFORE = 48   # the claim's subject sits right before the claim phrase
_SUBJECT_AFTER = 24    # … or right after it ("does not exist: `X`")
_MIN_VALUE_LEN = 4     # `pct`, `local`: too short to be a confirmed value the draft disowns


def find_contradicted_facts(text_out: str, environment: dict | None) -> list[dict]:
    """Values the draft calls fake/absent that the confirmed facts record as
    real. Returns ``[{value, claim}]``.

    §17.1123 — re-measured read-only on the real corpus (517 stored fix/guide
    replies, 2 sessions with facts): the first cut flagged 24 (4.6 %) and every
    one was false — any backticked value within ±220 chars of a does-not-exist
    phrase was taken as its subject, values matched the facts as substrings
    (`local` inside `local-lvm`, `pct` inside a sentence), placeholder
    instructions ("Replace each `<PLACEHOLDER>`") tripped the "placeholder"
    word, quoted error text ("If it says `storage does not exist`") counted as
    the draft's own claim, and a draft that said a file was missing when the
    fact ITSELF said the file was missing was flagged as a contradiction —
    three of five scratch fix turns regenerated on exactly that. Now:

    * the subject is the backticked value immediately before the claim (or
      immediately after, for "does not exist: `X`");
    * it must match the facts as a whole token, be ≥4 chars, and not be a
      placeholder shape;
    * quoted / conditional lead-in text is not a claim;
    * a fact that records the value as absent or failing makes the draft's
      absence claim AGREEMENT, not contradiction.
    """
    facts_list = [str(f) for f in ((environment or {}).get("facts") or [])]
    facts = " \n".join(facts_list)
    if not facts.strip() or not (text_out or "").strip():
        return []
    hits: list[dict] = []
    seen: set[str] = set()
    for m in _FAKE_VALUE_CLAIM_RE.finditer(text_out):
        before = text_out[max(0, m.start() - _SUBJECT_BEFORE):m.start()]
        cands = _BACKTICKED_RE.findall(before)
        if not cands:
            cands = _BACKTICKED_RE.findall(text_out[m.end():m.end() + _SUBJECT_AFTER])[:1]
        if not cands:
            continue
        v = cands[-1].strip()
        if len(v) < _MIN_VALUE_LEN or v.startswith("<") or "PLACEHOLDER" in v.upper():
            continue
        lead = text_out[max(0, m.start() - 90):m.start()]
        if _QUOTED_OR_CONDITIONAL_RE.search(lead):
            continue
        if not re.search(r"(?<![A-Za-z0-9_./-])" + re.escape(v) + r"(?![A-Za-z0-9_./-])", facts):
            continue
        if any(v in f and _NEGATIVE_FACT_RE.search(f) for f in facts_list):
            continue   # the ledger says it is absent too — agreement
        if v in seen:
            continue
        seen.add(v)
        lo = max(0, m.start() - 60)
        hits.append({
            "value": v,
            "claim": " ".join(text_out[lo:m.end() + 60].split())[:160],
        })
    return hits


# §17.913 — the engine prescribing a tool the operator's box does not have.
# Live (session 613dd1df, turns 1423-1428): the environment profile records
# "Operator runs commands as root@pve in ONE interactive shell", and the engine
# still emitted `sudo lvextend ... && sudo resize2fs ...`. Proxmox is Debian
# minimal: no sudo, and root does not need it. The operator got
# `-bash: sudo: command not found` TWICE, four minutes apart, and the fix in
# between prescribed `qm config 106` — it never registered the actual error.
#
# Two halves. `find_missing_tools` reads the operator's own output for the
# shell's verdict; `find_unavailable_tools` refuses to hand back a command that
# depends on one. `sudo` is special-cased: on a root shell the remedy is to DROP
# it, not to install it.
# `zsh: command not found: jq` names the SHELL first and the tool last; the
# bash form is the reverse. The zsh alternative must therefore be tried FIRST,
# and shell names are never reported as the missing tool.
_SHELL_NAMES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh"})
# THREE separate patterns, not one alternation. `zsh: command not found: jq`
# names the shell first and the tool last; bash is the reverse. With a single
# alternation the bash branch matched "zsh: command not found", the shell-name
# filter then discarded it, and the scan resumed PAST the real tool — so the
# zsh form silently reported nothing.
_MISSING_TOOL_PATTERNS = (
    re.compile(r"command not found:\s*([A-Za-z0-9_.\-]{2,40})", re.IGNORECASE),
    re.compile(r"([A-Za-z0-9_.\-]{2,40}):\s*command not found", re.IGNORECASE),
    re.compile(r"([A-Za-z0-9_.\-]{2,40}):\s*not found", re.IGNORECASE),
)


def find_missing_tools(operator_text: str) -> list[str]:
    """Tools the operator's shell reported it does not have."""
    out: list[str] = []
    lowered: set[str] = set()
    for pat in _MISSING_TOOL_PATTERNS:
        for m in pat.finditer(operator_text or ""):
            tool = (m.group(1) or "").strip()
            key = tool.lower().lstrip("-")
            # a path is a missing FILE, not a missing tool; a shell name is the
            # reporter, not the subject
            if tool and "/" not in tool and key not in _SHELL_NAMES and key not in lowered:
                lowered.add(key)
                out.append(tool)
    return out




















# §17.957 — bash history expansion eats the command before it ever runs.
#
# Live, session 613dd1df/T33 (2026-09-06 15:28). The engine handed over a
# `cat > server.js <<'EOF'` heredoc containing, from the generated Express app:
#
#     if (!id) return res.status(400).json({ error: 'Invalid service' });
#
# The operator pasted it into their INTERACTIVE bash prompt and got:
#
#     -bash: !id: event not found
#
# History expansion runs while bash READS the line, before quoting or the
# heredoc are considered — so a quoted delimiter does not protect the body, and
# the whole paste died. What landed on their screen instead was the tail of the
# command interpreted as a new one (`EOF"listen(3001, …`). Three attempts, same
# wall, and nothing in the reply told them why.
#
# This is not a model mistake to prompt away: `!` is ordinary in JavaScript,
# Python, JSON and shell tests, and any file the engine writes may contain it.
# The remedy is one line, harmless, and belongs in the block the operator
# copies — `set +H` turns history expansion off for their shell.
#
# Detection is deliberately loose in one direction and tight in the other: only
# a `!` that bash would actually read as an event designator counts (`!=`, `!)`
# and a trailing `!` are all inert), single-quoted spans are respected per line
# the way bash reads them, and an already-prefixed block is left alone.







# §17.960 — the same nested construct corrupts the file SILENTLY.
#
# `bash -c "cat > f <<'EOF' … EOF"` puts the heredoc inside an open double
# quote, so the OUTER shell expands `$…` and backticks before the inner shell
# ever sees them — and a quoted `<<'EOF'` delimiter cannot protect what has
# already been substituted. Measured under a pty, a file meant to contain
#
#     const home = ${HOME};
#     const t = `date`;
#
# was written as `const home = /home/aedefruscio;` and
# `const t = Sun Sep  6 12:49:04 PM EDT 2026;`. No error, no warning, a broken
# file, and a diagnosis loop that cannot see why.
#
# The model DOES usually escape these (live T33 got every `\$` and `` \` ``
# right), which is the problem: it is one omission away from silent corruption
# every time, and the failure surfaces as mystery JavaScript errors rather than
# as a shell error. So escape it in code instead of hoping.
#
# Only lines that BEGIN inside an open double quote are touched — the command
# line itself is left exactly as written, and a true outer-level heredoc (which
# needs no escaping at all) is never in scope.






def find_unescaped_expansions(text_out: str) -> list[dict]:
    """Heredoc lines the outer double quote would expand before the file lands."""
    hits: list[dict] = []
    for m in re.finditer(r"```[a-z]*\n(.*?)```", text_out or "", re.S):
        body = m.group(1)
        lines = body.splitlines()
        for idx in sorted(_dquote_continuation_lines(body)):
            _, n = _escape_expansions(lines[idx])
            if n:
                hits.append({"line": " ".join(lines[idx].split())[:120], "count": n})
                break
    return hits




# §17.963 — never hand over a paste the terminal cannot swallow.
#
# Live, T34, twice: a ~3.6 KB heredoc writing `App.jsx` arrived in the shell
# spliced and truncated ("...Loading Lab StatuEOFort default App;..."), the file
# was written corrupt, the page came up blank, and the next turns debugged React
# against garbage. The engine's output was verified clean both times, so the
# loss was on the way IN. Both pastes opened with `^C` — a hung shell they had
# to interrupt.
#
# The cause is not worth diagnosing per-terminal (canonical-mode tty buffers are
# 4096 bytes, noVNC and web consoles are worse, SSH without flow control worse
# again). The fix is cause-agnostic: do not emit a block big enough to be at
# risk. Split the write into appends that each fit comfortably, tell the
# operator to paste them one at a time, and finish with a byte count they can
# check — which is the part that turns "did that work?" into a yes or a no.
#
# The threshold is deliberately far below 4096. A few extra pastes cost seconds;
# a silently corrupt file cost this session two hours.









# §17.966 — the same file, printed twice in one reply.
#
# §17.741 mandates a leading `## 👉 Do this next` carrying the single immediate
# action, and then "continue with the full walkthrough". For a one-line command
# that repetition is the point — the operator sees it up top and again in
# context. For a file, it means the whole file twice.
#
# Live (turn 1746): `App.jsx` appeared complete in the 👉 block (2291 bytes,
# flattened) and complete again under `## Fix` (2715 bytes, indented) — 73 lines
# each, identical once indentation is ignored. The costs compound:
#
#   * the operator must decide which of two blocks to paste, and they differ;
#   * §17.963 chunks BOTH, so a 3-paste job becomes 6;
#   * §17.965 sees two `cat >` writes for one path and has to guess which byte
#     count to hold the file to (2287 or 2711 — one of them permanently wrong).
#
# Only large blocks are collapsed. Repeating a short command is the §17.741
# design working, and stripping that would make walkthroughs harder to follow.








# §17.964 — a command that never returns to the prompt.
#
# Live, session 613dd1df/T33 (2026-09-06 17:52). The engine asked the operator
# to verify the backend API with:
#
#     pct exec 111 -- pm2 logs control-panel-backend --lines 20
#
# and then "tell me what it shows". `pm2 logs` TAILS. It prints the backlog and
# then sits there forever. In the operator's own words:
#
#     "it then is just blank, as if i'm in a program and its waiting for a
#      command."
#
# They were stuck in a running process with no prompt, and the only way out was
# Ctrl-C — which the engine then read as an aborted step rather than as its own
# instruction never terminating.
#
# The class is much wider than pm2, and splits cleanly in two:
#
#   FIXABLE  — the tool has a flag that makes it print and exit
#              (`pm2 logs --nostream`, `--no-pager`, `tail -n`, `ping -c`).
#              Rewrite it; the operator gets the same information and a prompt.
#   PAGED    — output goes through `less`, so the shell is not hung but the
#              screen is captive until `q`. Same felt experience.
#   BLOCKING — an editor, a REPL, a dev server. No flag fixes those; say what
#              it is and how to leave it, and never pair it with "tell me what
#              it shows".
#
# `--lines 20` in the live command is the trap in miniature: it looks like it
# bounds the output, and it does — but it bounds the BACKLOG, not the tail.
























# §17.918 — the GUIDE path must research the operator's BLOCKER, not the step's
# title. §17.909 established this for /fix ("a blocker is frequently UPSTREAM of
# the step it blocks, so the step title is then the worst term to lead with")
# and it was never carried to /guide. Live (ADD5): the only research query on a
# step the operator had been stuck on for three days was
#
#     kind=milvus  query="Install Ubuntu Server 22.04 on VM 106"
#
# — my own §17.912 floor, doing exactly what §17.909 proved wrong. Nothing was
# ever asked about the hang, so the walkthrough's installer details came from
# model memory, and got the screen flow wrong: it told the operator to "uncheck
# the update box" AFTER they had said, at turn 1417, "There is no option to
# uncheck for the security update."
_BLOCKER_FACT_RE = re.compile(
    r"\b(hang|hangs|hung|stuck|frozen|freeze|unresponsive|fail(?:s|ed|ing)?|"
    r"error|crash(?:es|ed)?|loop|won'?t boot|times? out|timed out)\b"
    # §17.1440 — how this engine's own facts say something is broken. None of these matched before: "ENGINE
    # MEASURED: VM 106 cannot resolve names", "VM 106 is stopped … reopened", "QEMU guest agent is not
    # running", "Let's Encrypt: Timeout during connect", "/opt/… does not exist", "'pct' … not available".
    # Measured on every stored fact and note (37 + 49): 12 newly matched, all real blockers or constraints.
    r"|\b(?:cannot|can'?t|could\s*n[o']t|unable\s+to|won'?t|will\s+not|does\s*n[o']t|did\s*n[o']t)\s+"
    r"(?:resolve|reach|connect|start|boot|load|mount|find|open|bind|ping|access|install|verify|authenticate|"
    r"see|detect)\b"
    r"|\bnot\s+(?:running|responding|reachable|found|resolving|starting|booting|detected|installed|available|"
    r"listening)\b"
    r"|\b(?:is|are|was|remains?)\s+(?:still\s+)?(?:stopped|down|offline|unreachable|missing|disabled|inactive)\b"
    r"|\b(?:refuses?|refused|rejects?|rejected|denied|unreachable|no\s+route\s+to\s+host|connection\s+refused|"
    r"timeout|timed?[-\s]out|does\s+not\s+exist|printed\s+nothing|returns?\s+nothing|no\s+output|"
    r"exit(?:ed)?\s+(?:code\s+)?[1-9]\d*)\b",
    re.IGNORECASE,
)
# A message ADDRESSED TO THE ENGINE is not a technical symptom. The first cut
# picked "You still have not fixed the ubuntu server install and it getting hung
# up on the install" — the operator's frustration, which describes nothing a
# search engine can act on.
_BLOCKER_NOISE_RE = re.compile(
    r"^\s*(?:operator (?:has )?(?:decided|wants|attempted)|i (?:think|want))\b"
    r"|\byou (?:still )?(?:have not|haven'?t|keep|are not|aren'?t)\b"
    r"|\bnot fixed\b|\bperhaps we should\b"
    # §17.1012 — a QUESTION or a REQUEST is not a symptom. Live miss: "can we
    # switch to ssh so i can copy and paste? and there seems to be an error to
    # long for me to sit here and type out" passed the symptom filter on the
    # word "error" and, being the longest recent note, won the blocker slot on
    # every step. It describes the operator's console ergonomics, which no
    # search engine can act on.
    r"|^\s*(?:can|could|should|would|will|do|does|did|how|why|what|is|are)\s+"
    r"(?:we|i|you|it|this|that)\b"
    r"|\bso i can\b|\bfor me to\b|\bcopy and paste\b",
    re.IGNORECASE,
)


async def _add_blocker_research(
    sources: list, *, environment, operator_notes, ctx, node_key, domain,
    node_description: Optional[str] = None,
) -> None:
    """§17.918 — append ONE deterministic query about what is BLOCKING this step.

    The prepass is anchored on the step's task text and therefore researches the
    TASK; a step the operator is stuck on needs the stuck-ness researched.
    Mirrors §17.882 on the fix path. Fail-soft: extra grounding must never break
    walkthrough generation.

    §17.1012 — extracted so both guide paths call it. It had lived inline in the
    NON-stream generator only, so the SPA path — `generate_guidance_stream`, the
    one the operator actually drives — never ran blocker research at all. That
    is the same stream-vs-non-stream divergence as §17.854 (environment
    grounding), §17.975 (research grounding) and §17.976 (the §17.912 floor),
    which is why this one is a shared function rather than a second copy.
    """
    try:
        bq = blocker_research_query(environment, operator_notes, ctx.title,
                                    task_text=node_description)  # §17.1440 — the step's own text
        if bq and bq not in {s.get("query") for s in sources}:
            from app.modules.assist_research_lib import _confirm_query
            sources.extend(await _confirm_query(
                bq, node_key=node_key, domain=domain, deep=True,
            ))
            logger.info("assist_guide_blocker_query node_key=%s q=%r",
                        node_key, bq[:120])
    except Exception as exc:
        logger.warning("assist_guide_blocker_query_failed: %s", exc)


# §17.1014 — line shapes for pulling a section out of stored guidance.
_FENCE_LINE_RE = re.compile(r"^\s*(?:```|~~~)")
_H2_LINE_RE = re.compile(r"^##\s+(?!#)")
_VERIFY_HEADING_RE = re.compile(r"verify|how\s+to\s+check|check\s+it", re.IGNORECASE)


# §17.1012 — how many trailing facts/notes the blocker search may consider, and
# the query length cap. The window is what stops a resolved problem from being
# researched forever; 8 covers the current step and the couple before it.
_BLOCKER_RECENT_WINDOW = 8
_BLOCKER_QUERY_MAX = 180


# §17.1439 — what a fact says WORKS is not a symptom. "Inside LXC container 101 (jellyfin), apt-get update now
# succeeds … without error" matched `error` and won ADD4's (router port forwarding) blocker query. Phrases of
# success are removed before the symptom test, so "X now succeeds but Y fails" still counts.
_RESOLVED_PHRASE_RE = re.compile(
    r"\b(?:without|with no|no(?:\s+more)?)\s+(?:an?\s+|any\s+)?(?:errors?|issues?|problems?|failures?|hangs?)\b"
    r"|\bno\s+longer\s+\w+(?:\s+\w+)?"
    r"|\b(?:now\s+)?(?:succeeds?|succeeded|works?|worked|resolved|fixed)\b",
    re.IGNORECASE,
)


# §17.1439 — words that say nothing about WHICH machine or task a fact is about ("apt-get" and "can get" share
# "get"; every guest is a "container").
_RELEVANCE_STOP = frozenset({
    "get", "got", "can", "its", "now", "not", "that", "this", "then", "when", "will", "has", "have", "had",
    "from", "into", "inside", "container", "lxc", "guest", "host", "machine", "operator", "fails", "failed",
    "error", "errors", "using", "use", "via", "all", "any", "one", "two", "so", "but", "also", "still",
    # the ledger's own words
    "engine", "measured", "recorded", "reopened", "done", "though", "list", "output", "shows", "returns",
    "true", "more", "state", "printed", "nothing",
})


def _is_symptom(text: str) -> bool:
    return bool(_BLOCKER_FACT_RE.search(_RESOLVED_PHRASE_RE.sub(" ", text)))


# §17.1440 — which machine a text is about: "VM 106", "container '111'", "LXC 120", or an IPv4 address.
_INSTANCE_ID_RE = re.compile(r"\b(?:VM|CT|LXC|container|guest)\s*'?(\d{2,5})'?", re.IGNORECASE)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.;!])\s+(?=[A-Z'\"(])|\s+(?:--|—)\s+")


# …and as a Proxmox command addresses it: `qm agent 106 ping`, `pct exec 111 -- …`.
_PVE_CMD_ID_RE = re.compile(r"\b(?:qm|pct)\s+[a-z-]+\s+(\d{2,5})\b")


def _machine_ids(text: str) -> set[str]:
    t = text or ""
    return ({f"#{n}" for n in _INSTANCE_ID_RE.findall(t)} | {f"#{n}" for n in _PVE_CMD_ID_RE.findall(t)}
            | set(_IPV4_RE.findall(t)))


def _symptom_sentences(fact: str) -> str:
    """The sentences of a fact that carry the symptom — a fact can be a paragraph of state ("container 120 is
    running; Caddy is active … serves Jellyfin/Prowlarr/Radarr … Let's Encrypt: Timeout during connect"), and
    only its broken part is the blocker. The whole fact when no single sentence carries it."""
    parts = [p for p in _SENTENCE_SPLIT_RE.split(fact or "") if p.strip()]
    hit = [p for p in parts if _is_symptom(p)]
    return " ".join(hit) if hit else fact


# A machine's name as the ledger writes it beside its number: "container 111 (control-panel)",
# "VM 106 (palworld-server)", "container 120 (caddy-proxy, 192.168.50.26)".
_MACHINE_NAME_RE = re.compile(r"\b(?:VM|CT|LXC|container)\s*'?\d{2,5}'?\s*\(\s*([A-Za-z][\w-]{2,})", re.IGNORECASE)
# A fact about the ENGINE's own machinery is not something to search the web for ("The local runner
# (pve-runner) refuses mutation verbs …" rode along on every step that mentioned apt or systemctl).
_ENGINE_INTERNAL_RE = re.compile(r"\b(?:local\s+runner|pve-runner|runner\s+helper|the\s+engine)\b", re.IGNORECASE)


def _names_machine(step_text: str, name: str) -> bool:
    flat = lambda t: re.sub(r"[\s_-]+", " ", t.lower())  # noqa: E731 — "control-panel" ≡ "control panel"
    return f" {flat(name)} " in f" {flat(re.sub(r'[^A-Za-z0-9_-]+', ' ', step_text))} "


def _fact_on_step(fact: str, step_text: str) -> bool:
    """§17.1440 — the facts window is session-wide, so a fact must show it is about this step before it is
    searched as the step's blocker. Measured on the live job: with the wider symptom vocabulary and word
    overlap against the step's assembled prompt (which carries the whole project brief), one fact about
    container 120 rode along on 151 of 178 steps.
    - a fact about the engine's own runner is never a web search;
    - a fact that names a MACHINE is about the steps on that machine — by number or address when the step
      names one ("VM 106 cannot resolve names" → "Give VM 106 a working nameserver", not container 111), by
      the machine's name otherwise ("container 111 (control-panel) is stopped" → "Build control panel
      backend");
    - otherwise the SYMPTOM sentence must share a distinctive word with the step's own title/description."""
    if _ENGINE_INTERNAL_RE.search(fact):
        return False
    fid = _machine_ids(fact)
    if fid:
        sid = _machine_ids(step_text)
        if sid:
            return bool(fid & sid)
        return any(_names_machine(step_text, n) for n in _MACHINE_NAME_RE.findall(fact))
    words = _distinctive(step_text) - _RELEVANCE_STOP
    return bool(words & (_distinctive(_symptom_sentences(fact)) - _RELEVANCE_STOP))


def blocker_research_query(
    environment: dict | None, operator_notes: list | None, title: str,
    *, task_text: str | None = None,
) -> str:
    """§17.918 — one deterministic query about what is actually BLOCKING this
    step, drawn from the facts ledger and operator notes. "" when the session
    records no blocker (a step going fine needs no blocker research).

    The mirror of §17.882's "one DETERMINISTIC error-derived query, always" on
    the fix path: same medicine, the surface that never got it.
    """
    # FACTS are distilled observations of the system; NOTES are whatever the
    # operator typed, complaints included. Prefer a fact, and only fall back to
    # notes when no fact records a blocker.
    def _pick(items) -> list[str]:
        out = []
        for it in items:
            t = " ".join(str(it).split())
            if t and _is_symptom(t) and not _BLOCKER_NOISE_RE.search(t):
                out.append(t)
        return out

    # §17.1012 — bound the search to RECENT entries before ranking. Facts and
    # notes are append-ordered, so the tail is the current state of the work.
    # Without this the ranking below runs over the session's entire history: on
    # the live homelab job that was 50 notes, and the winner was a resolved
    # VM-110 reboot hang that then rode along on the reverse-proxy, VPN,
    # validation and documentation steps alike. A blocker nobody is blocked on
    # is not a blocker; if nothing recent records one, returning "" is correct.
    facts = list((environment or {}).get("facts") or [])[-_BLOCKER_RECENT_WINDOW:]
    notes = list(operator_notes or [])[-_BLOCKER_RECENT_WINDOW:]
    # §17.1440 — a FACT earns the step's one blocker query by being about THIS step, judged on the step's own
    # text (title + description, never the project brief, which shares words with everything) — see
    # `_fact_on_step`. On-step facts first; with none, the operator's notes, which must share a title word.
    topic = _distinctive(title)
    step_text = f"{title}\n{task_text or ''}"
    candidates = [c for c in _pick(facts) if _fact_on_step(c, step_text)]
    if candidates:
        # the machine named on both sides first, then the symptom's overlap with the step, then the NEWEST
        # (facts are distilled measurements: the latest is the machine's current state — length was a proxy
        # for a rambling note, and made "VM 106 is stopped … recorded done" beat the newer, sharper "VM 106
        # cannot resolve names")
        candidates = [_symptom_sentences(c) for c in candidates]
        blocker = max(candidates, key=lambda c: (
            bool(_machine_ids(c) & _machine_ids(step_text)),
            len((_distinctive(step_text) - _RELEVANCE_STOP) & _distinctive(c)),
            candidates.index(c)))
    else:
        candidates = _pick((n or {}).get("text") or "" for n in notes)
        if not candidates:
            return ""
        # Prefer the MOST SPECIFIC blocker, not merely the newest: "installation hangs during the final system
        # configuration phase while downloading and installing security updates" retrieves an answer;
        # "installation is hung on rebooting" retrieves noise. §17.1012 — relevance to the step outranks
        # length, and a raw NOTE (whatever the operator typed) must share a title word to count at all.
        blocker = max(candidates, key=lambda c: (
            len(topic & _distinctive(c)), len(c[:220]), candidates.index(c)))
        if topic and not (topic & _distinctive(blocker)):
            logger.info("assist_blocker_query_off_topic node=%r skipped", title)
            return ""
    # Instance identifiers ("VM 106") are noise to a search engine; the
    # technology and the symptom are the signal.
    blocker = re.sub(r"\b(?:VM|CT|container)\s+\d{2,5}\b", "", blocker,
                     flags=re.IGNORECASE)
    blocker = re.sub(r"\s+", " ", blocker).strip(" .,:;-")
    # Instance identifiers are noise in the SUBJECT too — "VM 106" tells a
    # search engine nothing.
    subject_src = re.sub(r"\b(?:on|in)?\s*(?:VM|CT|container)\s+\d{2,5}\b", " ",
                         title or "", flags=re.IGNORECASE)
    subject = " ".join(w for w in subject_src.split()
                       if w.lower() not in _GENERIC_TITLE_WORDS)
    # §17.1439 — cut on a word boundary and drop what is left dangling: a hard [:60] ended ADD4's subject on
    # "Caddy proxy (192.168.1." — half an address and an open parenthesis.
    if len(subject) > 60:
        subject = subject[:61].rsplit(" ", 1)[0]
    subject = " ".join(w for w in subject.split()
                       if w.count("(") == w.count(")")
                       and not re.fullmatch(r"\d+(?:\.\d+)+\.?", w.strip("(),;:")))   # an address, whole or cut
    query = f"{subject} {blocker}".strip() if subject else blocker
    # §17.1020 — and the model, when the blocker is about that device.
    from app.modules.assist_render import hardware_for_text
    _hw = hardware_for_text(query, operator_notes)
    if _hw:
        query = " ".join(_hw) + " " + query
    # §17.1012 — cut on a WORD boundary. A hard [:180] ended queries mid-token
    # ("... plus it app"), and a dangling fragment is a term the search engine
    # matches on.
    if len(query) > _BLOCKER_QUERY_MAX:
        query = query[:_BLOCKER_QUERY_MAX].rsplit(" ", 1)[0]
    return query.strip(" .,:;-")
















# §17.961 — a URL inside a file the operator is WRITING is not a URL the engine
# is prescribing.
#
# Live, session 613dd1df/T33 (2026-09-06 17:41 and 17:46), two cautions in a row:
#
#   ⚠️ repeats something already tried … (`https://\${PVE_HOST}:8006/api2/json\``)
#   ⚠️ contains unverified URL(s) the engine could not trace to any source
#      (`https://${PVE_HOST}:8006/api2/json`)
#
# That string is a JavaScript template literal in the operator's own Express
# app. It is not an endpoint anyone can fetch, it has no provenance to trace,
# and it "repeats" only because the same source file was written twice.
#
# §17.956 fixed this for COMMANDS by skipping heredoc bodies in the per-line
# corpus. URLs escaped that fix because both URL gates extract them by regex
# over the WHOLE text, independently of command granularity — deliberately, so
# that a URL buried in a chained command still counts. The body of a heredoc is
# the one place that reasoning does not hold.
#
# Cost of leaving it: these two banners are what the operator was reacting to
# with "i'm confused why we are doing this again, it appears to be working, did
# you read through the whole pasted command sequence?"






# §17.954 — a repeat that is not the IMMEDIATE action is not the engine going
# in circles.
#
# Live (session 613dd1df/T31, 2026-09-06 12:09): the fix was correct. It read
# the real template filename out of the operator's own `pvesm list local`
# output and opened with a NEW `pct create … debian-12-standard_12.12-1_amd64
# .tar.zst`. Its step 2 then re-listed `pct set 111 --net0 firewall=1`, which
# had failed exactly once, for the single reason that container 111 did not
# exist yet — the very thing step 1 creates. The banner told the operator to
# distrust a fix that was right, and "reply 'different approach'" would have
# thrown away the correct answer.
#
# §17.913 exempted idempotent lifecycle commands and §17.916 required evidence
# the operator actually RAN it; this is the third class — a prerequisite step
# further down a sequence whose earlier failure the same fix repairs above it.
# The gate exists (§17.882/906) to stop the engine RE-HANDING the same
# immediate action, so that is what it now warns about. A hit deeper in the
# walkthrough is the fix making progress, not repeating itself.
#
# URLs are deliberately exempt from the demotion: a re-prescribed failing
# endpoint is wrong wherever it appears, and §17.883's version-guess skeleton
# match is the whole reason the URL half of this gate exists.











# §17.909 — the research query is built from the OPERATOR'S SYMPTOM, not the
# step's task. §17.882 built it as `step title + first error line`, and on the
# live T23 marathon that produced, for six consecutive blocker reports:
#
#   "Install PalWorld server curtin command in-target'"
#   "Install PalWorld server when attempting to set up the ubuntu server, it
#    continues to hang. I thing it would be bes"
#   "Install PalWorld server It got hung up on install again, however it appears
#    to be when installing the openssh-serv"
#
# Three compounding defects. (a) The step title ANCHORS retrieval on the wrong
# subject: the operator was fighting the Ubuntu installer, and every query was
# steered at PalWorld/SteamCMD. (b) Conversational filler ("I thing it would be
# best to", "I appear to have been mistaken") ate the character budget. (c) The
# 130-char cap then truncated the actual diagnostic terms — "downloading and
# installing security update" never survived into a single query.
#
# A blocker is frequently UPSTREAM of the step it is blocking. When the operator
# names their own subject, that subject is the query.

# "hung"/"stuck"/"frozen" were absent from the §17.882 line detector, so a HANG —
# the most common non-error blocker — never even registered as the error line.
_SYMPTOM_LINE_RE = (
    # §17.1027 — a symptom word must START a word: unanchored, "hang" matched
    # inside "changes", so the two-word status "no changes" read as a failure
    # and was researched as one. Suffixes stay free ("fail" → "failed").
    r"(?<![A-Za-z])(?:"
    r"error|fail|not found|not in |unable|denied|refus|timeout|timed out|"
    r"invalid|cannot|can't|no such|returned status|unexpected|corrupt|E:|"
    r"curl: \(|hang|hung|hangs|stuck|frozen|freeze|unresponsive|crash|panic|"
    r"no progress|never finish|won't boot|wont boot|"
    # §17.1446 — "loop" alone matched `LOOPBACK` in every `ip a`: ADD4's healthy `pct exec 120 -- ip a`
    # (turn 3147) read as a failure, and its loopback line became the search query.
    r"loop(?:s|ing|ed)?(?![A-Za-z])"
    r")"
)

# §17.1018 — tokens that are unique to ONE occurrence of an event. A timestamp,
# a unix epoch or a PID cannot match any document, and including them costs the
# query the terms that could. Live queries this stripped:
#   'caddy-proxy level error Sep 11 14:41:01 caddy-proxy caddy[1797]:
#    {"level":"error","ts":1789137661.7748446,"logger":"tls.obtain'
#   'root@pve:~# echo "=== Firewall ==='
_VOLATILE_TOKEN_RE = __import__("re").compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"   # ISO
    r"|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}\s+"
    r"\d{2}:\d{2}:\d{2}"                                                  # syslog
    r"|\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"                                  # bare clock
    r"|\b1[0-9]{9}(?:\.\d+)?\b"                                            # unix epoch
    r"|\[\d{2,7}\]"                                                        # [1797] pid
    r"|\b[0-9a-f]{12,}\b",                                                 # long hex ids
    __import__("re").IGNORECASE,
)

# A pasted shell prompt is the operator's machine, not the subject of a search.
_SHELL_PROMPT_PREFIX_RE = __import__("re").compile(
    r"^\s*(?:\[?[\w.-]+@[\w.-]+[^$#>]*\]?\s*[$#>]|PS\s+[A-Z]:\\[^>]*>)\s*")

# Hedges and first-person narration carry no retrieval signal and crowd out the
# terms that do.
_QUERY_FILLER_RE = __import__("re").compile(
    r"\b(?:i\s+(?:think|thing|guess|believe|assume|appear\s+to\s+have\s+been\s+"
    r"mistaken|viewed\s+the\s+full\s+logs\s+and)|it\s+(?:appears?|seems?)"
    r"(?:\s+to\s+be|\s+that|\s+as\s+though)?|perhaps|maybe|however|actually|"
    r"basically|i\s+would|we\s+should|it\s+would\s+be\s+best\s+to|"
    r"when\s+(?:attempting|trying)\s+to|now\s+its|now\s+it's"
    # §17.1018 — narration that describes where the operator IS looking. Live:
    # "i am in the spectrum app under the router, which is where the DNS server
    # forwarding is but it only lists Primary DNS Server and Secondary DNS
    # server" went to the search engine verbatim, 148 chars of first person.
    r"|i(?:'?m|\s+am)\s+(?:in|on|at|under|looking\s+at)|i\s+(?:see|went\s+to|"
    r"clicked|opened|checked|found|only\s+see)|which\s+is\s+where|"
    r"but\s+it\s+only\s+(?:lists?|shows?|has)|it\s+only\s+(?:lists?|shows?|has)|"
    r"there\s+(?:is|are)\s+only)\b",
    __import__("re").IGNORECASE,
)

# A quoted span or a hyphen/dot identifier is the operator naming a thing.
_SIGNAL_TOKEN_RE = __import__("re").compile(
    r"'([^']{4,70})'|\"([^\"]{4,70})\"|`([^`]{4,70})`"
    r"|\b([a-z][a-z0-9]*(?:[-_.][a-z0-9]+)+)\b",
    __import__("re").IGNORECASE,
)


# The operator's PROPOSAL is not the symptom. "I think we should destroy this
# VM and start over" steers retrieval at how to delete a VM — live, four of six
# queries carried a "start over"/"destroy the curren" tail.
_PROPOSAL_CLAUSE_RE = __import__("re").compile(
    r"[^.;!?]*\b(?:start(?:ing)?\s+over|destroy|delete|remove\s+this|recreate|"
    r"rebuild|wipe|from\s+the\s+beginning|from\s+scratch)\b[^.;!?]*",
    __import__("re").IGNORECASE,
)

# Words that name no subject. A title contributes to a query only through its
# DISTINCTIVE terms — "Install PalWorld server" contributes "palworld", and if
# the operator never mentions PalWorld, the title is the wrong anchor entirely.
_GENERIC_TITLE_WORDS = frozenset({
    "install", "installing", "installation", "setup", "set", "up", "configure",
    "configuring", "config", "create", "creating", "add", "adding", "deploy",
    "deploying", "server", "service", "system", "the", "a", "an", "and", "or",
    "for", "to", "of", "on", "in", "with", "run", "running", "start", "enable",
    "build", "building", "new", "step", "verify", "test", "check",
})


def _distinctive(title: str) -> set[str]:
    return {w for w in (
        __import__("re").sub(r"[^a-z0-9 ]", " ", (title or "").lower()).split()
    ) if w and w not in _GENERIC_TITLE_WORDS and len(w) > 2}


def _symptom_tokens(line: str) -> list[str]:
    """Quoted phrases and identifier-shaped words — what the operator NAMED."""
    out: list[str] = []
    for m in _SIGNAL_TOKEN_RE.finditer(line or ""):
        tok = next((g for g in m.groups() if g), "").strip()
        if tok and tok.lower() not in {t.lower() for t in out}:
            out.append(tok)
    return out


def _error_focus_query(title: str, error_text: str,
                       operator_notes: list | None = None) -> str:
    """§17.882/909 — a DETERMINISTIC research query from the operator's symptom.

    Leads with what the operator described; the step title is appended ONLY when
    the symptom does not already name its own subject, because a blocker is
    often upstream of the step it blocks.
    """
    import re as _re
    line = ""
    for ln in (error_text or "").splitlines():
        s_ = ln.strip()
        if s_ and _re.search(_SYMPTOM_LINE_RE, s_, _re.I):
            line = s_
            break
    if not line:
        tail = [s_.strip() for s_ in (error_text or "").splitlines() if s_.strip()]
        line = tail[-1] if tail else ""
    # Drop the operator's proposed remedy, but never the whole line.
    without_proposal = _PROPOSAL_CLAUSE_RE.sub(" ", line)
    if without_proposal.strip(" ,.;:-"):
        line = without_proposal
    # §17.1018 — strip the machine's own bookkeeping before the filler pass:
    # a prompt prefix, then timestamps/epochs/PIDs that can match no document.
    line = _SHELL_PROMPT_PREFIX_RE.sub("", line)
    line = _VOLATILE_TOKEN_RE.sub(" ", line)
    line = _re.sub(r"\s+", " ", _QUERY_FILLER_RE.sub(" ", line)).strip(" ,.;:-'\"")
    if not line:
        return " ".join((title or "").split()[:6]).strip()

    # The title anchors the query ONLY when the operator is talking about the
    # thing it names. A blocker upstream of the step shares none of its
    # distinctive vocabulary, and prefixing it there points retrieval at the
    # wrong subject — the whole §17.909 defect.
    distinctive = _distinctive(title)
    lowered = line.lower()
    on_topic = any(w in lowered for w in distinctive) if distinctive else True

    lead = " ".join(_symptom_tokens(line)[:3])
    if on_topic:
        title_part = " ".join((title or "").split()[:6])
        body = f"{title_part} {line}"
    else:
        # §17.1018 — `lead` is drawn FROM `line`, so prefixing it repeated the
        # query's own opening words: "caddy-proxy level error caddy-proxy level
        # error Sep 11 …". It only earns its place when it surfaces terms the
        # line does not already start with.
        body = (f"{lead} {line}"
                if lead and not line.lower().startswith(lead.lower())
                else line)
    # §17.1020 — lead with the operator's own model when the symptom is about
    # that device. This is the fix path's LAST line of grounding: when the LLM
    # query generator declines, §17.882's deterministic query is the only one
    # that runs, and it knew nothing about the hardware.
    from app.modules.assist_render import hardware_for_text
    _models = hardware_for_text(f"{title} {line}", operator_notes)
    if _models:
        body = " ".join(_models) + " " + body
    body = _re.sub(r"\s+", " ", body)
    # Filler removal leaves orphaned punctuation ("again. , it was on the …").
    body = _re.sub(r"\s+([,;:.])", r"\1", body)
    body = _re.sub(r"([,;:.])\s*[,;:.]+", r"\1", body)
    return body.strip(" ,.;:-").strip()[:150]














async def enforce_resource_kinds(
    *, text_out: str, environment: Optional[dict], messages: list[dict],
    role: str, label: str,
) -> tuple[str, list[dict], bool]:
    """§17.898 — redraw-once enforcement of the VM/container verb against the
    confirmed facts. Same contract as ``enforce_banned_values``: returns
    ``(text, remaining_hits, redrew)`` and fail-soft on any model failure."""
    from app.modules.assist_gates import run_gate
    kinds = resource_kinds_from_facts(environment)
    hits = run_gate("resource_kind", find_resource_kind_violations, text_out, kinds, default=[])
    if not hits:
        return text_out, [], False
    logger.warning(
        "assist_resource_kind_violation label=%s hits=%s (regenerating)",
        label, ",".join(f"{h['id']}:{h['used']}->{h['correct']}" for h in hits),
    )
    directive = (
        "REGENERATION NOTICE: your draft addressed the wrong RESOURCE TYPE. "
        "Proxmox uses `qm` for VMs and `pct` for LXC containers; these ids are "
        "recorded in the confirmed facts as:\n"
        + "\n".join(
            f"- {h['id']} is {_kind_word(h['correct'])} — you wrote "
            f"`{h['command']}`" for h in hits[:5])
        + "\nRewrite every affected command with the correct tool for that "
          "resource type. If a step genuinely needs the other type, say so and "
          "explain — do not silently switch verbs. Output the corrected reply "
          "in full."
    )
    try:
        resp = await chat_until_nonempty(
            model_router.chat,
            list(messages) + [
                {"role": "assistant", "content": text_out},
                {"role": "user", "content": directive},
            ],
            {"role": role},
            temperature=0.3, max_tokens=settings.assist_guide_max_tokens,
            draws=2, label=f"{label}_reskind_regen", think_off_rescue=True,
        )
        new = (resp.text or "").strip() if (resp and resp.success) else ""
    except Exception:
        new = ""
    if not new:
        return text_out, hits, False
    return new, run_gate("resource_kind", find_resource_kind_violations, new, kinds, default=[]), True




async def enforce_banned_values(
    *, text_out: str, environment: Optional[dict], messages: list[dict],
    role: str, label: str,
) -> tuple[str, list[dict], bool]:
    """§17.893 — redraw-once enforcement: if the draft uses a banned value,
    regenerate with the violation NAMED; a still-dirty redraw returns its
    remaining hits for the caller to flag visibly. Returns
    ``(text, remaining_hits, redrew)``. Fail-soft: any model failure keeps the
    original draft with its hits."""
    from app.modules.assist_gates import run_gate
    banned = (environment or {}).get("banned_values") or []
    hits = run_gate("banned_values", find_banned_values, text_out, banned, default=[])
    if not hits:
        return text_out, [], False
    logger.warning("assist_banned_value_violation label=%s values=%s (regenerating)",
                   label, ",".join(h["value"] for h in hits))
    directive = (
        "REGENERATION NOTICE: your draft used value(s) the operator has "
        "EXPLICITLY ruled out for new use:\n"
        + "\n".join(f"- `{h['value']}`" + (f" — {h['reason']}" if h["reason"] else "")
                    for h in hits[:5])
        + "\nReplace EVERY occurrence — commands, verification checks, prose — "
          "with a correct or freshly-chosen value that fits this step. Output "
          "the corrected walkthrough in full."
    )
    try:
        resp = await chat_until_nonempty(
            model_router.chat,
            list(messages) + [
                {"role": "assistant", "content": text_out},
                {"role": "user", "content": directive},
            ],
            {"role": role},
            temperature=0.3, max_tokens=settings.assist_guide_max_tokens,
            draws=2, label=f"{label}_banned_regen", think_off_rescue=True,
        )
        new = (resp.text or "").strip() if (resp and resp.success) else ""
    except Exception:
        new = ""
    if not new:
        return text_out, hits, False
    return new, run_gate("banned_values", find_banned_values, new, banned, default=[]), True


async def enforce_coherence(
    *, text_out: str, messages: list[dict], role: str, label: str,
) -> tuple[str, dict, str]:
    """§17.1098 — single-action + no-self-contradiction enforcement.

    Detects (deterministically) a walkthrough that holds more than one action or
    that stops a resource then uses it. Policy: regenerate ONCE with the problem
    named; if the redraw is still not a single coherent action, CLIP to the first
    action and hold the rest for the next step. A stubborn contradiction that
    survives is FLAGGED visibly rather than shipped silently.

    Returns ``(durable_text, meta, stream_block)``:
    - ``durable_text`` — what to persist / reload (may be regenerated or clipped);
    - ``meta`` — ``{}`` when clean, else the action taken and the issues found;
    - ``stream_block`` — the delta to append on the STREAM path so the operator
      sees the correction (``""`` when clean). The non-stream caller uses
      ``durable_text`` and can ignore the block.

    Fail-soft: any model failure falls back to clip-or-flag; a detector crash is
    contained by ``run_gate`` and the turn proceeds with the original draft.
    """
    from app.modules import assist_coherence as coh
    from app.modules.assist_gates import run_gate

    if not (text_out or "").strip():
        return text_out, {}, ""

    # §17.1441 — never "press ✓ Done and I'll give the rest": Done closes the step. Deterministic, first.
    defused = 0
    if run_gate("no_premature_done", coh.premature_done_issue, text_out, default=[]):
        text_out, defused = coh.defuse_premature_done(text_out)
        logger.warning("assist_premature_done_defused label=%s n=%d", label, defused)

    ma = run_gate("single_action", coh.multi_action_issue, text_out, default=None)
    sc = run_gate("no_self_contradiction", coh.self_contradictions, text_out, default=[])
    issues: dict = {}
    if ma:
        issues["multi_action"] = ma
    if sc:
        issues["contradictions"] = sc
    if not issues:
        return (text_out, {"action": "defused_done", "issues": {"premature_done": defused}}, "") if defused \
            else (text_out, {}, "")

    logger.warning("assist_coherence_violation label=%s multi_action=%s contradictions=%d (regenerating)",
                   label, bool(ma), len(sc))

    # (1) regenerate once, naming the problem.
    new = ""
    try:
        resp = await chat_until_nonempty(
            model_router.chat,
            list(messages) + [
                {"role": "assistant", "content": text_out},
                {"role": "user", "content": coh.coherence_directive(issues)},
            ],
            {"role": role},
            temperature=0.3, max_tokens=settings.assist_guide_max_tokens,
            draws=2, label=f"{label}_coherence_regen", think_off_rescue=True,
        )
        new = (resp.text or "").strip() if (resp and resp.success) else ""
    except Exception:
        new = ""

    if new and run_gate("no_premature_done", coh.premature_done_issue, new, default=[]):
        # §17.2486 — the redraw is held to the same ✓Done rule as the draft:
        # it used to be accepted on coherence_issues alone (which does not
        # include premature_done), so "press ✓ Done and I'll give you the rest"
        # came back in the regenerated copy and was persisted.
        new, _d2 = coh.defuse_premature_done(new)
        defused += _d2
        logger.warning("assist_premature_done_defused label=%s n=%d (redraw)", label, _d2)
    if new:
        redo = coh.coherence_issues(new)
        if not redo:
            block = ("\n\n---\n♻️ **Rewritten as one step** — the draft above tried "
                     "to do more than one thing; this version keeps just the first "
                     "action (the corrected copy is what gets saved):\n\n" + new)
            return new, {"action": "regenerated", "issues": issues}, block
        # a cleaner-but-still-imperfect redraw is a better base to clip than the original
        if len(coh.coherence_issues(new).get("contradictions", [])) < len(sc):
            text_out = new
            issues = redo

    # (2) clip to the first action.
    clipped, did = coh.first_action_only(text_out)
    if did:
        block = ("\n\n---\n✳️ **Trimmed to one action** — this walkthrough had more "
                 "than one; keeping the first. When it's done, tell me what you see and I'll "
                 "give you the next part of this step.\n\n" + clipped)   # §17.1441
        return clipped, {"action": "clipped", "issues": issues}, block

    # (3) can't cleanly clip (single-block contradiction) — flag it visibly.
    warn = coh.contradiction_warning(issues)
    return text_out + warn, {"action": "flagged", "issues": issues}, warn


# ── §17.2482 — the post-draft gate pipeline, declared ONCE ────────────────
#
# generate_guidance and generate_guidance_stream each listed their own
# post-draft gates, and they drifted for the seventh time: the stream (the SPA
# path) ran coherence + banned values only, so a walkthrough that presupposed
# its own step was done (§17.919) or drove a VM with `pct` (§17.898) streamed,
# persisted and replayed uncorrected. Both now call apply_draft_gates; the
# gate list and order live here, every detector runs through run_gate, and
# tests/test_assist_gates_registry.py holds both callers to it.
from app.modules.assist_gates import DRAFT_GATES  # noqa: E402 — the list lives in the registry

_STREAM_REASONS = {
    "multi_action": "♻️ Rewritten as ONE action — the first draft asked for several commands at once.",
    "defused_done": "♻️ Corrected — ✓ Done closes this step, so the next part comes when you tell me.",
    "contradiction": "♻️ Rewritten — the first draft contradicted itself.",
    "banned": "♻️ Rewritten — the first draft used a value you ruled out.",
    "reskind": "♻️ Rewritten — the first draft addressed a VM or container with the wrong tool.",
}


def presupposed_caution(title: str) -> str:
    """The flag for a walkthrough that still reads as if its step is done."""
    return ("⚠️ **Caution:** this walkthrough reads as though \""
            + (title or "this step") + "\" is already done, and it is "
            "not — treat its steps as unverified and tell me where you "
            "actually are.")


def _presupposed_directive(title: str, hits: list[dict]) -> str:
    return (
        "\n\n---\nREGENERATION NOTICE:\n"
        f"Your previous draft asserted that \"{title}\" has ALREADY been "
        "done, and wrote the steps that come AFTER it. It has NOT been done "
        "— that is why the operator is on this step. Offending text:\n"
        + "\n".join(f"- \"{h['sentence']}\"" for h in hits[:3])
        + "\nWrite the walkthrough that ACHIEVES the step, from where the "
          "operator actually is. Configuration values in the prompt describe "
          "how a resource is set up; they do NOT mean the work inside it has "
          "been performed. Do not add a 'Prerequisites' line asserting the "
          "step is already complete.")


def draft_candidate_hits(text_out: str, *, environment: Optional[dict], title: str) -> list[str]:
    """§17.2482 — the DRAFT_GATES a candidate text trips (deterministic, no
    model). A regenerated candidate that trips any of them is not "better"
    than the draft it would replace — the guide grounding regen used to check
    presupposed completion only."""
    from app.modules import assist_coherence as coh
    from app.modules.assist_gates import run_gate

    if not (text_out or "").strip():
        return []
    checks = {
        "no_premature_done": (coh.premature_done_issue, (text_out,)),
        "single_action": (coh.multi_action_issue, (text_out,)),
        "no_self_contradiction": (coh.self_contradictions, (text_out,)),
        "banned_values": (find_banned_values, (text_out, (environment or {}).get("banned_values") or [])),
        "resource_kind": (find_resource_kind_violations, (text_out, resource_kinds_from_facts(environment))),
        "presupposed_completion": (find_presupposed_completion, (text_out, title)),
    }
    return [name for name in DRAFT_GATES
            if name in checks and run_gate(name, checks[name][0], *checks[name][1], default=None)]


async def apply_draft_gates(
    *, text_out: str, messages: list[dict], role: str, label: str,
    environment: Optional[dict], title: str, node_key: str, stream: bool,
) -> tuple[str, dict, list[dict]]:
    """§17.2482 — run every DRAFT_GATES gate on a fresh walkthrough draft.

    Returns ``(text, meta, events)``. ``meta`` carries ``coherence``,
    ``banned_value_violations``, ``resource_kind_violations`` and
    ``presupposed``. ``events`` are the stream frames (``replace`` for a
    correction, ``delta`` for a flag) — empty when ``stream`` is False.

    Non-stream: regenerate (coherence, banned values, resource kind) and RETRY
    the presupposed-completion redraw (§17.921), keeping the first clean draw.
    Stream: the operator already watched the draft, so a clean redraw REPLACES
    it, a surviving violation is flagged as a final delta, and presupposed
    completion is annotated (the §17.919 caution), not regenerated.
    """
    from app.modules.assist_gates import run_gate

    meta: dict[str, Any] = {"coherence": {}, "banned_value_violations": [],
                            "resource_kind_violations": [], "presupposed": []}
    events: list[dict] = []
    if not text_out:
        return text_out, meta, events

    # 1. one coherent action (no_premature_done, single_action, no_self_contradiction)
    before = text_out
    text_out, coh_meta, coh_block = await enforce_coherence(
        text_out=text_out, messages=messages, role=role, label=label)
    meta["coherence"] = coh_meta
    if stream:
        if coh_meta and text_out != before:
            reason = (_STREAM_REASONS["multi_action"] if (coh_meta.get("issues") or {}).get("multi_action")
                      else _STREAM_REASONS["defused_done"] if coh_meta.get("action") == "defused_done"
                      else _STREAM_REASONS["contradiction"])
            events.append({"type": "replace", "text": text_out, "reason": reason})
        elif coh_block:
            events.append({"type": "delta", "text": coh_block})

    # 2./3. banned values (§17.893) and resource kind (§17.898): same contract
    for key, enforce, warn_fn, reason in (
        ("banned_value_violations", enforce_banned_values, banned_values_warning, _STREAM_REASONS["banned"]),
        ("resource_kind_violations", enforce_resource_kinds, resource_kind_warning, _STREAM_REASONS["reskind"]),
    ):
        new, hits, redrew = await enforce(
            text_out=text_out, environment=environment, messages=messages, role=role, label=label)
        if stream:
            if redrew and new != text_out and not hits:
                text_out = new
                events.append({"type": "replace", "text": new, "reason": reason})
            elif hits:
                w = warn_fn(hits)
                text_out += w
                events.append({"type": "delta", "text": w})
        else:
            text_out = new
            if hits:
                text_out += warn_fn(hits)
        meta[key] = hits

    # 4. presupposed completion (§17.919 / §17.921)
    presupposed = run_gate("presupposed_completion", find_presupposed_completion,
                           text_out, title, default=[]) or []
    if presupposed:
        logger.warning(
            "assist_guide_presupposes_completion node_key=%s title=%r sentence=%r%s",
            node_key, title, presupposed[0]["sentence"][:120], " (stream)" if stream else "")
    if presupposed and not stream:
        directive = _presupposed_directive(title, presupposed)
        retry_messages = list(messages[:-1]) + [
            {"role": "user", "content": (messages[-1].get("content") or "") + directive}]
        for attempt in range(settings.assist_guide_presupposed_retries):
            try:
                regen = await chat_until_nonempty(
                    model_router.chat, retry_messages, {"role": role},
                    temperature=0.3, max_tokens=settings.assist_guide_max_tokens,
                    draws=2, label="assist_guide_presupposed_regen", think_off_rescue=True,
                )
            except Exception as exc:
                logger.warning("assist_guide_presupposed_regen_failed: %s", exc)
                break
            regen_text = (regen.text or "").strip() if (regen and regen.success) else ""
            if not regen_text:
                continue
            still = run_gate("presupposed_completion", find_presupposed_completion,
                             regen_text, title, default=[]) or []
            text_out, presupposed = regen_text, still
            if not still:
                logger.info("assist_guide_presupposed_cleared node_key=%s attempt=%d",
                            node_key, attempt + 1)
                break
        if presupposed:
            text_out = presupposed_caution(title) + "\n\n" + text_out
    elif presupposed:
        caution = "\n\n---\n" + presupposed_caution(title)
        text_out += caution
        events.append({"type": "delta", "text": caution})
    meta["presupposed"] = [h.get("sentence", "")[:160] for h in presupposed]
    return text_out, meta, events


def guide_integrity_warning(text_out: str, user_prompt: str, failed_commands: str,
                            runner_ledger: Optional[list[dict]] = None) -> str:
    """§17.887 (audit #8) — the §17.882/883 gates for GUIDE output. Returns a
    warning block to append ("" when clean). Guides get flag-don't-regen: a
    visible warning beats doubled latency on every walkthrough, and the live
    radarr.video guessed-URL incident entered through a guide."""
    if not (text_out or "").strip():
        return ""
    bits = []
    if (failed_commands or "").strip():
        hits = find_repeated_failed(text_out, failed_commands)
        if hits:
            bits.append("re-prescribes something ALREADY TRIED on this step "
                        "that did not resolve it (" +
                        "; ".join(f"`{h[:70]}`" for h in hits[:2]) + ")")
    # §17.906 — a guide emits commands too, and the live `order=scsi0;net0;cdrom`
    # reached the operator this way. Guides get flag-don't-regen (§17.887).
    shell_unsafe = find_shell_unsafe_commands(text_out)
    if shell_unsafe:
        bits.append("contains a command the shell will SPLIT on an unquoted "
                    "separator — only the text before it reaches the program (" +
                    "; ".join(f"`{h['token'][:70]}`" for h in shell_unsafe[:2]) + ")")
    # §17.1166 — the backstop behind runner_ledger_block: the walkthrough was
    # handed these answers and asked for them anyway.
    try:
        from app.modules.assist_runner_lookup import find_repeated_lookups
        _again = find_repeated_lookups(text_out, runner_ledger)
    except Exception:
        _again = []
    if _again:
        bits.append("asks you to run command(s) whose answer is already on file ("
                    + "; ".join(f"`{h['command'][:60]}`" for h in _again[:2])
                    + ") — " + _again[0]["known"])
    novel = find_novel_urls(text_out, (user_prompt or "") + "\n" + (failed_commands or ""))
    if novel:
        bits.append("contains download URL(s) not traceable to research, the "
                    "playbook, or your own output (" +
                    "; ".join(f"`{n[:70]}`" for n in novel[:2]) + ") — verify before running")
    if not bits:
        return ""
    return ("\n\n---\n⚠️ **Integrity check:** this walkthrough " +
            " and ".join(bits) + ". Reply \"different approach\" to force a method change.")


def fix_rewrite_line(*, hits=(), novel=(), banned=(), reskind=(), shell=(), look=(),
                     contra=(), redundant=()) -> str:
    """§17.2201 — the status line a fix regeneration shows while it runs: WHY the
    first draft is being rewritten, in the operator's words, naming the first
    offending command or value. Same families, same order as the visible
    warning a still-dirty regeneration carries (§17.2191)."""
    bits: list[str] = []
    if redundant:
        _c = str((redundant[0] or {}).get("command") or "")[:60] if isinstance(redundant[0], dict) else ""
        bits.append(f"it asked again for output already on file (`{_c}`)" if _c
                    else "it asked again for output already on file")
    if contra:
        bits.append("it called a confirmed value fake")
    if look:
        bits.append("it changed the system before reading its current state")
    if shell:
        bits.append("a command in it would be split by the shell")
    if reskind:
        bits.append("it addressed the wrong resource type")
    if hits:
        bits.append(f"it repeated a command you already ran (`{str(hits[0])[:60]}`)")
    if novel:
        bits.append(f"it used a URL no source backs (`{str(novel[0])[:60]}`)")
    if banned:
        _v = str((banned[0] or {}).get("value") or "")[:40] if isinstance(banned[0], dict) else ""
        bits.append(f"it used a value you ruled out (`{_v}`)" if _v else "it used a value you ruled out")
    if not bits:
        return "Rewriting the fix…"
    return "Rewriting the fix: " + "; ".join(bits[:3]) + (" (and more)" if len(bits) > 3 else "") + "…"


@tagged_calls("assist.fix.write")  # §17.2197
async def generate_fix(
    *,
    ctx: StepContext,
    error_text: str,
    research: bool,
    environment: Optional[dict] = None,
    node_key: str,
    domain: Optional[str] = None,
    verbosity: str = "normal",
    job_digest: Optional[str] = None,
    operator_notes: Optional[list[dict]] = None,
    conversation: Optional[str] = None,
    failure_streak: int = 0,
    failed_commands: Optional[str] = None,
    prescribed_commands: Optional[str] = None,  # §17.898
    recent_replies: Optional[list[str]] = None,  # §17.925
    hypotheses: Optional[dict] = None,  # §17.973
    step_recap: Optional[str] = None,  # §17.1027 — the OPEN item is the fallback subject
    operator_conversation: Optional[str] = None,  # §17.1028 — operator-authored dialogue only
    runner_ledger: Optional[list[dict]] = None,  # §17.1158 — what the local runner already ran this session
    session_id: Optional[str] = None,  # §17.1437 — the step's kept sources
    db=None,
    progress: Optional[ProgressFn] = None,  # §17.2201 — None → the turn's status line
) -> dict:
    """Diagnose an operator-reported error on a step and produce corrected steps.

    Conversational (not persisted). Reuses the research pre-pass with the error
    folded into the task text so unknown-detection surfaces error-specific
    lookups. Returns ``{"fix": str, "guidance_meta": dict, "status": str}``
    (``fix`` key so it can't be confused with persisted guidance). Fail-soft.

    §17.2201 — every awaited stage (research, the draft, each regeneration with
    its reason) reports one plain line through ``progress``: this function ran
    ~27 s (p50) behind a single "Diagnosing the error…" status frame.
    """
    role = settings.assist_guide_model_role
    say = progress_or_note(progress)
    # §17.873 — cap the pasted error like every other evidence site ([:6000]
    # house pattern) but keep the TAIL: shell errors live at the end of long
    # output. Live incident: a 9.9k-char paste interpolated UNTRUNCATED (twice
    # — prepass task_text + the prompt section) starved the thinking model into
    # 3/3 empty draws (§17.465) → "(no fix returned)".
    if len(error_text or "") > 6000:
        error_text = "(earlier output truncated)\n…" + error_text[-6000:]

    # §17.881 — repeat-failure escalation. At the streak threshold the current
    # METHOD is failing, not just its last command: floor the research budget
    # (a single generic query re-fed the same weak grounding three fixes in a
    # row live) and demand a materially different approach below.
    escalated = failure_streak >= settings.assist_fix_streak_threshold
    # §17.1027 — what this turn actually needs to know, decided BEFORE any
    # query is built. Live, the deterministic fallback below searched the open
    # web for `qm config 106`, `pct exec 111 -- ls -la /opt` and `no changes`:
    # the operator's typed command, or a two-word status, was the whole query.
    # A paste with no failure line and no question is researched by the step's
    # recorded OPEN item — the live blocker — or not at all.
    from app.modules.assist_evidence import derive_need, rank_evidence, verify_answer
    need = derive_need(error_text, title=ctx.title, step_recap=step_recap,
                       operator_notes=operator_notes)
    sources: list[dict] = []
    _research_rep = start_research_report() if research else None  # §17.2203
    if research:
        max_q = settings.assist_guide_max_research_queries
        if escalated:
            max_q = max(3, max_q)
        # §17.974 — research the REMAINING space, not the same symptom again.
        #
        # Verified before writing this: the prepass was fed the step prompt plus
        # the operator's latest error, and — only once escalated — a generic
        # "previous fixes did not resolve it". It never named WHICH causes had
        # been eliminated, so every turn re-grounded on the same symptom and the
        # model kept drawing from the same well. That is why T34 re-diagnosed
        # "App.jsx is corrupted" four times: the research behind each of those
        # fixes was asking the same question.
        #
        # §17.973 now knows exactly what is closed. Naming it here is the whole
        # connection — the queries are generated from this text.
        _elim = list((hypotheses or {}).get("eliminated") or [])
        _elim_block = ""
        if _elim:
            _elim_block = (
                "\n\nCauses ALREADY tested on this step and eliminated — do NOT "
                "research these again, and do not look for variations of them:\n"
                + "\n".join(f"- {d}" for d in _elim[-8:])
                + "\nSearch for causes that are NOT in that list, including ones "
                  "UPSTREAM of this step and ones in the files or services this "
                  "session itself created.")
        sources = await _research_prepass(
            task_text=f"{ctx.base_prompt}\n\nOperator hit this error:\n{error_text}"
                      + _elim_block
                      + ("\n\n(Note: this is a REPEATED failure — previous fixes did "
                         "not resolve it; look up the current OFFICIAL method, not "
                         "variations of the failing one.)" if escalated else ""),
            tool=ctx.tool,
            role=role,
            max_queries=max_q,
            node_key=node_key,
            domain=domain,
            # §17.975 — the fix path had NO environment grounding. §17.771 gave
            # it to guide/decision and §17.854 restored it on the stream path;
            # this call was never included, so every troubleshooting query was
            # generated blind to the operator's actual system — on the one path
            # that only runs when something is already wrong.
            environment_block=render_research_grounding(
                environment, operator_notes),  # §17.975 · §17.1018 hardware
            deep=True,  # §17.500 — troubleshooting wants real doc content, not snippets
            progress=progress,  # §17.2201
        )
        # §17.882 — one DETERMINISTIC error-derived query, always. The
        # LLM query generator emitted the same generic query five fixes in a
        # row live; grounding on the ACTUAL error must not depend on it.
        # §17.1027 — the query is the NEED's query: the symptom query for an
        # error (unchanged, via `_error_focus_query`), the OPEN item for a
        # paste that carries no error, and NOTHING for a paste that carries
        # neither — logged, so "no research ran" is visible instead of silent.
        try:
            from app.modules.assist_research_lib import _confirm_query
            eq = need.query if need.researchable else ""
            if not need.researchable:
                logger.info("assist_research_no_need node_key=%s kind=%s reason=%s",
                            node_key, need.kind, need.reason)
            elif eq and eq not in {s.get("query") for s in sources}:
                logger.info("assist_fix_need_query node_key=%s kind=%s q=%r",
                            node_key, need.kind, eq[:120])
                say(f"Researching the error itself: “{eq[:70]}”…")   # §17.2201
                sources.extend(await _confirm_query(
                    eq, node_key=node_key, domain=domain, deep=True,
                    operator_text=error_text,  # §17.1049 — a page quoting the paste is an echo
                ))
        except Exception as exc:
            logger.debug("assist_fix_error_query_failed: %s", exc)
        # §17.1437 — the pages this step's research found before, ranked with the fresh ones.
        sources = await keep_and_recall(db, session_id=session_id, node_key=node_key, sources=sources)
        sources = rank_evidence(sources, need, node_key=node_key)  # §17.1027
        # §17.974b — a durable record of what this fix actually researched.
        # `guidance_meta.research_sources` is returned by this function and then
        # dropped: the fix caller never persists it, and `assist_steps.
        # guidance_meta` holds the GUIDE's sources (empty `[]` on T34). So the
        # 54 fix turns in this session left no trace of what any of them looked
        # up — §17.909's own triage instruction, "read the actual query", had
        # nothing to read. Logged, so it is greppable per node.
        logger.info(
            "assist_fix_research node_key=%s queries=%r eliminated_known=%d",
            node_key, [s.get("query") for s in sources][:6], len(_elim),
        )

    parts = [ctx.assembled_prompt]
    # §17.1028 — blocks the ENGINE authored (its earlier replies, its own
    # prescriptions, its hypothesis ledger) go to the model but may not vouch
    # for a value in the next answer. Tracked here; the provenance corpus is
    # `parts` minus these, plus the operator-authored half of the dialogue.
    _engine_authored: list[str] = []
    if job_digest and job_digest.strip():   # §17.653 — project-wide context
        parts.append(job_digest.strip())
    # §17.745 — same unified session memory (facts + provided values + operator
    # notes, with §17.714 reset supersession) that guide/ask/decision inject.
    # Previously /fix rendered only the legacy env block (facts, no notes), so a
    # captured pivot or tool preference never reached the fix walkthrough.
    # §17.2048 — and the file ledger in it is scoped to the failing step, the
    # same scope as the mismatch/conflict directives below.
    parts.extend(_render_memory_or_legacy(environment, operator_notes, node_key=node_key))
    if conversation and conversation.strip():  # §17.687 — recent back-and-forth
        parts.append(conversation.strip())
        _engine_authored.append(conversation.strip())
    # §17.914 — SALIENCE. The confirmed state is already in the session-memory
    # block, but that block runs ~12k chars and the model argued around it
    # ("Even if the configuration says `scsi0` is first…") while re-asking for
    # `qm config 106`. Repeat the records for the resources THIS error is about,
    # immediately beside the error, where they cannot be skimmed past.
    try:
        from app.modules.assist_state import render_system_state
        _st = ((environment or {}).get("system_state")
               if isinstance((environment or {}).get("system_state"), dict) else {})
        _ids = set(re.findall(r"\b(\d{2,5})\b", error_text or ""))
        _relevant = {k: v for k, v in _st.items() if k in _ids} or _st
        _sb = render_system_state(_relevant)
        if _sb:
            parts.append(
                "## Already gathered — do NOT ask the operator to re-run these\n"
                + _sb
                + "\n\nThese values were read from the operator's own output. "
                  "Use them directly. Asking for them again is a failure of this "
                  "step, not a safe default.")
    except Exception as exc:
        logger.debug("assist_fix_state_salience_failed: %s", exc)
    # §17.923 — the console-typing contract applies to /fix as well. It was
    # added to the guide prompt only, and the very next live fix emitted
    # `apt update && apt install -y qemu-guest-agent && systemctl enable --now
    # qemu-guest-agent` — 88 characters and two chains — for a VM console the
    # operator has to TYPE into.
    parts.append(_CONSOLE_TYPING_RULE)
    # §17.925 — the step's own DEFINITION OF DONE, next to the error. It was
    # already inside `ctx.assembled_prompt` and demonstrably not steering: the
    # live step said "complete when the VM boots ... and is reachable via SSH
    # from the Proxmox host", the operator reported the login prompt, and the
    # engine then spent six consecutive turns on `qemu-guest-agent` — a package
    # the criteria never mention — without once proposing openssh-server.
    # generate_fix has no `node_description` parameter; the step's description
    # (and therefore its acceptance criteria) is inside the assembled prompt.
    _criteria = (extract_acceptance_criteria(getattr(ctx, "base_prompt", "") or "")
                 or extract_acceptance_criteria(
                     getattr(ctx, "assembled_prompt", "") or ""))
    # §17.926 — the first cut tested whether recent replies MENTIONED a
    # criteria term. Useless: the criteria contain "vm", "disk", "host",
    # "prompt", words that appear in nearly every reply, so it never fired on
    # the live six-turn yak-shave it was written for. Turn COUNT is crude and
    # actually reliable: a step that has absorbed this many replies without
    # closing is one where the engine should re-state the goal and name which
    # criterion it is advancing, rather than open another sub-problem.
    _stalled = bool(_criteria) and failure_streak >= settings.assist_stalled_step_replies
    if _stalled:
        logger.warning(
            "assist_step_stalled node_key=%s replies=%d criteria=%r",
            node_key, failure_streak, _criteria[:120])
    if _criteria:
        parts.append(
            "## Definition of done for THIS step\n" + _criteria + "\n"
            "Every reply must move the operator toward THIS. Before proposing "
            "work, ask yourself which part of it the work advances — if the "
            "answer is 'none', you are solving an incidental error instead of "
            "the step. If the criteria already appear MET from what the operator "
            "has reported, say so plainly and ask them to confirm rather than "
            "finding more work.")
        if _stalled:
            parts.append(
                "## STOP — this step has stalled\n"
                f"You have now sent {failure_streak} replies on this step without "
                "closing it. Do not open another sub-problem. Either (a) take "
                "the action that directly advances an UNMET criterion above — "
                "and say which one it is — or (b) if the criteria already appear "
                "met from what the operator has reported, say so plainly and ask "
                "them to confirm so the step can be closed.")
    parts.append(f"## Error the operator hit\n{error_text.strip()}")
    # §17.1159 — the same paste, parsed: each command with ITS output and which
    # ones errored, so the diagnosis names the right command.
    try:
        from app.modules import assist_paste as _ap
        # §17.1167 — §17.925's recent replies ARE the issued blocks: parsed with
        # them, a multi-line paste's later commands are commands, not the first
        # command's output, and the diagnosis stops blaming the wrong one.
        _pp = _ap.parse_with_context(error_text, list(recent_replies or []))
        if _pp.entries:
            _failed = ", ".join(f"`{e.command[:70]}`" for e in _pp.failed[:4]) or "none by their output"
            parts.append("## The same paste, parsed (authoritative for which command printed what)\n"
                         f"Commands that errored: {_failed}\n{_ap.render_pairs(_pp, max_chars=4000)}")
    except Exception as exc:   # §17.3290 — the raw paste above still reaches the diagnosis
        from app.utils.best_effort import note_swallowed
        note_swallowed("assist_fix_paste_unparsed", exc, log=logger)
    research_block = _render_research_block(sources)
    if research_block:
        parts.append(research_block)
    if (prescribed_commands or "").strip():
        # §17.898 — self-attribution. Without this the fix reconstructs blame
        # from the operator's paste alone and lands on "the error happened
        # because YOU used `pct enter`" for a command the ENGINE prescribed two
        # turns earlier. Owning the mistake is not politeness: a model that
        # thinks the operator improvised looks for operator error, while one
        # that knows it mis-prescribed looks at its own assumption — which is
        # where the actual bug (VM addressed as a container) was.
        parts.append(
            "## Commands YOU (the engine) prescribed on this step\n"
            "These came from your own earlier replies, newest first, tagged with "
            "the reply kind that issued them. If the operator's error is from one "
            "of these, it is YOUR command that failed: say so plainly ('the "
            "`pct enter` I gave you was wrong — 106 is a VM, not a container') "
            "and correct YOUR assumption. NEVER write 'the error happened because "
            "you used X' or 'you ran X' about a command in this list — the "
            "operator ran what you asked them to run. Equally, do NOT assume the "
            "operator did anything you never asked for: if a resource, service, "
            "or container does not appear in these commands or in the confirmed "
            "facts, it was never created, started, or configured.\n\n```\n"
            + prescribed_commands.strip()[:3000] + "\n```"
        )
        _engine_authored.append(parts[-1])
    if failure_streak >= 1 and (failed_commands or "").strip():
        # §17.881/882 — from the FIRST repeat (the operator returning with an
        # error IS the proof the prior fix failed), the commands already tried
        # are placed LAST before the trailer (recency) with a hard directive.
        parts.append(
            "## Fixes already prescribed for THIS problem that did NOT resolve it\n"
            "The operator ran these (or was given them) and still hit the error. "
            "Do NOT prescribe them again, and do not prescribe a trivial variation "
            "of them. Produce a MATERIALLY DIFFERENT approach: prefer the session "
            "playbook's proven-here methods; if the research or playbook shows the "
            "whole method is wrong for this system, CHANGE THE METHOD — do not "
            "retune the failing command. After repeated failures your FIRST "
            "command must be a DISCOVERY command that PRINTS the ground truth "
            "(query the release API for the real URL, list the actual assets, "
            "curl -I the endpoint) — never another guessed download attempt; "
            "URLs you prescribe must appear VERBATIM in the research, the "
            "playbook, or the operator's own output.\n\n```\n"
            + failed_commands.strip()[:3000] + "\n```"
        )
        _engine_authored.append(parts[-1])
    # §17.973 — what this step has already eliminated, and the demand to name
    # what is left. Placed last in the user prompt so it is the final constraint
    # read before the model writes its Diagnosis.
    from app.modules.assist_hypotheses import (
        find_retested_hypothesis, render_cross_step_eliminated,
        render_tested_hypotheses)
    _hyp_block = render_tested_hypotheses(hypotheses)
    if _hyp_block:
        parts.append(_hyp_block)
        _engine_authored.append(_hyp_block)
    # §17.977 — what the rest of the project disproved. Informational, and
    # AFTER the same-step ledger, which is the part that binds.
    _cross_block = render_cross_step_eliminated(
        (hypotheses or {}).get("cross_step"))
    if _cross_block:
        parts.append(_cross_block)
        _engine_authored.append(_cross_block)
    parts.append(_FIX_USER_TRAILER)
    user = "\n\n".join(parts)
    # §17.1028 — provenance: everything the model saw EXCEPT what the engine
    # itself wrote earlier, plus the operator's half of the dialogue and the
    # step recap. The engine's earlier replies are what carried the value it
    # is about to be checked for.
    _provenance = "\n\n".join(
        [p_ for p_ in parts if p_ not in _engine_authored]
        + [operator_conversation or "", render_step_recap_block(step_recap) or ""])
    _trusted = (error_text or "") + "\n" + research_block
    from app.modules.assist_evidence import flagged_values
    _flagged = flagged_values(recent_replies)

    # §17.903 — the fix path also carries the answer-and-lean rule: the blocked
    # flow routes through here, and a blocked operator asking "should we start
    # over?" needs a recommendation, not a balanced menu.
    # §17.958/959 — the fix path receives operator pastes too, so a stopped
    # command or a GUI question can arrive here as easily as on the ask path.
    from app.modules import assist_policy as _pol
    _pending_prompt = _pol.detect_interactive_prompt(error_text or "")
    _gui_question = _pol.looks_like_gui_question(error_text or "")
    if _pending_prompt:
        logger.info("assist_fix_interactive_prompt node_key=%s kind=%s",
                    node_key, _pending_prompt.get("kind"))
    _truncated = _pol.detect_truncated_paste(error_text or "")
    # §17.965 — a size the engine can check itself outranks any symptom report.
    from app.modules.assist_files import (
        conflicts_for_step, find_content_mismatches, find_size_mismatches,
        find_verified_file_rewrites, step_file_state, verified_files)
    _fw_state = ((environment or {}).get("file_writes")
                 if isinstance((environment or {}).get("file_writes"), dict) else {})
    # §17.2048 — the ledger is SESSION-wide; the directive is about THIS step.
    # Live (job 0fb4ea7f, 2026-11-26 21:47:54): RDV80, a read-back that writes
    # no files, failed and its fix prompt was ordered to act on
    # `/etc/pve/firewall/cluster.fw` (45 written / 872 measured) and
    # `/tmp/Caddyfile` (17 / 3 lines) — other, older steps' files. Only files
    # this step wrote or measured reach the mismatch and conflict directives.
    _fw_mine = step_file_state(_fw_state, node_key)
    # §17.978 — a file whose CONTENT came back wrong deserves the same directive
    # as one whose SIZE did. §17.967 detected it and only ever put it in prose.
    _size_bad = find_size_mismatches(_fw_mine) + find_content_mismatches(_fw_mine)
    # §17.967 — stays SESSION-wide on purpose (§17.2048 checked it): it is a
    # restraint, not a directive — "do not rewrite a file proven correct by
    # hash" is true whichever step wrote the file, and it never points the
    # diagnosis AT a file.
    _verified = verified_files(_fw_state)
    from app.modules.assist_contracts import bounded_artefacts, find_contract_conflicts
    # §17.968 — the cross-check runs over every retained body (a pair can span
    # steps); §17.2048 — only a pair that includes this step's file is its cause.
    _conflicts = conflicts_for_step(
        find_contract_conflicts(bounded_artefacts(_fw_state)), _fw_state, node_key)
    if _conflicts:
        logger.warning("assist_contract_conflict node_key=%s kinds=%r", node_key,
                       [c.get("kind") for c in _conflicts[:3]])
    if _size_bad:
        logger.warning("assist_file_size_mismatch node_key=%s %r", node_key, _size_bad[:2])
    if _truncated:
        logger.warning("assist_truncated_paste node_key=%s hung=%s", node_key,
                       _truncated.get("hung"))
    fix_system = apply_contract_conflict(apply_file_mismatch(apply_truncated_paste(
      apply_interface_fidelity(apply_interactive_prompt(
      apply_recommendation(apply_location_callout(  # §17.852
        apply_screen_grounding(  # §17.758
            apply_ground_or_ask(  # §17.756
                apply_problem_solving(  # §17.742
                    apply_next_callout(  # §17.741
                        apply_verbosity(GUIDE_SYSTEM_FIX, verbosity),
                        is_decision=False, enabled=settings.assist_next_callout_enabled),
                    enabled=settings.assist_problem_solving_enabled),
                is_decision=False, enabled=settings.assist_ground_or_ask_enabled),
            is_decision=False, enabled=settings.assist_screen_grounding_enabled),
        is_decision=False, enabled=settings.assist_location_callout_enabled)),
      prompt=_pending_prompt), gui=_gui_question), truncated=_truncated),
      mismatches=_size_bad), conflicts=_conflicts)
    # §17.2194 — a CHECK step's fix diagnoses with reads and proposes each repair as its own step.
    from app.modules import assist_check_step as _chk
    _check_step = _chk.is_check_step(ctx.title)
    if _check_step:
        fix_system = fix_system + "\n\n" + _chk.FIX_RULE

    async def _draw_fix(messages):
        return await chat_until_nonempty(
            model_router.chat, messages, {"role": role},
            temperature=0.3, max_tokens=settings.assist_guide_max_tokens,
            draws=3, label="assist_fix", think_off_rescue=True,  # §17.876
        )

    say(f"Drafting the fix from {plural(len(sources), 'source')}…" if sources
        else "Drafting the fix from the step and your output (no sources found)…" if research
        else "Drafting the fix from the step and your output…")   # §17.2201
    resp = await _draw_fix([
        {"role": "system", "content": fix_system},
        {"role": "user", "content": user},
    ])
    text_out = (resp.text or "").strip() if (resp and resp.success) else ""
    if text_out:
        say("Checking the draft against what you already ran and what its sources say…")   # §17.2201

    # §17.882/883 — CODE-ENFORCED integrity gate, two deterministic checks:
    #   repeats    — already-failed commands/URLs, exactly OR as version-guess
    #                variations of the same endpoint family (§17.883 skeleton);
    #   novel URLs — external URLs with NO PROVENANCE (absent from research,
    #                playbook, conversation, the operator's output, the task).
    #                A URL from nowhere is a GUESS — the root disease behind
    #                today's cycles (radarr.video, then three invented GitHub
    #                version tags that each "passed" the exact-repeat check).
    # Violation → ONE regeneration with the violations NAMED and a
    # diagnose-first directive → still dirty → a visible warning leads the
    # answer so the operator is never silently handed a guess.
    repeat_meta: list[str] = []
    _sourced_meta_fix: list[dict] = []  # §17.1030
    banned_meta_fix: list[dict] = []  # §17.893
    novel_meta: list[str] = []
    reskind_meta_fix: list[dict] = []  # §17.898
    shell_meta_fix: list[dict] = []  # §17.906
    look_meta_fix: list[dict] = []  # §17.907
    contra_meta_fix: list[dict] = []  # §17.908
    redundant_meta_fix: list[dict] = []  # §17.914

    _banned_list = (environment or {}).get("banned_values") or []
    _kinds = resource_kinds_from_facts(environment)  # §17.898

    _known_state = ((environment or {}).get("system_state")
                    if isinstance((environment or {}).get("system_state"), dict) else {})

    def _gate(draft: str) -> tuple[list[str], list[str], list[dict], list[dict],
                                   list[dict], list[dict], list[dict], list[dict]]:
        # §17.2147 — every FIX gate is called through the registry's runner
        # (§17.1085): a gate that raises on a new draft shape is logged as
        # `assist_gate_crashed`, counted on /health, and treated as "no hits"
        # — it used to escape `_gate`, and with no try at the generate_fix
        # call site, one broken detector failed the operator's whole fix turn.
        from app.modules.assist_gates import run_gate
        hits_ = (run_gate("no_repeat_fix", find_repeated_failed, draft, failed_commands, default=[])
                 if failure_streak >= 1 and (failed_commands or "").strip() else [])
        # §17.954 — warn only about a repeat the operator is told to run NOW.
        hits_ = run_gate("no_repeat_fix", _repeats_in_primary_action, draft, hits_, default=hits_)
        # §17.973 — re-diagnosing a cause this step already eliminated. Same
        # class of loop, one level up from the command: T34 re-diagnosed
        # "App.jsx is corrupted" three times after ruling it out.
        for _h in run_gate("no_repeat_fix", find_retested_hypothesis, draft, hypotheses, default=[]):
            _hm = (f"a cause already tested and eliminated on this step "
                   f"({_h['previous'][:90]})")
            if _hm not in hits_:
                hits_.append(_hm)
        # §17.967 — rewriting a file the operator has PROVEN correct is the
        # loop this gate exists to stop. Folded into the repeat class so it
        # rides the existing regenerate-then-warn machinery.
        for _v in run_gate("no_repeat_fix", find_verified_file_rewrites, draft, _verified, default=[]):
            _msg = (f"a rewrite of {_v['path']}, which the operator already "
                    "pasted back and which matches what you wrote")
            if _msg not in hits_:
                hits_.append(_msg)
        novel_ = (run_gate("novel_urls", find_novel_urls, _text_without_heredoc_bodies(draft),
                           user + "\n" + (failed_commands or ""), default=[])
                  if failure_streak >= settings.assist_fix_streak_threshold else [])
        # §17.893 — banned values are banned at ANY streak.
        banned_ = run_gate("banned_values", find_banned_values, draft, _banned_list, default=[])
        # §17.898 — wrong resource verb is wrong at ANY streak, and a FIX is
        # exactly where it surfaced live (the fix that "corrected" pct enter
        # still had to be told 106 was a VM).
        reskind_ = run_gate("resource_kind", find_resource_kind_violations, draft, _kinds, default=[])
        # §17.906 — a shell metachar inside an unquoted argument value is a
        # SYNTAX defect: wrong at any streak, and decidable without a model.
        shell_ = run_gate("shell_unsafe", find_shell_unsafe_commands, draft, default=[])
        # §17.907 — at/after the escalation threshold the engine has PROVED it
        # does not know the current state, so it must print it before changing
        # it. Same knob as the novel-URL gate: below the threshold a direct fix
        # is usually right and a mandatory discovery step would just add noise.
        # §17.914 — "look before you mutate" is SATISFIED when the state is
        # already on file. The two gates must agree: §17.907 exists to stop
        # blind guessing, and a draft acting on values read from the operator's
        # own `qm config` output is the opposite of a guess. Without this, the
        # moment §17.914 got the model to USE the records, §17.907 started
        # flagging it for not re-reading them — the engine would be warned for
        # doing the right thing.
        look_ = (run_gate("look_before_change", find_guess_before_look, draft, default=[])
                 if failure_streak >= settings.assist_fix_streak_threshold else [])
        # §17.926 — a console has no copy-paste, so "run this and show me the
        # output" costs the operator hand-transcription of every line. §17.907
        # exists to stop blind guessing; in a console it was forcing
        # `cat /etc/apt/sources.list` + "paste the output here" in place of a
        # direct, idempotent one-line fix the operator could simply type. When
        # the draft's first actionable block is a console block, the gate is
        # satisfied — looking is not free there.
        if look_ and not _block_runs_on_root_host(draft, draft.find("```")):
            look_ = []
        if look_ and _known_state:
            _ids = set(re.findall(r"\b(\d{2,5})\b", look_[0].get("command") or ""))
            if _ids and _ids <= set(_known_state):
                look_ = []  # every resource it touches is already recorded
        # §17.908 — disowning a CONFIRMED fact is wrong at any streak.
        contra_ = run_gate("contradicted_facts", find_contradicted_facts, draft, environment, default=[])
        # §17.914 — re-asking for state already on file is wrong at ANY streak.
        from app.modules.assist_state import find_redundant_discovery
        redundant_ = run_gate("redundant_discovery", find_redundant_discovery, draft, _known_state, default=[])
        # §17.1158 — a look-up the runner ALREADY ran this session is redundant
        # discovery too: the directive names when it ran and what it printed.
        from app.modules.assist_runner_lookup import find_repeated_lookups, find_dead_channel_commands
        redundant_ = redundant_ + run_gate("redundant_discovery", find_repeated_lookups, draft, runner_ledger, default=[])
        # §17.1182 — and a fix routed through a guest agent the record says is
        # NOT running is arguing with the record too (folded into the same
        # family so it rides the regenerate-then-warn machinery; its `known`
        # names the way in).
        redundant_ = redundant_ + run_gate("redundant_discovery", find_dead_channel_commands, draft, runner_ledger, default=[])
        return hits_, novel_, banned_, reskind_, shell_, look_, contra_, redundant_

    if text_out:
        draft_src = text_out  # §17.907 — the text the directive is reasoning about
        (hits, novel, banned_hits, reskind_hits,
         shell_hits, look_hits, contra_hits, redundant_hits) = _gate(text_out)
        if (hits or novel or banned_hits or reskind_hits or shell_hits
                or look_hits or contra_hits or redundant_hits):
            logger.warning(
                "assist_fix_gate_violation node_key=%s repeats=%d novel_urls=%d "
                "banned=%d reskind=%d shell_unsafe=%d guess_before_look=%d "
                "contradicted_facts=%d redundant_discovery=%d (regenerating)",
                node_key, len(hits), len(novel), len(banned_hits), len(reskind_hits),
                len(shell_hits), len(look_hits), len(contra_hits),
                len(redundant_hits),
            )
            say(fix_rewrite_line(hits=hits, novel=novel, banned=banned_hits, reskind=reskind_hits,
                                 shell=shell_hits, look=look_hits, contra=contra_hits,
                                 redundant=redundant_hits))   # §17.2201
            directive = ["\n\n---\nREGENERATION NOTICE:"]
            if _verified:  # §17.967
                directive.append(
                    "These files have been pasted back by the operator and match "
                    "what you wrote, BY HASH: "
                    + ", ".join(f"`{p}`" for p in _verified[:3])
                    + ". They are correct on disk. Do not rewrite them, do not "
                    "re-send them in pieces, and do not name them as the "
                    "suspect. The symptom has another cause: check the OTHER "
                    "artefacts this session produced against each other — the "
                    "shape one program returns versus the shape another expects, "
                    "the port one listens on versus the one another calls, the "
                    "path one writes versus the one another reads.")
            _dead = [h for h in redundant_hits if h.get("kind") == "dead_channel"]   # §17.1182
            _redo = [h for h in redundant_hits if h.get("kind") != "dead_channel"]
            if _redo:  # §17.914 — you already have this; §17.1158 — or the runner already ran it
                directive.append(
                    "You asked for a DISCOVERY command whose answer is ALREADY on "
                    "file — read from the operator's earlier output, or run by the "
                    "engine itself through the local runner. Use the recorded "
                    "values; do not ask again, and do not state anything that "
                    "contradicts them. If they do not settle the question, ask for "
                    "something DIFFERENT that would:\n"
                    + "\n".join(
                        f"- `{h['command']}` — already known: {h['known']}"
                        for h in _redo[:3]))
            if _dead:  # §17.1182 — the channel is dead; the record says so
                # Generic on purpose (§17.1025 — no operator's stack named in
                # query logic): the record entry below carries the specifics.
                directive.append(
                    "Your previous draft sent commands THROUGH a management "
                    "channel that the record says is not working, so none of "
                    "them can work — and a channel cannot repair itself. Route "
                    "the repair AROUND it: a console or a direct login into that "
                    "machine, fix it there, and only then verify through the "
                    "channel. The record says exactly what is down and the way in:\n"
                    + "\n".join(f"- `{h['command']}` — {h['known']}" for h in _dead[:3]))
            if look_hits:  # §17.907 — method before content
                # The probe must name the resource THIS step is about. Sorting
                # the whole ledger and truncating suggested `pct config 102`
                # for a step whose command was `qm set 106 ...` — a discovery
                # step pointed at the wrong box is worse than none.
                _bad_cmd = look_hits[0]["command"]
                _ids = [rid for rid in re.findall(r"\b(\d{2,5})\b", _bad_cmd)
                        if rid in _kinds]
                if not _ids:  # fall back to whatever the draft mentions at all
                    _ids = [rid for rid in _kinds if re.search(rf"\b{rid}\b", draft_src)]
                _probe = ", ".join(
                    f"`{'qm' if _kinds[rid] == 'vm' else 'pct'} config {rid}`"
                    for rid in dict.fromkeys(_ids)
                ) or "the command that prints this resource's current configuration"
                directive.append(
                    f"You have now issued {failure_streak} fixes on this step "
                    "without resolving it. That means you do NOT know the "
                    "current state, so STOP changing it and LOOK at it. Your "
                    "previous draft opened with the state-changing command "
                    f"`{look_hits[0]['command']}` and never printed the state it "
                    "depends on. Open instead with a READ-ONLY command whose "
                    f"output contains the answer ({_probe}) and ask the operator "
                    "to paste it back. Do not guess the next value — read it.")
            if contra_hits:  # §17.908
                directive.append(
                    "Your previous draft called a value FAKE that the confirmed "
                    "facts record as REAL — the facts were written from the "
                    "operator's own output, so they win:\n"
                    + "\n".join(f"- `{h['value']}` is confirmed to exist; you "
                                 f"wrote: \"{h['claim']}\"" for h in contra_hits[:3]))
            if shell_hits:  # §17.906 — syntax first: it is the least arguable
                directive.append(
                    "Your previous draft emitted command(s) the SHELL WILL "
                    "SPLIT: an unquoted `;`, `&` or `|` sits inside an argument "
                    "value, so only the text before it reaches the program and "
                    "the rest runs as separate commands. Quote the value or use "
                    "the separator the program actually expects:\n"
                    + "\n".join(f"- `{h['line']}` — the token `{h['token']}`"
                                 for h in shell_hits[:5]))
            if reskind_hits:
                directive.append(
                    "Your previous draft addressed the wrong RESOURCE TYPE "
                    "(`qm` is for VMs, `pct` is for LXC containers) — the "
                    "confirmed facts record:\n"
                    + "\n".join(
                        f"- {h['id']} is {_kind_word(h['correct'])} — you wrote "
                        f"`{h['command']}`" for h in reskind_hits[:5]))
            if banned_hits:
                directive.append(
                    "Your previous draft used value(s) the operator has EXPLICITLY "
                    "ruled out for new use — replace every occurrence:\n"
                    + "\n".join(f"- `{b['value']}`" + (f" — {b['reason']}" if b["reason"] else "")
                                for b in banned_hits[:5]))
            if hits:
                directive.append(
                    # §17.906 — the wording used to assert these commands
                    # "ALREADY FAILED". For the live destroy/recreate loop that
                    # was literally false: `qm destroy 106 --purge` succeeded
                    # every time, it just never resolved the symptom — so a
                    # model handed that premise can reject it and re-emit.
                    # State the actual, unarguable fact instead: it was tried
                    # on this step and the step is still not done.
                    "Your previous draft re-prescribed command(s)/URL(s) ALREADY "
                    "TRIED on this step, which did NOT resolve it — either the "
                    "command errored, or it ran cleanly and the operator came "
                    "back with the same symptom. Re-running them cannot help "
                    "(this includes version-guess variations of the same "
                    "failing endpoint):\n"
                    + "\n".join(f"- {h}" for h in hits[:5]))
            if novel:
                directive.append(
                    "Your previous draft prescribed URL(s) that appear NOWHERE in "
                    "the research, the playbook, or the operator's own output — "
                    "you may have invented them:\n"
                    + "\n".join(f"- {n}" for n in novel[:5]))
            if novel:
                directive.append(
                    "STOP guessing. Lead with a DISCOVERY command whose OUTPUT prints "
                    "the ground truth (e.g. query the project's release API and print "
                    "the real download URL, `curl -I` the endpoint, list the actual "
                    "assets) and have the operator paste it back — OR use only URLs "
                    "that appear VERBATIM in the research/playbook/operator output.")
            elif hits or redundant_hits:
                # §17.1182 — "lead with a discovery command" was appended for EVERY
                # violation. With the local runner running every read-only ask
                # (§17.1150), that directive manufactured the loop it was meant to
                # end: repeat → "go discover" → look-up → regenerated fix → repeat.
                # A repeat wants a DIFFERENT METHOD, not another read.
                directive.append(
                    "Do not re-run what is listed above and do not ask for output "
                    "that is already on file — use it. Change the METHOD: a "
                    "different mechanism or route to the goal, not a different "
                    "spelling of the same command. If the recorded output names "
                    "why the method cannot work, say so in one line and take the "
                    "other route.")
            regen = await _draw_fix([
                {"role": "system", "content": fix_system},
                {"role": "user", "content": user + "\n".join(directive)},
            ])
            regen_text = (regen.text or "").strip() if (regen and regen.success) else ""
            if regen_text:
                (rehits, renovel, rebanned, rereskind,
                 reshell, relook, recontra, reredundant) = _gate(regen_text)
                if (not rehits and not renovel and not rebanned
                        and not rereskind and not reshell and not relook
                        and not recontra and not reredundant):
                    text_out = regen_text
                else:
                    repeat_meta, novel_meta, banned_meta_fix = rehits, renovel, rebanned
                    reskind_meta_fix = rereskind
                    shell_meta_fix = reshell  # §17.906
                    look_meta_fix = relook  # §17.907
                    contra_meta_fix = recontra  # §17.908
                    redundant_meta_fix = reredundant  # §17.914
                    warn_bits = []
                    if reredundant:
                        _rd = [h for h in reredundant if h.get("kind") == "dead_channel"]
                        _rr = [h for h in reredundant if h.get("kind") != "dead_channel"]
                        if _rr:
                            warn_bits.append(
                                "asks you to re-run `" + _rr[0]["command"]
                                + "`, whose answer the engine already has")
                        if _rd:   # §17.1182
                            warn_bits.append(
                                "sends `" + _rd[0]["command"][:60] + "` through a channel your own "
                                "record says is not working (resource " + _rd[0]["resource"]
                                + ") — repair it from a console or a direct login first")
                    if recontra:
                        warn_bits.append(
                            "calls a confirmed value fake ("
                            + "; ".join(f"`{h['value'][:60]}`" for h in recontra[:2])
                            + ")")
                    if relook:
                        warn_bits.append(
                            "changes the system without first showing you its "
                            f"current state (`{relook[0]['command'][:70]}`)")
                    if reshell:
                        warn_bits.append(
                            "contains a command the shell will split on an "
                            "unquoted separator ("
                            + "; ".join(f"`{h['token'][:70]}`" for h in reshell[:2])
                            + ")")
                    if rereskind:  # §17.898
                        warn_bits.append(
                            "addresses the wrong resource type ("
                            + "; ".join(
                                f"`{h['used']}` for {h['id']}, which is "
                                f"{_kind_word(h['correct'])}" for h in rereskind[:2])
                            + ")")
                    if rehits:
                        warn_bits.append(
                            "repeats something already tried on this step that "
                            "did not resolve it ("
                            + "; ".join(f"`{h[:70]}`" for h in rehits[:2]) + ")")
                    if renovel:
                        warn_bits.append(
                            "contains unverified URL(s) the engine could not trace "
                            "to any source (" + "; ".join(f"`{n[:70]}`" for n in renovel[:2]) + ")")
                    if rebanned:  # §17.893
                        warn_bits.append(
                            "uses a value the operator has ruled out ("
                            + "; ".join(f"`{b['value']}`" for b in rebanned[:2]) + ")")
                    # §17.2191 — plain words, and what to DO: 16% of the measured fix replies (92/589) opened
                    # with "flagged twice by the integrity gate", the engine's own jargon, before the action.
                    text_out = (
                        "⚠️ **Check before you run this:** this fix " + " and ".join(warn_bits)
                        + ". The engine could not get a clean answer in two tries. Run the commands that "
                        "only read first; if the rest still looks wrong, reply **different approach**.\n\n"
                        + regen_text
                    )
            else:
                repeat_meta, novel_meta, banned_meta_fix = hits, novel, banned_hits
                reskind_meta_fix = reskind_hits  # §17.898
                shell_meta_fix = shell_hits  # §17.906
                look_meta_fix = look_hits  # §17.907
                contra_meta_fix = contra_hits  # §17.908
                redundant_meta_fix = redundant_hits  # §17.914
                text_out = (   # §17.2191 — plain words (see above)
                    "⚠️ **Check before you run this:** this fix includes "
                    + ("a request to re-run a command already answered "
                       if redundant_hits else "")
                    + ("a claim that a confirmed value is fake " if contra_hits else "")
                    + ("a change made without reading the current state first "
                       if look_hits else "")
                    + ("a shell-unsafe command " if shell_hits else "")
                    + ("a wrong-resource-type command " if reskind_hits else "")
                    + ("already-tried command(s) " if hits else "")
                    + ("unverified URL(s) " if novel else "")
                    + ("a ruled-out value " if banned_hits else "")
                    + "that the engine's own checks flagged. Run the commands that only read first; if the rest "
                    "still looks wrong, reply **different approach**.\n\n" + text_out
                )
    # §17.2194 — the prompt rule is guidance; this is the check. A check-step fix that still tells the
    # operator to change the system is regenerated once; a regeneration that writes too, or trips the
    # integrity gate above, is rejected and the draft is kept under a plain warning.
    if text_out and _check_step:
        _writes = _chk.writes_outside_proposal(text_out)
        if _writes:
            logger.warning("assist_check_step_fix_writes node_key=%s n=%d first=%r (regenerating)",
                           node_key, len(_writes), _writes[0][:80])
            say(f"Rewriting the fix: this step only checks, and the draft changed the system "
                f"(`{_writes[0][:60]}`)…")   # §17.2201
            _r = await _draw_fix([
                {"role": "system", "content": fix_system},
                {"role": "user", "content": user + "\n\n---\nREGENERATION NOTICE:\n" + _chk.REGEN_DIRECTIVE.format(
                    cmds="\n".join(f"- `{c[:120]}`" for c in _writes[:5]))},
            ])
            _cand = (_r.text or "").strip() if (_r and _r.success) else ""
            if _cand and not _chk.writes_outside_proposal(_cand) and not any(_gate(_cand)):
                text_out = _cand
                logger.info("assist_check_step_fix_regenerated node_key=%s", node_key)
            else:
                logger.warning("assist_check_step_fix_writes_kept node_key=%s", node_key)
                text_out = (
                    "⚠️ **Check before you run this:** this is a check step, and this fix changes the system "
                    f"(`{_writes[0][:70]}`). To keep the check honest, make the repair its own step: reply "
                    "**add a step to** followed by what to repair. It runs before this check, and the check "
                    "then re-runs.\n\n" + text_out)
    # §17.1027 — VERIFY the fix against its own grounding. Every version / IP /
    # external URL / non-standard port it states must trace to the prompt it
    # was given (research, facts, notes, the operator's paste); every `[n]`
    # must be backed by source n. One regeneration with the values named; a
    # candidate that trips the integrity gate above is rejected so the two
    # gates cannot undo each other. What still fails is listed under a visible
    # warning rather than handed over as fact.
    if text_out:
        async def _regen_grounded(notice: str) -> str:
            r = await _draw_fix([
                {"role": "system", "content": fix_system},
                {"role": "user", "content": user + notice},
            ])
            cand = (r.text or "").strip() if (r and r.success) else ""
            if cand and any(_gate(cand)):
                logger.info("assist_answer_grounding_regen_rejected node_key=%s "
                            "(integrity gate)", node_key)
                return ""
            if cand and _check_step and _chk.writes_outside_proposal(cand):  # §17.2194 — nor undo the check rule
                logger.info("assist_answer_grounding_regen_rejected node_key=%s (check step writes)", node_key)
                return ""
            return cand

        from app.modules.assist_evidence import (
            ledger_text as _ledger_text, owned_hosts as _owned_hosts,
            sourced_values_from_environment)
        text_out, _vreport_fix = await verify_answer(
            text_out, sources=sources, corpus=_provenance, need=need,
            node_key=node_key, label="assist_fix", regenerate=_regen_grounded,
            trusted=_trusted, flagged=_flagged,  # §17.1028
            sourced=sourced_values_from_environment(environment),  # §17.1030
            owned_hosts=_owned_hosts(environment, operator_notes),  # §17.1032
            confirmed=_ledger_text(environment, operator_notes),  # §17.1034
            topology=_topology_of(environment),  # §17.1083b
            prerequisite_env=environment,  # §17.1091
            progress=progress,  # §17.2201 — the grounding re-draft says why
        )
        _sourced_meta_fix = list(_vreport_fix.get("sourced_now") or [])
    # §17.897 — every command the operator is handed must be copy-pasteable,
    # whichever path produced it. The fenced-block mandate is a prompt rule and
    # prompt rules get ignored; only a fenced block gets a ⧉ copy button.
    # §17.913 — make it runnable on the box the operator actually has.
    text_out, _tool_notes = repair_unavailable_tools(text_out, environment)
    # §17.924 — console blocks are typed by hand: unchain them.
    text_out, _console_notes = repair_console_commands(text_out)
    # §17.957 — a `!` in the block is an event designator to an interactive bash.
    text_out, _histfix_notes = repair_history_expansion(text_out)
    # §17.960 — and it would expand `$…`/backticks straight into the file.
    text_out, _escape_notes = repair_unescaped_expansions(text_out)
    # §17.964 — every command must return the operator to a prompt.
    text_out, _term_notes = repair_nonterminating_commands(text_out)
    # §17.966 — one copy of a file per reply, before it gets chunked.
    text_out, _dedupe_notes = dedupe_repeated_file_writes(text_out)
    # §17.963 — chunk last, so the pieces account for every rewrite above.
    text_out, _chunk_notes = split_large_paste_blocks(text_out)
    _tool_notes = (list(_tool_notes) + list(_console_notes)
                   + list(_histfix_notes) + list(_escape_notes)
                   + list(_term_notes) + list(_dedupe_notes)
                   + list(_chunk_notes))
    text_out = strip_operator_meta_preamble(text_out)  # §17.908
    text_out = promote_inline_commands(text_out)
    text_out += unavailable_tools_note(_tool_notes)  # §17.913
    # §17.926 — when a step has absorbed this many replies without closing, the
    # model has repeatedly been told to re-anchor on the definition of done and
    # has repeatedly continued its existing thread instead (live: six turns on
    # `qemu-guest-agent` for a step whose criteria name SSH). Prompt rules are
    # guidance. Surface it to the OPERATOR, who can judge whether the current
    # approach is worth continuing — that decision is theirs, and stating the
    # criteria plainly is the honest way to hand it over.
    if _stalled and text_out:
        text_out += (
            "\n\n---\n🧭 **Still on this step after "
            f"{failure_streak} replies.** Its definition of done is:\n"
            f"> {_criteria}\n"
            "If any part of that is already true on your machine, say so and I "
            "will close the step. If the current approach is not getting you "
            "there, say \"different approach\" and I will work the goal from "
            "another angle instead of continuing this thread."
        )
    # §17.2203 — a fix written with no source says so, in one line.
    _no_src = no_sources_note(sources, _research_rep, what="fix") if text_out else ""
    text_out += _no_src
    status = "ready" if text_out else "failed"
    meta: dict[str, Any] = {
        "model": getattr(resp, "model", "") if resp else "",
        "tool": ctx.tool,
        "research_sources": [{"query": s["query"], "kind": s["kind"]} for s in sources],
        "no_sources": bool(_no_src),  # §17.2203
        "status": status,
        "generated_at": _utcnow_iso(),
        # §17.492 — destructive-command safety gate (fixes can carry rm/dd too).
        "destructive": scan_destructive(text_out) if settings.assist_destructive_scan else [],
        # §17.882/883 — violations that survived the regeneration gate (visible
        # warning was prepended; recorded here for triage/telemetry).
        "repeat_violations": repeat_meta,
        "novel_url_violations": novel_meta,
        "banned_value_violations": banned_meta_fix,  # §17.893
        "resource_kind_violations": reskind_meta_fix,  # §17.898
        "shell_unsafe_violations": shell_meta_fix,  # §17.906
        "guess_before_look_violations": look_meta_fix,  # §17.907
        "contradicted_fact_violations": contra_meta_fix,  # §17.908
        "redundant_discovery_violations": redundant_meta_fix,  # §17.914
        "sourced_values": _sourced_meta_fix,  # §17.1030 — for the session ledger
    }
    if status == "failed":
        meta["error"] = (getattr(resp, "error", None) if resp else None) or "empty model output"
    return {"fix": text_out, "guidance_meta": meta, "status": status}


# ── Persistence (cache write + idempotent read) ──────────────────────────


async def persist_guidance(
    *, session_id: str, node_key: str, guidance: str,
    guidance_meta: dict, status: str, db,
    only_if_pending: bool = False,
) -> None:
    """``only_if_pending`` (§17.2190, the pre-write): store only while the step is still ``pending`` — a step the
    operator reached while its walkthrough was being pre-written keeps the walkthrough they were shown."""
    await db.execute(
        text("""
            UPDATE assist_steps
               SET guidance = :g,
                   guidance_meta = CAST(:m AS jsonb),
                   guidance_status = :s,
                   guidance_generated_at = CASE
                       WHEN :s = 'ready' THEN NOW()
                       ELSE guidance_generated_at END,
                   updated_at = NOW()
             WHERE session_id = :sid AND node_key = :nk
        """ + ("   AND status = 'pending'" if only_if_pending else "")),  # noqa: S608 — literal suffix
        {
            "g": guidance or None,
            "m": json.dumps(guidance_meta),
            "s": status,
            "sid": session_id,
            "nk": node_key,
        },
    )
    await db.commit()


async def read_cached_guidance(
    *, session_id: str, node_key: str, db,
) -> Optional[dict]:
    """Return cached guidance only when a prior generation succeeded."""
    row = (await db.execute(
        text("""
            SELECT guidance, guidance_meta, guidance_status, guidance_generated_at
              FROM assist_steps
             WHERE session_id = :sid AND node_key = :nk
        """),
        {"sid": session_id, "nk": node_key},
    )).mappings().first()
    if not row or row["guidance_status"] != "ready" or not row["guidance"]:
        return None
    meta = row["guidance_meta"]
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (ValueError, TypeError):
            meta = {}
    gen_at = row["guidance_generated_at"]
    return {
        "guidance": row["guidance"],
        "guidance_meta": meta or {},
        "status": "ready",
        "cached": True,
        "generated_at": gen_at.isoformat() if hasattr(gen_at, "isoformat") else gen_at,
        "_generated_at_raw": gen_at,
    }


def _trivial_turns() -> set[str]:
    """§17.908 — the contentless-message set, owned by assist_memory. Deferred
    import: assist_memory imports assist_guide, so a module-level import here
    would close the cycle."""
    from app.modules.assist_memory import _TRIVIAL_TURN
    return set(_TRIVIAL_TURN)


# §17.1444 — when the engine changes HOW a walkthrough is researched or written, a walkthrough saved before
# the change is the old engine's answer. Live: after §17.1443 shipped (research read pages from their first
# 2000 chars; the callout pointed at folded steps), ADD4's Guide re-served turn 3141's saved text in 0.15 s —
# "Add Port Forwarding", no IP reservation, "follow the steps below". Bump this with any such change.
GUIDE_RULES_EPOCH = datetime(2026, 10, 10, 12, 12, tzinfo=timezone.utc)


def _cached_predates_rules(cached: dict) -> bool:
    gen = (cached or {}).get("_generated_at_raw")
    if isinstance(gen, str):
        try:
            gen = datetime.fromisoformat(gen.replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(gen, datetime):
        return False
    if gen.tzinfo is None:
        gen = gen.replace(tzinfo=timezone.utc)
    old = gen < GUIDE_RULES_EPOCH
    if old:
        logger.info("assist_guide_cache_predates_rules_regen generated_at=%s epoch=%s",
                    gen.isoformat(), GUIDE_RULES_EPOCH.isoformat())
    return old


def _cached_sends_to_done_early(cached: dict) -> bool:
    """§17.1441 — a saved walkthrough that tells the operator to press ✓ Done while promising more of the
    step (written before the gate existed — ADD4's turn 3140) is regenerated, never re-served."""
    from app.modules import assist_coherence as coh
    try:
        bad = bool(coh.premature_done_issue(str((cached or {}).get("guidance") or "")))
    except Exception:
        return False
    if bad:
        logger.info("assist_guide_cache_premature_done_regen")
    return bad


async def cached_guidance_is_stale(
    *, session_id: str, node_key: str, generated_at, db, prefetched_after: Optional[str] = None,
) -> bool:
    """§17.877 — cached guidance predating operator work on the step is stale.

    The live incident: "Guide me" hours into a troubleshooting marathon
    re-served the walkthrough cached at step-claim time ("pct start 102" for an
    already-running container) — the engine looked like it was repeating itself
    and ignoring everything the operator had done since. Any operator turn on
    the node NEWER than ``guidance_generated_at`` means the cached text was
    written without knowledge of that work. Fail-soft → False (serve cache).

    §17.894 — that probe was NODE-scoped, which misses the costlier failure:
    guidance written for a step that is reached much *later*, after the rest of
    the project moved on. Live incident — T23 ("Install PalWorld server") was
    guided at 02:44 while the plan still called for an LXC container; the plan
    was then re-planned so T22 created a QEMU **VM**; 20h later T23 was reached
    and the cached walkthrough was served verbatim, opening with
    ``pct enter 106`` against a container that never existed. There were no
    operator turns on T23 in that window, so node-scoped staleness saw nothing
    to invalidate and the engine looked like it had forgotten the VM it had
    just walked the operator through building.

    Two deterministic session-level signals are therefore checked as well:

    * **advanced** — another node on the job reached ``done``/``skipped`` after
      the guide was written, so the completed-work digest the guide was built
      from is out of date.
    * **replanned** — this node, or one of its ``depends_on``, was edited after
      the guide was written, so the guide may encode a superseded plan.

    Both are pure SQL over columns the assist path already maintains (verified
    on the live job: presenting a step does not touch ``dag_nodes.updated_at``,
    so a step being viewed does not self-invalidate). Instant re-views survive
    — with no operator turns, no commits and no plan edits since, the cache
    still hits.

    §17.2197 — a walkthrough PRE-WRITTEN (§17.2190) while the operator worked on ``prefetched_after`` is read
    right after that step commits; that one completion is the event the pre-write anticipated, so it does not
    count as "advanced" (the prefetch fingerprint already re-checks the facts it could change). Without this
    every pre-write was thrown away by the very commit that leads to it."""
    if not generated_at or not settings.assist_guide_stale_cache_refresh:
        return False
    try:
        async with savepoint(db):  # §17.2494 — a failed read leaves the caller's session usable
            row = (await db.execute(
                text("""
                    SELECT
                      (SELECT count(*) FROM assist_turns t
                        WHERE t.session_id = :sid AND t.node_key = :nk
                          AND t.role = 'operator' AND t.created_at > :gen
                          -- §17.908: a CONTENTLESS turn must not invalidate a
                          -- walkthrough. A submit/note is always a real event; a
                          -- bare message counts only if it carries something,
                          -- using the SAME predicate derive_turn_memory already
                          -- applies to decide a message is worth reading.
                          AND (t.kind IN ('submit', 'note')
                               OR (COALESCE(array_length(
                                     regexp_split_to_array(btrim(t.content),
                                                           '[[:space:]]+'), 1), 0) >= 2
                                   AND lower(btrim(t.content)) <> ALL(:trivial))))
                        AS operator_turns,
                      (SELECT count(*) FROM dag_nodes n
                        WHERE n.job_id = s.job_id AND n.node_key <> :nk
                          AND n.node_key <> :after
                          AND n.status IN ('done', 'skipped')
                          AND COALESCE(n.completed_at, n.updated_at) > :gen)
                        AS advanced,
                      (SELECT count(*) FROM dag_nodes n
                        WHERE n.job_id = s.job_id AND n.updated_at > :gen
                          AND (n.node_key = :nk
                               OR n.node_key = ANY(
                                    COALESCE(cur.depends_on, ARRAY[]::text[]))))
                        AS replanned
                      FROM assist_sessions s
                      LEFT JOIN dag_nodes cur
                        ON cur.job_id = s.job_id AND cur.node_key = :nk
                     WHERE s.id = :sid
                """),
                {"sid": session_id, "nk": node_key, "gen": generated_at, "after": prefetched_after or "",
                 "trivial": sorted(_trivial_turns())},
            )).mappings().first()
            if not row:
                return False
            on_advance = settings.assist_guide_stale_on_advance
            if row["operator_turns"]:
                reason = "operator_turns"
            elif on_advance and row["advanced"]:
                reason = "project_advanced"
            elif on_advance and row["replanned"]:
                reason = "plan_changed"
            else:
                return False
            logger.info(
                "assist_guide_cache_stale node_key=%s reason=%s "
                "operator_turns=%s advanced=%s replanned=%s",
                node_key, reason,
                row["operator_turns"], row["advanced"], row["replanned"],
            )
            return True
    except Exception as exc:
        logger.warning("assist_guide_staleness_check_failed node_key=%s: %s", node_key, exc)
        return False








def false_plan_claim_banner(title: str) -> str:
    """§17.937 — the correction that leads a walkthrough whose plan claim is FALSE.

    Leads rather than trails for the same reason §17.882's integrity warning
    does: the operator reads the top of the reply and acts on it. A correction
    under a confident false statement is a correction they never see.
    """
    return (
        "⚠️ **Correction: the plan has NOT changed.** I said this step was "
        f"removed — it was not. \"{title}\" is still in your plan, and saying so "
        "does not retire it.\n\n"
        "**To actually retire it, reply `skip`** (or press ⏩ Skip). That records "
        "it as deliberately not done and moves you on. If you meant something "
        "else — that the step is finished, or that the plan should change in a "
        "different way — tell me which and I will do that instead.\n\n---\n\n"
    )




async def _next_claimable_step(*, db, job_id: str, exclude: str) -> Optional[dict]:
    """The step the operator would move to next — named so the offer is concrete."""
    try:
        async with savepoint(db):  # §17.2494 — a failed read leaves the caller's session usable
            row = (await db.execute(
                text("""
                    SELECT n.node_key, n.title
                      FROM dag_nodes n
                     WHERE n.job_id = :jid
                       AND n.node_key <> :nk
                       AND n.status NOT IN ('done', 'skipped', 'failed')
                       AND NOT EXISTS (
                           SELECT 1 FROM unnest(COALESCE(n.depends_on, ARRAY[]::text[])) d
                            JOIN dag_nodes p
                              ON p.job_id = n.job_id AND p.node_key = d
                           WHERE p.status NOT IN ('done', 'skipped')
                       )
                     ORDER BY n.execution_order NULLS LAST, n.node_key
                     LIMIT 1
                """),
                {"jid": job_id, "nk": exclude},
            )).mappings().first()
            return dict(row) if row else None
    except Exception as exc:
        logger.warning("assist_next_claimable_failed: %s", exc)
        return None




def _with_advance_footer(guidance: Optional[str], title: str) -> str:
    """§17.932 — append `advance_footer` unless the text already closes itself.
    Valve-gated and fail-soft: guidance must never fail over a footer."""
    text_out = guidance or ""
    try:
        if not settings.assist_done_criterion_enabled:
            return text_out
        if not text_out.strip() or has_done_criterion(text_out):
            return text_out
        return text_out + advance_footer(title)
    except Exception as exc:
        logger.warning("assist_advance_footer_failed: %s", exc)
        return text_out






def advance_footer(title: str) -> str:
    """§17.932 — the close every walkthrough needs and the model kept omitting:
    what finishing looks like, and the exact control that ends the step.

    The live session ran for days on walkthroughs that closed with *"then tell
    me what it shows"*. That is an instruction to REPORT — the operator pastes
    output, the engine answers, and neither of them ever says the step is over.
    Steps that had genuinely succeeded stayed open, which is what "it doesn't
    move through the steps smoothly" looked like from the operator's chair.
    """
    return (
        "\n\n---\n## ✅ Done when\n"
        f"This step is finished when **{title}** is actually true on your "
        "machine — NOT when the last command merely returned without an error. "
        "A command succeeding is one move toward the goal; it is not the "
        "goal.\n\n"
        "**Once that is genuinely achieved, press ✓ Done → next step** (or type "
        "`next`).\n\n"
        "**If it is not — or you are not sure — paste what you see and I will "
        "keep working THIS step with you.** I would rather stay here than move "
        "you on from something that is not finished."
    )


def no_action_footer(next_step: Optional[dict], title: str) -> str:
    """The action that makes the conclusion usable."""
    nxt = ""
    if next_step:
        nxt = (f" and move on to **{next_step['node_key']} — "
               f"{next_step.get('title') or ''}**".rstrip())
    return (
        "\n\n---\n➡️ **This step needs no work.** Reply **`skip`** to retire "
        f"\"{title}\"{nxt}. Skipping records it as deliberately not done — it "
        "does NOT claim the work happened. If you think it IS still needed, say "
        "what is missing and I will work it instead."
    )


async def how_to_check_block(*, session_id: str, node_key: str, db) -> str:
    """§17.1014 — the step's own "how would I know" instructions, for an
    operator who has just said they cannot tell.

    Every walkthrough already carries a ``## Verify`` section: the exact checks
    that answer "is this done?". When the operator submits uncertainty, that
    section is the answer to their actual question, and the engine already has
    it on disk. Before this, the blocked path replied *"If it IS done, reply
    `confirm`… You know your machine; I only see what you paste"* — handing the
    question back to the person who had just said they could not answer it.

    Returns "" when the step has no stored walkthrough or no Verify section, so
    the caller falls through to the existing offer unchanged.
    """
    try:
        async with savepoint(db):  # §17.2494 — a failed read leaves the caller's session usable
            row = (await db.execute(
                text("SELECT guidance FROM assist_steps "
                     "WHERE session_id = :sid AND node_key = :nk"),
                {"sid": session_id, "nk": node_key},
            )).mappings().first()
    except Exception as exc:
        logger.warning("assist_how_to_check_failed: %s", exc)
        return ""
    guidance = (row or {}).get("guidance") or ""
    if not guidance.strip():
        return ""

    # Pull the `## Verify` section, tracking fences so a `##` inside a heredoc
    # is not mistaken for a heading (the §17.1011 lesson, server-side).
    out: list[str] = []
    in_verify = False
    in_fence = False
    for line in guidance.split("\n"):
        if _FENCE_LINE_RE.match(line):
            in_fence = not in_fence
            if in_verify:
                out.append(line)
            continue
        if not in_fence and _H2_LINE_RE.match(line):
            in_verify = bool(_VERIFY_HEADING_RE.search(line))
            continue
        if in_verify:
            out.append(line)
    body = "\n".join(out).strip()
    if not body:
        return ""
    return ("**You said you are not sure — here is how to find out.** Run or "
            "check this, then paste what you see:\n\n" + body)


async def apply_post_generation_guards(
    guidance: str, *, session_id: str, node_key: str, title: str, db,
    banner_position: str = "prepend",
) -> tuple[str, dict]:
    """The three post-generation guards every walkthrough must pass.

    §17.937 false-plan-claim correction · §17.927 no-action offer · §17.932
    advance footer. Returns the corrected text plus the meta flags to merge.

    §17.1013 — these ran ONLY inside ``ensure_guidance``, which
    ``generate_guidance_stream`` does not call; the stream path is the SPA path
    the operator drives. Live consequence on the homelab job: node ADD3
    ("Rewrite the Caddyfile…") was told *"This step has been removed from the
    project plan"* across six generations over eleven days. The node was live
    the whole time, the detector fires on that exact sentence, and the
    correction banner exists — it simply never ran on that path. The operator
    pressed Done on a Caddyfile rewrite that had never happened, and the file is
    still corrupt (21 lines on disk vs 15 written).

    Sixth instance of the same stream-vs-non-stream divergence (§17.854,
    §17.975, §17.976, §17.984, §17.1012), so it is a shared function rather
    than a second copy.

    ``banner_position`` is "prepend" for a non-streamed answer, which the
    operator reads whole, and "append" for a streamed one, which they have
    already watched go by — a correction cannot be inserted above text that is
    on screen, so it follows it.
    """
    meta: dict = {}
    out = guidance or ""
    if not out.strip():
        return out, meta

    # §17.937 — the engine may not assert a plan change it did not make. Checked
    # against the ACTUAL node status: if the walkthrough says this step was
    # removed and the node is still live, the claim is false and is corrected.
    # Runs BEFORE the §17.927 offer so the operator reads "the plan has NOT
    # changed — reply `skip` to retire it" as one coherent instruction, instead
    # of a skip offer stapled under a confident false statement.
    try:
        async with savepoint(db):  # §17.1132 — a failure here rolls back ONLY this optional work
            if claims_plan_mutation(out):
                _job_row = (await db.execute(
                    text("SELECT job_id FROM assist_sessions WHERE id = :sid"),
                    {"sid": session_id},
                )).mappings().first()
                _node_status = (await db.execute(
                    text("SELECT status FROM dag_nodes "
                         "WHERE job_id = :jid AND node_key = :nk"),
                    {"jid": str(_job_row["job_id"]), "nk": node_key},
                )).scalar() if _job_row else None
                # 'skipped' means the claim is TRUE — leave it alone. 'done' does
                # NOT: a COMPLETED step was not "removed from the plan", and
                # §17.1013 found that conflation shielding the false claim on ADD3.
                if _node_status is not None and _node_status != "skipped":
                    banner = false_plan_claim_banner(title)
                    out = (out + "\n\n" + banner) if banner_position == "append" \
                        else (banner + out)
                    meta["false_plan_claim"] = True
                    logger.warning(  # LOUD: the model asserted state it cannot set
                        "assist_false_plan_claim node_key=%s node_status=%s",
                        node_key, _node_status)
    except Exception as exc:
        logger.warning("assist_false_plan_claim_check_failed: %s", exc)

    # §17.927 — a "no action required" conclusion must carry the action that
    # acts on it, or the operator is parked on a dead step (live turn 1497).
    try:
        if concludes_no_action_required(out):
            _job = (await db.execute(
                text("SELECT job_id FROM assist_sessions WHERE id = :sid"),
                {"sid": session_id},
            )).mappings().first()
            _nxt = await _next_claimable_step(
                db=db, job_id=str(_job["job_id"]), exclude=node_key,
            ) if _job else None
            out = out + no_action_footer(_nxt, title)
            meta["no_action_offer"] = True
            logger.info("assist_no_action_offer node_key=%s next=%r",
                        node_key, (_nxt or {}).get("node_key"))
    except Exception as exc:
        logger.warning("assist_no_action_offer_failed: %s", exc)

    # §17.932 — state the finish line and the control that ends the step. Runs
    # AFTER the §17.927 no-action offer on purpose: a step that needs no work is
    # retired with `skip`, not finished by observation, so that footer owns the
    # close and this one stands down. Idempotent — `_with_advance_footer`
    # no-ops when the text already states a finish line.
    if not meta.get("no_action_offer"):
        out = _with_advance_footer(out, title)
    return out, meta


# §17.1147 — a plan step the ENGINE wrote (an engine-capability recipe step)
# is guided from the recipe itself: no research pre-pass, no model draft, no
# cache replay (the verify step re-checks the runner every time it is opened).
# Live: the install step's guide took 42 s, two web searches and five model
# calls, and opened with an `ls` check of its own invention ahead of the one
# line the operator had to paste.
async def _recipe_guidance(*, session_id: str, node_key: str, node_description: Optional[str], db) -> Optional[dict]:
    from app.modules import engine_setup as _es
    if not node_description or (_es.RECIPE_STEP_MARK not in node_description
                                and _es.REPAIR_MARK not in node_description):   # §17.1149 — repair steps too
        return None
    rendered = await _es.render_recipe_guide(node_description, db=db)
    if not rendered:
        return None   # an older version's step: the ordinary path guides it until it is replaced
    meta = dict(rendered.get("meta") or {})
    await persist_guidance(session_id=session_id, node_key=node_key, guidance=rendered["text"],
                           guidance_meta=meta, status="ready", db=db)
    logger.info("assist_guide_recipe_rendered node_key=%s recipe=%s probe=%s",
                node_key, meta.get("recipe"), (meta.get("probe") or {}).get("ok"))
    return {"guidance": rendered["text"], "guidance_meta": meta, "status": "ready", "cached": False}


async def ensure_guidance(
    *,
    session_id: str,
    node_key: str,
    ctx: StepContext,
    node_description: Optional[str] = None,
    research: bool,
    refine_hint: Optional[str] = None,
    force: bool = False,
    domain: Optional[str] = None,
    environment: Optional[dict] = None,
    verbosity: str = "normal",
    job_digest: Optional[str] = None,
    operator_notes: Optional[list[dict]] = None,
    is_decision: bool = False,
    conversation: Optional[str] = None,
    operator_conversation: Optional[str] = None,  # §17.1029
    flagged: Optional[set] = None,  # §17.1029
    runner_ledger: Optional[list[dict]] = None,  # §17.1166 — already run this session
    extra_meta: Optional[dict] = None,  # §17.2190 — the pre-write's {prefetch: {fp, at, after}}
    only_if_pending: bool = False,      # §17.2190 — the pre-write never overwrites a reached step
    db,
) -> dict:
    """Return guidance, generating + persisting only when needed.

    ``force=False`` (the auto-guide / re-view path) returns a cached ``ready``
    row without spending an LLM call. ``force=True`` (``/assist guide``) always
    regenerates.
    """
    _recipe = await _recipe_guidance(session_id=session_id, node_key=node_key,
                                     node_description=node_description, db=db)  # §17.1147
    if _recipe:
        return _recipe
    if not force:
        cached = await read_cached_guidance(
            session_id=session_id, node_key=node_key, db=db,
        )
        if cached:
            # §17.877 — never re-serve a walkthrough that predates operator
            # work on the step; regenerate from current session memory instead.
            stale = await cached_guidance_is_stale(
                session_id=session_id, node_key=node_key,
                generated_at=cached.get("_generated_at_raw"), db=db,
                prefetched_after=_prefetch.prefetched_after(cached),
            ) or _cached_sends_to_done_early(cached) or _cached_predates_rules(cached) \
                or _prefetch.prefetch_is_stale(  # §17.1441/1444 · §17.2190
                    cached, ctx=ctx, node_description=node_description,
                    environment=environment, operator_notes=operator_notes)
            if not stale:
                cached.pop("_generated_at_raw", None)
                # §17.932 — a CACHED walkthrough needs the finish line just as
                # much as a fresh one; it is the same text served again.
                cached["guidance"] = _with_advance_footer(
                    cached.get("guidance"), ctx.title or node_key)
                return cached
            logger.info("assist_guide_cache_stale_regen node_key=%s", node_key)
    failed_cmds = ""
    from app.utils.best_effort import best_effort
    # §17.887(#8) — guides see the step's failed-command history too. §17.3290 — _fix_failure_streak is itself
    # fail-soft (savepoint, returns (0, "")); this only absorbs an import-level fault, said at DEBUG.
    with best_effort("assist_guide_failure_streak_failed", log=logger, node_key=node_key):
        from app.modules.assist_agent import _fix_failure_streak
        _stk, failed_cmds = await _fix_failure_streak(
            session_id=session_id, node_key=node_key, db=db)
    # §17.1166 — the look-ups already answered this session (runner + operator
    # pastes). Fail-soft: an empty ledger renders no block.
    _ledger = runner_ledger
    if _ledger is None:
        try:
            from app.modules.assist_runner_lookup import recent_lookups as _rlk
            _ledger = await _rlk(db, session_id)
        except Exception as _exc:
            logger.warning("runner_ledger_failed sid=%s err=%r", session_id, _exc)
            _ledger = []
    res = await generate_guidance(
        ctx=ctx,
        failed_commands=failed_cmds,
        node_description=node_description,
        research=research,
        refine_hint=refine_hint,
        node_key=node_key,
        domain=domain,
        environment=environment,
        verbosity=verbosity,
        job_digest=job_digest,
        operator_notes=operator_notes,
        is_decision=is_decision,
        conversation=conversation,
        operator_conversation=operator_conversation, flagged=flagged,  # §17.1029
        runner_ledger=_ledger,  # §17.1166
        session_id=session_id, db=db,  # §17.1437
    )
    # §17.851 — code-enforced placeholder resolution (see resolve_placeholders).
    from app.config import settings as _settings
    if res.get("guidance") and _settings.assist_placeholder_resolver_enabled:
        resolved, resolved_map = await resolve_placeholders(
            text=res["guidance"], session_id=session_id, environment=environment,
            step_title=ctx.title, db=db, node_key=node_key,  # §17.892
        )
        res["guidance"] = resolved
        meta = res.setdefault("guidance_meta", {})
        meta["placeholders_resolved"] = resolved_map
        # §17.854 (audit C3) — generate_guidance scanned the PRE-resolution text,
        # so a value substituted in here (e.g. a pinned "local-lvm; wipefs …")
        # was never re-scanned. Re-run the destructive scan on the resolved text
        # so the meta the SPA reads reflects what will actually be shown/run.
        if _settings.assist_destructive_scan:
            meta["destructive"] = scan_destructive(resolved)
    # §17.2147 — the guards run BEFORE the persist, as the stream path's do: the
    # walkthrough was cached unguarded, so the next cache hit served it without
    # the §17.937 false-plan-claim correction or the §17.927 no-action offer
    # (the hit re-applies only the §17.932 footer).
    res["guidance"], _guard_meta = await apply_post_generation_guards(
        res.get("guidance") or "", session_id=session_id, node_key=node_key,
        title=ctx.title or node_key, db=db, banner_position="prepend",
    )
    res.setdefault("guidance_meta", {}).update(_guard_meta)
    if extra_meta:   # §17.2190
        res["guidance_meta"].update(extra_meta)
    await persist_guidance(
        session_id=session_id,
        node_key=node_key,
        guidance=res["guidance"],
        guidance_meta=res["guidance_meta"],
        status=res["status"],
        db=db,
        only_if_pending=only_if_pending,
    )

    res["cached"] = False
    return res


# ── Streaming generation (§17.493) ─────────────────────────────────────────


#: §17.1436 — a step the operator performs in an app or admin page (a router app, a device's web UI). Its
#: research must READ the top pages, not their search snippets: live, ADD4's snippets stopped one line
#: short of "Set up an IP reservation for your device", and the walkthrough skipped the screen the
#: operator actually landed on (Create IP Reservations).
_UI_WALKTHROUGH_RE = re.compile(r"\b(?:app|router|admin page|web ?ui|web interface|portal|dashboard|"
                                r"settings page|control panel ui|phone)\b", re.I)


def _is_ui_walkthrough(ctx) -> bool:
    tool = str(getattr(ctx, "tool", "") or "").lower()
    return tool not in ("shell", "codegen") and bool(_UI_WALKTHROUGH_RE.search(str(getattr(ctx, "base_prompt", "") or "")))


@tagged_stream("assist.guide.write")  # §17.2197
async def generate_guidance_stream(
    *,
    session_id: str,
    node_key: str,
    ctx: StepContext,
    node_description: Optional[str] = None,
    research: bool,
    refine_hint: Optional[str] = None,
    force: bool = False,
    domain: Optional[str] = None,
    environment: Optional[dict] = None,
    verbosity: str = "normal",
    job_digest: Optional[str] = None,
    operator_notes: Optional[list[dict]] = None,
    is_decision: bool = False,
    conversation: Optional[str] = None,
    operator_conversation: Optional[str] = None,  # §17.1029
    flagged: Optional[set] = None,  # §17.1029
    runner_ledger: Optional[list[dict]] = None,  # §17.1166 — already run this session
    db,
    progress: Optional[ProgressFn] = None,  # §17.2201 — None → the turn's status line
):
    """Stream a walkthrough as it generates. Yields event dicts:

      ``{"type": "delta", "text": ...}``  — one per content chunk
      ``{"type": "done", "status": ..., "guidance_meta": {...}, "cached": bool}``

    - Cache hit (``force=False``) → a single delta + a ``done(cached=True)``, no
      model stream (re-views stay instant).
    - Empty stream → falls back to the non-streamed ``chat_until_nonempty`` so
      streaming cannot regress the §17.465 thinking-model empty-content guard.
    - Persists the full accumulated text + meta (destructive scan, sources)
      before the ``done`` event — same record a non-streamed generate produces.
    """
    role = settings.assist_guide_model_role

    _recipe = await _recipe_guidance(session_id=session_id, node_key=node_key,
                                     node_description=node_description, db=db)  # §17.1147
    if _recipe:
        yield {"type": "delta", "text": _recipe["guidance"]}
        yield {"type": "done", "status": "ready", "guidance_meta": _recipe["guidance_meta"], "cached": False}
        return

    # (a) cache short-circuit — no stream. §17.877: a cached walkthrough that
    # predates operator work on the step is stale — regenerating (with a
    # graceful explanation delta) replaces the "engine repeats itself" replay.
    if not force:
        cached = await read_cached_guidance(
            session_id=session_id, node_key=node_key, db=db,
        )
        if cached:
            # §17.2190 — a pre-written walkthrough whose inputs moved on is simply written fresh: the operator
            # never saw it, so the "from before your recent work" note below would be false.
            prefetch_stale = _prefetch.prefetch_is_stale(
                cached, ctx=ctx, node_description=node_description,
                environment=environment, operator_notes=operator_notes)
            stale = prefetch_stale or await cached_guidance_is_stale(
                session_id=session_id, node_key=node_key,
                generated_at=cached.get("_generated_at_raw"), db=db,
                prefetched_after=_prefetch.prefetched_after(cached),
            ) or _cached_sends_to_done_early(cached) or _cached_predates_rules(cached)  # §17.1441/1444
            if not stale:
                yield {"type": "delta", "text": cached["guidance"]}
                yield {"type": "done", "status": "ready",
                       "guidance_meta": cached.get("guidance_meta") or {}, "cached": True}
                return
            logger.info("assist_guide_cache_stale_regen node_key=%s (stream)", node_key)
            if not prefetch_stale:
                yield {"type": "delta", "text": (
                    "_The saved walkthrough for this step is from before your recent "
                    "work on it — writing a fresh one that picks up from where you "
                    "actually are (this can take a minute or two)…_\n\n"
                )}

    # (b) research pre-pass (awaited, non-streamed).
    sources: list[dict] = []
    _research_rep = start_research_report() if research else None  # §17.2203
    if research:
        sources = await _research_prepass(
            task_text=ctx.base_prompt, tool=ctx.tool, role=role,
            max_queries=settings.assist_guide_max_research_queries,
            node_key=node_key, domain=domain,
            deep=_is_ui_walkthrough(ctx),                     # §17.1436 — read the pages, not snippets
            # §17.854 (audit C1) — the STREAM path had dropped the §17.771
            # environment grounding the non-stream path passes, so a streamed
            # DECISION step (the SPA path) researched generic textbook options
            # instead of system-specific ones. Restored to parity.
            environment_block=render_research_grounding(
                environment, operator_notes),  # §17.975 · §17.1018 hardware
            # §17.976 — the §17.912 floor, which this path never asked for.
            # Measured: `floor_when_empty=True` appeared at exactly ONE call
            # site, the NON-stream guide. The stream path is the SPA path — the
            # one the operator actually uses — so whenever the query generator
            # declined, its walkthrough was written with zero research and
            # nothing recorded that it had happened. Third instance of this same
            # stream-vs-non-stream divergence after §17.854 and §17.975.
            floor_when_empty=True,
            # §17.2201 — the walkthrough's longest silence (9 gaps > 15 s after
            # "The saved walkthrough… from before", mean 44 s, on 613dd1df)
            # was this awaited pass; it now reports each search.
            progress=progress,
        )
        # §17.1012 — the blocker query the non-stream path had and this one did
        # not. Fourth instance of the same divergence (§17.854/975/976).
        await _add_blocker_research(
            sources, environment=environment, operator_notes=operator_notes,
            ctx=ctx, node_key=node_key, domain=domain,
            node_description=node_description,  # §17.1440
        )
        # §17.1437 — what this step's research found on an earlier pass rides along.
        sources = await keep_and_recall(db, session_id=session_id, node_key=node_key, sources=sources)
        progress_or_note(progress)(f"Writing the walkthrough from {plural(len(sources), 'source')}…")   # §17.2201

    # §17.1166 — a walkthrough must not ask for what the runner already ran.
    # Fetched HERE (this path has db + session_id) so every caller of the
    # streaming guide gets it without threading a new argument.
    if runner_ledger is None:
        try:
            from app.modules.assist_runner_lookup import recent_lookups as _rlk
            runner_ledger = await _rlk(db, session_id)
        except Exception as _exc:
            logger.warning("runner_ledger_failed sid=%s err=%r", session_id, _exc)
            runner_ledger = []
    system = _build_guide_system(ctx, verbosity, is_decision=is_decision)
    user = _build_guide_user_prompt(
        ctx, node_description, sources, refine_hint, environment=environment,
        job_digest=job_digest, operator_notes=operator_notes, is_decision=is_decision,
        conversation=conversation, runner_ledger=runner_ledger,
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    # (c) stream content deltas.
    stream_broken = False
    chunks: list[str] = []
    model_used = role
    try:
        async for delta in model_router.stream_chat(
            messages, role=role, temperature=0.3,
            max_tokens=settings.assist_guide_max_tokens,
        ):
            if delta:
                chunks.append(delta)
                yield {"type": "delta", "text": delta}
    except Exception as exc:
        # §17.887 (audit #7) — a mid-stream failure with partial chunks was
        # persisted status='ready' and REPLAYED from cache forever ("half an
        # answer" on every re-view). Mark broken → persist non-ready below so
        # the cache never serves a walkthrough that didn't finish cleanly.
        logger.warning("assist_guide_stream_failed: %s", exc)
        stream_broken = True

    text_out = "".join(chunks).strip()
    if stream_broken and text_out:
        yield {"type": "delta", "text": "\n\n_⚠️ The stream broke mid-walkthrough — the steps above may be incomplete. Press Guide again for a fresh full version._"}

    # (d) empty-guard fallback — preserve §17.465 (stream yielded nothing).
    if not text_out:
        resp = await chat_until_nonempty(
            model_router.chat, messages, {"role": role},
            temperature=0.3, max_tokens=settings.assist_guide_max_tokens,
            draws=3, label="assist_guide_stream_fallback",
            think_off_rescue=True,  # §17.876
        )
        text_out = (resp.text or "").strip() if (resp and resp.success) else ""
        model_used = getattr(resp, "model", role) if resp else role
        if text_out:
            yield {"type": "delta", "text": text_out}

    # §17.2482 — the SAME post-draft gate pipeline as generate_guidance
    # (coherence → banned values → resource kind → presupposed completion).
    # The operator has watched the draft stream, so a correction is a
    # `replace` frame (§17.1165) and a surviving violation a final delta.
    text_out, _draft_meta, _draft_events = await apply_draft_gates(
        text_out=text_out, messages=messages, role=role, label="assist_guide_stream",
        environment=environment, title=ctx.title, node_key=node_key, stream=True)
    for _ev in _draft_events:
        yield _ev
    banned_meta: list[dict] = _draft_meta["banned_value_violations"]
    reskind_meta: list[dict] = _draft_meta["resource_kind_violations"]

    # §17.887(#8) — guide integrity gate on the stream path too.
    if text_out:
        _failed_cmds = ""
        from app.utils.best_effort import best_effort
        with best_effort("assist_guide_failure_streak_failed", log=logger, node_key=node_key):   # §17.3290
            from app.modules.assist_agent import _fix_failure_streak
            _stk, _failed_cmds = await _fix_failure_streak(
                session_id=session_id, node_key=node_key, db=db)
        _warn = guide_integrity_warning(text_out, user, _failed_cmds, runner_ledger)
        if _warn:
            logger.warning("assist_guide_integrity_flag node_key=%s (stream)", node_key)
            text_out += _warn
            yield {"type": "delta", "text": _warn}
    # §17.854 (audit C1) — decision-suggestion enforcement was ONLY on the
    # non-stream path, so a streamed DECISION walkthrough that dropped the
    # "## My suggestion" lean shipped un-enforced even with the valve on. Run the
    # same guard here; the appended block is yielded as a delta AND folded into
    # the durable copy the client reloads post-stream. Fail-soft.
    suggestion_enforced = False
    if (is_decision and text_out
            and settings.assist_decision_suggestion_enforce
            and not _has_decision_suggestion(text_out)):
        block = await _generate_decision_suggestion(
            title=ctx.title, task_prompt=ctx.base_prompt, options_text=text_out,
            environment=environment, role=role, operator_notes=operator_notes,  # §17.1137
        )
        if block:
            yield {"type": "delta", "text": f"\n\n{block}"}
            text_out = f"{text_out}\n\n{block}"
            suggestion_enforced = True
            logger.info("assist_decision_suggestion_enforced(stream) node_key=%s", node_key)

    # §17.851 — code-enforced placeholder resolution before persist: the
    # DURABLE copy (what load() re-renders and future reads serve) carries
    # concrete values; the live-streamed raw text is replaced on the client's
    # post-stream reload.
    resolved_map: dict = {}
    if text_out and settings.assist_placeholder_resolver_enabled:
        text_out, resolved_map = await resolve_placeholders(
            text=text_out, session_id=session_id, environment=environment,
            step_title=ctx.title, role=role, db=db, node_key=node_key,  # §17.892
        )

    # §17.979 — the nine output repairs, which this path had NONE of.
    #
    # Found by auditing every repair against every producer: `generate_guidance`
    # and `generate_fix` each ran all nine; `generate_guidance_stream` ran zero.
    # It is the SPA path, so every walkthrough the operator actually received
    # skipped §17.897 copy-pasteable blocks, §17.908 preamble stripping, §17.913
    # unavailable-tool repair, §17.924 console unchaining, and — added tonight
    # and wired only to the other two — §17.957 `set +H`, §17.960 escaping,
    # §17.963 paste chunking, §17.964 non-terminating commands and §17.966
    # de-duplication.
    #
    # Applied HERE, beside §17.851's placeholder resolution, for the reason that
    # comment gives: the durable copy is what `load()` re-renders and what the
    # client shows on its post-stream reload, so repairing before persist is how
    # this path has always corrected streamed text.
    if text_out:
        text_out, _tn = repair_unavailable_tools(text_out, environment)
        text_out, _cn = repair_console_commands(text_out)
        text_out, _hn = repair_history_expansion(text_out)
        text_out, _en = repair_unescaped_expansions(text_out)
        text_out, _nn = repair_nonterminating_commands(text_out)
        text_out, _dn = dedupe_repeated_file_writes(text_out)
        text_out, _sn = split_large_paste_blocks(text_out)
        text_out = strip_operator_meta_preamble(text_out)
        text_out = promote_inline_commands(text_out)
        _stream_notes = (list(_tn) + list(_cn) + list(_hn) + list(_en)
                         + list(_nn) + list(_dn) + list(_sn))
        if _stream_notes:
            text_out += unavailable_tools_note(_stream_notes)
            logger.info("assist_stream_repairs node_key=%s applied=%d",
                        node_key, len(_stream_notes))

    # §17.2203 — a walkthrough written with no source says so, in one line,
    # streamed to the screen and kept in the stored copy (past tense: it stays
    # true for a cached replay, and a regenerated guide writes its own).
    _no_src = (no_sources_note(sources, _research_rep, what="walkthrough")
               if (text_out and not stream_broken) else "")
    if _no_src:
        text_out += _no_src
        yield {"type": "delta", "text": _no_src}
    status = "ready" if (text_out and not stream_broken) else "failed"  # §17.887(#7)
    meta: dict[str, Any] = {
        "model": model_used,
        "tool": ctx.tool,
        "research_sources": [{"query": s["query"], "kind": s["kind"]} for s in sources],
        "no_sources": bool(_no_src),  # §17.2203
        "refine_hint": refine_hint,
        "suggestion_enforced": suggestion_enforced,
        "status": status,
        "generated_at": _utcnow_iso(),
        "placeholders_resolved": resolved_map,
        "banned_value_violations": banned_meta,  # §17.893
        "resource_kind_violations": reskind_meta,  # §17.2482 — parity with the non-stream guide
        # §17.854 (audit C3) — scan runs on the POST-resolution text (matches the
        # ensure_guidance rescan on the non-stream path), so substituted values
        # that introduce a destructive command are caught.
        "destructive": scan_destructive(text_out) if settings.assist_destructive_scan else [],
    }
    if status == "failed":
        meta["error"] = "empty model output"

    # §17.1013 — the post-generation guards the non-stream path has always run
    # and this one never did: the §17.937 false-plan-claim correction, the
    # §17.927 no-action offer, the §17.932 advance footer. They live in
    # `ensure_guidance`, which this generator does not call, so a streamed
    # walkthrough asserting "this step has been removed from the project plan"
    # reached the operator uncorrected. Position is "append" because they have
    # already watched the text stream past; the added text is yielded as one
    # final delta so the screen matches what gets persisted.
    if status != "failed":
        _before = text_out
        text_out, _guard_meta = await apply_post_generation_guards(
            text_out, session_id=session_id, node_key=node_key,
            title=ctx.title or node_key, db=db, banner_position="append",
        )
        meta.update(_guard_meta)
        if len(text_out) > len(_before):
            yield {"type": "delta", "text": text_out[len(_before):]}

    # §17.1029 — VERIFY, annotate-only. The draft has already streamed to the
    # operator, so a regeneration would contradict what they have read; the
    # footer names what to confirm and the annotated copy is what gets saved.
    if status != "failed" and text_out:
        _conv = (conversation or "").strip()
        _provenance = "\n\n".join([
            user.replace(_conv, "") if _conv else user, operator_conversation or ""])
        _trusted = "\n".join([ctx.base_prompt or "", node_description or "",
                              _render_research_block(sources)])
        from app.modules.assist_evidence import (
            ledger_text as _ledger_text, owned_hosts as _owned_hosts,
            sourced_values_from_environment, verify_answer)
        _before = text_out
        text_out, _vreport_stream = await verify_answer(
            text_out, sources=sources, corpus=_provenance, need=None,
            node_key=node_key, label="assist_guide_stream",
            regenerate=None,  # annotate-only: the text is already on screen
            trusted=_trusted, flagged=flagged,
            sourced=sourced_values_from_environment(environment),  # §17.1030
            owned_hosts=_owned_hosts(environment, operator_notes),  # §17.1032
            confirmed=_ledger_text(environment, operator_notes),  # §17.1034
            topology=_topology_of(environment),  # §17.1083b
            prerequisite_env=environment,  # §17.1091
        )
        meta["sourced_values"] = list(_vreport_stream.get("sourced_now") or [])
        if len(text_out) > len(_before):
            yield {"type": "delta", "text": text_out[len(_before):]}

    await persist_guidance(
        session_id=session_id, node_key=node_key, guidance=text_out,
        guidance_meta=meta, status=status, db=db,
    )
    yield {"type": "done", "status": status, "guidance_meta": meta, "cached": False}


# ── Explicit one-off research (/assist research <question>) ───────────────






