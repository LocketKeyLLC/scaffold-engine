"""§17.2256–2259 — the planner's requirement-coverage critic: the model judges whether the plan does what the brief asks.

§17.2210 (PR #1303) measured a deterministic critic first: a word-overlap matcher over the 28 stored plans flagged
70 of 184 brief goals as uncovered, and the spot-checks found them covered in substance ("Display open positions
plus recent orders and fills" ↔ "Write dashboard view builder"). Whether a step does what a goal asks is a judgement
about meaning, so it is the model's: ONE structured call per plan (call_kind ``plan.coverage_critic``) lists each
requirement of the brief with the step(s) that cover it and names any requirement no step covers, with the one step
that would cover it.

What happens with a gap (``generate_dag``):

* ``repair_plan`` inserts the critic's proposed step into the planner's task list BEFORE the well-formedness passes
  (connectivity, convergence, cycle breaking, ``validate_dag``), so it is normalized, edged and checked like any node
  the planner wrote. Bounded: at most ``plan_coverage_critic_max_added`` steps, one pass, never a re-plan loop.
* A gap it could not repair (no usable step proposed, or over the cap) is never dropped: it is a plan warning, it is
  in ``jobs.metadata.plan_coverage`` (the plan view shows it) and in the ``dag_generated`` status reason (a
  ``job_events`` row).
* A critic that errors or times out never blocks planning: the plan proceeds and the record says the critic did not
  run, and why.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app import model_router
from app.config import settings
from app.utils.cost_tracking import tagged_calls

logger = logging.getLogger("scaffold")

CALL_KIND = "plan.coverage_critic"
_NOTES_CHARS = 600            # per step, in the critic's view of the plan
_ID_PREFIX = "COV"

CRITIC_SYSTEM = """You audit a build plan against the brief it was planned from. You judge MEANING, not wording: a \
requirement is covered when a step (or several steps together) does that work, whatever words the step uses. \
Return ONLY the JSON object the schema asks for."""

CRITIC_PROMPT = """BRIEF (what the operator asked for):
{brief}

PLAN (every step; id, name, what the step does, what it produces):
{plan}

TASK
1. List every REQUIREMENT of the brief: each goal, each expected output, and each operator answer that asks for \
something to be built, configured or shown. Do NOT list:
   - constraints or prohibitions ("do not modify X", "no new secrets", "preserve Y") — they restrict how steps work,
     no step "covers" them;
   - things the brief says are already available or already done (inputs_available);
   - the same requirement twice (a goal and an expected output that ask for the same thing are ONE requirement).
2. For each requirement give `covered_by`: the ids of the steps that do that work. A requirement is covered when \
any step's name OR notes does it, even with different words, even as part of a larger step, or when several steps \
do it together. A verification step alone does not cover a requirement to BUILD or CONFIGURE something.
3. `uncovered`: ONLY the requirements for which no step and no combination of steps does the work. Be strict: if a \
step plausibly does it, it is covered — a false alarm adds a needless step to the operator's plan. For each \
uncovered requirement write the ONE step that would cover it: a short name (at most 5 words), a type \
(research | decision | action | validation | output), a tool (LLM | CodeGen | Shell | SearXNG | Milvus), notes \
saying what the step does and "Done when: ..." (how the operator sees it is done), and depends_on = the ids of the \
existing steps it must come after.

Most plans cover every requirement; then `uncovered` is [].

Reply with exactly this JSON shape (these key names, no others):
{{"requirements": [{{"requirement": "<the requirement, in the brief's words>", "covered_by": ["T3", "T7"]}}],
 "uncovered": [{{"requirement": "<the requirement>", "why": "<why no step does it>",
                "step": {{"name": "...", "type": "action", "tool": "Shell", "notes": "... Done when: ...",
                         "depends_on": ["T7"]}}}}]}}"""

CRITIC_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "requirements": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "requirement": {"type": "string"},
                    "covered_by": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["requirement", "covered_by"],
            },
        },
        "uncovered": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "requirement": {"type": "string"},
                    "why": {"type": "string"},
                    "step": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "type": {"type": "string"},
                            "tool": {"type": "string"},
                            "notes": {"type": "string"},
                            "depends_on": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["name", "type", "tool", "notes", "depends_on"],
                    },
                },
                "required": ["requirement", "why", "step"],
            },
        },
    },
    "required": ["requirements", "uncovered"],
}

# The brief keys a requirement can come from, and the keys that inform the judgement (what is already on hand, what
# the operator answered). Constraints ride along so the critic can tell a prohibition from a requirement.
_BRIEF_KEYS = ("title", "description", "goals", "outputs_expected", "user_feedback", "operator_answers",
               "operator_decision", "inputs_available", "constraints")


@dataclass
class CriticResult:
    ran: bool
    error: str | None = None
    model: str | None = None
    requirements: list[dict] = field(default_factory=list)   # [{requirement, covered_by}]
    uncovered: list[dict] = field(default_factory=list)      # [{requirement, why, step}]
    dropped: list[str] = field(default_factory=list)          # "uncovered" items the critic itself listed as covered


def _brief_view(brief: dict) -> str:
    view = {k: brief[k] for k in _BRIEF_KEYS if isinstance(brief, dict) and brief.get(k)}
    return json.dumps(view, indent=1, ensure_ascii=False)


def _plan_view(tasks: list[dict]) -> str:
    rows = []
    for t in tasks:
        if not isinstance(t, dict) or not t.get("id"):
            continue
        row: dict[str, Any] = {"id": t["id"], "name": t.get("name") or ""}
        notes = " ".join(str(t.get("notes") or "").split())
        if notes:
            row["does"] = notes[:_NOTES_CHARS] + ("…" if len(notes) > _NOTES_CHARS else "")
        outs = [str(o) for o in (t.get("outputs") or []) if o]
        if outs:
            row["produces"] = outs[:6]
        rows.append(row)
    return json.dumps(rows, indent=0, ensure_ascii=False)


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", str(s).lower()).split())


# §17.2259 — the measured run: with the schema not enforced (Ollama, structured outputs off) the model named the
# requirement's text ``text`` (2026-12-06, every reply after think_policy turned thinking off for this site). Read by
# any of these names; the prompt now spells the shape out too.
_REQ_KEYS = ("requirement", "text", "description", "name", "goal")


def _req_text(item: dict) -> str:
    for k in _REQ_KEYS:
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def read_verdict(parsed: Any, task_ids: set[str]) -> tuple[list[dict], list[dict], list[str]]:
    """The critic's reply as ``(requirements, uncovered, dropped)``, held to the plan it judged.

    A ``covered_by`` id that is not a step of the plan is dropped (the model cannot cover a requirement with a step
    that does not exist). An ``uncovered`` item that the SAME reply lists as a requirement covered by a real step is
    a contradiction: it is dropped (named in ``dropped``) rather than turned into a step — a false alarm adds work to
    the operator's plan, a missed gap is what the record is for."""
    if not isinstance(parsed, dict):
        raise ValueError("critic reply is not a JSON object")
    reqs_in = parsed.get("requirements")
    unc_in = parsed.get("uncovered")
    if not isinstance(reqs_in, list) or not isinstance(unc_in, list):
        raise ValueError("critic reply lacks the requirements/uncovered lists")
    requirements = []
    covered_keys: set[str] = set()
    for r in reqs_in:
        req = _req_text(r) if isinstance(r, dict) else ""
        if not req:
            continue
        by = [str(i).strip() for i in (r.get("covered_by") or []) if str(i).strip() in task_ids]
        requirements.append({"requirement": req, "covered_by": by})
        if by:
            covered_keys.add(_norm(req))
    if not requirements:
        # every brief has goals: a reply that lists none did not do the audit (seen live, 2026-12-06: one draw on
        # 69fe61c4 answered two empty lists) — reported as a critic that did not run, never as "all covered"
        raise ValueError("the critic listed no requirement of the brief")
    uncovered, dropped = [], []
    for u in unc_in:
        req = _req_text(u) if isinstance(u, dict) else ""
        if not req:
            continue
        if _norm(req) in covered_keys:
            dropped.append(req)
            continue
        step = u.get("step") if isinstance(u.get("step"), dict) else None
        uncovered.append({"requirement": req, "why": str(u.get("why") or "").strip(), "step": step})
    return requirements, uncovered, dropped


@tagged_calls(CALL_KIND)
async def _ask(prompt: str, route_kwargs: dict) -> tuple[Any, Any]:
    kwargs = {k: v for k, v in route_kwargs.items() if k in ("model", "role", "overrides") and v is not None}
    return await model_router.generate_json(
        prompt, CRITIC_SCHEMA, system=CRITIC_SYSTEM, temperature=0.0,
        max_tokens=settings.plan_coverage_critic_max_tokens,
        # think off, as for the planner and its validator (§17.683): in the measured run the first two draws starved
        # (reasoning ate the 8192 budget and think_policy turned thinking off for this call site); the judgement
        # lands in the answer either way
        think=False, **kwargs,
    )


async def critique_plan(brief: dict, tasks: list[dict], route_kwargs: dict) -> CriticResult:
    """ONE model call: which requirement of ``brief`` no step of ``tasks`` covers. Never raises — a failure is a
    ``CriticResult(ran=False, error=...)`` so planning goes on."""
    task_ids = {str(t["id"]) for t in tasks if isinstance(t, dict) and t.get("id")}
    prompt = CRITIC_PROMPT.format(brief=_brief_view(brief), plan=_plan_view(tasks))
    try:
        parsed, resp = await asyncio.wait_for(_ask(prompt, route_kwargs),
                                              timeout=settings.plan_coverage_critic_timeout_s)
    except asyncio.TimeoutError:
        logger.warning("plan_critic_did_not_run: timeout after %.0fs", settings.plan_coverage_critic_timeout_s)
        return CriticResult(ran=False, error=f"timed out after {settings.plan_coverage_critic_timeout_s:.0f}s")
    except Exception as exc:                          # noqa: BLE001 — a critic failure never blocks a plan
        logger.warning("plan_critic_did_not_run: err=%r", exc)
        return CriticResult(ran=False, error=f"{type(exc).__name__}: {exc}"[:300])
    model = getattr(resp, "model", None)
    if not getattr(resp, "success", False):
        err = str(getattr(resp, "error", "") or "model call failed")[:300]
        logger.warning("plan_critic_did_not_run: model=%s err=%s", model, err)
        return CriticResult(ran=False, error=err, model=model)
    try:
        requirements, uncovered, dropped = read_verdict(parsed, task_ids)
    except ValueError as exc:
        logger.warning("plan_critic_did_not_run: model=%s unreadable reply: %s", model, exc)
        return CriticResult(ran=False, error=f"unreadable reply: {exc}", model=model)
    logger.info("plan_critic_ran: model=%s requirements=%d uncovered=%d dropped_contradictions=%d",
                model, len(requirements), len(uncovered), len(dropped))
    return CriticResult(ran=True, model=model, requirements=requirements, uncovered=uncovered, dropped=dropped)


def _step_task(step: dict | None, new_id: str, ids: set[str], requirement: str) -> dict | None:
    """The critic's proposed step in the planner's task vocabulary, or None when it is not a usable step."""
    if not isinstance(step, dict):
        return None
    name = " ".join(str(step.get("name") or "").split())
    if not name:
        return None
    notes = str(step.get("notes") or "").strip()
    notes = (f"{notes}\n\n" if notes else "") + f"(Added by the coverage critic: the plan had no step for the " \
        f"brief's requirement \"{requirement}\".)"
    return {
        "id": new_id, "name": name, "type": str(step.get("type") or "action").strip(),
        "tool": str(step.get("tool") or "LLM").strip(), "notes": notes,
        "depends_on": [d for d in (str(x).strip() for x in (step.get("depends_on") or [])) if d in ids],
        "inputs": [], "outputs": [],
    }


def repair_plan(tasks: list[dict], result: CriticResult, *, max_added: int) -> list[dict]:
    """Insert the critic's step for each uncovered requirement into ``tasks`` (in place), at most ``max_added``.

    Each step goes through ``_normalize_tasks`` exactly like a planner task (type/tool coerced, name capped), so what
    is inserted is a well-formed node; the passes that follow wire and validate it. Returns one record per uncovered
    requirement: ``{requirement, why, repaired_by}`` — ``repaired_by`` is the new step id, or None with ``reason``."""
    from app.modules.dag_generator import _normalize_tasks
    ids = {str(t["id"]) for t in tasks if isinstance(t, dict) and t.get("id")}
    records = []
    added = 0
    n = 1
    for gap in result.uncovered:
        rec = {"requirement": gap["requirement"], "why": gap.get("why") or "", "repaired_by": None}
        if added >= max_added:
            rec["reason"] = f"over the per-plan cap of {max_added} added step(s)"
            records.append(rec)
            continue
        while f"{_ID_PREFIX}{n}" in ids:
            n += 1
        new_id = f"{_ID_PREFIX}{n}"
        raw = _step_task(gap.get("step"), new_id, ids, gap["requirement"])
        normalized, errors, _w = _normalize_tasks([raw]) if raw else ([], ["no step proposed"], [])
        if errors or not normalized:
            rec["reason"] = "the critic proposed no usable step" + (f" ({'; '.join(errors)})" if errors else "")
            records.append(rec)
            continue
        tasks.append(normalized[0])
        ids.add(new_id)
        added += 1
        rec["repaired_by"] = new_id
        records.append(rec)
    return records


def coverage_record(result: CriticResult, gaps: list[dict]) -> dict:
    """What ``jobs.metadata.plan_coverage`` keeps: whether the critic ran, what it judged, what it added, and every
    gap left open."""
    rec: dict[str, Any] = {"ran": result.ran, "model": result.model}
    if not result.ran:
        rec["error"] = result.error
        return rec
    rec["requirements"] = len(result.requirements)
    rec["covered"] = sum(1 for r in result.requirements if r["covered_by"])
    rec["added"] = [g for g in gaps if g.get("repaired_by")]
    rec["open"] = [g for g in gaps if not g.get("repaired_by")]
    if result.dropped:
        rec["contradictions_dropped"] = result.dropped
    return rec


def coverage_warnings(record: dict) -> list[str]:
    """The plan warnings for a coverage record (empty when every requirement is covered)."""
    if not record.get("ran"):
        return [f"plan_coverage_critic_did_not_run: {record.get('error') or 'unknown error'} — the plan was not "
                f"checked against the brief's requirements"]
    out = []
    for g in record.get("added") or []:
        out.append(f"plan_coverage_step_added: {g['repaired_by']} covers the brief's requirement "
                   f"\"{g['requirement']}\", which no planned step did")
    for g in record.get("open") or []:
        out.append(f"plan_coverage_gap: no step covers the brief's requirement \"{g['requirement']}\" "
                   f"({g.get('reason') or 'not repaired'}) — the operator will have to do it themselves")
    return out


def status_note(record: dict) -> str:
    """A short addition to the ``dag_generated`` status reason (a ``job_events`` row) when something is open."""
    if not record.get("ran"):
        return f"; coverage critic did not run ({str(record.get('error') or '')[:120]})"
    open_ = record.get("open") or []
    if not open_:
        return ""
    names = "; ".join(g["requirement"][:100] for g in open_[:3])
    return f"; {len(open_)} requirement(s) no step covers: {names}"
