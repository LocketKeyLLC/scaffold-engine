"""§17.2196 — when the operator says it can't be done, stop asking; offer to park the step.

Measured (session 613dd1df, T37, 2026-09-11): the operator said four times that the Spectrum app "only
gives you the option to fill out primary server and secondary server" and got "open http://192.168.50.1
in a browser" each time; about 25 turns went to a router that could not forward a port to the container.
Nothing noticed: the no-repeat gate (§17.882) matches only commands that FAILED and exempts local URLs,
and there was no way to set a step aside — ⏩ Skip was the only exit, and nothing offered it.

Two deterministic signals on the operator's own message, measured on all 511 live operator messages:

  * ``says_not_possible`` — "it only gives you the option…", "wouldn't allow me to port forward",
    "there is no option to…": 11 real hits, the T37 and ADD4 router loop among them;
  * ``repeats_itself`` — the same message (≥0.9 similar) already sent on this step: 9 real hits (T37's
    four, "please assist me in setting up the local runner" twice on T6, a correction repeated on ADD128).

When either fires, the reply is told so (the instruction the operator says they cannot follow must not
come back) and it carries the offer: reply **park this** to set the step aside with the reason and move
on; **unpark <step>** brings it back. Parking is the existing skip (the dependents may proceed) plus the
reason, kept on the step (`evidence_meta.parked`) and in its friction trail.
"""
from __future__ import annotations

import difflib
import re
from typing import Iterable, Optional

_NOT_POSSIBLE_RE = re.compile(
    r"(?ix)\b(?:"
    r"only\s+(?:gives?|has|have|lets?|allows?|shows?|offers?)\b"
    r"|(?:does\s*n[o']?t|did\s*n[o']?t|would\s*n[o']?t|won'?t|wo\s*n[o']?t|can\s*n?[o']?t|cannot|isn'?t|is\s+not)\s+"
    r"(?:allow|let|give|have\s+(?:an?\s+)?(?:option|setting|field|button)|offer|support|possible|available|an?\s+option)"
    r"|there\s+(?:is|'s)\s+no\s+(?:option|way|setting|place|field|button|menu)"
    r"|no\s+(?:option|way|setting)\s+(?:to|for)\b"
    r"|not\s+(?:possible|an?\s+option|available)\b"
    r"|(?:i|we)\s+(?:can'?t|cannot|can\s+not)\s+(?:do|find|access|change|set|reach|log\s*in)\b"
    r"|(?:i|we)\s+(?:do\s*n[o']?t|don'?t)\s+have\s+(?:access|the\s+option|that\s+option|permission)"
    r")")
#: a pasted shell prompt line: the message is evidence, and "does not have a value" is the program talking
_PROMPT_LINE_RE = re.compile(r"^\S[^\s@]*@\S[^\s:]*:[^\n]*[#$]", re.M)
#: the engine's own runner report rides in the operator's slot (§17.1446)
_OWN_REPORT_RE = re.compile(r"^\s*\[local-runner\]")
_PARK_RE = re.compile(r"(?i)^\s*(?:please\s+|ok(?:ay)?[,\s]+|yes[,\s]+)*park\s+(?:this|it|that|the\s+step|this\s+step)"
                      r"(?:\s+(?:step|one|for\s+now))*\s*(?:[.!]+\s*)?"
                      # §17.2204 — an optional reason after a separator ("park this — the router only lets me set
                      # DNS"); the ⋯ More → Park this step… dialog sends that shape. Without a separator a longer
                      # message is not a park request (it may be a question about parking).
                      r"(?:(?:—|–|-{1,2}|:|;|,\s*because|(?<=\s)because)\s*(?P<reason>\S(?:.{0,398}\S)?)\s*)?$", re.S)
_UNPARK_RE = re.compile(r"(?i)^\s*(?:please\s+)?(?:un-?park|resume)\s+(?:step\s+)?([A-Za-z]+\d+)\s*(?:[.!]+\s*)?$")

REPEAT_RATIO = 0.9


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


def _is_command(msg: str) -> bool:
    from app.modules import assist_policy
    m = (msg or "").strip()
    return bool(_PARK_RE.match(m) or _UNPARK_RE.match(m) or assist_policy.looks_like_add_step_request(m)
                or re.match(r"(?i)^\s*(?:confirm|skip|different approach|pause|resume|next)\s*(?:[.!]+\s*)?$", m))


def says_not_possible(msg: str) -> bool:
    m = msg or ""
    if len(m) > 600 or _PROMPT_LINE_RE.search(m) or _OWN_REPORT_RE.match(m):
        return False
    return bool(_NOT_POSSIBLE_RE.search(m))


def repeats_itself(msg: str, earlier: Iterable[str]) -> bool:
    m = _norm(msg)
    if not (15 <= len(m) <= 600) or _PROMPT_LINE_RE.search(msg or "") or _OWN_REPORT_RE.match(msg or "") \
            or _is_command(msg):
        return False
    return any(difflib.SequenceMatcher(None, m, _norm(e)).ratio() >= REPEAT_RATIO for e in earlier if e)


def is_park_request(msg: str) -> bool:
    return bool(_PARK_RE.match(msg or ""))


def park_reason(msg: str) -> Optional[str]:
    """§17.2204 — the reason given IN the park request ("park this — <reason>"), or None."""
    m = _PARK_RE.match(msg or "")
    r = (m.group("reason") or "").strip(" .!") if m else ""
    return r or None


def unpark_target(msg: str) -> Optional[str]:
    m = _UNPARK_RE.match(msg or "")
    return m.group(1).upper() if m else None


def signal(msg: str, earlier: Iterable[str]) -> Optional[dict]:
    """``{"kind": "repeat" | "not_possible", "quote": msg}`` or None. A repeat outranks: it is the
    stronger sign the engine did not hear the first time."""
    earlier = list(earlier)
    if repeats_itself(msg, earlier):
        return {"kind": "repeat", "quote": (msg or "").strip()[:400]}
    if says_not_possible(msg):
        return {"kind": "not_possible", "quote": (msg or "").strip()[:400]}
    return None


def engine_note(sig: dict) -> str:
    """The bracketed note appended to what the model reads (the §17.884 shape)."""
    said = ("has now said this MORE THAN ONCE — the previous answer did not help"
            if sig["kind"] == "repeat" else "says this cannot be done the way you described")
    return (f"\n\n[Engine note (§17.2196): the operator {said}: «{sig['quote'][:300]}». Do NOT repeat the "
            "instruction they say they cannot follow, or a variation of it. If there is a genuinely different "
            "route, give that. If what is needed depends on something outside the operator's control (an ISP "
            "router, a provider's app, a vendor), say so plainly in one line and stop.]")


def park_offer(node_key: str) -> str:
    return (f"⏸ **If this depends on something you can't change** (an ISP router, a provider's app), reply "
            f"**park this**: I'll set **{node_key}** aside with the reason and move on. It stays in your plan; "
            f"reply **unpark {node_key}** when it's unblocked.")


_FIRST_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.S)


def lead_action(reply: str) -> str:
    """The first thing a reply tells the operator to do: its first fenced block, else its first bold
    instruction. Normalised, for comparing two replies."""
    t = reply or ""
    # §17.3273 — only the FIRST ``` can start the match: when it fails, every later one fails too (its line
    # ends at the same or a later newline, and no ``` follows that newline). A plain search retried at each
    # of them, rescanning to the end every time (1.4 s on 50 kB of backticks).
    first = t.find("```")
    m = _FIRST_FENCE_RE.match(t, first) if first >= 0 else None
    if m and m.group(1).strip():
        return _norm(m.group(1))
    m = re.search(r"\*\*([^*]{6,200})\*\*", t)
    return _norm(m.group(1)) if m else ""


def with_offer(reply: str, *, node_key: str, previous_reply: Optional[str]) -> tuple[str, bool]:
    """The reply with the park offer: AFTER it normally, but LEADING it when the reply opens with the same
    action as the previous one on this step (the loop itself). Returns ``(text, repeated_lead)``."""
    offer = park_offer(node_key)
    a, b = lead_action(reply), lead_action(previous_reply or "")
    repeated = bool(a) and a == b
    if repeated:
        return ("⏸ **This opens with the same suggestion as my last reply.** "
                + offer.removeprefix("⏸ ") + "\n\n---\n" + reply.strip()), True
    return reply.rstrip() + "\n\n---\n" + offer, False
