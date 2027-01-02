"""§17.1184 — the autonomous run stops to ASK at a decision step.

The plan marks the choices that are the operator's to make (`node_type =
'decision'`: "Decide P40 GPU passthrough strategy — whole-GPU vs Docker vs
LXC"), and the approve page promises that a question left blank "becomes an
explicit decision point that pauses the run and asks you". Assist mode kept
that promise (§17.654/689 — one choice at a time, suggest, never resolve).
Auto mode did not: the executor prompted the LLM with the decision step like
any other and the model picked for the operator — the review of the live
home-lab job found no runtime stop of any kind.

Now the executor, before it claims a decision node, parks the job in
``awaiting_decision`` with the question framed for the operator (the options
the plan names, a suggestion marked "your call"), emits ``awaiting_decision``,
and returns. ``POST /jobs/{id}/decide`` records the choice as the node's
output — downstream steps read it as upstream context, exactly as if the
model had produced it — and restarts the detached run. "Let the engine
decide" is explicit: the node is marked delegated and the next run executes
it the old way.

Fail-soft on the framing call only: if the model cannot frame the question,
the operator gets the step's own text and a free-text answer. The PAUSE is
not fail-soft — a decision the engine could not frame is still not the
engine's to make.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional, Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.modules import audit as _audit
from app.modules.job_state import transition

if TYPE_CHECKING:
    from app.authz import Principal

logger = logging.getLogger("scaffold")

STATUS = "awaiting_decision"
MAX_OPTIONS = 5


# ── what is waiting ─────────────────────────────────────────────────────

async def delegated_decisions(db: AsyncSession, job_id: str) -> list[str]:
    """Node keys the operator handed back to the engine ("you decide")."""
    row = (await db.execute(
        text("SELECT metadata->'decisions' FROM jobs WHERE id = :jid"), {"jid": job_id},
    )).scalar()
    decisions = _as_dict(row)
    return [k for k, v in decisions.items() if isinstance(v, dict) and v.get("by") == "engine"]


#: §17.1581 — words that ask the operator something
_ASKS_RE = re.compile(r"\?|\b(?:decide|decision|choose|choice|which|whether|should\s+(?:we|i|the)|do\s+you|would\s+you|"
                      r"operator|pick\s+(?:one|a|the)|option|prefer|confirm|approve|go\s+ahead)\b", re.I)


def asks_the_operator(node: dict) -> bool:
    """§17.1581 — does this "decision" node ask the operator anything?

    The planner marks a node `decision` when the operator must choose; live (c2792d4b T3 "Identify
    loading failure causes — correlate each endpoint's failure with backend code … produce a per-endpoint
    cause list") it marked WORK so. The pause then asked "How should I proceed?", the answer closed the
    node `done` with the decision text as its whole output, and the fix steps drafted with no cause list.
    A node whose words carry no question and no choice is a task: it runs."""
    text_value = " ".join(str((node or {}).get(k) or "") for k in ("title", "description", "prompt_template"))
    return bool(_ASKS_RE.search(text_value))


async def context_through_decisions(db: AsyncSession, job_id: str, keys: list[str], *,
                                    report: bool = False, step: str = "") -> tuple[list[str], Optional[int]]:
    """§17.3620 — the steps a step reads, with every decision it stands on opened up to the work that decision was about.

    Live (job 62bcf026, 2026-12-25): T7 "Implement core inference engine" and T8 "Implement baseline method" depended
    only on T6, the design approval, whose output is its one-line record ("Decision (operator): Approve as written").
    The approved design (T2–T5) never reached them: T7 wrote a 0.5 threshold, no rule base, MAX_DECISIONS 64, 120 s,
    4096 MB, 40 questions — none of it the design's.

    Returns (keys, budget): ``keys`` with each decision's own dependencies (through decisions that stand on decisions)
    placed before it, and the upstream budget — the report budget when the step is a report or reads approved work,
    through its decision or directly (a design runs to ~58,000 characters; the default 24,000 would cut every part), else None (the default)."""
    nodes: dict = {}
    if keys:
        rows = (await db.execute(text("SELECT node_key, node_type, depends_on, status, is_output_node, is_deliverable "
                                      "FROM dag_nodes WHERE job_id = :jid"), {"jid": job_id})).mappings().all()
        nodes = {r.get("node_key"): r for r in rows}
    out: list[str] = []

    def _add(k: str) -> None:
        if k in out:
            return
        row = nodes.get(k)
        if row is not None and str(row.get("node_type") or "") == "decision":
            for d in row.get("depends_on") or []:
                _add(d)
        if k not in out:
            out.append(k)

    for k in keys:
        _add(k)
    opened = [k for k in out if k not in keys]
    if opened:
        logger.info("approved_work_opened job=%s keys=%s opened=%s", job_id, keys, opened)
    # §17.3730 — a step that reads approved work DIRECTLY reads it at the same budget. Live (job 62bcf026 T9,
    # 2026-12-26): the harness depended on T5 (the task set, part of the design T6 approved) as well as on T7 and T8;
    # with no decision to open it got the default 24,000, T5 was cut in its middle ("[...truncated 6037 chars...]",
    # Q5–Q17 gone), and the harness embedded twelve questions the design never wrote.
    approved = {d for r in nodes.values() if str(r.get("node_type") or "") == "decision"
                and str(r.get("status") or "") == "done" for d in (r.get("depends_on") or [])}
    direct = [k for k in keys if k in approved]
    if direct and not opened:
        logger.info("approved_work_read job=%s keys=%s approved=%s", job_id, keys, direct)
    if report and whole_job_step(nodes.get(step)):          # §17.3880 — it checks or assembles every finished step
        return out, max(settings.max_whole_job_upstream_chars, settings.max_report_upstream_chars)
    return out, (settings.max_report_upstream_chars if (report or opened or direct) else None)


def whole_job_step(row) -> bool:
    """§17.3880 — a report step that checks or assembles the whole job: a checkpoint, or the job's deliverable."""
    if row is None:
        return False
    return bool(str(row.get("node_type") or "") == "checkpoint" or row.get("is_output_node") or row.get("is_deliverable"))


async def pending_decision(db: AsyncSession, job_id: str) -> dict | None:
    """The first dep-satisfied pending decision node the operator has not
    delegated — the same NOT EXISTS shape as ``_claim_ready_nodes`` so the
    pause fires exactly where a claim would have.

    §17.1581 — a `decision` node that asks the operator nothing is demoted to a
    `task` here (and logged), so the executor claims and RUNS it."""
    delegated = await delegated_decisions(db, job_id)
    rows = (await db.execute(
        text("""
            SELECT n.node_key, n.title, n.description, n.prompt_template, n.depends_on, n.execution_order,
                   n.tool_config
            FROM dag_nodes n
            WHERE n.job_id = :jid AND n.status = 'pending' AND n.node_type = 'decision'
              AND NOT (n.node_key = ANY(:delegated))
              AND NOT EXISTS (
                  SELECT 1
                  FROM unnest(COALESCE(n.depends_on, ARRAY[]::text[])) AS dep(k)
                  WHERE NOT EXISTS (
                      SELECT 1 FROM dag_nodes d
                      WHERE d.job_id = :jid AND d.node_key = dep.k
                        AND d.status IN ('done', 'skipped')
                  )
              )
            ORDER BY n.execution_order ASC
        """),
        {"jid": job_id, "delegated": delegated},
    )).mappings().all()
    for row in rows:
        node = dict(row)
        # §17.1730 — a credential the engine can read itself is not a question: the step becomes the read.
        from app.modules import machine_values as _mv
        _app = _mv.asks_for_a_readable_credential(node)
        if _app:
            _new = _mv.read_the_credential_instead(_app, node)
            await db.execute(
                text("UPDATE dag_nodes SET node_type = 'task', tool = 'Shell', title = :t, description = :d, "
                     "prompt_template = :p, optimized_prompt = NULL, updated_at = NOW() "
                     "WHERE job_id = :jid AND node_key = :nk AND node_type = 'decision' AND status = 'pending'"),
                {"jid": job_id, "nk": node["node_key"], "t": _new["title"], "d": _new["description"],
                 "p": _new["prompt_template"]})
            await db.commit()
            logger.warning("decision_asks_for_a_readable_credential job=%s node=%s app=%s — now a task that reads "
                           "it on the machine (§17.1730)", job_id, node["node_key"], _app)
            continue
        # §17.2083 — "are the keys stored?" is the engine's own reading of its secret store, by name: met -> done,
        # missing -> a block naming exactly those (frame_decision), never a question the operator vouches on
        from app.modules import secret_questions as _sq
        _names = await _sq.names_asked(db, job_id, node)
        if _names:
            _read = await _sq.reading(db, _names)
            if not _read["missing"]:
                if await _met_on_reading(db, job_id, node["node_key"], _names):
                    await db.commit()
                    logger.info("decision_met_on_reading job=%s node=%s secrets=%s — stored, not asked (§17.2083)",
                                   job_id, node["node_key"], ",".join(_names))
                continue
            return {**node, "secrets": _read}
        if asks_the_operator(node):
            return node
        await db.execute(
            text("UPDATE dag_nodes SET node_type = 'task', updated_at = NOW() "
                 "WHERE job_id = :jid AND node_key = :nk AND node_type = 'decision' AND status = 'pending'"),
            {"jid": job_id, "nk": node["node_key"]})
        await db.commit()
        logger.warning("decision_node_is_work job=%s node=%s title=%r — asks the operator nothing; now a task (§17.1581)",
                       job_id, node["node_key"], str(node.get("title") or "")[:60])
    return None


async def _met_on_reading(db: AsyncSession, job_id: str, node_key: str, names: list[str]) -> Optional[dict]:
    """§17.2083 — close a stored-question on the engine's reading: the node's output names the names (never a value)
    and `metadata.decisions` records it was the engine's reading, not the operator's word. Returns that record, or
    None when the node is no longer pending. The caller commits."""
    from app.modules import secret_questions as _sq
    upd = await db.execute(
        text("UPDATE dag_nodes SET status = 'done', output_text = :out, completed_at = NOW(), "
             "started_at = COALESCE(started_at, NOW()), updated_at = NOW() "
             "WHERE job_id = :jid AND node_key = :nk AND status = 'pending'"),
        {"jid": job_id, "nk": node_key, "out": _sq.met_record(names)})
    if not upd.rowcount:
        return None
    entry = {"by": "engine_reading", "at": datetime.now(timezone.utc).isoformat(), "secrets_stored": list(names),
             "node_status": "done"}
    await db.execute(
        text("UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object('decisions', "
             "COALESCE(metadata->'decisions', '{}'::jsonb) || CAST(:entry AS jsonb)) WHERE id = :jid"),
        {"jid": job_id, "entry": json.dumps({node_key: entry})})
    return entry


# ── framing the question ────────────────────────────────────────────────

def _frame_tool():
    from app.providers.base import Tool
    return Tool(
        name="frame_decision",
        description=(
            "Put ONE decision to the person who owns the outcome. State the question in "
            "plain words, list the options the step names (add one only if the step "
            "clearly implies it), give each a fit and a trade-off, and suggest one — "
            "the choice stays theirs. When the step asks them to approve or review work the "
            "completed steps produced, one option MUST send that work back for changes, "
            "marked sends_back: true (§17.3570)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The one question, in plain words, ending with '?'."},
                "options": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string", "description": "Short name for the option"},
                            "fit": {"type": "string", "description": "When it is the right pick"},
                            "tradeoff": {"type": "string", "description": "What it costs"},
                            "sends_back": {"type": "boolean", "description": (
                                "true ONLY when picking this option means the work in the completed steps is "
                                "not accepted and must be redone with the person's note before this question "
                                "is asked again")},
                        },
                        "required": ["label", "fit", "tradeoff"],
                    },
                },
                "suggested": {"type": "string", "description": "The label you would lean toward (must match one above)."},
                "why": {"type": "string", "description": "One line on why."},
            },
            "required": ["question", "options"],
        },
    )


_FRAME_SYSTEM = (
    "You frame a decision for the person whose system this is. They will answer in one "
    "line and the plan continues on their answer. Use ONLY the step text, the brief and "
    "the completed steps below — no options from outside them. Never decide for them. "
    # §17.4190 — the operator's answers bound the options
    "The brief's 'Goals', 'Operator answers' and 'Constraints' are already decided: every option "
    "must honour all of them, and an option that contradicts one is not offered (§17.4191). Nothing in the "
    "completed steps is approved by the operator unless an answer or an approval step says so: "
    "a file or data set a step read from another job is a reference, not this job's work."
)
#: §17.4190 — the brief in the framing prompt: its description, then the operator's answers and constraints
FRAME_BRIEF_CHARS = 10_000   # §17.4191 — goals too: the live brief is 6,377


def fallback_frame(node: dict) -> dict:
    """What the operator sees when the model could not frame the step."""
    title = str(node.get("title") or "").strip()
    body = str(node.get("prompt_template") or node.get("description") or "").strip()
    return {
        "question": (title.rstrip(".?") + "?") if title else "What do you want here?",
        "detail": body[:1200],
        "options": [],
        "suggested": "",
        "why": "",
        "framed": False,
    }


async def frame_decision(node: dict, *, brief: str = "", upstream: str = "") -> dict:
    """``{question, detail, options[{label,fit,tradeoff}], suggested, why, framed}``.
    Fail-soft to ``fallback_frame`` — the pause happens either way."""
    from app import model_router
    from app.modules import operator_ask
    from app.utils.tool_call_args import read_tool_args

    # §17.1764 — a question engine code asked: its own words and options, nothing for the model to frame or suggest
    if operator_ask.fixed_options(node):
        return operator_ask.fixed_frame(node)
    # §17.2083 — names missing from the secret store: what to store and where, nothing for the model to frame
    if isinstance(node.get("secrets"), dict):
        from app.modules import secret_questions as _sq
        return _sq.block_frame(node, node["secrets"])
    fb = fallback_frame(node)
    prompt = (
        f"Step: {node.get('title') or ''}\n"
        f"Step text: {str(node.get('prompt_template') or node.get('description') or '')[:2000]}\n\n"
        + (f"Brief: {brief[:FRAME_BRIEF_CHARS]}\n\n" if brief else "")   # §17.4190 — was 1,200: the answers fell off
        # §17.3570 — the whole upstream block (already budgeted by `_format_upstream_block`), not its first 3000
        # characters: live (job 62bcf026 T6) four design steps of ~6,400 words were framed from the first page of
        # one, so the approval question called that part "cut off" and the other three "not written"
        + (f"Completed steps:\n{upstream[:settings.max_upstream_chars]}\n\n" if upstream else "")
        + "Call frame_decision."
    )
    try:
        resp = await model_router.tool_call(
            messages=[{"role": "system", "content": _FRAME_SYSTEM}, {"role": "user", "content": prompt}],
            tools=[_frame_tool()], role="model_general", temperature=0.2, max_tokens=1536,
        )
        parsed = read_tool_args(resp)
    except Exception as exc:  # the pause must not depend on the model
        logger.warning("decision_frame_failed node=%s err=%s", node.get("node_key"), exc)
        return fb
    if not parsed or not str(parsed.get("question") or "").strip():
        return fb
    opts = [
        {"label": str(o.get("label", "")).strip(), "fit": str(o.get("fit", "")).strip(),
         "tradeoff": str(o.get("tradeoff", "")).strip(),
         **({"sends_back": True} if o.get("sends_back") is True else {})}      # §17.3570
        for o in (parsed.get("options") or []) if isinstance(o, dict) and str(o.get("label", "")).strip()
    ][:MAX_OPTIONS]
    labels = {o["label"] for o in opts}
    suggested = str(parsed.get("suggested") or "").strip()
    if suggested not in labels:
        suggested = ""
    return {
        "question": str(parsed["question"]).strip()[:600],
        "detail": fb["detail"],
        "options": opts,
        "suggested": suggested,
        "why": str(parsed.get("why") or "").strip()[:400] if suggested else "",
        "framed": True,
    }


# ── park / resolve ──────────────────────────────────────────────────────

def frame_id_of(frame: Optional[dict]) -> str:
    """§17.1681 — the identity of a RUN frame: a hash of exactly what approving it would run (commands, checks, the
    files it writes). "" for a frame that runs nothing (a decision node's question)."""
    import hashlib
    f = frame or {}
    files = [(str((x or {}).get("path") or ""), str((x or {}).get("content") or "")) for x in (f.get("files") or [])]
    if not f.get("commands") and not files:
        return ""
    blob = json.dumps({"c": [str(c) for c in f.get("commands") or []], "v": [str(v) for v in f.get("verify") or []],
                       "f": files}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def frame_is_stale(given: Optional[str], current: Optional[str]) -> bool:
    """§17.1681 — the operator approved frame `given`, and the frame parked now is `current`. Live (job c2518102 T2,
    2026-10-19): the run a re-ask starts re-parked T2 with a different draft ten seconds after the operator read the
    first one, and the approval ran the frame they had never seen. Only a GIVEN id that differs is stale: a caller that
    sends none (an older client) keeps today's behaviour."""
    return bool(given) and bool(current) and str(given) != str(current)


def is_run_approval(choice: Optional[str], delegate: bool = False) -> bool:
    """§17.2595 — is this answer the one that executes a parked hands-on step's block (`run`)?"""
    return not delegate and (choice or "").strip().lower() == "run"


async def parked_kind(db: AsyncSession, job_id: str) -> str:
    """§17.2595 — the parked frame's kind (``run`` for a hands-on step), "" when nothing is parked."""
    row = (await db.execute(text("SELECT metadata->'awaiting_decision'->>'kind' FROM jobs WHERE id = :jid"),
                            {"jid": job_id})).first()
    return str(row[0] or "") if row else ""


async def parked_frame_id(db: AsyncSession, job_id: str) -> str:
    row = (await db.execute(text("SELECT metadata->'awaiting_decision'->>'frame_id' FROM jobs WHERE id = :jid"),
                            {"jid": job_id})).first()
    return str(row[0] or "") if row else ""


# ── §17.1989 a parked frame follows its step ────────────────────────────

#: where a withdrawn frame is written down (newest last; the last WITHDRAWN_KEEP are kept)
WITHDRAWN_KEY = "decisions_withdrawn"
WITHDRAWN_KEEP = 20


def frame_withdrawn_because(frame: Optional[dict], node: Optional[dict]) -> str:
    """§17.1989 — why the parked frame no longer asks about its step, or "" while it still does.

    A frame is a draft of ONE version of a step. Live (job 69fe61c4 T4, 2026-11-21): T4 was parked as a Shell frame
    (`pct exec <ENGINE_GUEST_ID> …` on pve-runner); complete-plan (§17.1985) then made T4 a CodeGen step with new text,
    T4 ran and was `done` -- and the job still carried the Shell frame, a question about a step that no longer existed
    in that form and had already finished. The step's own row is the fact: gone, settled (done / skipped), or its tool,
    text or dependencies are not the ones the frame was drafted from. A `running` step is not stale: an approved run
    (`resolve_run`) holds it there with the frame up until the answer is recorded."""
    f = frame or {}
    if not f.get("node_key"):
        return ""
    if not node:
        return "deleted"
    st = str(node.get("status") or "")
    if st in ("done", "skipped"):
        return f"step_{st}"
    if st == "running":
        return ""
    if f.get("tool") and str(f["tool"]).lower() != str(node.get("tool") or "").lower():
        return "tool_changed"
    if "prompt_template" in f and str(f.get("prompt_template") or "") != str(node.get("prompt_template") or ""):
        return "text_changed"
    if "depends_on" in f and sorted(f.get("depends_on") or []) != sorted(node.get("depends_on") or []):
        return "deps_changed"
    return ""


async def withdraw_stale_frame(db: AsyncSession, job_id: str, *, node_keys: Optional[list[str]] = None,
                               why: str = "") -> Optional[dict]:
    """§17.1989 — clear the parked frame when its step moved on, write down that it was withdrawn, re-derive the job.

    With `why` the caller already knows (a delete, a reset, a satisfied mark, an edit: §17.1639) and only `node_keys` is
    checked; without it the step's row decides (`frame_withdrawn_because`), so every writer of a step -- a plan
    re-apply, a node PATCH, the run finishing it -- is covered by reading the fact, not by each writer remembering. A job
    waiting on the frame goes to `blocked` (nothing is asked; Run picks the plan up -- §17.1211), or to `executing` while
    another step is running; a job already running keeps its status. The record (`metadata.decisions_withdrawn`) is
    what a late `decide` on that frame is refused with. Returns the record, or None when nothing was withdrawn. The
    caller commits."""
    row = (await db.execute(
        text("SELECT status, metadata -> 'awaiting_decision' AS asked, metadata -> :key AS gone "
             "FROM jobs WHERE id = :j FOR UPDATE"), {"j": job_id, "key": WITHDRAWN_KEY})).mappings().first()
    asked = _as_dict(row.get("asked")) if row else {}
    nk = str(asked.get("node_key") or "")
    if not nk or (node_keys is not None and nk not in set(node_keys)):
        return None
    if not why:
        node = (await db.execute(text(
            "SELECT status, tool, prompt_template, depends_on FROM dag_nodes WHERE job_id = :j AND node_key = :k"),
            {"j": job_id, "k": nk})).mappings().first()
        why = frame_withdrawn_because(asked, dict(node) if node else None)
        if not why:
            return None
    rec = {"node_key": nk, "frame_id": str(asked.get("frame_id") or ""), "title": str(asked.get("title") or ""),
           "asked_at": asked.get("asked_at"), "why": why, "at": datetime.now(timezone.utc).isoformat()}
    gone = row.get("gone")
    gone = json.loads(gone) if isinstance(gone, str) else gone
    kept = [r for r in (gone if isinstance(gone, list) else []) if isinstance(r, dict)][-(WITHDRAWN_KEEP - 1):]
    await db.execute(
        text("UPDATE jobs SET metadata = (COALESCE(metadata, '{}'::jsonb) - 'awaiting_decision') "
             "|| CAST(:patch AS jsonb), updated_at = now() WHERE id = :j"),
        {"j": job_id, "patch": json.dumps({WITHDRAWN_KEY: [*kept, rec]})})
    if str(row["status"]) == STATUS:
        busy = (await db.execute(text("SELECT 1 FROM dag_nodes WHERE job_id = :j AND status = 'running' LIMIT 1"),
                                 {"j": job_id})).first()
        await transition(db, job_id, to=("executing" if busy else "blocked"), expected_from=(STATUS,),
                         reason=f"decision_withdrawn:{why}:{nk}")
    logger.warning("decision_withdrawn job=%s node=%s frame=%s why=%s", job_id, nk, rec["frame_id"] or "-", why)
    return rec


def withdrawn_record(metadata: Any, node_key: str, frame_id: Optional[str] = None) -> Optional[dict]:
    """§17.1989 — the newest withdrawal of `frame_id` (when given) or of `node_key`'s frame, or None."""
    recs = [r for r in (_as_dict(metadata).get(WITHDRAWN_KEY) or []) if isinstance(r, dict)]
    for r in reversed(recs):
        if (frame_id and r.get("frame_id") == frame_id) or (not frame_id and r.get("node_key") == node_key):
            return r
    return None


async def withdrawn_frame(db: AsyncSession, job_id: str, node_key: str, frame_id: Optional[str] = None) -> Optional[dict]:
    """§17.1989 — the withdrawal a `decide` for (`node_key`, `frame_id`) is answering, or None when that question is
    the one parked now (or was never withdrawn)."""
    row = (await db.execute(text("SELECT metadata FROM jobs WHERE id = :j"), {"j": job_id})).first()
    md = _as_dict(row[0]) if row else {}
    asked = _as_dict(md.get("awaiting_decision"))
    if asked.get("node_key") == node_key and (not frame_id or str(asked.get("frame_id") or "") in ("", frame_id)):
        return None
    return withdrawn_record(md, node_key, frame_id)


async def park_awaiting_decision(db: AsyncSession, job_id: str, node: dict, frame: dict) -> Optional[dict]:
    """Write the question on the job, move it to ``awaiting_decision`` and
    return the SSE payload. The node stays ``pending`` — nothing was claimed."""
    asked = {
        "node_key": node["node_key"], "title": node.get("title") or "",
        # §17.1396 — the done-condition travels with the question, so the judge
        # that reads the run's checks sees what the operator decided
        "description": node.get("description") or node.get("prompt_template") or "",   # §17.1593 — the step's text (§17.1550's rule)
        # §17.1625 — and the prompt itself: a short description ("From D9.") hid its "Done when" checks at the run
        "prompt_template": node.get("prompt_template") or "",
        # §17.1407 — and what it stands on, so the answer can re-check it with no extra read
        "depends_on": list(node.get("depends_on") or []),
        "asked_at": datetime.now(timezone.utc).isoformat(), **frame,
        "frame_id": frame_id_of(frame),          # §17.1681 — what an approval of THIS frame would run
        "tool": node.get("tool") or "",          # §17.1989 — the step's tool the frame was drafted for
    }
    await db.execute(
        text("UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:patch AS jsonb) WHERE id = :jid"),
        {"jid": job_id, "patch": json.dumps({"awaiting_decision": asked})},
    )
    ok = await transition(db, job_id, to=STATUS, expected_from=("running", "executing"),
                          reason=f"decision:{node['node_key']}")
    if not ok:
        # §17.1496 — the job moved while the frame was being drawn (an operator cancel
        # during the minutes of model calls): the guard held, but the question used to
        # be committed anyway -- a cancelled job carrying a live `awaiting_decision`
        # frame it can never answer (`decide` 409s on a non-waiting job). Nothing is
        # written; the executor's next read sees the job's real status.
        await db.rollback()
        logger.warning("decision_pause_park_refused job=%s node=%s (the job is no longer running)",
                       job_id, node["node_key"])
        return None
    await db.commit()
    logger.info("decision_pause_parked job=%s node=%s framed=%s options=%d transitioned=%s",
                job_id, node["node_key"], frame.get("framed"), len(frame.get("options") or []), ok)
    return {"job_id": job_id, "status": STATUS, **asked}


def decision_record(choice: str, note: str, frame: dict | None) -> str:
    """The node's output — what downstream steps read as the decision."""
    lines = [f"Decision (operator): {choice.strip()}"]
    if note and note.strip():
        lines.append(f"Note: {note.strip()}")
    opts = (frame or {}).get("options") or []
    if opts:
        lines.append("Options considered: " + "; ".join(o.get("label", "") for o in opts if o.get("label")))
    return "\n".join(lines)


#: §17.3031 — what a decision outcome is in the audit log
_DECISION_OUTCOMES = {"resolved": "ok", "delegated": "ok", "sent_back": "ok"}   # §17.3570


def _audited_decision(fn):
    """§17.3031 — every answer to a parked step lands in the audit log through here, whoever gave it (the Run button,
    the chat, the auto_run policy, a delegation): the job, the step, the choice, who answered and the outcome. A
    ``run`` answer executes a parked hands-on step's block, i.e. overrides the destructive-step gate: it is flagged
    ``gate_override``."""
    @functools.wraps(fn)
    async def wrapper(db, job_id, node_key, *args, **kwargs):
        choice = kwargs.get("choice")
        delegate = bool(kwargs.get("delegate", False))
        principal = kwargs.get("principal")
        detail = {"step": node_key, "choice": (choice or "")[:80] or None, "delegate": delegate,
                  "by": kwargs.get("by", "operator"), "gate_override": is_run_approval(choice, delegate)}
        try:
            out = await fn(db, job_id, node_key, *args, **kwargs)
        except Exception as exc:
            status_code = getattr(exc, "status_code", 500)
            await _audit.record("run.decision", outcome=_audit.outcome_for_status(int(status_code)),
                                principal=principal, target_type="job", target_id=job_id,
                                status_code=int(status_code), detail=detail)
            raise
        result = (out or {}).get("outcome") if isinstance(out, dict) else None
        await _audit.record("run.decision", outcome=_DECISION_OUTCOMES.get(result or "", "refused"),
                            principal=principal, target_type="job", target_id=job_id,
                            detail={**detail, "result": result})
        return out
    return wrapper


@_audited_decision
async def resolve_decision(
    db: AsyncSession, job_id: str, node_key: str, *, choice: str | None, note: str = "", delegate: bool = False,
    inputs: dict | None = None, verdict: str | None = None, by: str = "operator",
    principal: Principal | None = None,
) -> dict:
    """Record the operator's answer (or their delegation) and put the job back
    to ``executing`` so the run can be restarted. Returns ``{"outcome": …}``:
    ``resolved`` | ``delegated`` | ``not_waiting`` (nothing pending, or a
    different node) | ``node_gone`` (the node is no longer pending)."""
    job = (await db.execute(
        text("SELECT status, metadata FROM jobs WHERE id = :jid FOR UPDATE"), {"jid": job_id},
    )).mappings().first()
    if not job:
        return {"outcome": "not_found"}
    md = _as_dict(job.get("metadata"))
    waiting = md.get("awaiting_decision") if isinstance(md.get("awaiting_decision"), dict) else {}
    if job["status"] != STATUS or waiting.get("node_key") != node_key:
        return {"outcome": "not_waiting", "current_status": job["status"], "waiting_on": waiting.get("node_key")}
    # §17.1407 — and the step's dependencies must still be done when the answer
    # comes. A question parked before an upstream step was reopened would otherwise
    # run work on top of work that is no longer there.
    if not delegate and (choice or "").strip().lower() in ("run", "yes", "approve"):
        from app.modules.execution_agent import unmet_dependencies
        _unmet = await unmet_dependencies(db, job_id, {"depends_on": waiting.get("depends_on") or []})
        if _unmet:
            logger.warning("decision_refused_upstream_open job=%s node=%s unmet=%s", job_id, node_key, _unmet)
            return {"outcome": "upstream_open", "node_key": node_key, "unmet": _unmet,
                    "detail": f"{node_key} depends on {', '.join(_unmet)}, which is not done any more; "
                              f"reask so the run asks about {_unmet[0]} first"}
    # §17.2083 — a stored-question is answered by the secret store, whatever is typed: every name stored closes it on
    # the engine's reading; one missing is refused naming it. Never the engine's to "decide" either.
    from app.modules import secret_questions as _sq
    if _sq.is_secrets_wait(waiting):
        # §17.2093 — re-derived from the step's text the frame carries, never the stored (maybe over-wide) `names`
        _names = await _sq.names_waited_on(db, job_id, waiting)
        if _names:
            if delegate:
                await db.rollback()
                return {"outcome": "bad_choice", "choices": [_sq.CHECK_AGAIN], "current_status": job["status"],
                        "waiting_on": node_key, "detail": "the engine reads this from its secret store -- store "
                                                          "the names and it clears by itself"}
            _read = await _sq.reading(db, _names)
            if _read["missing"]:
                await db.rollback()
                verdicts = [f"secret `{n}` is not stored ({_sq.WHERE})" for n in _read["missing"]]
                logger.warning("decision_not_yet job=%s node=%s secrets_missing=%s", job_id, node_key,
                               ",".join(_read["missing"]))
                return {"outcome": "not_yet", "current_status": job["status"], "waiting_on": node_key,
                        "evidence": "; ".join(verdicts), "verdicts": verdicts, "missing": _read["missing"]}
            _entry = await _met_on_reading(db, job_id, node_key, _names)
            if _entry is None:
                await db.rollback()
                return {"outcome": "node_gone"}
            await db.execute(
                text("UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) - 'awaiting_decision' WHERE id = :jid"),
                {"jid": job_id})
            await transition(db, job_id, to="executing", expected_from=(STATUS,), reason=f"decided:{node_key}")
            await db.commit()
            logger.info("decision_pause_resolved job=%s node=%s on the engine's reading (§17.2083)", job_id, node_key)
            return {"outcome": "resolved", "node_key": node_key, "record": _entry}
    # §17.1907 — a question whose answer is a fact the engine holds (the code is in it, the keys are stored, the run
    # wrote its tables) is answered when the engine sees it, whatever is typed, and is never the engine's to decide
    from app.modules import engine_plan
    if waiting.get("kind") not in ("run", "yours") and engine_plan.answered_by_the_engine(str(waiting.get("title") or "")):
        if delegate:
            await db.rollback()
            return {"outcome": "bad_choice", "choices": [], "current_status": job["status"], "waiting_on": node_key,
                    "detail": "the engine reads this answer from itself -- answer it when it is done"}
        unmet = await engine_plan.answer_unmet(db, job_id, str(waiting.get("title") or ""))
        if unmet:
            await db.rollback()
            logger.warning("decision_not_yet job=%s node=%s %s", job_id, node_key, unmet["evidence"])
            return {"outcome": "not_yet", "current_status": job["status"], "waiting_on": node_key, **unmet}
    now = datetime.now(timezone.utc).isoformat()
    if waiting.get("kind") == "run" and not delegate and (choice or "").strip().lower() == "redraft":
        # §17.1472 — the operator read the block and says what is wrong with it: that review joins the step's own
        # text (which every draft reads), nothing runs, and the run drafts the step again.
        if not (note or "").strip():
            await db.rollback()
            return {"outcome": "bad_choice", "choices": ["run", "myself", "skip", "redraft"],
                    "current_status": job["status"], "waiting_on": node_key,
                    "detail": "redraft needs a note: what is wrong with the block"}
        await add_review(db, job_id, node_key, note, now)
        entry = {"by": "operator", "choice": "redraft", "note": note.strip(), "at": now,
                 "result": "redraft", "node_status": "pending"}
        outcome = "redraft"
        run_detail = {}
    elif waiting.get("kind") == "yours":
        # §17.1458 — the operator's part: "I've done it — check" reads the machine; done only on its word
        from app.modules import operator_steps
        res = await operator_steps.resolve_operator(db, job_id, node_key, ("skip" if delegate else (choice or "")), waiting,
                                                    note=note or "")     # §17.1743 — what they report is the record
        if res["outcome"] in ("bad_choice", "no_channel", "node_gone", "not_yet"):
            await db.rollback()
            return {"outcome": res["outcome"], "current_status": job["status"], "waiting_on": node_key,
                    **{k: v for k, v in res.items() if k != "outcome"}}
        entry = {"by": "operator", "choice": (choice or "").strip(), "note": (note or "").strip(), "at": now,
                 "result": res["outcome"], "node_status": res.get("node_status")}
        outcome = res["outcome"]
        run_detail = {k: v for k, v in res.items() if k not in ("outcome", "node_key")}
    elif waiting.get("kind") == "run":
        # §17.1186 — a hands-on step parked with its commands: run / myself / skip
        from app.modules import supervised_runs
        if is_run_approval(choice, delegate) and not (principal and principal.is_admin):
            # §17.2594 — THE runner chokepoint: a `run` answer executes the block on the engine's shared runner
            # (the operator's machine). Only an admin principal may give it; a caller that names none is refused
            # (fail closed). The Run button (POST /jobs/{id}/decide) passes the request's principal; the auto_run
            # policy passes the admin's, whose level (set admin-only) or engine default authorised it.
            from app.authz import ROLE_USER, Principal as _P, require_runner_operator
            await db.rollback()
            logger.warning("decision_run_refused_not_admin job=%s node=%s who=%s", job_id, node_key,
                           getattr(principal, "identity", None))
            require_runner_operator(principal or _P(identity="(none)", role=ROLE_USER))
        try:
            res = await supervised_runs.resolve_run(db, job_id, node_key, ("myself" if delegate else (choice or "")),
                                                    waiting, inputs=inputs, note=note or "",   # §17.1614c
                                                    verdict=verdict)                           # §17.1661
        except BaseException as exc:
            # §17.1496 — the run claimed the node and then died (runner error, the client
            # dropping this request, a restart): record it on the node before the error
            # goes up, so nothing is left at `running` under a job still waiting.
            # §17.2374 — release THIS session's row lock first: resolve_run's uncommitted `status='done'` UPDATE
            # holds the node's row while it awaits the after-run probes, and settle_interrupted's own-session UPDATE
            # of the same row would wait on it forever (no lock_timeout anywhere). Shielded: a cancelled request
            # still rolls back.
            try:
                await asyncio.shield(db.rollback())
            except BaseException as rb_exc:          # noqa: BLE001 — the original error is what goes up
                logger.warning("resolve_run_rollback_failed job=%s node=%s err=%r", job_id, node_key, rb_exc)
            await supervised_runs.settle_interrupted(job_id, node_key, exc)
            raise
        if res["outcome"] in ("bad_choice", "not_runnable", "no_channel", "node_gone", "inputs_missing"):
            await db.rollback()
            return {"outcome": res["outcome"], "current_status": job["status"], "waiting_on": node_key, **{k: v for k, v in res.items() if k != "outcome"}}
        # §17.2307 — `by` is "policy" when auto_run approved the step for the operator (their level, its proof)
        entry = {"by": by, "choice": ("myself" if delegate else choice), "note": (note or "").strip(),
                 "at": now, "result": res["outcome"], "node_status": res.get("node_status"),
                 "inputs": sorted((inputs or {}).keys())}       # names only — a value may be a secret
        outcome = res["outcome"]
        # §17.1458 — the engine's half ran and the check failed: if the rest is the operator's, it is theirs
        # to do (with a walkthrough), not a failed step. Live ADD150: the route was advertised and needed
        # approving in their Tailscale account.
        if outcome == "failed":
            from app.modules import operator_steps
            _row = (await db.execute(text(
                "SELECT node_key, title, description, prompt_template, tool, depends_on FROM dag_nodes "
                "WHERE job_id = :jid AND node_key = :nk"), {"jid": job_id, "nk": node_key})).mappings().first()
            if _row and await operator_steps.hand_back_engine_half(db, job_id, dict(_row), res):
                entry["result"] = operator_steps.ENGINE_HALF_DONE
                entry["node_status"] = "pending"
                outcome = "yours"
        # §17.1261 — what actually happened has to reach the caller. The
        # early-return path above splats this detail; the final return dropped it,
        # so a run that worked answered `executed: 0` and a run that failed gave
        # no `reason`, no `verify` and none of the researched `diagnosis`. Errors
        # carried detail, successes did not. The commands and their output are
        # already masked by `resolve_run` (§17.1193), so this leaks nothing.
        run_detail = {k: v for k, v in res.items() if k not in ("outcome", "node_key", "record")}
    elif waiting.get("kind") == "upstream":
        # §17.3800 — defects a reviewer found in an earlier step's work: send that work back, or keep going
        from app.modules import upstream_defects
        if delegate:
            await db.rollback()
            return {"outcome": "bad_choice", "choices": [upstream_defects.SEND_BACK, upstream_defects.KEEP_GOING],
                    "current_status": job["status"], "waiting_on": node_key,
                    "detail": "sending work back is the operator's call, never the engine's"}
        res = await upstream_defects.resolve(db, job_id, node_key, waiting, choice, note, now)
        if res["outcome"] == "bad_choice":
            await db.rollback()
            return {**res, "current_status": job["status"], "waiting_on": node_key}
        entry, outcome, run_detail = res["entry"], res["outcome"], res["detail"]
    elif waiting.get("fixed") and (delegate or not _fixed_choice(choice, waiting)):
        # §17.1764 — a question engine code asked takes one of its own options, and is never the engine's to answer
        await db.rollback()
        labels = [o.get("label") for o in waiting.get("options") or []]
        return {"outcome": "bad_choice", "choices": labels, "current_status": job["status"], "waiting_on": node_key,
                "detail": ("this decision is the operator's; choose one of " if delegate else "choose one of ")
                          + ", ".join(labels)}
    elif delegate:
        entry = {"by": "engine", "at": now}
        outcome = "delegated"
        run_detail = {}
    elif sends_back_option(choice, waiting):
        # §17.3570 — "send it back" is not an answer the plan builds on: the work under the question is redone with
        # the operator's note and the question is asked again. Live (job 62bcf026 T6): "Send Part 1 back for
        # changes" was written as T6's output, T6 went `done`, and the code steps it gated started on the design the
        # operator had just refused.
        if not (note or "").strip():
            await db.rollback()
            return {"outcome": "bad_choice", "choices": [o.get("label") for o in waiting.get("options") or []],
                    "current_status": job["status"], "waiting_on": node_key,
                    "detail": "sending the work back needs a note: what has to change"}
        reopened = await send_back(db, job_id, node_key, list(waiting.get("depends_on") or []), note, now)
        if not reopened:
            await db.rollback()
            return {"outcome": "bad_choice", "choices": [o.get("label") for o in waiting.get("options") or []],
                    "current_status": job["status"], "waiting_on": node_key,
                    "detail": "there is no finished work under this question to send back"}
        entry = {"by": "operator", "choice": (choice or "").strip(), "note": note.strip(), "at": now,
                 "result": "sent_back", "reopened": reopened, "node_status": "pending"}
        outcome = "sent_back"
        run_detail = {"reopened": reopened}
    elif any(o.get("sends_back") is True for o in _options(waiting)) and _named_option(choice, waiting) is None:
        # §17.3580 — a question that can send the work back takes one of its options: an answer that names none is
        # not guessed at (recorded as the answer, it goes `done` and the work it gates starts)
        await db.rollback()
        labels = [o.get("label") for o in _options(waiting)]
        return {"outcome": "bad_choice", "choices": labels, "current_status": job["status"], "waiting_on": node_key,
                "detail": "choose one of " + ", ".join(str(lb) for lb in labels) + " (anything else goes in the note)"}
    else:
        if waiting.get("fixed"):
            choice = _fixed_choice(choice, waiting)
        elif any(o.get("sends_back") is True for o in _options(waiting)):
            choice = _named_option(choice, waiting)
        rec = decision_record(choice or "", note, waiting)
        upd = await db.execute(
            text("UPDATE dag_nodes SET status = 'done', output_text = :out, completed_at = NOW(), "
                 "started_at = COALESCE(started_at, NOW()), updated_at = NOW() "
                 "WHERE job_id = :jid AND node_key = :nk AND status = 'pending'"),
            {"jid": job_id, "nk": node_key, "out": rec},
        )
        if upd.rowcount == 0:
            return {"outcome": "node_gone"}
        entry = {"by": "operator", "choice": (choice or "").strip(), "note": (note or "").strip(), "at": now}
        outcome = "resolved"
        run_detail = {}
    decisions = _as_dict(md.get("decisions"))
    decisions[node_key] = entry
    await db.execute(
        text("UPDATE jobs SET metadata = (COALESCE(metadata, '{}'::jsonb) - 'awaiting_decision') "
             "|| CAST(:patch AS jsonb) WHERE id = :jid"),
        {"jid": job_id, "patch": json.dumps({"decisions": decisions})},
    )
    await transition(db, job_id, to="executing", expected_from=(STATUS,), reason=f"decided:{node_key}")
    await db.commit()
    logger.info("decision_pause_%s job=%s node=%s", outcome, job_id, node_key)
    if outcome == "resolved" and waiting.get("fixed"):
        from app.modules import operator_ask
        await operator_ask.answered(db, job_id, node_key)      # §17.1764 — the code that asked acts on it now
    return {"outcome": outcome, "node_key": node_key, "record": entry, **run_detail}


#: §17.3580 — an answer that asks for the work to be sent back, however the frame worded the option ("send back",
#: "send it back", "send Part 1 back", "sent back"); not when it says not to
_SEND_BACK_RE = re.compile(r"\bsen[dt]\b(?:\W+\w+){0,4}?\W+back\b", re.I)   # \W+ and \w+ never overlap
_NOT_SEND_BACK_RE = re.compile(r"\b(?:don'?t|do not|never|no need to|not)\W+sen[dt]\b", re.I)


def _options(waiting: dict) -> list[dict]:
    return [o for o in waiting.get("options") or [] if isinstance(o, dict)]


def sends_back_option(choice: str | None, waiting: dict) -> Optional[dict]:
    """§17.3570 — the framed option ``choice`` names, when that option sends the work back (``sends_back: true``).

    §17.3580 — the frame rewords its options on every ask: live (job 62bcf026 T6, sixth review) the option was "Send
    it back for changes" and the answer "Send back for changes" matched nothing, so it was recorded as a free-form
    answer, T6 went `done` and the code steps started. An answer that names no other option and asks for a send-back
    is taken as the question's one send-back option."""
    picked = (choice or "").strip().lower()
    if not picked:
        return None
    back = [o for o in _options(waiting) if o.get("sends_back") is True]
    named = _named_option(choice, waiting)
    if named is not None:
        return next((o for o in back if str(o.get("label")) == named), None)
    if len(back) != 1:
        return None
    if _SEND_BACK_RE.search(picked[:200]) and not _NOT_SEND_BACK_RE.search(picked[:200]):
        return back[0]
    return None


def _named_option(choice: str | None, waiting: dict) -> Optional[str]:
    """The label of the framed option ``choice`` names (case and surrounding words ignored), or None."""
    from app.modules import operator_ask
    return operator_ask.match_choice(choice or "", [str(o.get("label")) for o in _options(waiting) if o.get("label")])


async def send_back(db: AsyncSession, job_id: str, node_key: str, depends_on: list[str], note: str,
                    when: str) -> list[str]:
    """§17.3570 — reopen the finished work a question stands on, with the operator's note in each step it reviewed.

    The steps reopened are the question's own finished, non-decision dependencies (the work the operator read) and
    every finished step built on them, between them and the question or beside it (stale with that work, as
    ``node_editor.revise_decision`` treats work built on a changed answer). Decisions are kept: the operator's other
    answers still hold. The question itself stays ``pending`` and is asked again once the work is done. Pre-images are
    kept (``node_editor._reset_keys``, §17.1211). Returns the reopened keys, sorted."""
    from app.modules import node_editor
    nodes = await node_editor._load_nodes(db, job_id)
    by_key = {n["node_key"]: n for n in nodes}
    reviewed = [k for k in depends_on if k in by_key and by_key[k]["status"] == "done"
                and (by_key[k].get("node_type") or "") != "decision"]
    if not reviewed:
        return []
    stale: set[str] = set(reviewed)
    for k in reviewed:
        stale |= node_editor._transitive_downstream(nodes, k)
    reopen = sorted((k for k in stale if k != node_key and by_key[k]["status"] == "done"
                     and (by_key[k].get("node_type") or "") != "decision"),
                    key=lambda k: by_key[k].get("execution_order") or 0)
    await node_editor._reset_keys(db, job_id, reopen, "operator:send_back")
    for k in reviewed:
        await add_review(db, job_id, k, note, when, of=SENT_BACK_OF.format(node_key))
    logger.warning("decision_sent_back job=%s node=%s reopened=%s", job_id, node_key, reopen)
    return reopen


def _fixed_choice(choice: str | None, waiting: dict) -> str | None:
    from app.modules import operator_ask
    return operator_ask.match_choice(choice or "", [str(o.get("label")) for o in waiting.get("options") or []])


REVIEW_HEAD = "Operator review"
#: §17.3570 — what a send-back's review is "of"; §17.3600 reads it to give the step back the draft that was reviewed
SENT_BACK_OF = "the work {} asked them to approve"
#: the review heads a send-back writes into a step (`with_review` with `of=SENT_BACK_OF`)
_SENT_BACK_REVIEW_RE = re.compile(rf"{REVIEW_HEAD} \d{{4}}-\d{{2}}-\d{{2}} of the work [\w-]+ asked them to approve: ")
#: §17.3670 — any operator review of a step's finished work in the engine's form ("Operator review <date> of <what>: "),
#: a send-back's or one written on the step itself; not a redraft of a drafted block (`with_review`'s default)
_REVIEWED_RE = re.compile(rf"{REVIEW_HEAD} \d{{4}}-\d{{2}}-\d{{2}} of (?!the drafted block: )[^:\n]{{1,80}}: ")
#: §17.3600 — how much of the reviewed draft is given back (a design part ran to ~31,000 characters)
REVIEWED_DRAFT_CHARS = 60000


def was_sent_back(step_text: str) -> bool:
    """§17.3600 — the step carries a review written by a send-back (not a redraft of a drafted block)."""
    return bool(_SENT_BACK_REVIEW_RE.search(step_text or ""))


def was_reviewed(step_text: str) -> bool:
    """§17.3670 — the step carries an operator review of its finished work (a send-back's, §17.3600, or one written
    on the step). Live (job 62bcf026 T7, 2026-12-26): a review of T7's code asked for one rule to change and "keep
    everything else as it is"; the step was not sent back from an approval, so it was not given its code, wrote the
    module from nothing (a new API: rules returning strings, `check_consistency` gone) and failed its own tests 3x."""
    return bool(_REVIEWED_RE.search(step_text or ""))


async def reviewed_draft(db: AsyncSession, job_id: str, node_key: str) -> str:
    """§17.3600 — the step's output the operator last reviewed: the newest reset pre-image that had one.

    Live (job 62bcf026, rounds 1–8 of T6): a send-back reset T2–T5 to an empty output, so each rerun saw only its
    brief plus the accumulated notes and wrote the design from scratch. "Keep everything else exactly as it is" could
    not be followed — the step never saw everything else — and round 8 replaced all 20 questions the operator had
    asked to keep, bringing old errors back. The reset keeps the draft (`dag_node_edits` op `reset`, §17.1047).

    §17.3670 — a FINISHED output only: a failed step keeps its last refused attempt as its output, and a reset of it
    (an edit resets too) stored that. Live (T7, 2026-12-26): after a review and three failures, the newest pre-image
    with an output was the third refused draft, not the approved module the operator reviewed (edit 2521)."""
    row = (await db.execute(text(
        "SELECT before->>'output_text' FROM dag_node_edits WHERE job_id = :jid AND node_key = :nk AND op = 'reset' "
        "AND before->>'status' = 'done' AND COALESCE(before->>'output_text', '') <> '' ORDER BY id DESC LIMIT 1"),
        {"jid": job_id, "nk": node_key})).scalar()
    return str(row or "")


async def reviewed_draft_inputs(db: AsyncSession, job_id: str, node_key: str) -> str:
    """§17.3750 — the input fingerprint (§17.3630) of the run that wrote the reviewed draft: the newest `-> done` log
    of the step at or before the reset that kept it ('' when unknown, e.g. a run logged before fingerprints)."""
    row = (await db.execute(text(
        "SELECT COALESCE(l.details->>'inputs', '') FROM execution_logs l JOIN dag_nodes n ON n.id = l.node_id "
        "WHERE n.job_id = :jid AND n.node_key = :nk AND l.message LIKE '%-> done' AND l.created_at <= ("
        "  SELECT e.created_at FROM dag_node_edits e WHERE e.job_id = :jid AND e.node_key = :nk AND e.op = 'reset' "
        "  AND e.before->>'status' = 'done' AND COALESCE(e.before->>'output_text', '') <> '' ORDER BY e.id DESC LIMIT 1) "
        "ORDER BY l.created_at DESC LIMIT 1"), {"jid": job_id, "nk": node_key})).scalar()
    return str(row or "")


async def reviewed_draft_grounding(job_id: str, node_key: str, step_text: str, *, superseded: bool = False,
                                   inputs: str = "", tool: str = "") -> str:
    """The draft the step revises (`_draft_grounding`), then what of the step's text is new since that draft
    (§17.4120, `review_changed_block`), then the headings its kept later steps cite (§17.3930,
    `cited_outline_grounding`). One call from the executor: `execute_next_node` sits at pyright's complexity limit."""
    draft = await _draft_grounding(job_id, node_key, step_text, superseded=superseded, inputs=inputs, tool=tool)
    fresh = review_changed_block(await review_changed_lines(job_id, node_key)) if draft else ""
    return draft + fresh + await cited_outline_grounding(job_id, node_key)


#: §17.4120 — the new lines shown, each cut to this many characters
_CHANGED_SHOWN, _CHANGED_KEEP = 20, 1_500


def new_review_lines(old: str, new: str) -> list[str]:
    """§17.4120 — the lines of the step's text ``new`` that ``old`` (the text its previous version was written on)
    does not have, whitespace aside; [] when either is unknown."""
    if not (old or "").strip() or not (new or "").strip():
        return []
    have = {" ".join(ln.split()) for ln in old.splitlines()}
    fresh = [ln.strip() for ln in new.splitlines() if ln.strip() and " ".join(ln.split()) not in have]
    return [ln[:_CHANGED_KEEP] for ln in fresh[:_CHANGED_SHOWN]]


async def review_changed_lines(job_id: str, node_key: str) -> list[str]:
    """§17.4120 — what of the step's text is new since its previous finished version (the one a rerun revises: the
    version the operator named, else the newest finished pre-image) was written. The text that version answered is
    the `before` of the first edit made after it finished; a rerun that returned it byte for byte is the same version,
    first written where the identical copies begin. Never raises ([] when unknown or unchanged).

    Live (job 62bcf026 T9, 2027-01-01 11:31): the operator reworded item 2 of a review the draft already carried out
    the old way ("the cut-off that removes nothing (τ = 0)" -> "from the rules alone"). The step was handed the draft
    with "make the changes the Operator review above asks for, keep everything else as it is"; the review's three
    rounds all read as done -- the draft's own comment quoted the old item 2 -- and it came back byte for byte, passed
    by the reviewer as "implements every review item". Over the 48 reruns after a review edit, the one unchanged."""
    try:
        from app.database import async_session
        async with async_session() as db:
            base = (await db.execute(text(
                "SELECT after->>'base_edit' FROM dag_node_edits WHERE job_id = :jid AND node_key = :nk AND op = 'reset' "
                "AND after ? 'cascade' ORDER BY id DESC LIMIT 1"), {"jid": job_id, "nk": node_key})).scalar()
            named = int(base) if base and str(base).isdigit() else None
            versions = (await db.execute(text(
                "SELECT id, md5(before->>'output_text') AS h FROM dag_node_edits WHERE job_id = :jid AND node_key = :nk "
                "AND op = 'reset' AND before->>'status' = 'done' AND COALESCE(before->>'output_text', '') <> '' "
                "AND COALESCE(before->>'completed_at', '') <> '' AND (CAST(:named AS bigint) IS NULL OR id <= :named) "
                "ORDER BY id DESC LIMIT 50"), {"jid": job_id, "nk": node_key, "named": named})).all()
            if not versions:
                return []
            # a rerun that came back byte for byte is the same version: it was first written where the run of
            # identical copies begins (live, T9 11:34 repeated 12-28 21:32 word for word)
            first = versions[0]
            for v in versions[1:]:
                if v.h != first.h:
                    break
                first = v
            # the first edit after it finished (the time compared in SQL: a bound string is no timestamp to asyncpg)
            old = (await db.execute(text(
                "SELECT e.before->>'prompt_template' FROM dag_node_edits e, dag_node_edits v WHERE v.id = :vid "
                "AND e.job_id = :jid AND e.node_key = :nk AND e.op = 'edit' AND e.before ? 'prompt_template' "
                "AND e.created_at > CAST(v.before->>'completed_at' AS timestamptz) ORDER BY e.id LIMIT 1"),
                {"jid": job_id, "nk": node_key, "vid": first.id})).scalar()
            if old is None:
                return []
            new = (await db.execute(text(
                "SELECT prompt_template FROM dag_nodes WHERE job_id = :jid AND node_key = :nk"),
                {"jid": job_id, "nk": node_key})).scalar()
    except Exception as exc:                       # noqa: BLE001 — the step still runs without it
        logger.warning("review_changed_unreadable job=%s node=%s err=%r", job_id, node_key, exc)
        return []
    fresh = new_review_lines(str(old or ""), str(new or ""))
    if fresh:
        logger.info("review_changed_since_draft job=%s node=%s lines=%d", job_id, node_key, len(fresh))
    return fresh


def review_changed_block(lines: list[str]) -> str:
    """§17.4120 — the writer's view of `review_changed_lines` ('' when none)."""
    if not lines:
        return ""
    return ("\n\nTHE STEP'S TEXT CHANGED SINCE THAT DRAFT WAS WRITTEN. These lines are new or reworded, and the draft "
            "was written before them: it does not do them yet, even where it does an earlier wording of the same item "
            "(its own comments may still quote that wording). Make these changes; keep everything else as it is:\n"
            + "\n".join(f"> {ln}" for ln in lines))


def review_changed_check(lines: list[str]) -> str:
    """§17.4120 — the reviewer's view of `review_changed_lines` ('' when none)."""
    if not lines:
        return ""
    return ("\nTHE STEP'S TEXT CHANGED SINCE ITS PREVIOUS VERSION -- these lines are new or reworded. Check the output "
            "against each: an output that still does an earlier wording of the same item has not done it:\n"
            + "\n".join(f"- {ln}" for ln in lines))


async def _draft_grounding(job_id: str, node_key: str, step_text: str, *, superseded: bool = False,
                           inputs: str = "", tool: str = "") -> str:
    """§17.3600 — the reviewed-draft block for a step carrying a send-back review ('' otherwise, or when unreadable).
    §17.3670 — any operator review of its finished work (`was_reviewed`).

    §17.3720 — not on a retry that carries its own refused draft (`superseded`): that draft is the newer one, written
    against the review, and the refusal cites its lines. Live (job 62bcf026 T11, 2026-12-26 15:06): each retry was
    handed the refused draft ("correct it, do not start over") and then, last in the prompt, the pre-review draft
    ("Revise THIS draft … keep everything else as it is"); three draws in a row came back as the same draft.

    §17.3750 — nor when the draft was written on other inputs than the step reads now (``inputs``, its §17.3630
    fingerprint): "keep everything else" then keeps what the new inputs replace. Live (job 62bcf026 T9, 2026-12-26
    18:48): T9 was reset to rebuild on the whole task set (§17.3730) and on T7's fixed engine; its prompt carried all
    20 approved questions AND the reviewed draft, written when T5 reached it cut -- and it kept the draft's twelve
    invented questions word for word."""
    if superseded:
        return ""
    if not was_reviewed(step_text):                 # §17.3810 — a reopened code step revises its last version
        return await previous_version_grounding(job_id, node_key, step_text, tool=tool)
    try:
        from app.database import async_session
        async with async_session() as db:
            # §17.3811 — a version the operator named on reset wins here too, and is theirs: no inputs check. Live
            # (job 62bcf026 T7, 2026-12-27 00:52): T7 carries operator reviews, so this path ran, took the newest
            # finished pre-image -- the rewrite the reset was meant to undo -- and ignored base_edit 2578.
            named = await named_version(db, job_id, node_key)
            draft = named or await reviewed_draft(db, job_id, node_key)
            drawn_on = await reviewed_draft_inputs(db, job_id, node_key) if (draft and inputs and not named) else ""
            changed, read = await _changed_or_unknown(db, job_id, node_key, named=bool(named)) if draft else ([], 0)
            shown = await _input_lines_or_none(db, job_id, node_key, changed, named=bool(named))
    except Exception as exc:                       # noqa: BLE001 — the step still runs, on its brief and notes
        logger.warning("reviewed_draft_unreadable job=%s node=%s err=%r", job_id, node_key, exc)
        return ""
    if not draft:
        return ""
    if drawn_on and drawn_on != inputs:
        # §17.3990 — explained by a minority of what it builds on finishing again: revise the draft, told what changed
        if not changed or len(changed) * 2 > read:
            logger.info("reviewed_draft_on_other_inputs job=%s node=%s was=%s now=%s changed=%s of %d", job_id,
                        node_key, drawn_on, inputs, [k for k, _ in changed], read)
            return ""
        logger.info("reviewed_draft_on_changed_inputs job=%s node=%s changed=%s of %d", job_id, node_key,
                    [k for k, _ in changed], read)
    logger.info("reviewed_draft_attached job=%s node=%s chars=%d", job_id, node_key, len(draft))
    # the note only where the inputs differ (a re-finish with the same output changed nothing), or for a named version
    # §17.4161 — or where an input's result has lines the draft was never written on (a byte-for-byte copy of a
    # draft that predates them carries the same input fingerprint as the run now)
    noted = changed if (named or (drawn_on and drawn_on != inputs) or shown) else []
    return reviewed_draft_block(draft) + changed_since_block(noted, shown if noted else [])


def _built_on(rows, node_key: str) -> set[str]:
    """§17.3930 — the steps built on ``node_key``, transitively (from rows with ``node_key`` and ``depends_on``)."""
    built: set[str] = set()
    grew = True
    while grew:
        grew = False
        for r in rows:
            if r["node_key"] not in built and ({node_key} | built) & set(r["depends_on"] or []):
                built.add(r["node_key"])
                grew = True
    return built


async def _draft_written(db: AsyncSession, job_id: str, node_key: str, *, named: bool) -> str:
    """§17.3990 — when the draft a rerun revises finished (the named version's, else the newest finished pre-image's
    ``completed_at``; '' when not recorded).

    §17.4161 — a rerun that returned the draft byte for byte wrote nothing: the draft was written where the run of
    identical copies begins (as §17.4120 dates a version). Live (job 62bcf026 T13, 2027-01-01 18:01): T13's newest
    version finished at 15:17, after T12's 15:16 rerun, but was its 14:41 draft word for word -- so T12 read as
    unchanged "since the draft", and the draft's 2026-12-27 heading and two commands were handed back to be kept."""
    base_clause = ("id = (SELECT CAST(after->>'base_edit' AS BIGINT) FROM dag_node_edits WHERE job_id = :jid AND "
                   "node_key = :nk AND op = 'reset' AND after ? 'cascade' ORDER BY id DESC LIMIT 1)") if named else (
        "id = (SELECT max(id) FROM dag_node_edits WHERE job_id = :jid AND node_key = :nk AND op = 'reset' "
        "AND before->>'status' = 'done' AND COALESCE(before->>'output_text', '') <> '')")
    base = (await db.execute(text(
        "SELECT id, md5(COALESCE(before->>'output_text', '')) AS h, before->>'completed_at' AS c FROM dag_node_edits "  # noqa: S608 — constant clauses
        "WHERE job_id = :jid AND node_key = :nk AND " + base_clause), {"jid": job_id, "nk": node_key})).first()
    if base is None or not base.c:
        return ""
    earlier = (await db.execute(text(
        "SELECT md5(before->>'output_text') AS h, before->>'completed_at' AS c FROM dag_node_edits WHERE job_id = :jid "
        "AND node_key = :nk AND op = 'reset' AND id < :id AND before->>'status' = 'done' "
        "AND COALESCE(before->>'output_text', '') <> '' AND COALESCE(before->>'completed_at', '') <> '' "
        "ORDER BY id DESC LIMIT 50"), {"jid": job_id, "nk": node_key, "id": base.id})).all()
    written = str(base.c)
    for v in earlier:
        if v.h != base.h:
            break
        written = str(v.c)
    return written


async def changed_since_draft(db: AsyncSession, job_id: str, node_key: str, *, named: bool) -> tuple[list, int]:
    """§17.3990 — the steps this step builds on that finished again after the draft it revises was written, as
    ``[(key, title)]``, and how many finished steps it could build on (every finished step not built on it).
    ``([], 0)`` when the draft's own finishing time is not recorded.

    Live (job 62bcf026, 2026-12-28 02:00): T9 (the harness) was sent back for a 30-line forced check; T13 and T14 read
    it, their input fingerprints changed, and §17.3750 withheld their reviewed drafts -- both were written again from
    nothing: T13 lost a flagged discrepancy and its flag totals, T14 called Q11–Q20 "the rule-bearing half" and
    printed another machine's timings as "exactly" what the report shows. One of the eleven steps T13 reads had
    changed, by one function."""
    written = await _draft_written(db, job_id, node_key, named=named)
    if not written:
        return [], 0
    rows = (await db.execute(text(
        "SELECT node_key, title, depends_on, status, completed_at FROM dag_nodes WHERE job_id = :jid"),
        {"jid": job_id})).mappings().all()
    built = _built_on(rows, node_key) | {node_key}
    t = datetime.fromisoformat(str(written))
    readable = [r for r in rows if r["node_key"] not in built and r["status"] in ("done", "skipped")]
    changed = [(r["node_key"], str(r["title"] or "")) for r in readable
               if r["status"] == "done" and r["completed_at"] is not None and r["completed_at"] > t]
    return changed, len(readable)


async def _changed_or_unknown(db: AsyncSession, job_id: str, node_key: str, *, named: bool) -> tuple[list, int]:
    """`changed_since_draft`, or unknown (``([], 0)``) when it cannot be read: the note is optional, the draft is not --
    an unknown change is handled exactly as before §17.3990."""
    try:
        return await changed_since_draft(db, job_id, node_key, named=named)
    except Exception as exc:                       # noqa: BLE001 — the last read on this session; the draft stands
        logger.warning("changed_since_draft_unreadable job=%s node=%s err=%r", job_id, node_key, exc)
        return [], 0


def changed_since_block(changed: list, shown: list | None = None) -> str:
    """§17.3990 — what finished again since the draft was written ('' when nothing did); §17.4160 — then the lines of
    their results that are new since the draft read them (``shown``, from `changed_input_lines`)."""
    if not changed:
        return ""
    names = "; ".join(f"{k} \"{title}\"" for k, title in changed)
    return ("\n\nSINCE THAT DRAFT WAS WRITTEN, these steps it builds on finished again: " + names + ". Their current "
            "results are in the upstream block. Keep everything in the draft they do not affect, word for word; where "
            "the draft states something they now say differently, follow them." + _input_lines_block(shown or []))


#: §17.4160 — a changed input's new lines shown: the first ones, and the last ones (a run's record ends in its result)
_INPUT_HEAD, _INPUT_TAIL = 15, 5


def new_input_lines(old: str, new: str) -> list[str]:
    """§17.4160 — the lines of an input's result ``new`` that ``old`` (the result the draft was written on) does not
    have, whitespace aside; past ``_INPUT_HEAD + _INPUT_TAIL`` the first and the last, the count between them said.
    [] when either is unknown."""
    if not (old or "").strip() or not (new or "").strip():
        return []
    have = {" ".join(ln.split()) for ln in old.splitlines()}
    fresh = [ln.strip()[:_CHANGED_KEEP] for ln in new.splitlines() if ln.strip() and " ".join(ln.split()) not in have]
    if len(fresh) > _INPUT_HEAD + _INPUT_TAIL:
        cut = len(fresh) - _INPUT_HEAD - _INPUT_TAIL
        fresh = fresh[:_INPUT_HEAD] + [f"… ({cut} more new lines not shown)"] + fresh[-_INPUT_TAIL:]
    return fresh


async def changed_input_lines(db: AsyncSession, job_id: str, node_key: str, changed: list, *,
                              named: bool) -> list[tuple[str, str, list[str]]]:
    """§17.4160 — for each ``(key, title)`` of `changed_since_draft`, the lines of its current result new since the
    result the draft read: the input's newest finished version that had finished when the draft did. Inputs with
    no earlier finished version, or nothing new, are left out.

    Live (job 62bcf026 T13, 2027-01-01 15:17): T12 ran in the engine's sandbox again -- its record now dated
    "2027-01-01 at 15:16 UTC", three commands, "Result: all 3 commands exited 0." T13 was handed its draft ("### 3.1
    Smoke test, 2026-12-27", "Both commands exited 0") and told T12 had finished again and to follow it where the
    draft said something differently. It came back byte for byte: nothing said what in T12 had changed, and
    "keep everything in the draft ... word for word" won -- as the reworded review had for T9 (§17.4120)."""
    if not changed:
        return []
    written = await _draft_written(db, job_id, node_key, named=named)
    if not written:
        return []
    at = datetime.fromisoformat(written)
    out = []
    for key, title in changed:
        old = (await db.execute(text(
            "SELECT before->>'output_text' FROM dag_node_edits WHERE job_id = :jid AND node_key = :k AND op = 'reset' "
            "AND before->>'status' = 'done' AND COALESCE(before->>'output_text', '') <> '' "
            "AND COALESCE(before->>'completed_at', '') <> '' AND CAST(before->>'completed_at' AS timestamptz) <= :at "
            "ORDER BY CAST(before->>'completed_at' AS timestamptz) DESC, id DESC LIMIT 1"),
            {"jid": job_id, "k": key, "at": at})).scalar()
        new = (await db.execute(text(
            "SELECT output_text FROM dag_nodes WHERE job_id = :jid AND node_key = :k"),
            {"jid": job_id, "k": key})).scalar()
        lines = new_input_lines(str(old or ""), str(new or ""))
        if lines:
            out.append((key, title, lines))
    if out:
        logger.info("changed_input_lines job=%s node=%s inputs=%s", job_id, node_key,
                    {k: len(ls) for k, _, ls in out})
    return out


async def _input_lines_or_none(db: AsyncSession, job_id: str, node_key: str, changed: list, *,
                               named: bool) -> list:
    """`changed_input_lines`, or none when it cannot be read (the last read on the session: the note stands without
    it, as before §17.4160)."""
    try:
        return await changed_input_lines(db, job_id, node_key, changed, named=named)
    except Exception as exc:                       # noqa: BLE001 — optional detail of an optional note
        logger.warning("changed_input_lines_unreadable job=%s node=%s err=%r", job_id, node_key, exc)
        return []


def _input_lines_block(shown: list) -> str:
    """§17.4160 — the writer's view of `changed_input_lines` ('' when none)."""
    if not shown:
        return ""
    parts = [f"{k} \"{title}\":\n" + "\n".join(f"> {ln}" for ln in lines) for k, title, lines in shown]
    return ("\nThese lines of their results are new or changed since the draft was written. The draft was written "
            "before them and does not reflect them yet: where it states the same thing differently -- a date, a "
            "count, a command, a result, a heading that names them -- it is wrong there now; change it to agree with "
            "these lines:\n" + "\n\n".join(parts))


async def changed_inputs_since_version(job_id: str, node_key: str) -> list[tuple[str, str, list[str]]]:
    """§17.4160 — `changed_input_lines` for the version a rerun revises, on its own session (for the reviewer).
    Never raises ([] when unknown or nothing changed)."""
    try:
        from app.database import async_session
        async with async_session() as db:
            named = bool(await named_version(db, job_id, node_key))
            changed, _ = await changed_since_draft(db, job_id, node_key, named=named)
            return await changed_input_lines(db, job_id, node_key, changed, named=named)
    except Exception as exc:                       # noqa: BLE001 — the reviewer still reviews without it
        logger.warning("changed_inputs_unreadable job=%s node=%s err=%r", job_id, node_key, exc)
        return []


def changed_inputs_check(shown: list) -> str:
    """§17.4160 — the reviewer's view of `changed_input_lines` ('' when none)."""
    if not shown:
        return ""
    parts = [f"{k} \"{title}\":\n" + "\n".join(f"- {ln}" for ln in lines) for k, title, lines in shown]
    return ("\nSTEPS THIS ONE BUILDS ON FINISHED AGAIN SINCE ITS PREVIOUS VERSION -- these lines of their results are "
            "new or changed. Where the output states the same thing (a date, a count, a command, a result), check it "
            "agrees with these lines; an output that still gives the earlier value has not followed them:\n"
            + "\n\n".join(parts))


async def named_version(db: AsyncSession, job_id: str, node_key: str) -> str:
    """§17.3810 — the finished version the operator named when they last reset the step (``base_edit``, the id of
    the `reset` edit that saved it); '' when the last reset named none."""
    base = (await db.execute(text(
        "SELECT after->>'base_edit' FROM dag_node_edits WHERE job_id = :jid AND node_key = :nk AND op = 'reset' "
        "AND after ? 'cascade' ORDER BY id DESC LIMIT 1"), {"jid": job_id, "nk": node_key})).scalar()
    if not (base and str(base).isdigit()):
        return ""
    row = (await db.execute(text(
        "SELECT before->>'output_text' FROM dag_node_edits WHERE id = :id AND job_id = :jid AND node_key = :nk "
        "AND op = 'reset' AND before->>'status' = 'done'"), {"id": int(base), "jid": job_id, "nk": node_key})).scalar()
    return str(row or "")


async def previous_version(db: AsyncSession, job_id: str, node_key: str) -> str:
    """§17.3810 — the finished output a reopened step revises: the one the operator named (`named_version`), else
    its newest finished pre-image (`reviewed_draft`)."""
    return await named_version(db, job_id, node_key) or await reviewed_draft(db, job_id, node_key)


async def previous_version_grounding(job_id: str, node_key: str, step_text: str, *, tool: str = "",
                                     superseded: bool = False) -> str:
    """§17.3810 — a code step reopened after it finished revises that finished version, not a blank page ('' for a
    retry carrying its own refused draft, a step with an operator review (§17.3600's block), another tool, or no
    finished version).

    Live (job 62bcf026, 2026-12-26 23:48–23:57): sending T5 back reopened T7 and T9, both finished and checked. Each
    was written again from nothing: T7's new R2 fired on any closed-system answer without "zero" and eliminated Q5's
    and Q6's keys; T9's new harness no longer wrote `benchmark_comparison.json`, the file T10 reads. Only steps the
    operator had reviewed were given their draft back."""
    if superseded or (tool or "").lower() != "codegen" or was_reviewed(step_text):
        return ""
    try:
        from app.database import async_session
        async with async_session() as db:
            draft = await previous_version(db, job_id, node_key)
    except Exception as exc:                       # noqa: BLE001 — the step still runs, on its brief
        logger.warning("previous_version_unreadable job=%s node=%s err=%r", job_id, node_key, exc)
        return ""
    if not draft:
        return ""
    logger.info("previous_version_attached job=%s node=%s chars=%d", job_id, node_key, len(draft))
    return previous_version_block(draft)


#: §17.3930 — a Markdown heading line of a step's output
_OUTLINE_RE = re.compile(r"(?m)^#{1,6}[ \t]+\S[^\n]*$")
#: §17.3980 — a fenced block: a `#` line inside one is code (a Python comment, a shell comment), not a heading. Live
#: (job 62bcf026 T9, harness.py, before its send-back 2026-12-28): the cited-headings block listed "# harness.py" and
#: eleven "# -----" separators and comments as headings to keep "worded and numbered as here".
_FENCE_RE = re.compile(r"(?ms)^[ \t]*```.*?^[ \t]*```[^\n]*$")


async def cited_version(db: AsyncSession, job_id: str, node_key: str) -> str:
    """§17.3930 — the finished version of this step that its kept later steps read: the output it had when the newest
    of its finished dependents last finished ('' when no finished step is built on it, or that version was not kept).

    It is the pre-image of the step's first reset after that moment; with no reset since, the step's current output."""
    rows = (await db.execute(text(
        "SELECT node_key, depends_on, status, completed_at FROM dag_nodes WHERE job_id = :jid"),
        {"jid": job_id})).mappings().all()
    built_on = _built_on(rows, node_key)
    read_at = [r["completed_at"] for r in rows
               if r["node_key"] in built_on and r["status"] == "done" and r["completed_at"] is not None]
    if not read_at:
        return ""
    saved = (await db.execute(text(
        "SELECT before->>'output_text' FROM dag_node_edits WHERE job_id = :jid AND node_key = :nk AND op = 'reset' "
        "AND before->>'status' = 'done' AND COALESCE(before->>'output_text', '') <> '' AND created_at > :t "
        "ORDER BY id LIMIT 1"), {"jid": job_id, "nk": node_key, "t": max(read_at)})).scalar()
    if saved is not None:
        return str(saved)
    return str((await db.execute(text(
        "SELECT output_text FROM dag_nodes WHERE job_id = :jid AND node_key = :nk AND status = 'done'"),
        {"jid": job_id, "nk": node_key})).scalar() or "")


async def cited_outline_grounding(job_id: str, node_key: str) -> str:
    """§17.3930 — a step run again while steps built on it are kept is given the headings of the version those steps
    read, and told to keep them ('' when nothing finished is built on it, or that version had no headings).

    Live (job 62bcf026 T13, 2026-12-27 20:59): rerun with T14, T15 and T16 kept, the test record came back with the
    same numbers under new headings -- "## Smoke test record (appended)" for "## Part 3 — Test Record …", no §3.1 or
    §3.2 -- while the three kept steps cite "T13 §3.2" five times. Nothing told the step its headings were cited."""
    try:
        from app.database import async_session
        async with async_session() as db:
            version = await cited_version(db, job_id, node_key)
    except Exception as exc:                       # noqa: BLE001 — the step still runs, on its brief
        logger.warning("cited_outline_unreadable job=%s node=%s err=%r", job_id, node_key, exc)
        return ""
    heads = _OUTLINE_RE.findall(_FENCE_RE.sub("", version))
    if not heads:
        return ""
    logger.info("cited_outline_attached job=%s node=%s headings=%d", job_id, node_key, len(heads))
    return ("\n\nTHIS STEP'S HEADINGS -- steps built on this one are finished and kept, and they cite its sections by "
            "these headings and numbers. Use exactly these headings, worded and numbered as here, in this order; put "
            "each part of your output under the heading it belongs to. Do not rename, renumber, merge or drop them.\n\n"
            + "\n".join(heads) + "\n")


def previous_version_block(draft: str) -> str:
    body = draft if len(draft) <= REVIEWED_DRAFT_CHARS else draft[:REVIEWED_DRAFT_CHARS] + "\n… (cut)"
    return ("\n\nTHIS STEP'S PREVIOUS VERSION -- it was finished and passed its checks; the step is open again because "
            "the work it builds on changed (or it was rerun). Revise THIS version: keep its structure, names, function "
            "signatures, the files it reads and writes and their layout, and every part the upstream work above does "
            "not change. Change only what the upstream work now requires, and what a refusal names. Do not write it "
            "again from nothing.\n\n" + body + "\n")


def reviewed_draft_block(draft: str) -> str:
    """§17.3600 — the reviewed draft, put in front of the step so it revises it instead of starting again."""
    body = draft[:REVIEWED_DRAFT_CHARS]
    cut = "" if len(draft) <= REVIEWED_DRAFT_CHARS else (
        f"\n[... the draft continues for {len(draft) - REVIEWED_DRAFT_CHARS} more characters; keep that part as it was]")
    return ("\n\n## The draft the operator reviewed\n"
            "The operator reviewed this step's finished work. Below is the draft they read. Revise THIS draft: make "
            "the changes the Operator review above asks for, and keep everything else as it is -- the same sections, "
            "wording, questions, values and numbers, and in code the same names, signatures, return values and "
            "tests -- unless a requested change needs it to differ. Write out the "
            "whole revised text, not a list of changes, and leave out your own working.\n\n"
            "<reviewed_draft>\n" + body + cut + "\n</reviewed_draft>")


def with_review(step_text: str, note: str, when: str, of: str = "the drafted block") -> str:
    """The step's text with the operator's review of a drafted block added before its "Done when"."""
    review = f"{REVIEW_HEAD} {when[:10]} of {of}: {note.strip()}"
    parts = re.split(r"(\n\s*\n)(?=Done when\b)", step_text or "", maxsplit=1)
    if len(parts) == 3:
        return parts[0].rstrip() + "\n\n" + review + parts[1] + parts[2]
    return (step_text or "").rstrip() + "\n\n" + review


async def add_review(db: AsyncSession, job_id: str, node_key: str, note: str, when: str,
                     of: str = "the drafted block") -> None:
    from app.modules.plan_reconcile import STEP_TEXT_SET, STEP_TEXT_SQL
    row = (await db.execute(text(f"SELECT {STEP_TEXT_SQL} FROM dag_nodes WHERE job_id = :jid AND node_key = :nk"),  # noqa: S608 — STEP_TEXT_SQL constant
                            {"jid": job_id, "nk": node_key})).mappings().first()
    if not row:
        return
    await db.execute(text(f"UPDATE dag_nodes SET {STEP_TEXT_SET}, updated_at = NOW() "  # noqa: S608 — STEP_TEXT_SET constant
                          "WHERE job_id = :jid AND node_key = :nk AND status = 'pending'"),
                     {"jid": job_id, "nk": node_key, "pt": with_review(str(row["prompt_template"] or ""), note, when, of)})


def _as_dict(v: Any) -> dict:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except (ValueError, TypeError):
            return {}
    return dict(v) if isinstance(v, dict) else {}


def enabled() -> bool:
    return bool(settings.decision_pause_enabled)


async def reask(db: AsyncSession, job_id: str) -> dict:
    """§17.1197 — throw away a parked question and let the run ask it again.

    A pause is a snapshot of what was possible when it was drawn. The operator
    then does exactly what it asked — widens the allow-list, installs the root
    grant — and returns to the same greyed-out button, because nothing re-reads
    the policy for a question already on screen. This clears the frame and puts
    the job back to ``executing``; the caller restarts the run, which re-drafts
    the step against the permissions that exist now.

    Nothing is decided and no node is touched: the same step is asked again.
    """
    job = (await db.execute(
        text("SELECT status, metadata FROM jobs WHERE id = :jid FOR UPDATE"), {"jid": job_id},
    )).mappings().first()
    if not job:
        return {"outcome": "not_found"}
    if str(job["status"]) != STATUS:
        return {"outcome": "not_waiting", "current_status": str(job["status"])}
    meta = job["metadata"] if isinstance(job["metadata"], dict) else json.loads(job["metadata"] or "{}")
    asked = meta.get("awaiting_decision") or {}
    await db.execute(
        text("UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) - 'awaiting_decision' WHERE id = :jid"),
        {"jid": job_id},
    )
    ok = await transition(db, job_id, to="executing", expected_from=(STATUS,), reason="reask")
    await db.commit()
    logger.warning("decision_pause_reask job=%s node=%s transitioned=%s", job_id, asked.get("node_key"), ok)
    return {"outcome": "reasked", "node_key": asked.get("node_key"), "status": "executing"}


async def recheck_secret_waits(db: AsyncSession, stored: Optional[str] = None) -> list[str]:
    """§17.2083 — a secret was just stored as `stored`: re-read every job parked on a stored-question about that name.
    A job whose names are now all stored is resolved on the engine's reading (`resolve_decision`) and its id returned
    for the caller to restart; one still short of a name keeps waiting, its frame re-drawn to name what is left.
    Frames parked before §17.2083 (a vouch question) are matched by their title, so a job parked on one clears too.

    §17.2090 — `stored=None` re-reads EVERY such wait, whatever was stored (`reread_secret_waits_on_startup`): a frame
    parked before §17.2083 kept its vouch options until some name it is about happened to be stored, so the operator
    was asked a question the engine answers. A frame already showing exactly what is missing is not rewritten.
    Names only -- this never reads a value."""
    from app.modules import secret_questions as _sq
    rows = (await db.execute(text(
        "SELECT id, metadata->'awaiting_decision' AS asked FROM jobs WHERE status = :st"), {"st": STATUS})
    ).mappings().all()
    resumed: list[str] = []
    for r in rows:
        job_id, asked = str(r["id"]), _as_dict(r["asked"])
        if not asked.get("node_key") or not _sq.is_secrets_wait(asked):
            continue
        # §17.2093 — the names are re-derived from the step's own text the frame carries: a frame parked with every
        # secret the job's code reads (over-wide) is narrowed to the names the step is about, and redrawn below
        names = await _sq.names_waited_on(db, job_id, asked)
        if not names or (stored is not None and stored not in names):
            continue                    # no name to read: it stays the question it was (an empty reading is not met)
        out = await resolve_decision(db, job_id, str(asked["node_key"]), choice=_sq.CHECK_AGAIN)
        if out.get("outcome") == "resolved":
            resumed.append(job_id)
        elif out.get("outcome") == "not_yet" and out.get("missing"):
            frame = _sq.block_frame(asked, {"names": names, "missing": out["missing"],
                                            "stored": [n for n in names if n not in out["missing"]]})
            if not (asked.get("kind") == _sq.KIND and list(asked.get("missing") or []) == frame["missing"]
                    and list(asked.get("names") or []) == frame["names"]
                    and asked.get("question") == frame["question"]):
                await db.execute(
                    text("UPDATE jobs SET metadata = jsonb_set(metadata, '{awaiting_decision}', "
                         "(metadata->'awaiting_decision') || CAST(:patch AS jsonb)) "
                         "WHERE id = :jid AND status = :st AND metadata->'awaiting_decision'->>'node_key' = :nk"),
                    {"jid": job_id, "st": STATUS, "nk": str(asked["node_key"]), "patch": json.dumps(
                        {k: frame[k] for k in _sq.FRAME_KEYS})})
                await db.commit()
                logger.info("secret_wait_redrawn job=%s node=%s missing=%s legacy=%s", job_id, asked["node_key"],
                            ",".join(frame["missing"]), asked.get("kind") != _sq.KIND)
        logger.info("secret_wait_rechecked job=%s node=%s stored=%s outcome=%s", job_id, asked["node_key"],
                    stored or "-", out.get("outcome"))
    return resumed


async def restart_cleared(job_ids: list[str], why: str) -> None:
    """§17.2090 — start the run again, as Run would, for each job a secrets re-read just resolved. One copy for the
    secrets save route and the startup pass."""
    from app.modules import run_broker
    from app.modules.profiles import resolve_job_overrides

    for job_id in job_ids:
        overrides = await resolve_job_overrides(job_id, None)
        run_broker.start_job(job_id, model_overrides=overrides)
        logger.info("secret_wait_cleared job=%s why=%s — the run continues (§17.2083/§17.2090)", job_id, why)


async def reread_secret_waits_on_startup() -> list[str]:
    """§17.2090 — at boot, re-read every job parked on "are the keys stored?" against the secret store, by name: all
    stored -> resolved on the engine's reading and the run restarted; some missing -> the frame redrawn as the block
    naming them. Boot is where a frame parked by older code meets the code that reads it, so this is the chokepoint
    that writes (a view must not mutate: GET /jobs/{id} serves the stored frame as it is). Fail-soft."""
    try:
        from app.database import async_session
        async with async_session() as db:
            resumed = await recheck_secret_waits(db, None)
    except Exception as exc:                                  # noqa: BLE001 — boot never stops on it
        logger.error("secret_wait_startup_reread_failed err=%r", exc)
        return []
    if resumed:
        await restart_cleared(resumed, "startup")
    return resumed
