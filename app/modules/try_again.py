"""§17.2312 — "Try again with changes": a new job from an old one, carrying what the operator already said.

Live: the paper-trading lab took four attempts (6c401b85, 2772acae, 918b6274, f00ea97f) and the control panel
two (5b71ec89, c28ddeb0); each new job started from a fresh idea and refinement asked again what earlier
attempts had already been told. The old job holds those answers — the brief's `user_feedback` Q/A pairs
(`unanswered.answers`) and the decisions made at run time (a decision step's output, "Decision (operator):
…"). A retry is the original idea, what to change, and those answers, so refinement does not re-ask them.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from sqlalchemy import text

logger = logging.getLogger("scaffold")

_DECISION_PREFIX = "Decision (operator):"
MAX_CARRIED = 25


def answered(brief: Optional[dict]) -> list[tuple[str, str]]:
    """Pure: the questions the operator answered in the brief, ``[(question, answer)]``."""
    from app.modules.unanswered import answers
    out = []
    for p in answers(brief or {}):
        if p.get("answered") and str(p.get("answer") or "").strip():
            out.append((str(p.get("question") or "").strip(), str(p.get("answer") or "").strip()))
    return out[:MAX_CARRIED]


def decided(nodes: list[dict]) -> list[tuple[str, str]]:
    """Pure: the decisions the operator made at run time, ``[(step title, choice)]`` in plan order."""
    out = []
    for n in sorted(nodes or [], key=lambda n: n.get("execution_order") or 0):
        first = str(n.get("output_text") or "").strip().splitlines()[:1]
        if first and first[0].startswith(_DECISION_PREFIX):
            choice = first[0][len(_DECISION_PREFIX):].strip()
            title = str(n.get("title") or "").removeprefix("Decide with the operator: ").strip()
            if choice:
                out.append((title, choice))
    return out[:MAX_CARRIED]


def retry_idea(original: str, title: str, changes: str, answers: list[tuple[str, str]],
               decisions: list[tuple[str, str]]) -> str:
    """Pure: the new idea text — the original, what to change, and everything already answered."""
    parts = [str(original or "").strip()]
    if (changes or "").strip():
        parts.append(f"WHAT TO CHANGE from the last attempt (\"{title}\"):\n{changes.strip()}")
    if answers:
        parts.append("ALREADY ANSWERED last time (do not ask these again):\n"
                     + "\n".join(f"- Q: {q}\n  A: {a}" for q, a in answers))
    if decisions:
        parts.append("ALREADY DECIDED last time (keep unless the changes above say otherwise):\n"
                     + "\n".join(f"- {t}: {c}" for t, c in decisions))
    return "\n\n".join(p for p in parts if p)


async def start(db, job_id: str, changes: str, owner: Optional[str]) -> dict:
    """Create the new job from `job_id` and start its refinement (the same path as New idea)."""
    from app.modules.idea_refinement import create_ideation_job
    from app.modules.ideation_workflow import spawn_phase1_background
    row = (await db.execute(text("SELECT title, input_text, refined_brief FROM jobs WHERE id = :j"),
                            {"j": job_id})).mappings().first()
    if not row:
        return {"error": "not_found"}
    brief = row["refined_brief"] if isinstance(row["refined_brief"], dict) else json.loads(row["refined_brief"] or "{}")
    nodes = [dict(r) for r in (await db.execute(text(
        "SELECT title, execution_order, output_text FROM dag_nodes WHERE job_id = :j AND status = 'done'"),
        {"j": job_id})).mappings()]
    ans, dec = answered(brief), decided(nodes)
    idea = retry_idea(row["input_text"] or row["title"] or "", row["title"] or "", changes, ans, dec)
    new_id = await create_ideation_job(idea, db, owner=owner)
    await db.execute(text(
        "UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object('previous_attempt', "
        "CAST(:p AS text)) WHERE id = :j"), {"j": new_id, "p": job_id})
    await db.commit()
    spawn_phase1_background(new_id, idea)
    logger.info("try_again_started from=%s new=%s answers=%d decisions=%d", job_id, new_id, len(ans), len(dec))
    return {"job_id": new_id, "status": "refining", "previous_attempt": job_id,
            "carried_answers": len(ans), "carried_decisions": len(dec)}
