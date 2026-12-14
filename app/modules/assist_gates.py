"""§17.1085 — the gate REGISTRY: every fail-safe in the assist loop, named,
with the surfaces it must cover and a runner that cannot fail silently.

Why this exists. On 2026-09-17 a port-forwarding step went wrong four ways
with fourteen gates in the code. Reading how: each gate had been built
from ONE incident and keyed to that incident's shape; they were attached
to generation paths one call site at a time (two prompt renderers, five
verifier call sites — every new gate reached some and missed others,
§17.751/§17.914/§17.1083 all found this the same way); they validated
the ANSWER but never the RECORDS the answer was built from; and every one
of them ran inside `except Exception: pass`, so a gate that crashed on a
new shape simply vanished from the run. Fail-soft is right for the turn
and wrong for the gate: the operator must never lose a turn to a gate
bug, and the operator must always be able to see that a gate is broken.

This module makes three things true by construction:
- REGISTRY: `GATES` lists every gate — answer gates, record invariants,
  prompt guards — with the surfaces it must be applied on. A test walks the
  code and fails when a surface lacks one.
- FAIL-LOUD: `run_gate` wraps a gate call; an exception is logged as
  `assist_gate_crashed gate=<name>` with the traceback, counted, and
  surfaced on `/health` as `assist_gates` (degraded when any crashed since
  start). The turn still completes; the crash is never invisible.
- REPLAY: `tests/fixtures/assist_replay/*.json` hold real drafts and the
  gate outcomes they must produce; CI runs them (deterministic gates), the
  nightly goldens run the model-in-the-loop ones.
"""
from __future__ import annotations

import logging
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger("scaffold")

# Surfaces — where an answer is produced or a record is written.
GUIDE, FIX, RESEARCH, STREAM, EXECUTOR = "guide", "fix", "research", "stream", "executor"
STATE_WRITE, FACT_WRITE, PROMPT = "state_write", "fact_write", "prompt"


@dataclass(frozen=True)
class Gate:
    name: str
    kind: str                       # answer | record | prompt
    module: str                     # where it lives
    symbol: str                     # the function/marker a surface must call
    surfaces: tuple[str, ...]
    since: str                      # the §17.x that introduced it
    what: str                       # one line, plain words
    alias: str = ""                 # §17.2890 — the name a surface calls it by, when it imports it under another


GATES: tuple[Gate, ...] = (
    # ── answer gates (inside verify_answer, so one call covers them all) ──
    Gate("unsourced_values", "answer", "assist_evidence", "verify_answer", (GUIDE, FIX, RESEARCH, STREAM, EXECUTOR), "§17.1027",
         "every version / IP / URL / non-standard port in an answer must trace to the prompt it was given"),
    Gate("citation_backing", "answer", "assist_evidence", "verify_answer", (GUIDE, FIX, RESEARCH, STREAM), "§17.1027",
         "every [n] must be backed by source n"),
    Gate("addresses_question", "answer", "assist_evidence", "verify_answer", (GUIDE, FIX, RESEARCH, STREAM), "§17.1031",
         "the answer talks about what was asked"),
    Gate("command_shape", "answer", "assist_evidence", "verify_answer", (GUIDE, FIX, RESEARCH, STREAM), "§17.1033",
         "commands are copy-pasteable and of the right shape"),
    Gate("ingress_target", "answer", "assist_inventory", "topology=", (GUIDE, FIX, RESEARCH, STREAM), "§17.1083b",
         "a port forward / reservation targets the map's entry point, never a management port"),
    # §17.1175 — three checks inside verify_answer that ran OUTSIDE the runner,
    # so a crash in them escaped into the operator's turn instead of being
    # counted and shown on /health. They answer different questions from
    # `unsourced_values`, so they are catalogued separately rather than
    # inflating its call count.
    Gate("plan_only_values", "answer", "assist_evidence", "verify_answer", (GUIDE, FIX, RESEARCH, STREAM, EXECUTOR), "§17.1034",
         "a value the plan states but nothing the operator confirmed is named, not silently trusted"),
    Gate("interface_specifics", "answer", "assist_evidence", "verify_answer", (GUIDE, FIX, RESEARCH, STREAM), "§17.1036",
         "screen labels and menu paths stated with no documentation retrieved are marked as general knowledge"),
    Gate("source_authority", "answer", "assist_evidence", "verify_answer", (GUIDE, FIX, RESEARCH, STREAM), "§17.1036",
         "how authoritative the best retrieved source is, so an unsourced interface answer can say so"),
    Gate("interface_path_hosts", "answer", "assist_evidence", "verify_answer", (GUIDE, FIX, RESEARCH, STREAM), "§17.1448",
         "an unofficial-docs footer names the fetched pages that state the menu path, never 'general knowledge'"),
    Gate("web_only_values", "answer", "assist_evidence", "verify_answer", (GUIDE, FIX, RESEARCH, STREAM, EXECUTOR), "§17.2163",
         "a host / URL / IP or network-reaching command found only in fetched text is labelled 'from a web page — verify', never credited as sourced"),
    Gate("sourced_now", "answer", "assist_evidence", "verify_answer", (GUIDE, FIX, RESEARCH, STREAM, EXECUTOR), "§17.1030",
         "what THIS turn's sources confirmed, so the next turn need not refetch to credit it"),
    Gate("problem_class_query", "retrieval", "assist_evidence", "class_query", (RESEARCH,), "§17.1086",
         "a second web query with the operator's specifics removed and the vendor kept — the threads by everyone who hit this before"),
    Gate("ingress_prerequisite", "answer", "assist_inventory", "prerequisite_issues", (GUIDE, FIX, RESEARCH, STREAM), "§17.1091",
         "a TLS/HTTPS symptom at the entry point while the router does not reach it yet is expected — no config rewrites; direct to the router step"),
    # ── coherence gates: a walkthrough is ONE coherent action (§17.1098) ──
    Gate("single_action", "answer", "assist_coherence", "multi_action_issue", (GUIDE, STREAM), "§17.1098",
         "a step's walkthrough is one action in one place — not two phases or two execution contexts; enforced (regenerate-then-clip) via enforce_coherence"),
    Gate("no_premature_done", "answer", "assist_coherence", "premature_done_issue", (GUIDE, STREAM), "§17.1441",
         "a walkthrough never sends the operator to ✓ Done while promising more of the same step — Done closes it; defused deterministically via enforce_coherence"),
    Gate("no_self_contradiction", "answer", "assist_coherence", "self_contradictions", (GUIDE, STREAM), "§17.1098",
         "a walkthrough never stops a resource and then uses that same resource's console/exec afterwards; enforced via enforce_coherence"),
    # ── fix-path integrity gates ──
    Gate("no_repeat_fix", "answer", "assist_guide", "_gate(", (FIX,), "§17.906", "a fix does not repeat a command already tried on the step"),
    # §17.2482 — banned_values / resource_kind run on the guide + stream through
    # assist_guide.apply_draft_gates (DRAFT_GATES below), and on the fix in `_gate`.
    Gate("banned_values", "answer", "assist_guide", "find_banned_values", (FIX, GUIDE, STREAM), "§17.893", "a ruled-out value never comes back"),
    Gate("resource_kind", "answer", "assist_guide", "find_resource_kind_violations", (FIX, GUIDE, STREAM), "§17.898", "qm for VMs, pct for containers"),
    Gate("presupposed_completion", "answer", "assist_draft", "find_presupposed_completion", (GUIDE, STREAM), "§17.919",
         "a walkthrough never presupposes its own step is already done; retried on the guide, cautioned on the stream"),
    Gate("shell_unsafe", "answer", "assist_guide", "find_shell_unsafe_commands", (FIX, RESEARCH), "§17.906", "no metacharacter inside an unquoted --flag=value"),
    Gate("look_before_change", "answer", "assist_guide", "guess_before_look", (FIX,), "§17.907", "after N failed fixes the next thing is a command that PRINTS state"),
    Gate("contradicted_facts", "answer", "assist_guide", "find_contradicted_facts", (FIX,), "§17.908", "a fix does not call a confirmed value fake"),
    Gate("redundant_discovery", "answer", "assist_state", "find_redundant_discovery", (FIX,), "§17.914", "never re-ask for state already on file"),
    # §17.2147 — ran inside the fix `_gate` unregistered and outside the runner
    Gate("novel_urls", "answer", "assist_draft", "find_novel_urls", (FIX,), "§17.883",
         "a URL a fix tells the operator to download, pipe to a shell or install from appears in its grounding"),
    # ── record invariants (what the answers are built FROM) ──
    Gate("state_invariants", "record", "assist_state", "reconcile_system_state", (STATE_WRITE,), "§17.1084",
         "a MAC belongs to one machine, a disk to its id, a record to its kind's form; list names authoritative"),
    Gate("surface_fact", "record", "assist_screens", "looks_like_screen_paste", (FACT_WRITE,), "§17.1087",
         "a pasted SCREEN must yield a fact about what that surface offers, does not, and where it sends the operator"),
    Gate("fact_plan_trigger", "record", "assist_plan_facts", "blocking_candidates", (FACT_WRITE,), "§17.1089",
         "a fact that blocks a pending step (absent/gated/unsupported capability) is judged for a re-plan proposal"),
    Gate("fact_satisfies_step", "record", "assist_plan_facts", "satisfied_candidates", (FACT_WRITE,), "§17.1104",
         "a fact showing a pending step's outcome is already achieved → verify and complete it (plan reconciliation)"),
    Gate("fact_obsoletes_step", "record", "assist_plan_facts", "obsolete_candidates", (FACT_WRITE,), "§17.1104",
         "a fact that reversed a pending step's basis (reverted/replaced/changed) → propose dropping it"),
    Gate("fact_reconcile", "record", "assist_inventory", "reconcile_fact", (FACT_WRITE,), "§17.1084",
         "a new fact is read against the records before it is stored; MAC fragments name their machine"),
    Gate("contract_conflicts", "record", "assist_contracts", "find_contract_conflicts", (PROMPT,), "§17.968",
         "two artefacts the session wrote that disagree with each other are named"),
    # ── prompt guards (what every generation sees) ──
    Gate("system_map", "prompt", "assist_inventory", "render_system_map", (PROMPT,), "§17.1083",
         "one line per machine + the ingress path + conflicts, at the head of the state tier on BOTH renderers"),
    Gate("confirmed_state", "prompt", "assist_state", "render_system_state", (PROMPT,), "§17.914",
         "the operator's own config output, marked as configuration only"),
    Gate("missing_tools", "prompt", "assist_render", "missing_tools", (PROMPT,), "§17.913",
         "tools the shell has proven it lacks are never prescribed"),
)

BY_NAME: dict[str, Gate] = {g.name: g for g in GATES}

# §17.2482 — the post-draft gates every walkthrough draft passes, in order,
# declared ONCE. assist_guide.apply_draft_gates runs exactly these, and both
# walkthrough producers (the non-stream guide and the streamed SPA guide) must
# call it — tests/test_assist_gates_registry.py::test_draft_pipeline_parity.
DRAFT_GATES: tuple[str, ...] = (
    "no_premature_done", "single_action", "no_self_contradiction",   # via enforce_coherence
    "banned_values", "resource_kind", "presupposed_completion",
)
DRAFT_PIPELINE_SURFACES: tuple[str, ...] = (GUIDE, STREAM)
# surface -> the producer function that must call apply_draft_gates
DRAFT_PIPELINE_CALLERS: dict[str, str] = {
    GUIDE: "async def generate_guidance(",
    STREAM: "async def generate_guidance_stream(",
}

# Where each surface's code lives — the coverage test walks these.
SURFACE_CODE: dict[str, tuple[str, str, str]] = {
    # surface: (module file, start marker, end marker) — the region that must contain every gate's symbol
    GUIDE: ("assist_guide.py", "_vreport_guide = await verify_answer(", "_sourced_meta_guide"),
    FIX: ("assist_guide.py", "def _gate(draft: str)", "_sourced_meta_fix = list("),
    RESEARCH: ("assist_research_lib.py", "need = derive_need(question, operator_notes=operator_notes,", "grounding = _vreport"),
    # the research surface's post-answer gates live in assist_agent.run_step_research
    "research_post": ("assist_agent.py", "res = await assist_guide.research_one(", "return {"),
    STREAM: ("assist_guide.py", "_vreport_stream = await verify_answer(", "_vreport_stream.get"),
}
# surfaces whose code spans more than one region
SURFACE_UNION: dict[str, tuple[str, ...]] = {RESEARCH: (RESEARCH, "research_post")}
RENDERERS: tuple[tuple[str, str], ...] = (
    ("assist_render.py", "def render_environment_block"),
    ("assist_render.py", "def render_session_memory"),
)


# ---------------------------------------------------------------------------
# Fail-loud runner
# ---------------------------------------------------------------------------

@dataclass
class _Crash:
    gate: str
    count: int = 0
    last_error: str = ""
    last_at: float = 0.0
    last_trace: str = ""


_CRASHES: dict[str, _Crash] = {}
_RUNS: dict[str, int] = {}
_STARTED_AT = time.time()


def run_gate(name: str, fn: Callable[..., Any], *args: Any, default: Any = None, **kwargs: Any) -> Any:
    """Call a gate. The gate's own exception never breaks the turn — but it is
    logged with its traceback under ONE event name, counted, and shown on
    /health. `default` is what the caller proceeds with (usually "no hits")."""
    _RUNS[name] = _RUNS.get(name, 0) + 1
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        c = _CRASHES.setdefault(name, _Crash(gate=name))
        c.count += 1
        c.last_error = f"{type(exc).__name__}: {exc}"[:300]
        c.last_at = time.time()
        c.last_trace = traceback.format_exc()[-1500:]
        logger.error("assist_gate_crashed gate=%s count=%d err=%s", name, c.count, c.last_error, exc_info=True)
        return default


async def run_gate_async(name: str, fn: Callable[..., Any], *args: Any, default: Any = None, **kwargs: Any) -> Any:
    _RUNS[name] = _RUNS.get(name, 0) + 1
    try:
        return await fn(*args, **kwargs)
    except Exception as exc:
        c = _CRASHES.setdefault(name, _Crash(gate=name))
        c.count += 1
        c.last_error = f"{type(exc).__name__}: {exc}"[:300]
        c.last_at = time.time()
        c.last_trace = traceback.format_exc()[-1500:]
        logger.error("assist_gate_crashed gate=%s count=%d err=%s", name, c.count, c.last_error, exc_info=True)
        return default


def gate_health() -> dict[str, Any]:
    """The /health block: registered gates, runs and crashes since start."""
    crashed = {n: {"count": c.count, "last_error": c.last_error, "last_at": c.last_at} for n, c in _CRASHES.items()}
    return {
        "status": "degraded" if crashed else "up",
        "registered": len(GATES),
        "runs": dict(_RUNS),
        "crashed": crashed,
        "since": _STARTED_AT,
    }


def reset_for_tests() -> None:
    _CRASHES.clear()
    _RUNS.clear()
