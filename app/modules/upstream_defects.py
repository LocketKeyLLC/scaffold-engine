"""§17.3800 — a defect the code reviewer finds in an earlier step's work is put to the operator: send it back?

Live (job 62bcf026, 2026-12-26 22:40): T7's reviewer passed the engine and listed, as an earlier step's (§17.3790),
"T5's Q8 givens record carries no stated mass, so R4 cannot fire on Q8". No code in T7 could supply it; the record was
written in the reason and nothing else happened -- T7 went `done`, the benchmark ran on T5's data as it was, and the
only way to have T5 redone was the operator reading the log and resetting it with a note by hand.

Now the run asks before it ends: when nothing is left to claim (`_pause_for_decision`), a finished or failed step whose
last verdict names output-changing defects in a done step it builds on parks the job with a fixed question -- "Send
back" or "Keep going". "Send back" reopens those steps and the finished work built on them (the step that found the
defects included), and writes each step's own defects into its text as the operator's review (§17.3570's form, so
§17.3600 gives it back its draft to revise). "Keep going" records the answer, and the same verdict is not asked about
again. The operator's note, if any, joins each review. Never the engine's to decide: delegation is refused.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("scaffold")

#: the head execution_verify writes before the earlier steps' defects, one "- T<n>: what" line each
HEAD = "In an earlier step's work, not this step's to fix:"
SEND_BACK, KEEP_GOING = "Send back", "Keep going"
KIND = "upstream"
_LINE_RE = re.compile(r"^- (T\d+[A-Za-z0-9]*): (.+)$", re.M)
#: what the reviews written into the earlier steps are "of" (decision_pause.SENT_BACK_OF's form, §17.3600 reads it)
OF = "the work {} asked them to approve"


def render(upstream: list[tuple[str, str]]) -> str:
    """The reason's tail naming each earlier step's defect on its own line ("" when there are none)."""
    if not upstream:
        return ""
    return f" | {HEAD}" + "".join(f"\n- {k.upper()}: {' '.join(w.split())}" for k, w in upstream)


_INLINE_RE = re.compile(r"(?:^|;\s)(T\d+[A-Za-z0-9]*): (.+?)(?=;\sT\d+[A-Za-z0-9]*: |$)", re.S)


def parse(reason: str) -> list[tuple[str, str]]:
    """The (step key, defect) pairs `render` wrote into ``reason`` -- or §17.3790's one-line form
    ("… not this step's to fix: T5: what; T9: what"), which verdicts recorded before this change carry."""
    at = (reason or "").find(HEAD)
    if at < 0:
        return []
    tail = reason[at + len(HEAD):]
    lines = [(m.group(1).upper(), m.group(2).strip()) for m in _LINE_RE.finditer(tail)]
    if lines:
        return lines
    return [(m.group(1).upper(), m.group(2).strip()) for m in _INLINE_RE.finditer(tail.strip().split(" | ")[0])]


def _ancestors(nodes: dict[str, dict], key: str) -> set[str]:
    seen: set[str] = set()
    todo = list(nodes.get(key, {}).get("depends_on") or [])
    while todo:
        k = todo.pop()
        if k in seen or k not in nodes:
            continue
        seen.add(k)
        todo.extend(nodes[k].get("depends_on") or [])
    return seen


def signature(finder: str, defects: dict[str, list[str]]) -> str:
    raw = json.dumps([finder, sorted((k, sorted(v)) for k, v in defects.items())], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _as_dict(v: Any) -> dict:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except (ValueError, TypeError):
            return {}
    return dict(v) if isinstance(v, dict) else {}


async def open_question(db: AsyncSession, job_id: str) -> Optional[dict]:
    """The first finished or failed step (plan order) whose latest verdict names defects in done steps it builds on,
    not yet answered: ``{"node_key", "title", "defects": {key: [what]}, "sig"}``; None when there is none."""
    rows = (await db.execute(text(
        "SELECT node_key, title, status, depends_on, execution_order FROM dag_nodes WHERE job_id = :j "
        "ORDER BY execution_order, node_key"), {"j": job_id})).mappings().all()
    nodes = {str(r["node_key"]): dict(r) for r in rows}
    md = _as_dict((await db.execute(text("SELECT metadata FROM jobs WHERE id = :j"), {"j": job_id})).scalar())
    answered = _as_dict(md.get("upstream_answered"))
    for key, node in nodes.items():
        if node["status"] not in ("done", "failed"):
            continue
        reason = (await db.execute(text(
            "SELECT l.details->>'reason' FROM execution_logs l JOIN dag_nodes n ON n.id = l.node_id "
            "WHERE l.job_id = :j AND n.node_key = :k AND (l.message LIKE '%-> done' OR l.message LIKE '%-> failed') "
            "ORDER BY l.created_at DESC LIMIT 1"), {"j": job_id, "k": key})).scalar()
        found = parse(str(reason or ""))
        if not found:
            continue
        built_on = _ancestors(nodes, key)
        defects: dict[str, list[str]] = {}
        for up, what in found:
            if up in built_on and nodes[up]["status"] == "done" and what not in defects.get(up, []):
                defects.setdefault(up, []).append(what)
        if not defects:
            continue
        sig = signature(key, defects)
        if sig in answered:
            continue
        return {"node_key": key, "title": str(node.get("title") or ""), "defects": defects, "sig": sig}
    return None


def frame(q: dict) -> dict:
    """The fixed question for ``q`` (from `open_question`)."""
    ups = sorted(q["defects"])
    lines = [f"{q['node_key']} (\"{q['title']}\") was reviewed, and its reviewer found defects in the work of "
             f"{', '.join(ups)} that change what this job produces and that no code in {q['node_key']} can fix:", ""]
    for k in ups:
        lines += [f"{k}:"] + [f"  - {w}" for w in q["defects"][k]]
    lines += ["", f"{SEND_BACK}: {', '.join(ups)} and the finished work built on {'them' if len(ups) > 1 else 'it'} "
                  f"(including {q['node_key']}) are redone, each with its own defects as your review; your note, "
                  "if any, is added to each.",
              f"{KEEP_GOING}: nothing is redone; this finding is not asked about again."]
    return {
        "question": f"Send {', '.join(ups)} back with the defects {q['node_key']}'s reviewer found?",
        "detail": "\n".join(lines),
        "options": [{"label": SEND_BACK, "fit": "", "tradeoff": "", "sends_back": True},
                    {"label": KEEP_GOING, "fit": "", "tradeoff": ""}],
        "suggested": "", "why": "", "framed": True, "fixed": True,
        "kind": KIND, "defects": q["defects"], "sig": q["sig"],
    }


async def pause_if_any(job_id: str) -> Optional[dict]:
    """Park the job on the first open question (`open_question`); the SSE payload, or None."""
    from app.database import async_session
    from app.modules import decision_pause
    if not decision_pause.enabled():
        return None
    try:
        async with async_session() as db:
            q = await open_question(db, job_id)
            if q is None:
                return None
            node = {"node_key": q["node_key"], "title": f"Send {', '.join(sorted(q['defects']))} back?",
                    "description": "", "prompt_template": "", "depends_on": sorted(q["defects"]), "tool": ""}
            parked = await decision_pause.park_awaiting_decision(db, job_id, node, frame(q))
    except Exception as exc:          # the look-up failing must not sink the run -- loud, as _pause_for_decision's own
        logger.error("upstream_defects_check_failed job=%s err=%r", job_id, exc)
        return None
    if parked:
        logger.warning("upstream_defects_asked job=%s node=%s upstream=%s sig=%s", job_id, q["node_key"],
                       sorted(q["defects"]), q["sig"])
    return parked


def review_note(defects: list[str], finder: str, note: str) -> str:
    said = "; ".join(defects)
    return (f"{finder}'s reviewer found in this step's work, and no code in {finder} can fix: {said}. Fix these in "
            "this step's output and keep everything else as it is." + (f" {note.strip()}" if (note or "").strip() else ""))


async def resolve(db: AsyncSession, job_id: str, finder: str, waiting: dict, choice: str | None, note: str,
                  when: str) -> dict:
    """Act on the operator's answer: ``{"outcome": "sent_back"|"resolved", "entry", "detail"}`` or
    ``{"outcome": "bad_choice", ...}``. The caller writes the decision record and restarts the run."""
    from app.modules import decision_pause, node_editor, operator_ask
    picked = operator_ask.match_choice(choice or "", [SEND_BACK, KEEP_GOING])
    if picked is None and decision_pause._SEND_BACK_RE.search((choice or "")[:200]):
        picked = SEND_BACK
    if picked is None:
        return {"outcome": "bad_choice", "choices": [SEND_BACK, KEEP_GOING],
                "detail": f"choose {SEND_BACK} or {KEEP_GOING} (anything else goes in the note)"}
    defects = {str(k): [str(w) for w in v] for k, v in _as_dict(waiting.get("defects")).items()}
    md = _as_dict((await db.execute(text("SELECT metadata FROM jobs WHERE id = :j"), {"j": job_id})).scalar())
    answered = _as_dict(md.get("upstream_answered"))
    answered[str(waiting.get("sig") or "")] = {"choice": picked, "at": when, "node_key": finder}
    await db.execute(text("UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:p AS jsonb) "
                          "WHERE id = :j"), {"j": job_id, "p": json.dumps({"upstream_answered": answered})})
    entry = {"by": "operator", "choice": picked, "note": (note or "").strip(), "at": when}
    if picked == KEEP_GOING:
        return {"outcome": "resolved", "entry": {**entry, "result": "kept"}, "detail": {}}
    nodes = await node_editor._load_nodes(db, job_id)
    by_key = {n["node_key"]: n for n in nodes}
    ups = [k for k in defects if k in by_key and by_key[k]["status"] == "done"]
    stale: set[str] = set(ups)
    for k in ups:
        stale |= node_editor._transitive_downstream(nodes, k)
    reopen = sorted((k for k in stale if by_key[k]["status"] in ("done", "failed")
                     and (by_key[k].get("node_type") or "") != "decision"),
                    key=lambda k: (by_key[k].get("execution_order") or 0, k))
    # the question is being answered: cleared first, so resetting the step it is parked on (the finder) does not
    # withdraw it as stale (§17.1639) and block the job
    await db.execute(text("UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) - 'awaiting_decision' "
                          "WHERE id = :j"), {"j": job_id})
    await node_editor._reset_keys(db, job_id, reopen, "operator:send_back")
    for k in ups:
        await decision_pause.add_review(db, job_id, k, review_note(defects[k], finder, note), when,
                                        of=OF.format(finder))
    logger.warning("upstream_defects_sent_back job=%s finder=%s upstream=%s reopened=%s", job_id, finder, ups, reopen)
    return {"outcome": "sent_back", "entry": {**entry, "result": "sent_back", "reopened": reopen},
            "detail": {"reopened": reopen}}
