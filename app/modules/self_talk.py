"""§17.3890 — a step's output does not open with the model talking to itself about its instructions.

Live (job 62bcf026 T15 "Validate deliverables coherence", 2026-12-27 17:25): refused once by §17.377 ("cite T11"),
the retry opened its report with "This is a validation node. I must produce a coverage-plus-verdicts report citing T11
inside MET/NOT MET/UNKNOWN claim lines, and also cite every other code-bearing upstream …" -- the model's reasoning
about the refusal, kept as the first paragraph of the step's result. §17.908's assist strip, for step outputs: FIRST
paragraph only, it must OPEN like that, structure (a heading, fence, list, table, quote) is never touched, and the
output is never emptied. Over the 1,040 stored step outputs it matches three -- each a validation report opening this
way (f00ea97f T27, 5b4880c0 API_CONGRESS_TRADES, 62bcf026 T15) -- and nothing else.

§17.3910 — or under its title. Live (62bcf026 T15 rerun, 2026-12-27 19:50): "## Cross-Artifact Consistency Check" then
"This is a validation node. The task asks whether …" -- the heading is structure, so the narration below it was kept.
A lone heading line that opens the output is set aside, the paragraph under it gets the same test, and the heading
stays. Over the 1,040 stored step outputs this shape matches that one report and nothing else.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger("scaffold")

_OPENER_RE = re.compile(
    r"^\s*(?:this\s+is\s+an?\s+(?:[\w-]+\s+){0,3}(?:node|step|task)\b"
    r"|i\s+(?:must|need\s+to|will|should|have\s+to|am\s+going\s+to)\s+(?:produce|write|output|generate|create|cite|"
    r"include|make|provide|return|give|re-?run|fix|add)\b"
    r"|let\s+me\s+(?:produce|write|output|generate|create|cite|start|begin|think|check|re-?read)\b"
    r"|(?:okay|ok|alright)[,.]\s+(?:i|let\s+me|so)\b)",
    re.IGNORECASE,
)
_STRUCTURE = ("#", "```", "-", "*", ">", "|", "1.")
_TITLE_RE = re.compile(r"\A\s*#{1,6}[ \t][^\n]*\n(?:[ \t]*\n)*")


def strip_self_talk(text: str, *, node_key: str = "") -> str:
    """``text`` without a leading paragraph in which the model narrates its own task; unchanged otherwise."""
    if not text or not text.strip():
        return text
    title = _TITLE_RE.match(text)
    if title:                                         # §17.3910 — the paragraph under an opening title
        body = text[title.end():]
        out = _strip_first(body, node_key=node_key)
        return text if out is body else title.group(0) + out
    return _strip_first(text, node_key=node_key)


def _strip_first(text: str, *, node_key: str) -> str:
    parts = re.split(r"(\n\s*\n)", text, maxsplit=1)
    first = parts[0].lstrip()
    if first.startswith(_STRUCTURE) or not _OPENER_RE.match(first):
        return text
    rest = "".join(parts[2:]) if len(parts) > 2 else ""
    if not rest.strip():
        return text                                   # the whole output: stripping would leave nothing
    logger.info("step_self_talk_stripped node=%s chars=%d first=%r", node_key, len(parts[0]), first[:120])
    return rest.lstrip()
