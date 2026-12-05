"""§17.2193 — a step with several goals keeps what each paste PROVED.

Measured (session 613dd1df, T37 "Validate entire build", 2026-09-11..17): 270
turns, 34 submits, 0 accepted. The step had about seven goals (firewall groups,
DNS, TLS, public HTTPS per service, Tailscale, GPU, control panel) and the
verifier judged every paste against all of them at once, remembering nothing:
a paste proving the GPU, then one proving the panel listens on 3001, each came
back "none of the step's deliverables".

The ledger, per step (``assist_steps.goal_ledger``):

  * ``goals`` — the step's goals, named ONCE by the judge on the first paste of
    a multi-goal step and then fixed, so later verdicts are given against the
    same list (a list the model re-derived every turn could never add up);
  * ``proven`` — goal → {proof, at}: a goal counts as proven only when the judge
    quotes the paste line that shows it AND that quote is really in the paste
    (checked here, deterministically — a model's "proven" alone is not proof);
  * ``fp`` — the step text the goals were named from. A re-plan that rewrites
    the step changes it, and the stale ledger is ignored.

A goal THIS paste shows broken leaves ``proven``. When every goal is proven
across the pastes, a verdict of incomplete/unclear becomes succeeded; a
'failed' verdict is never overridden (it is a failure signal in this paste).

Pure functions only; the read and the write live in ``assist_agent``.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Optional

#: a list longer than this is not a step's goals, it is a transcript
MAX_GOALS = 12
#: shorter than this, a "quote" matches anything
_MIN_PROOF = 6


def fingerprint(title: str, task_prompt: str) -> str:
    return hashlib.sha256(f"{title or ''}\n{task_prompt or ''}".encode("utf-8")).hexdigest()[:16]


def current(ledger: Optional[dict], *, title: str, task_prompt: str) -> Optional[dict]:
    """The ledger if it still describes this step's text, else None."""
    if not isinstance(ledger, dict) or not ledger.get("goals"):
        return None
    if ledger.get("fp") != fingerprint(title, task_prompt):
        return None
    return ledger


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


def _key(goal: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (goal or "").lower()).strip()


def proof_in_paste(proof: str, evidence: str) -> bool:
    """The quote is really in the paste, modulo whitespace and case. Each line of a multi-line quote
    must be present (a judge may join lines the terminal printed apart)."""
    p = _norm(proof).strip("`'\" ")
    if len(p) < _MIN_PROOF:
        return False
    ev = _norm(evidence)
    if p in ev:
        return True
    parts = [_norm(x).strip("`'\" ") for x in re.split(r"\n|\s\|\s|\s…\s|\.\.\.", proof or "")]
    parts = [x for x in parts if len(x) >= _MIN_PROOF]
    return bool(parts) and all(x in ev for x in parts)


def prompt_block(ledger: Optional[dict]) -> str:
    """What the judge is told about the goals. With no ledger it is asked to NAME them."""
    if not ledger:
        return (
            "This step may have SEVERAL separate goals (things it must deliver or checks it must show "
            "passing). In `goals`, list each one ONCE, in a few words, and give each a status for THIS "
            "paste: 'proven' only when this paste shows it done — and then quote, in `proof`, the exact "
            "line(s) of the paste that show it; 'failed' when this paste shows it broken; 'not_shown' "
            "otherwise. A step with a single goal gets a single entry.")
    proven = ledger.get("proven") or {}
    lines = []
    for g in ledger["goals"]:
        mark = "already proven by an earlier paste" if _key(g) in proven else "not yet proven"
        lines.append(f"- {g} — {mark}")
    return (
        "This step's goals (fixed — use these exact names in `goals`):\n" + "\n".join(lines) + "\n"
        "Give EVERY goal a status for THIS paste: 'proven' only when this paste shows it — quote the exact "
        "line(s) in `proof`; 'failed' when this paste shows it broken; 'not_shown' otherwise. A goal "
        "proven by an earlier paste does not need to be shown again. Judge `outcome` on the whole step: "
        "'succeeded' when every goal is now proven (earlier pastes included).")


def merge(ledger: Optional[dict], judged: list, *, evidence: str, title: str, task_prompt: str,
          now: Optional[datetime] = None) -> tuple[Optional[dict], dict]:
    """Fold one verdict's per-goal statuses into the ledger.

    Returns ``(ledger, stats)``: ledger None when the step has fewer than two goals (nothing to keep);
    stats carries ``proven_now``, ``failed_now``, ``unquoted`` (claimed proven, quote not in the paste)
    and ``all_proven``."""
    at = (now or datetime.now(timezone.utc)).isoformat()
    rows = [j for j in (judged or []) if isinstance(j, dict) and str(j.get("goal") or "").strip()]
    if ledger:
        goals = list(ledger["goals"])
    else:
        goals, seen = [], set()
        for j in rows:
            g = str(j["goal"]).strip()[:160]
            if _key(g) and _key(g) not in seen:
                seen.add(_key(g))
                goals.append(g)
        if len(goals) < 2 or len(goals) > MAX_GOALS:
            return None, {"proven_now": [], "failed_now": [], "unquoted": [], "all_proven": False}
    by_key = {_key(g): g for g in goals}
    proven = dict((ledger or {}).get("proven") or {})
    proven_now, failed_now, unquoted = [], [], []
    for j in rows:
        g = by_key.get(_key(str(j["goal"])))
        if not g:
            continue                                  # a goal not on the fixed list is ignored
        st = str(j.get("status") or "")
        if st == "proven":
            if proof_in_paste(str(j.get("proof") or ""), evidence):
                proven[_key(g)] = {"goal": g, "proof": str(j["proof"])[:300], "at": at}
                proven_now.append(g)
            else:
                unquoted.append(g)
        elif st == "failed":
            proven.pop(_key(g), None)
            failed_now.append(g)
    out = {"fp": fingerprint(title, task_prompt), "goals": goals, "proven": proven}
    return out, {"proven_now": proven_now, "failed_now": failed_now, "unquoted": unquoted,
                 "all_proven": all(_key(g) in proven for g in goals)}


def newly_proven(before: Optional[dict], proven_now: list) -> list:
    """§17.2200 — the goals THIS paste proved that no earlier paste had (a re-shown goal is not progress)."""
    had = set(((before or {}).get("proven") or {}).keys())
    return [g for g in (proven_now or []) if _key(g) not in had]


def missing(ledger: Optional[dict]) -> list:
    """§17.2200 — the step's goals not yet proven by any paste."""
    if not ledger:
        return []
    proven = ledger.get("proven") or {}
    return [g for g in ledger.get("goals") or [] if _key(g) not in proven]


def progress_line(ledger: Optional[dict]) -> str:
    """One line for the operator: what is proven, what is left. Empty without a ledger."""
    if not ledger:
        return ""
    proven = ledger.get("proven") or {}
    done = [g for g in ledger["goals"] if _key(g) in proven]
    left = [g for g in ledger["goals"] if _key(g) not in proven]
    if not done:
        return f"Still to show: {'; '.join(left)}."
    return (f"Proven so far ({len(done)} of {len(ledger['goals'])}): {'; '.join(done)}. "
            f"Still to show: {'; '.join(left) or 'nothing'}.")
