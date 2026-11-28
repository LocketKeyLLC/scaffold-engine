"""§17.1366 — a step that failed before is drafted with what failed and why.

ADD132 drafted **seven** times on 2026-10-04, and the seventh rediscovered
ground the second had already covered. The run on attempt six did most of the
work — `qBittorrent login: Ok.`, the credentials written into `[Preferences]`
and verified on the machine — and then failed loudly (`--fail-with-body`, exit
22) on Radarr's API:

    'Config Contract' must not be empty.
    'Priority' must be between 1 and 50. You entered 0.

The engine then diagnosed it, correctly and in detail: *"it sent an incomplete
payload … the correct move is to update the existing client … sends the full
existing client object back with PUT, so configContract and priority stay
intact."*

And the next draft was made blind to all of it. From `llm_traces`:

    23:24:45   51,271 chars   "Config Contract" present   <- diagnose_failure
    23:25:21   51,271 chars   "Config Contract" present   <- diagnose_failure
    23:25:46   10,834 chars   absent                      <- the DRAFTER
    23:27:40   17,106 chars   absent                      <- the drafter again

The redraft added `priority: 1` — half of one error, carried by luck through the
operator-facing text — and still omitted `configContract`.

`POST /nodes/{job}/{key}/reset` is the documented way to give a supervised step
another attempt (§17.1284), and it NULLs `output_text` and
`last_verification_reason`. It audits the pre-image first, so the whole report
survives in `dag_node_edits.before` — 11,465 bytes of it for ADD132, containing
the error and the diagnosis — read by nobody.

So the engine produced the knowledge, stored it, and threw it away at the moment
it was needed: the same shape as §17.1363 (a reading whose scope was recorded and
never consumed), one layer up.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

from sqlalchemy import text

logger = logging.getLogger("scaffold")

#: the sections worth carrying: what actually ran and what the engine concluded.
#: NOT "👉 Do this next", which is the operator-facing paste and the bulk of the
#: report.
_WANTED = ("Executed on", "What went wrong", "Diagnosis", "Fix")
#: per-section cap, so a retry's context does not crowd out the step itself
_SECTION_CHARS = 1400
_TOTAL_CHARS = 3600


def _sections(report: str) -> list:
    """``[(heading, body)]`` for the `## …` sections of a run report."""
    out: list = []
    parts = re.split(r"^##\s+(.+?)\s*$", str(report or ""), flags=re.M)
    for i in range(1, len(parts) - 1, 2):
        out.append((parts[i].strip(), parts[i + 1].strip()))
    return out


#: §17.1717 — a script the engine SUGGESTED in its diagnosis was never run: it is not carried as a template
_FENCE_RE = re.compile(r"^```[^\n]*\n.*?(?:^```[ \t]*$|\Z)", re.M | re.S)
_NOT_CARRIED = ("[a script the engine suggested here -- never run, never checked against this step's rules -- "
                "is not carried; write the step's own draft]")


def _without_suggested_scripts(head: str, body: str) -> str:
    """§17.1717 — live (job e5e22b92 HI1, 2026-10-21): the first attempt crashed reading Sonarr's history; the
    engine's diagnosis blamed the wrong line and its `## Fix` held a whole script -- no `X-Api-Key`, the tvdbId as
    Sonarr's series id. The redraft copied that script and failed at its first call (401). What RAN (`Executed on`)
    is the machine's answer and is kept whole; the diagnosis' prose is kept; its suggested code is not."""
    if "executed on" in head.lower():
        return body
    return _FENCE_RE.sub(_NOT_CARRIED, body)


def what_failed(report: str) -> str:
    """The decisive part of a previous attempt's report, for the drafter."""
    kept: list = []
    for head, body in _sections(report):
        if not any(w.lower() in head.lower() for w in _WANTED):
            continue
        body = _without_suggested_scripts(head, body)
        if not body:
            continue
        kept.append(f"### {head}\n{body[:_SECTION_CHARS]}")
    if not kept:
        return ""
    return "\n\n".join(kept)[:_TOTAL_CHARS]


async def previous_attempt(db, job_id: str, node_key: str) -> str:
    """What this step produced last time, or ``""``."""
    reports = await every_attempt(db, job_id, node_key, limit=1)
    return reports[0] if reports else ""


async def every_attempt(db, job_id: str, node_key: str, limit: int = 6) -> list:
    """This step's reports, newest first — the row's own, then the reset pre-images.

    §17.1371 — carrying only the LATEST one is why ADD132 oscillated. Live,
    2026-10-05, two consecutive runs of the same step:

        run A  'Config Contract' must not be empty.   (it had `priority`)
        run B  'Priority' must be between 1 and 50. You entered 0.   (it had `configContract`)

    Each draft read one failure, fixed exactly that, and dropped the field the
    previous draft had got right. A fix loop that trades one defect for another is
    not converging, and the engine had every attempt on disk the whole time:
    `reset` NULLs `output_text` after auditing it, so each failure survives in
    `dag_node_edits.before`.
    """
    out: list = []
    try:
        row = (await db.execute(
            text("SELECT output_text FROM dag_nodes WHERE job_id = :j AND node_key = :k"),
            {"j": job_id, "k": node_key})).scalar()
        if str(row or "").strip():
            out.append(str(row))
        pres = (await db.execute(
            text("SELECT before->>'output_text' FROM dag_node_edits "
                 " WHERE job_id = :j AND node_key = :k AND op = 'reset' "
                 "   AND length(coalesce(before->>'output_text','')) > 200 "
                 " ORDER BY created_at DESC, id DESC LIMIT :n"),   # §17.2078 — a tie: the later row
            {"j": job_id, "k": node_key, "n": max(1, limit)})).scalars().all()
        for pre in pres:
            if str(pre or "").strip():
                out.append(str(pre))
    except Exception as exc:
        logger.warning("previous_attempt_failed job=%s node=%s err=%r", job_id, node_key, exc)
    return out[:max(1, limit)]


#: §17.1371 — the machine's own words for why an attempt failed. Two different
#: ones mean two different defects, and a draft must fix BOTH.
_ERROR_LINE_RE = re.compile(
    r"^.*(?:\\u0027|['\"])(?P<what>[A-Z][A-Za-z ]{2,40})(?:\\u0027|['\"])\s*(?P<says>"
    r"must not be empty|must be between[^\n\"]{0,40}|is required|is invalid)", re.M)


def failures_in(reports: list) -> list:
    """Every DISTINCT complaint the machine made, across every attempt."""
    seen: dict = {}
    for rep in reports or []:
        for m in _ERROR_LINE_RE.finditer(str(rep or "")):
            key = m.group("what").strip()
            if key not in seen:
                seen[key] = f"`{key}` {m.group('says').strip()}"
    return list(seen.values())


async def carry_forward(db, job_id: str, node_key: str, reading=None) -> str:
    """The block the drafter gets about this step's attempts, or ``""``."""
    reports = await every_attempt(db, job_id, node_key)
    body = what_failed(reports[0] if reports else "")
    # §17.1371 — EVERY distinct complaint, not just the latest report's. ADD132
    # fixed `configContract` and dropped `priority`, because the draft before it
    # had failed on `priority` and that report was no longer in front of it.
    every = failures_in(reports)
    if not body and not every:
        return ""
    if reading is not None:
        reading.note(f"{node_key}'s previous attempts",
                     f"{len(reports)} report(s), {len(every)} distinct complaint(s) from the machine")
    # §17.1717 — the diagnosis is the engine's GUESS: live (HI1) it named the wrong line, and "differ in the way the
    # diagnosis says" made its suggested script the draft
    head = ("THIS STEP HAS BEEN TRIED BEFORE AND FAILED. What ran, what the machine answered, and the "
            "engine's own reading of it are below. Do not repeat the attempt that failed. The machine's answer "
            "(the error line in what ran) is the evidence; the diagnosis is the engine's own reading of it and can be "
            "wrong -- check it against that error line before following it, and keep to this step's own rules and "
            "API shapes (the diagnosis' suggested commands were never run and are not carried). Anything the last "
            "attempt got RIGHT (a value written, a service restarted, a login proved) is already done and must not "
            "be undone.")
    if len(every) > 1:
        head += ("\n\nEVERY COMPLAINT THE MACHINE HAS MADE ABOUT THIS STEP, ACROSS ALL ATTEMPTS — your "
                 "draft must satisfy ALL of them at once. Fixing the newest one and dropping what an "
                 "earlier draft already got right is how this step has been failing:\n"
                 + "\n".join(f"  - {e}" for e in every))
    elif every:
        head += "\n\nWhat the machine complained about: " + every[0]
    return head + "\n\n" + body
