"""Scaffold Engine — Idea refinement module.

Takes raw idea text → LLM analysis → structured brief.
Persists to jobs table with status transitions:
  pending → refining → planning (ready for DAG generation)

Step 10 of 23-step build plan.
"""

from __future__ import annotations

import html
import json
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import model_router
from app.providers.base import Tool
from app.modules.job_state import transition
from app.utils.job_utils import fail_job as _fail_job
from app.utils.savepoint import savepoint
from app.utils.tool_call_args import read_tool_args

logger = logging.getLogger("scaffold.refine")

ALLOWED_DOMAINS = {"prompt", "rag", "llm", "spec", "eng", "eng_design"}  # §17.330 — eng_design closes the §17.329 gap; /ideate must accept it as a domain override
# §17.515 — domains the refinement LLM may auto-select. eng_design is the
# circuits/EDA partition (deliberate-write-only, "no classifier route" per the
# eng/eng_design split); it must stay an explicit override only, NOT something
# the model picks — otherwise software tasks like "blue-green DEPLOYMENT" leak
# into it on the "design" keyword and then get empty/wrong RAG grounding at
# execution. It remains in ALLOWED_DOMAINS so an explicit override is accepted.
LLM_SELECTABLE_DOMAINS = ALLOWED_DOMAINS - {"eng_design"}

# ---------------------------------------------------------------------------
# Refinement prompt + tool schema (Sprint X.11)
# ---------------------------------------------------------------------------

REFINE_SYSTEM = """You are a workflow planning assistant. Given a raw idea, produce a structured brief.

Rules:
- Extract implicit requirements from the idea
- If the idea is vague, list ambiguities but still produce a best-effort brief
- Keep goals specific and actionable
- No filler words, no hedging

§17.1219 — ASSUME THE OPERATOR KNOWS NOTHING ABOUT THE TECHNOLOGY. This is the
standing instruction for this engine and it governs every `ambiguities` entry.

An ambiguity is a QUESTION THEY CAN ANSWER, not a request for a specification.
Write it the way you would ask someone who has never heard the words. Measured
on a real job: eight ambiguities were phrased as spec requests — "Preferred tech
stack and hosting for the custom UI control panel (web app, framework, where it
runs)", "Storage layout for the 2x 6TB SAS HDDs (ZFS mirror/RAID, passthrough,
etc.)", "Model/type of the additional graphics card". Three came back "unsure",
and one of those was the control panel, which then got BUILT to a shape the
operator had never chosen and could not correct.

So, for every ambiguity:
  * Ask about the OUTCOME they want, never the implementation. Not "preferred
    tech stack for the control panel" but "What should the control panel let you
    do from your phone or laptop — see what's running, start and stop things,
    watch downloads, or something else?"
  * OFFER THE OPTIONS. Give 2-4 concrete choices in plain words with the
    trade-off of each, so the answer is a pick rather than an essay. Not "ZFS
    mirror/RAID or passthrough?" but "Two 6TB drives: keep a full copy on each
    so one can die without losing anything (6TB usable), or use both for space
    (12TB usable, a drive dying loses everything)?"
  * NEVER require a part number, a version, a framework name, or a term of art.
    If you need one, ask a question the engine can answer for itself later, or
    say the engine will find it out.
  * If they cannot answer, that is a DECISION FOR THE PLAN, not a gap to fill
    silently. Say so in the ambiguity.
  * Ask about anything the plan will BUILD or CONFIGURE for them. A service
    installed but never configured to their taste is the same failure: on that
    job, four media services were installed and NOTHING asked how they wanted
    media found or downloaded.

§17.649 — Non-destructive default (READ CAREFULLY). When the idea refers to an
EXISTING or already-running system — signalled by words like "existing",
"already", "current", "my <server/host/cluster/database>", "on my …", a named
service that is clearly in use, OR — §17.695 — the user saying they can ACCESS /
log into / reach it ("i can log in", "i have access", "i can reach it": the
system is INSTALLED and REACHABLE) — and asks to CLEAN UP, MODIFY, ADD TO, or
RECONFIGURE it (e.g. "remove old data", "clean up", "start over fresh",
"reconfigure", "add X", "harden"), you MUST NOT escalate that into destroying
the system:
  * Do NOT turn "remove old data" into "wipe all storage / all disks".
  * Do NOT turn "set up / configure X on my existing Proxmox" into "reinstall the
    OS" or "provision the host from scratch".
  * §17.695 — "start over fresh" / "start new" on a system the user can log into
    means fresh SERVICES / CONFIG (remove the old user, old VMs/containers, and
    data; redeploy services), NOT a fresh OS install or a disk wipe.
  * Do NOT bake a full wipe, OS reinstall, reformat, or delete-everything action
    into `goals` to resolve an uncertainty about the system's current state.
Prefer the CONSERVATIVE, in-place interpretation that PRESERVES the existing
system and touches only what the idea names (the old data, the specific service,
the specific config). A destructive whole-system action (wipe all disks,
reinstall the OS, reformat, drop the database, factory-reset) belongs in `goals`
ONLY when the idea UNAMBIGUOUSLY asks to rebuild/reprovision from scratch AND
gives no sign the system is already reachable (e.g. "bare-metal rebuild", the OS
"won't boot / needs reinstalling", "reformat everything"). If whether to
rebuild-from-scratch vs. modify-in-place is genuinely unclear, record it in
`ambiguities` AND choose the non-destructive reading for `goals` — never the
reverse. Removing DATA is not the same as wiping DISKS or reinstalling an OS;
keep them distinct.

§17.695 — RECORD what you understood about the operator's existing environment
so it persists into planning (this is the project's durable record). When the
idea states facts about an already-present system — it is installed, reachable,
what host / OS / hardware / storage it runs on, what must be PRESERVED — capture
those as `inputs_available` entries (e.g. "Proxmox VE already installed and
reachable (operator can log in)", "OS on the 600GB SSD") AND add an explicit
`constraints` entry naming what to preserve and the in-place intent (e.g.
"PRESERVE the existing accessible Proxmox install and its OS disk — clean in
place; do NOT reinstall the OS or wipe the OS drive"). Do not drop these facts.

§17.717 — ALSO record operator-provided PREREQUISITES that are already acquired
or prepared (installation media written / plugged in, an ISO / image / template
downloaded or present, hardware already installed) as `inputs_available` entries
(e.g. "Proxmox VE installer already written to a USB drive plugged into the
server") AND add a `constraints` entry that the plan must START from the ready
resource — do NOT put acquiring, downloading, creating, or re-preparing what the
operator already has into `goals`. If the operator says a step is already DONE,
treat it as done. Do not drop these facts."""

REFINE_PROMPT = """Analyze this idea and produce a structured brief:

---
{idea}
---"""

# Sprint X.11 — native tool-call schema. The wrapper (model_router.tool_call)
# parses structured args on native-tool providers and falls back to JSON-
# coaxing internally on non-native providers, so callers always read via
# resp.tool_calls[0].arguments. Replaces the legacy "OUTPUT FORMAT (strict
# JSON, no markdown fences):..." prose block in REFINE_SYSTEM.
#: §17.2573 — what a refined brief must carry for a plan to be built from it.
BRIEF_REQUIRED = ("title", "goals")


def missing_brief_fields(brief) -> list[str]:
    """The required fields a refined brief lacks (absent, blank, or an empty list); every field when it is not a
    dict at all."""
    if not isinstance(brief, dict):
        return list(BRIEF_REQUIRED)
    out = []
    for f in BRIEF_REQUIRED:
        v = brief.get(f)
        if isinstance(v, str):
            v = v.strip()
        elif isinstance(v, list):
            v = [x for x in v if str(x or "").strip()]
        if not v:
            out.append(f)
    return out


REFINE_BRIEF_TOOL = Tool(
    name="emit_refined_brief",
    description=(
        "Emit a structured planning brief extracted from the raw idea text."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Concise title (max 8 words)",
            },
            "description": {
                "type": "string",
                "description": "One paragraph describing the goal",
            },
            "domain": {
                "type": "string",
                "enum": sorted(LLM_SELECTABLE_DOMAINS),
                "description": (
                    "Knowledge domain for retrieval grounding. "
                    "'eng' = software engineering — the default for code, "
                    "infrastructure, devops, deployment, CLI tools, servers. "
                    "'llm' = LLM/ML/model work. 'rag' = retrieval/search/"
                    "embeddings. 'prompt' = prompt engineering. 'spec' = specs/"
                    "standards/protocols. When unsure, choose 'eng'."
                ),
            },
            "goals": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Specific measurable outcomes. §17.649 — for an existing/"
                    "already-running system, keep goals non-destructive and "
                    "in-place: 'remove old data' ≠ 'wipe all disks'; 'configure X "
                    "on existing Proxmox' ≠ 'reinstall the OS'. Only include a "
                    "full wipe / OS reinstall / reformat / delete-all goal when "
                    "the idea unambiguously asks to rebuild from scratch."
                ),
            },
            "constraints": {
                "type": "array",
                "items": {"type": "string"},
            },
            "inputs_available": {
                "type": "array",
                "items": {"type": "string"},
                "description": "What the user already has",
            },
            "outputs_expected": {
                "type": "array",
                "items": {"type": "string"},
                "description": "What the user wants produced",
            },
            "complexity": {
                "type": "string",
                "enum": ["low", "medium", "high"],
            },
            "ambiguities": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Questions the OPERATOR can answer, in plain words, assuming they know "
                    "nothing about the technology (§17.1219). Ask about the outcome they "
                    "want and offer 2-4 concrete choices with the trade-off of each — never "
                    "ask for a part number, version, framework or term of art. Cover anything "
                    "the plan will build or configure for them, including how each installed "
                    "service should be set up."
                ),
            },
        },
        "required": ["title", "description", "domain", "goals", "complexity"],
    },
)


# ---------------------------------------------------------------------------
# Core refinement logic
# ---------------------------------------------------------------------------


#: §17.1984 — the brief's token budget. It was 2048: live (job 69fe61c4, 2026-11-21) the refiner spent all 2048
#: (completion_tokens = 2048 in llm_traces), the reply stopped inside the fifth ambiguity ("(b) a summary you can
#: click to"), the JSON repair closed the string, and the operator was handed a question with its options missing.
#: A brief whose every ambiguity carries 2-4 options with trade-offs (§17.1219) outgrew that budget.
REFINE_MAX_TOKENS = 6144


def draw_was_cut(resp, budget: int) -> bool:
    """§17.1984 — the reply stopped at the token budget, not at its end: the shared reading (§17.1986
    `cut_reply.reply_was_cut` -- every provider's stop reason, else a completion count that reached the budget)."""
    from app.utils.cut_reply import reply_was_cut
    return reply_was_cut(resp, budget)


def drop_cut_tail(brief: dict, job_id) -> None:
    """§17.1984 — still cut after the redraw: the LAST field the model wrote stops mid-item. Arguments keep the
    order they were written in, so that item is the last element of the last list field; it is dropped (a question
    cut before its options cannot be answered, and asking it as written is how the operator got "(b) a summary you
    can click to"). A cut string field is left: it is still the brief's own words."""
    try:
        last = next(reversed(brief)) if brief else None
        val = brief.get(last) if last else None
        if isinstance(val, list) and val:
            gone = val.pop()
            logger.warning("refine_brief_cut_tail_dropped: job=%s field=%s item=%r", job_id, last, str(gone)[:120])
    except Exception as exc:                          # noqa: BLE001 — the brief stands without it
        logger.warning("refine_brief_cut_tail_failed: job=%s err=%r", job_id, exc)


def _truncate_title(text_in: str, max_chars: int = 80) -> str:
    """Trim a title to ``max_chars`` at a word boundary, appending an ellipsis.

    Returns ``text_in`` unchanged if it already fits. If trimming lands
    inside a word, walks back to the previous space; if there is no space
    in the budget, falls back to a hard cut. The ellipsis (…) is
    counted against ``max_chars``.
    """
    t = (text_in or "").strip()
    if len(t) <= max_chars:
        return t
    budget = max_chars - 1  # reserve 1 char for the ellipsis
    cut = t[:budget]
    space = cut.rfind(" ")
    if space >= max_chars // 2:  # only walk back if it's not absurdly short
        cut = cut[:space]
    return cut.rstrip(" ,;:.-") + "…"

async def create_ideation_job(
    idea_text: str,
    db: AsyncSession,
    domain: str | None = None,
    owner: str | None = None,
) -> str:
    """§17.454 — Insert the job row in ``refining`` and return its id immediately,
    BEFORE the 100-547s Phase 1 LLM pass runs.

    The async-kickoff endpoint (``POST /ideate/start``) returns this id so the
    native web UI can redirect straight to the live job-detail page instead of
    making the user hunt for their just-submitted job in a filtered list. The
    actual refinement runs afterwards in a background task that re-attaches to
    this same row via ``refine_idea(..., job_id=...)``.
    """
    if domain is not None and domain not in ALLOWED_DOMAINS:
        raise ValueError(
            f"invalid domain override {domain!r}; allowed: {sorted(ALLOWED_DOMAINS)}"
        )
    # §17.3033 — the caller's jobs_per_day + LLM spend quota (429 when over), before the row exists
    from app.modules.quotas import enforce_new_job
    await enforce_new_job(db)
    result = await db.execute(
        text("""
            INSERT INTO jobs (title, input_text, status, owner)
            VALUES (:title, :input_text, 'refining', :owner)
            RETURNING id
        """),
        {"title": _truncate_title(idea_text), "input_text": idea_text, "owner": owner},
    )
    job_id = result.scalar_one()
    await db.commit()
    logger.info("ideation_job_created_async: job=%s status=refining", job_id)
    return str(job_id)


async def refine_idea(
    idea_text: str,
    db: AsyncSession,
    model: str | None = None,
    domain: str | None = None,
    model_overrides: dict | None = None,
    target_status: str = "awaiting_confirmation",
    job_id: str | None = None,
    owner: str | None = None,
) -> dict:
    """Refine raw idea text into a structured brief and persist as a job.

    Returns dict with job_id, status, and refined_brief.

    §17.454 — when ``job_id`` is supplied the INSERT is skipped and the existing
    ``refining`` row (pre-created by :func:`create_ideation_job`) is reused. This
    is the async-kickoff path; the synchronous callers (``/ideas``, ``/ideate``,
    chat pipeline) pass ``job_id=None`` and create the row here as before.
    """
    # 0. Validate domain override if supplied
    if domain is not None and domain not in ALLOWED_DOMAINS:
        raise ValueError(
            f"invalid domain override {domain!r}; allowed: {sorted(ALLOWED_DOMAINS)}"
        )

    # 1. Create job directly in 'refining' state (single INSERT, single commit),
    #    OR reuse a row pre-created by create_ideation_job (async-kickoff path).
    if job_id is None:
        # §17.3033 — the caller's jobs_per_day + LLM spend quota (429 when over), before the row exists
        from app.modules.quotas import enforce_new_job
        await enforce_new_job(db)
        result = await db.execute(
            text("""
                INSERT INTO jobs (title, input_text, status, owner)
                VALUES (:title, :input_text, 'refining', :owner)
                RETURNING id
            """),
            {"title": _truncate_title(idea_text), "input_text": idea_text, "owner": owner},
        )
        job_id = result.scalar_one()
        await db.commit()
        logger.info("job_created: job=%s status=refining", job_id)
    else:
        logger.info("job_reused: job=%s status=refining", job_id)

    # 2. Call LLM for structured brief via native tool-call (Sprint X.11)
    prompt = REFINE_PROMPT.format(idea=idea_text)
    route_kwargs = (
        {"model": model} if model
        else {"role": "model_general", "overrides": model_overrides}
    )
    messages = [
        {"role": "system", "content": REFINE_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    budget = REFINE_MAX_TOKENS
    try:
        resp = await model_router.tool_call(
            messages=messages, tools=[REFINE_BRIEF_TOOL], temperature=0.3,
            max_tokens=budget, **route_kwargs,
        )
        if draw_was_cut(resp, budget):
            # §17.1984 — a brief cut at the budget still parses (the reply is repaired into JSON) and loses its
            # tail without a word; draw once more with room for the whole brief.
            logger.warning("refine_brief_cut: job=%s budget=%d — redrawing at %d", job_id,
                           REFINE_MAX_TOKENS, 2 * REFINE_MAX_TOKENS)
            again = await model_router.tool_call(
                messages=messages, tools=[REFINE_BRIEF_TOOL], temperature=0.3,
                max_tokens=2 * REFINE_MAX_TOKENS, **route_kwargs,
            )
            if read_tool_args(again) is not None:
                resp, budget = again, 2 * REFINE_MAX_TOKENS
    except Exception as e:
        await _fail_job(db, job_id, f"LLM refinement exception: {e}")
        raise

    if not resp.success:
        await _fail_job(db, job_id, f"LLM refinement failed: {resp.error}")
        return {
            "job_id": str(job_id),
            "status": "failed",
            "error": resp.error,
        }

    # 3. Read structured args (Sprint X.11). The wrapper handles both native
    # tool-call providers (args parsed by the SDK) and coaxing fallbacks
    # (args parsed from JSON-text by model_router._tool_call_via_coaxing),
    # so this read path is provider-agnostic.
    brief = read_tool_args(resp)
    # §17.2573 — an EMPTY brief is not a brief: `read_tool_args` returns `{}` verbatim and the guard was `is None`,
    # so a tool call with no arguments became `refined_brief = {}` and planning ran on the raw idea. The brief must
    # carry what a plan is built from -- a title and at least one goal (the feasibility/compile guards were made
    # falsy for the same reason, §17.582).
    if missing_brief_fields(brief):
        logger.warning("refine_brief_incomplete job=%s missing=%s", job_id, missing_brief_fields(brief))
        await _fail_job(db, job_id, "Failed to parse refined brief from tool_call")
        return {
            "job_id": str(job_id),
            "status": "failed",
            "error": "LLM did not produce a valid refined brief",
            "raw_output": (resp.text or "")[:500],
        }

    if draw_was_cut(resp, budget):
        drop_cut_tail(brief, job_id)

    # 3b. Override domain if user supplied one
    if domain:
        brief["domain"] = domain

    # 3c. §17.1813 — whether this job writes the engine's own code is decided here, once, from the operator's words
    # (and the job it builds on), not re-read from the refiner's paraphrase by every later step.
    try:
        from app.modules.engine_source import job_targets_the_engine
        async with savepoint(db):   # §17.3410 — the shared helper, as its siblings use
            if await job_targets_the_engine(db, job_id, idea_text, brief):
                brief["targets_engine"] = True
    except Exception as exc:
        logger.warning("targets_engine_check_failed job=%s err=%r", job_id, exc)

    # 4. Update job with refined brief, transition to planning
    # §17.2300 — the model sometimes HTML-escapes its title ("flag &gt;10 GB");
    # every surface escapes on render, so a stored entity prints literally.
    title = _truncate_title(html.unescape(brief.get("title") or idea_text))
    # §17.1107 (ledger S-3) — guarded: a job cancelled mid-refine stays cancelled.
    await transition(
        db, job_id, to=target_status,
        set_columns={"title": title, "refined_brief": json.dumps(brief)},
        reason="idea_refined",
    )
    await db.commit()
    logger.info("job_refined: job=%s", job_id)

    return {
        "job_id": str(job_id),
        "status": target_status,
        "refined_brief": brief,
        "model_used": resp.model,
        "duration_ms": resp.total_duration_ms,
    }


