"""§17.1766 — a plan for code that extends the engine is complete: every module is tested where it is written, no
module takes an engine module's name, and one step wires the parts into the engine.

Live (job 2772acae, 28 steps): the plan wrote nineteen modules and nothing that joins them. No step registered the
daily run, mounted the dashboard, consumed the order stream or called ingest → propose → approve → execute in order
(a read-only review found no call sites at all); the one test step (T22) came last, depended on fourteen modules,
and failed three times on bugs in all of them at once; and T12 was planned as `kill_switch.py`, the engine's own VPN
kill switch. Each is a property of the plan, checkable before a step runs, so it is completed deterministically here
(the step texts gain what they lack, a missing step is added) rather than asked of the planner model again.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from app.modules.engine_source import module_index

logger = logging.getLogger("scaffold")

_MODULE_RE = re.compile(r"`?\b([a-z_][a-z0-9_]*)\.py\b`?")
_TEST_RE = re.compile(r"^(?:test_\w+|\w+_test|conftest)$")
_WIRING_RE = re.compile(r"\bapp/main\.py\b|\binclude_router\b|\bget_scheduler\b|\bon startup\b|\blifespan\b|"
                        r"\bwire[sd]?\b.{0,40}\b(?:engine|lab|modules?|together)\b|\bentry (?:point|function)\b", re.I)
#: the step that ASKS (not the ones that act on, record or show an approval)
_ASKS_APPROVAL_RE = re.compile(r"approve-before-run|\b(?:request|ask(?:s|ing)?\s+for|seek|get)\w*\s+(?:\w+\s+){0,3}"
                               r"(?:operator\s+)?approv|\bapproval (?:step|gate|request|prompt|flow)\b|\b(?:request|ask_for|get)_approval\b"
                               r"|\bfor (?:the )?(?:operator(?:'s)? )?approval\b",
                               re.I)
_STOP = {"implement", "build", "create", "add", "write", "the", "a", "an", "lab", "engine", "scaffold", "research"}


def _text(t: dict) -> str:
    return " ".join(str(t.get(k) or "") for k in ("name", "notes", "description"))


def _module_of(t: dict) -> str | None:
    """The module a CodeGen task writes: the first non-test `x.py` its text names."""
    if str(t.get("tool") or "").lower() != "codegen" or str(t.get("notes") or "").startswith(_STATIC_LEAD):
        return None                                   # §17.1985 — a static file names no module of its own
    for m in _MODULE_RE.finditer(_text(t)):
        if not _TEST_RE.match(m.group(1)):
            return m.group(1)
    return None


_VERB_RE = re.compile(r"^\s*(?:implement|configure|ingest|store|acquire|build|determine|create|add|write|define|"
                      r"design|make|set\s*up|compute|fetch|track|generate|record|run|load)\s+", re.I)
_LLM_WORK_RE = re.compile(r"^\s*(?:document|write\s+(?:the\s+)?(?:docs|readme|documentation|lab documentation)|design|"
                          r"decide|research|review|summari[sz]e|choose|plan|outline|draft\s+the\s+(?:docs|readme))\b", re.I)
_RUNTIME_VERB_RE = re.compile(r"^\s*(?:generate|produce|compute|calculate|score|rank|propose|run|send|place|fetch|"
                              r"ingest|record|store|reconcile|track|monitor|execute|classify|extract)\b", re.I)
_BLOCKS_RE = re.compile(r"[^.]*\b(?:blocks?|waits?|polls?)\b(?:\s+\w+){0,3}\s+(?:until|for)\b[^.]*\b(?:approv|reject|answer|decision)\w*[^.]*\.?",
                        re.I)
_CHECK_STEP_RE = re.compile(r"^\s*(?:verify|validate|check|ensure|confirm|assert|prove)\b\s*", re.I)
_MIGRATION_STEP_RE = re.compile(r"\bmigration\b", re.I)
_RUN_TESTS_RE = re.compile(r"\b(?:run|execute|runs|executes)\b.{0,30}\b(?:tests?|test suite|pytest)\b|\bpytest\b", re.I)
_STORE_SECRET_RE = re.compile(r"\b(?:store|save|add|put|integrate|set)\b.{0,60}\b(?:keys?|secrets?|credentials?|tokens?)\b",
                              re.I)
_SCHEMA_WORDS_RE = re.compile(r"\b(?:migration|ddl|schema)\b", re.I)
_APPLY_DDL_RE = re.compile(r"\b(?:run|runs|apply|applies|execute|executes)\b.{0,30}\b(?:ddl|schema|migrations?|create table)\b",
                           re.I)
_DDL_RE = re.compile(r"\bDDL\b|\bCREATE\s+TABLE\b|\bALTER\s+TABLE\b|\bcreate\s+(?:the\s+)?(?:\w+\s+){0,3}tables?\b", re.I)
_TESTS_STEP_RE = re.compile(r"\b(?:write|add|implement|build)\b.{0,40}\btests?\b|\btest suite\b", re.I)
_TESTS_WORD_RE = re.compile(r"\b(?:tests?|suite)\b", re.I)
_MIGRATION_RE = re.compile(r"\b(?:alembic|migration|(?:postgres|database|db|audit)\s+schema|create\s+tables?)\b", re.I)
_ARTICLES = {"a", "an", "the", "of", "for", "and", "to", "with", "via", "from", "into", "on", "in"}


def _slug(title: str) -> str:
    """`Implement audit trail writes` → `audit_trail_writes` (at most four words)."""
    words = [w for w in re.findall(r"[a-z0-9]+", _VERB_RE.sub("", title).lower()) if w not in _ARTICLES]
    return "_".join(words[:4]) or "step"


def prefix_for(brief: dict | None) -> str:
    """A short word from the brief's title for the job's own module names (`paper` for "Paper-trading …")."""
    title = str((brief or {}).get("title") or "")
    for w in re.findall(r"[A-Za-z]{4,}", title):
        if w.lower() not in _STOP:
            return w.lower()
    return "job"


#: §17.1985 — an engine file the brief names by its path ("routes in app/modules/paper_wire_engine_entry_module.py")
_ENGINE_PATH_RE = re.compile(r"\bapp/modules/([a-z_][a-z0-9_]*)\.py\b")


def extended_modules(brief: dict | None) -> set[str]:
    """§17.1985 — the engine modules a brief names by path: what the job extends in place (the caller keeps those
    that are the engine's own)."""
    b = brief if isinstance(brief, dict) else {}
    parts = [b.get("description"), *(b.get("goals") or []), *(b.get("inputs_available") or []),
             *(b.get("constraints") or [])]
    return {m.group(1) for p in parts if p for m in _ENGINE_PATH_RE.finditer(str(p))}


#: §17.1799 — "entry points for A, B, C" in a step's text
_ENTRY_POINTS_RE = re.compile(r"\bentry points? for ([^.;:`]+)", re.I)


def _stem(item: str) -> str:
    """The word that names an entry point (`dashboard` of "operator dashboard"); its first 6 letters match a step."""
    words = [w for w in re.findall(r"[a-z]+", item.lower()) if len(w) > 3 and w not in ("daily", "batch", "operator")]
    return words[-1][:6] if words else ""


#: §17.1797 — the per-module test sentence written before §17.1783 (no database; `async_session` mocked)
_STALE_TESTS_RE = re.compile(r"In this same step also write `tests/test_(\w+)\.py`:[^`]*(?:`[^`]*`[^`]*)*?with no network, "
                             r"database or secrets\.")


def _tests_note(mod: str) -> str:
    return (f"In this same step also write `tests/test_{mod}.py`: pytest tests of what `{mod}.py` must do (its "  # noqa: S608 — prompt text, not SQL
            "rules, its edge cases, its failure paths). They run before the step passes, with no network or secrets; "
            "`async_session` is a scratch database with this job's tables, so SQL is tested for real (each test starts "
            "with them empty and inserts the rows it needs; never DELETE from them yourself -- an append-only table "
            "refuses it); HTTP clients and model calls are mocked.")


def _carried_prefix(carried: list[str]) -> str | None:
    """§17.1814 — the word the earlier job's modules start with (`paper` for `paper_order_executor`, …)."""
    heads = [m.split("_", 1)[0] for m in carried if "_" in m]
    return max(sorted(set(heads)), key=heads.count) if heads else None


_EDITS_RE = r"\b(?:edit|fix|change|update|modify|correct|repair|extend)\w*\s+(?:the\s+|existing\s+|in\s+)*`?"


def _carried_own(t: dict, carried: list[str]) -> str | None:
    """§17.1814 — the earlier job's module this step changes: its title names it ("Fix SPY benchmark tracker"), or
    its text says to edit it ("Edit paper_order_executor in place"). A module it only USES is not its own."""
    from app.modules.engine_source import _names_module
    mod = _module_of(t)
    if mod in carried:                                # §17.1818 — the module it is given is the earlier job's
        return mod
    title = str(t.get("name") or "").lower()
    for leaf in carried:
        if _names_module(leaf, title, set(re.findall(r"[a-z0-9]+", title))):
            return leaf
    for leaf in carried:
        if re.search(_EDITS_RE + re.escape(leaf) + r"\b", _text(t), re.I):
            return leaf
    return None


#: §17.1818 — a step that reads the earlier job's code and reports on it
_REVIEW_STEP_RE = re.compile(r"^\s*(?:audit|review|inspect|examine|analy[sz]e|assess|inventory|read)\b", re.I)
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
_MET_RE = re.compile(r"\*{0,2}\bMET\b\*{0,2}")
_NOT_MET_RE = re.compile(r"\bNOT\s+MET\b|\bUNKNOWN\b")
#: §17.1928 — a verdict the documentation as read cannot give: a question for the research, not a defect
_UNVERIFIED_VERDICT_RE = re.compile(r"^\W*(?:UNVERIFIED|UNKNOWN)\b")
_UNVERIFIED_RE = re.compile(r"\bunverified\b|\bnot\s+verified\b|\bcannot\s+be\s+verified\b"
                            r"|\bno\s+(?:retrieved\s+)?source\s+(?:states|documents|lists|shows|gives|names)\b"
                            r"|\b(?:does|do)\s+not\s+(?:state|list|document|mention|print|show|give)\b"
                            r"|\bare\s+not\s+(?:listed|printed|stated|documented)\b", re.I)
#: §17.1928 — a NOT MET that says the code agrees: no finding and no question
_AGREES_RE = re.compile(r"\bno\s+disagreement\b|\bagrees\s+with\s+the\s+(?:research|documentation)\b", re.I)
_VERDICT_RE = re.compile(r"\b(?:NOT\s+MET|MET|UNKNOWN|UNVERIFIED)\b")
_DISAGREES_RE = re.compile(r"\bdisagree|\bcontradict|\bdiffers?\b|\bdifferent\b|\bwrong\b|\bincorrect\b"
                           r"|\binstead\s+of\b|\brather\s+than\b|,\s*not\s+`", re.I)


def _is_unverified(body: str) -> bool:
    """§17.1928 — a review line that holds the code to nothing the documentation says: an UNVERIFIED / UNKNOWN verdict,
    or a NOT MET whose own text says only that no source states it (and names no disagreement). Live (5b4880c0
    API_ALPACA_AUDIT, 2026-11-05): 11 of 13 NOT MET lines were "No retrieved source states the REST order-request
    parameter names ... Unverified." -- and one "matches the research's [3] ... No disagreement" -- each a fix step's
    finding; no code change can verify a field name, and the verifier refused every passing attempt as a no-op."""
    lead = re.sub(r"^[\W_]*", "", body)
    if _UNVERIFIED_VERDICT_RE.match(lead):
        return True
    return bool(_NOT_MET_RE.search(body) and _UNVERIFIED_RE.search(body) and not _DISAGREES_RE.search(body))


def review_findings(output: str, carried: list[str], gaps: bool = False) -> dict[str, list[str]]:
    """§17.1818 — what a review step found in each of the earlier job's modules: every bullet whose subject (the first
    module it names) is one of them and that says something about it; a bare
    list of paths -- "the twelve untested modules" -- is an inventory, not a finding (five words or more beside the
    code; a bare path has none)."""
    found: dict[str, list[str]] = {}
    # §17.1928 — an audit that writes verdicts: a bullet with none is its inventory (`paper_order_executor (T2):
    # submits orders via …`), not a finding
    verdicts = sum(1 for ln in (output or "").splitlines() if _BULLET_RE.match(ln) and _VERDICT_RE.search(ln)) >= 2
    for line in (output or "").splitlines():
        m = _BULLET_RE.match(line)
        if not m:
            continue
        body = m.group(1).strip()
        hits = sorted(((mm.start(), leaf) for leaf in carried
                       for mm in [re.search(rf"\b{re.escape(leaf)}\b", body)] if mm), key=lambda x: x[0])
        if not hits:
            continue
        prose = re.sub(r"`[^`]*`", " ", body)
        if len(re.findall(r"[A-Za-z]{2,}", prose)) < 5:
            continue
        # §17.1912 — a verdict line that says the module holds is not a finding: the validation-coverage guard
        # (§17.377) has a review cite every code step it read on a MET / NOT MET / UNKNOWN line, so an audit that
        # finds a module sound still writes "MET — `paper_reddit_ingestion` (T6U7) …" (live, API_REDDIT_AUDIT a1)
        if _MET_RE.search(body) and not _NOT_MET_RE.search(body):
            continue
        if verdicts and not _VERDICT_RE.search(body) or _NOT_MET_RE.search(body) and _AGREES_RE.search(body):
            continue
        if _is_unverified(body) != gaps:                                   # §17.1928 a question, not a defect
            continue
        found.setdefault(hits[0][1], []).append(body)
    return found


def review_gaps(output: str, carried: list[str]) -> dict[str, list[str]]:
    """§17.1928 — what a review could not verify in each module, for want of a source (`_is_unverified`)."""
    return review_findings(output, carried, gaps=True)


_FIX_TITLE_RE = re.compile(r"^Fix (\S+) \(review (\S+) findings\)$")
_FIX_BLOCK_RE = re.compile(r"(?:Fix|Also fix) what review step (\S+) found in it:\n((?:- [^\n]*\n)*)")


def _restate_open_fixes(tasks: list[dict], key: str, now: dict[str, list[str]]) -> list[str]:
    """§17.1928 — every open fix step holds what review `key` finds in its module as the review reads NOW: its block
    of that review's findings is rewritten (an unverified line is no finding, `_is_unverified`), and a fix step left
    with no finding of any review is skipped. Live (5b4880c0 API_ALPACA_AUDITF1, 2026-11-05): every finding was an
    "Unverified." line; four attempts passed the sandbox and the verifier refused each as a no-op against them."""
    changes: list[str] = []
    for t in tasks:
        fm = _FIX_TITLE_RE.match(str(t.get("name") or ""))
        dropped = t.get("status") == "skipped" and (t.get("tool_config") or {}).get("dropped_by_review")
        if not fm or (t.get("status", "pending") not in ("pending", "failed") and not dropped):
            continue
        leaf, notes = fm.group(1), str(t.get("notes") or "")
        lines = now.get(leaf, [])

        def _one(m: re.Match, *, lines: list[str] = lines) -> str:
            if m.group(1) != key:
                return m.group(0)
            if not lines:
                return "" if m.group(0).startswith("Also") else m.group(0).split("\n", 1)[0] + "\n"
            return m.group(0).split("\n", 1)[0] + "\n" + "".join(f"- {ln}\n" for ln in lines)

        new = _FIX_BLOCK_RE.sub(_one, notes)
        left = any(b.group(2).strip() for b in _FIX_BLOCK_RE.finditer(new))
        if dropped and left:                                        # the review found something again: reopened
            t["status"] = "pending"
            t["tool_config"] = {k: v for k, v in (t.get("tool_config") or {}).items() if k != "dropped_by_review"}
            t["notes"] = new
            changes.append(f"review_fix_reopened: {t['id']} -- {key} finds `{leaf}.py` wanting again")
            continue
        if new == notes or dropped:
            continue
        t["notes"] = new
        if not left:
            t["status"] = "skipped"
            t["tool_config"] = {**(t.get("tool_config") or {}), "dropped_by_review": key}
            changes.append(f"review_fix_dropped: {t['id']} -- no review finds anything left to fix in `{leaf}.py`")
        else:
            changes.append(f"review_fix_restated: {t['id']} holds what {key} finds in `{leaf}.py` now")
    return changes


#: §17.1928 — what the research step is asked again, the audit's open questions after it
_GAPS_NOTE = ("\n\nThe audit {audit} could not verify these against the pages read -- answer each from the {api}'s "
              "reference pages (each endpoint's own page: its parameters, its response fields and their nesting), "
              "quoting the page and citing its URL, or say plainly that the documentation does not state it:\n")


def ask_research_gaps(tasks: list[dict], reviews: dict[str, str], names: list[str]) -> tuple[list[str], list[str]]:
    """§17.1928 — an API audit that could not verify what the code relies on (its UNVERIFIED lines) sends the questions
    back to its research step, ONCE (§17.1948: again when the engine has pages for the API it has not read): the
    research step's text takes them and the two are read again (the keys
    returned, to reset); the fix steps wait on the audit. The engine's research component answers what a source does
    not yet say -- never a code step guessing at it. Live (5b4880c0, 2026-11-05): the Alpaca research had read the
    paper-trading, auth and streaming pages; 11 of the audit's 13 findings were "no retrieved source states" the order
    fields, the bars endpoint or the data host -- all documented on the reference pages it never read."""
    changes: list[str] = []
    reset: list[str] = []
    by_id = {str(t["id"]): t for t in tasks}
    for key, output in reviews.items():
        m = re.match(r"^(API_\w+)_AUDIT$", key)
        research = by_id.get(m.group(1)) if m else None
        if research is None:
            continue
        known = next((a for a in _KNOWN_APIS if f"API_{a['key']}" == str(research["id"])), None)
        had = list((research.get("tool_config") or {}).get("urls") or [])
        # §17.1948 — asked once; again only when the engine knows pages for this API the research has not read
        # (seeds added since, §17.1947). Live (5b4880c0): the SEC, Reddit and FINRA audits kept their UNVERIFIED lines
        # after the one ask, every page that could answer them unknown to the engine at the time
        unread = [u for u in (known.get("docs") or [])] if known else []
        unread = [u for u in unread if u not in had]
        if (research.get("tool_config") or {}).get("gaps_asked") and not unread:
            continue
        gaps = [ln for lines in review_gaps(output, names).values() for ln in lines]
        if not gaps:
            continue
        api = re.sub(r"^Research the (.+?) as its documentation states it$", r"\1", str(research.get("name") or ""))
        research["tool_config"] = {**(research.get("tool_config") or {}),
                                   **({"urls": had + [u for u in known.get("docs") or [] if u not in had]} if known else {})}
        research["notes"] = (str(research.get("notes") or "").rstrip() + _GAPS_NOTE.format(audit=key, api=api)
                             + "".join(f"- {ln}\n" for ln in gaps))
        research["tool_config"] = {**(research.get("tool_config") or {}), "gaps_asked": key}
        reset += [str(research["id"]), key]
        changes.append(f"research_gaps_asked: {research['id']} reads again for {len(gaps)} question(s) {key} "
                       "could not verify; the audit reads it again")
    return changes, reset


def add_review_fixes(tasks: list[dict], reviews: dict[str, str], carried: list[str],
                     own: list[str] | None = None, reviewed_at: dict | None = None) -> list[str]:
    """§17.1818 — each module of the earlier job a review step found defects in, and no step fixes, gets a fix step
    (that module, edited in place, with its tests); the code steps not yet run wait for the fixes. Live (follow-up
    5b4880c0): T1 "Audit existing paper modules" found `paper_trade_proposer` returning proposals with no `signal_id`
    and inserting rejected ones with NULL `signal_id` and quantity 0 -- both refused by the schema -- and nothing in the
    plan fixed it; T6, the daily batch built on it, failed nine attempts on those rows.

    §17.1908 — ``own``: this job's own modules, which an audit of the finished code (an API audit) finds defects in
    too; and a step that wrote a module BEFORE the review ran (one the review stands on) cannot have fixed what the
    review found in it -- only a step after it, or one already opened for this review, owns the finding."""
    changes: list[str] = []
    own = [m for m in own or [] if m not in carried]
    if not (carried or own) or not reviews:
        return changes
    names = [*carried, *own]
    existing = {t["id"] for t in tasks}
    fixes: list[str] = []
    for key, output in reviews.items():
        upstream = _upstream_of(tasks, key)
        at = (reviewed_at or {}).get(key)

        def _stale(t: dict, *, at=at) -> bool:
            # §17.1928 — a step that finished before this review's latest reading cannot have fixed what it finds now
            # (the review read again: its research asked again, or refreshed, §17.1908)
            return bool(at and t.get("status") == "done" and t.get("_done_at") and t["_done_at"] < at)
        owned = {m for t in tasks if str(t["id"]) not in upstream and str(t["id"]) != key and not _stale(t)
                 and (m := (_carried_own(t, carried) or (_module_of(t) if _module_of(t) in own else None)))}
        n = 0
        now = review_findings(output, names)
        changes += _restate_open_fixes(tasks, key, now)
        # §17.1928 — a step after this review that rewrote the module (not an open fix of a review) owns what the
        # review found in it: live (5b4880c0, the re-applied plan), T1's 10-25 finding of a placeholder price URL in
        # `paper_spy_benchmark_tracker` went to the open API_ALPACA_AUDITF5 though T5U4 had rewritten the module since
        rewrote = {m for t in tasks if str(t["id"]) not in upstream and str(t["id"]) != key and not _stale(t)
                   and not (_FIX_TITLE_RE.match(str(t.get("name") or "")) and t.get("status", "pending") in ("pending", "failed"))
                   and (m := (_carried_own(t, carried) or (_module_of(t) if _module_of(t) in own else None)))}
        for leaf, lines in now.items():
            if leaf in rewrote:
                continue
            if any(str(t.get("name") or "") == f"Fix {leaf} (review {key} findings)" and not _stale(t) for t in tasks):
                continue
            # §17.1908 — a module another review's fix step still has open takes these findings too (two API audits
            # finding the one client); a step that is not a review's fix keeps owning it as before
            open_fix = next((t for t in tasks if re.match(rf"^Fix {re.escape(leaf)} \(review \S+ findings\)$",
                                                             str(t.get("name") or ""))
                             and t.get("status", "pending") in ("pending", "failed")
                             and str(t["id"]) not in upstream), None)
            if open_fix is not None:
                marker = f"Also fix what review step {key} found in it:"
                if marker not in str(open_fix.get("notes") or ""):
                    open_fix["notes"] = (str(open_fix.get("notes") or "").rstrip() + f"\n{marker}\n"
                                         + "".join(f"- {ln}\n" for ln in lines))
                    open_fix["depends_on"] = list(dict.fromkeys([*(open_fix.get("depends_on") or []), key]))
                    changes.append(f"review_fix_extended: {open_fix['id']} also fixes what {key} found in `{leaf}.py`")
                continue
            if leaf in owned:
                continue
            n += 1
            fid = f"{key}F{n}"
            while fid in existing:
                n += 1
                fid = f"{key}F{n}"
            existing.add(fid)
            owned.add(leaf)
            tasks.append({"id": fid, "name": f"Fix {leaf} (review {key} findings)", "tool": "CodeGen",
                          "type": "action", "status": "pending", "depends_on": [key],
                          "notes": (f"Python module `{leaf}.py` -- "
                                    + ("the earlier job's module" if leaf in carried else "this job's module")
                                    + ": edit it in place (the whole "
                                    f"file, its public names kept). Fix what review step {key} found in it:\n"
                                    + "".join(f"- {ln}\n" for ln in lines) + _tests_note(leaf))})
            fixes.append(fid)
            changes.append(f"review_fix_added: {fid} fixes `{leaf}.py` ({len(lines)} finding(s) of {key})")
    if fixes:
        for t in tasks:
            if (t["id"] not in fixes and t.get("status", "pending") in ("pending", "failed")
                    and (str(t.get("tool") or "").lower() == "codegen"
                         or _DELIVER_QUESTION_RE.match(str(t.get("name") or "")))):     # §17.1908 — delivered fixed
                t["depends_on"] = list(dict.fromkeys([*(t.get("depends_on") or []), *fixes]))
    return changes


def complete_engine_plan(tasks: list[dict], brief: dict | None, carried: list[str] | None = None,
                         sources: dict[str, str] | None = None) -> list[str]:
    """Complete ``tasks`` in place; return what was changed, one line each (the plan's validator warnings).
    ``carried`` (§17.1814): the modules a job this one builds on finished -- a step that fixes one writes it in
    place, and the job's new modules take their prefix. ``sources`` (§17.1908): each finished module's code as it is
    now (`current_sources`), so an outside API the code calls is researched even when no step's text names it."""
    changes: list[str] = []
    engine_leaves = {m.rsplit(".", 1)[-1] for m in module_index() if m.startswith("app.modules.")}
    carried = list(carried or [])
    pre = _carried_prefix(carried) or prefix_for(brief)

    # 0a. §17.1768/1769/1771 — the engine's own tables are an Alembic revision, never DDL run by hand or by app code.
    #     Live (job 918b6274's re-plans): T3 [Shell] "Runs CREATE TABLE statements in the existing Postgres database";
    #     T3 [CodeGen] "Executable SQL migration implementing T2's schema"; and T2 [CodeGen] "Emit SQL DDL for tables …"
    #     with T3 [CodeGen] "Run the DDL against the existing Postgres" -- tables made at runtime from a module, which
    #     the engine's conventions forbid. A step that WRITES the schema becomes the revision; a step that only APPLIES
    #     it is dropped (the engine applies its revisions when it starts); a lone applier becomes the revision.
    from app.modules.engine_source import _latest_migration
    head = _latest_migration()
    num = int(head[:4]) + 1 if head[:4].isdigit() else 0
    schema = [t for t in tasks if str(t.get("tool") or "").lower() in ("shell", "codegen")
              and (_DDL_RE.search(_text(t)) or _MIGRATION_STEP_RE.search(_text(t)))
              and "alembic/versions/" not in _text(t) and not _CHECK_STEP_RE.match(str(t.get("name") or ""))
              # §17.1908 — a step already given its module is that module, whatever its findings say: live
              # (5b4880c0, re-applying the plan) T1F1 "Fix paper_p_l_calculator", whose finding quotes "Migration
              # 0010's `fill` table has no `ticker` column", was read as a schema step and made a revision
              and not str(t.get("notes") or "").startswith("Python module `")]
    appliers = [t for t in schema if _APPLY_DDL_RE.search(_text(t))]
    writers = [t for t in schema if t not in appliers]
    if appliers and not writers:
        writers = [appliers.pop(0)]
    for t in appliers:
        _drop(tasks, t)
        changes.append(f"ddl_apply_dropped: {t.get('id')} (the engine applies its Alembic revisions when it starts)")
    prev = head
    for t in writers:
        what = _SCHEMA_WORDS_RE.sub(" ", str(t.get("name") or "tables"))
        rev = f"{num:04d}_{pre}_{_slug(what)}"
        was = str(t.get("tool") or "")
        t["tool"] = "CodeGen"
        t["notes"] = (f"An Alembic revision `alembic/versions/{rev}.py` (revision = \"{rev}\", down_revision = "
                      f"\"{prev}\") creating these tables; the engine applies it when it starts -- no SQL is run by "
                      "hand or by app code. " + str(t.get("notes") or "").strip())
        changes.append(f"ddl_made_a_migration: {t.get('id')} is the Alembic revision {rev} (it was a {was} step)")
        prev, num = rev, num + 1

    # 0d. §17.1769 — a Shell step that runs this job's tests is the sandbox's work already (§17.1765 runs a test step's
    #     tests before it passes); live 918b6274 T29 [Shell] "Run integration tests: Execute test suite" would have run
    #     on the Proxmox host. It is dropped; what stood on it stands on what it stood on.
    for t in [t for t in tasks if str(t.get("tool") or "").lower() == "shell" and _RUN_TESTS_RE.search(_text(t))]:
        _drop(tasks, t)
        changes.append(f"test_run_dropped: {t.get('id')} (the engine-test sandbox runs the tests when their step passes)")

    # 0e. §17.1769 — a key only the operator holds is theirs to give, through the engine's secrets, once the code that
    #     reads it exists; live 918b6274 T4 [Shell] "Store paper-trading key in existing secrets store", first in the
    #     plan, would have blocked every step behind the runner. It becomes a question at the end.
    secret_steps = [t for t in tasks if str(t.get("tool") or "").lower() == "shell" and _STORE_SECRET_RE.search(_text(t))
                    and not _CHECK_STEP_RE.match(str(t.get("name") or ""))]
    for t in secret_steps:
        for u in tasks:
            # §17.1902 — code steps stop waiting on the keys (the sandbox has no secrets, and the code exists before
            # the keys do); a step that CHECKS what the keys make happen keeps waiting. Live (5b4880c0 T11, 2026-10-25
            # -> 11-04): "Validate end-to-end result" -- read the audit trail of the trade, confirm the P&L -- was
            # unhooked from the keys step, ran beside it, and "validated" a trade that never happened
            if t["id"] in (u.get("depends_on") or []) and not _checks_the_outcome(u):
                u["depends_on"] = [d for d in u["depends_on"] if d != t["id"]] + [
                    d for d in (t.get("depends_on") or []) if d not in u["depends_on"]]
        t["tool"], t["type"] = "LLM", "decision"
        subject = re.sub(r"\b(?:integrate|store|save|add|set|put|the|paper-trading|credentials?|keys?|secrets?|in|into|"
                         r"existing|store)\b", " ", _VERB_RE.sub("", str(t.get("name") or "")), flags=re.I)
        subject = " ".join(subject.split()) or "this lab"
        t["name"] = f"Are the {subject} keys stored in the engine's secrets?"
        t["notes"] = (_KEYS_NOTE + " " + str(t.get("notes") or "").strip()).strip()
        changes.append(f"secret_step_made_the_operators: {t.get('id')} asks the operator, after the code exists")

    # 0e'. §17.1903 — and it holds on every pass: a plan read back from the job has the question as an LLM step (0e
    #      fired once, on the Shell step), so nothing marked it a `decision` again, and a check of the outcome that 0e
    #      had unhooked stayed unhooked. Live (5b4880c0, 2026-11-04 16:31 UTC): re-applying the plan after §17.1902
    #      edited nothing. Every keys question is a `decision`, and every LLM step that checks what running the lab
    #      produced waits on it (unless the question already stands on that step).
    questions = [t for t in tasks if _KEYS_QUESTION_RE.match(str(t.get("name") or ""))]
    for q in questions:
        if str(q.get("type") or "") != "decision":
            q["type"] = "decision"
            changes.append(f"keys_question_is_a_decision: {q.get('id')}")
        upstream = _upstream_of(tasks, q["id"])
        for u in tasks:
            if u is q or not _checks_the_outcome(u) or u["id"] in upstream:
                continue
            if q["id"] not in (u.get("depends_on") or []):
                u["depends_on"] = list(u.get("depends_on") or []) + [q["id"]]
                changes.append(f"outcome_check_waits_on_the_keys: {u.get('id')} waits on {q.get('id')}")

    # 0e''. §17.1906 — the run that the keys are FOR is its own step, the operator's, after the question. Live
    #       (5b4880c0 T10): 0e made "Run end-to-end paper trade" the keys question and kept its text -- "Execute one
    #       end-to-end trade on the real Alpaca paper account … operator-approved, sent, filled, and visible in the
    #       audit trail and P&L" -- so answering "the keys are stored" was the whole of the trade: no step made it,
    #       and T11 was left to check an audit trail nothing had written.
    for q in questions:
        rest = str(q.get("notes") or "").removeprefix(_KEYS_NOTE).strip()
        if not _LIVE_WORK_RE.search(rest) or any(_RUN_QUESTION_RE.match(str(t.get("name") or "")) for t in tasks):
            continue
        subject = str(q.get("name") or "").removeprefix("Are the ").split(" keys stored")[0]
        ids = {str(t.get("id")) for t in tasks}
        rid, n = "RUN", 2
        while rid in ids:
            rid, n = f"RUN{n}", n + 1
        keys = re.findall(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b", rest)
        q["notes"] = _KEYS_NOTE + (f" The names: {', '.join(f'`{k}`' for k in dict.fromkeys(keys))}." if keys else "")
        tasks.insert(tasks.index(q) + 1, {
            "id": rid, "name": f"Has the {subject} been made on the real account?", "type": "decision", "tool": "LLM",
            "depends_on": [q["id"]], "inputs": [], "outputs": [],
            "notes": (_RUN_NOTE + " " + rest).strip()})
        for u in tasks:
            if _checks_the_outcome(u) and rid not in (u.get("depends_on") or []) and u["id"] != rid:
                u["depends_on"] = list(u.get("depends_on") or []) + [rid]
        changes.append(f"live_run_made_its_own_step: {rid} -- the operator makes the run {q.get('id')} asked the "
                       "keys for, through the lab's own entry points")

    # 0f'. §17.1985 — a job that ships into the engine ships through the engine's delivery, and what it adds is files
    #      of its own. Live (69fe61c4, 2026-11-21): T12 [Shell] "Deliver dashboard via lab flow" and T4 [Shell]
    #      "Vendor charting asset" -- framed as `pct exec <ENGINE_GUEST_ID> -- sh -c 'curl … -o <LAB_STATIC_DIR>/…'`
    #      on the Proxmox host, both values unknown: the engine is not a guest this job reaches through a runner, its
    #      code is the job's delivered files. The delivery is the delivery question; a vendored file is named in the
    #      lab's vendor manifest (the delivery fetches it); a page or an asset is a static file the export carries.
    for t in list(tasks):
        tool, name = str(t.get("tool") or "").lower(), str(t.get("name") or "")
        if (tool not in ("shell", "codegen") or _CHECK_STEP_RE.match(name) or _DELIVER_QUESTION_RE.match(name)
                or str(t.get("notes") or "").startswith(_STATIC_LEAD)):         # given its file by an earlier pass
            continue
        if _DELIVERY_STEP_RE.search(f"{name} {t.get('notes') or ''}"):
            if any(_DELIVER_QUESTION_RE.match(str(u.get("name") or "")) for u in tasks):
                _drop(tasks, t)
                changes.append(f"delivery_step_dropped: {t.get('id')} (the delivery question delivers the code)")
                continue
            t.update(name="Is this job's code merged into the engine and running?", type="decision", tool="LLM",
                     notes=_DELIVER_NOTE)
            changes.append(f"delivery_made_the_question: {t.get('id')} is the delivery question (it was a {tool} "
                           "step shipping the code by hand)")
        elif tool == "shell" and _VENDOR_STEP_RE.match(name):
            path = f"app/static/{pre}/vendor.json"
            t["tool"] = "CodeGen"
            t["notes"] = _VENDOR_NOTE.format(path=path, pre=pre) + " " + str(t.get("notes") or "").strip()
            changes.append(f"vendor_made_a_manifest: {t.get('id')} names its files in `{path}` (it was a Shell step)")
        elif (_STATIC_STEP_RE.search(name) and not _MODULE_RE.search(_text(t)) and not _WIRING_RE.search(name)
              and not str(t.get("notes") or "").startswith(_STATIC_LEAD)):
            ext = ("css" if re.search(r"\b(?:css|stylesheet)\b", name, re.I) else
                   "js" if re.search(r"\bjavascript\b", name, re.I) else "html")
            stem = _slug(_STATIC_WORDS_RE.sub(" ", name))
            path = f"app/templates/{pre}/{stem}.html" if ext == "html" else f"app/static/{pre}/{stem}.{ext}"
            header = f"<!-- {path} -->" if ext == "html" else f"/* {path} */"
            t["tool"] = "CodeGen"
            t["notes"] = _STATIC_NOTE.format(path=path, header=header) + " " + str(t.get("notes") or "").strip()
            changes.append(f"static_file_named: {t.get('id')} writes `{path}` (it was a {tool} step"
                           + (" naming no file)" if tool == "codegen" else ")"))

    # 0f. §17.1770 — what is left as Shell in a plan for engine code is code the job must write. Live (918b6274's
    #     fourth plan): "Run daily proposal batch", "Execute approved orders", "Acquire point-in-time data", "Run
    #     backtest validation" and three "Verify …" checkpoints were Shell steps -- operating the lab on the Proxmox
    #     host before its code was wired, and checking it by hand. Building the engine is writing its code: a check
    #     becomes a test module the sandbox runs (§17.1765); anything else becomes the module that does it, which
    #     WIRE calls.
    for t in tasks:
        if str(t.get("tool") or "").lower() != "shell":
            continue
        name = str(t.get("name") or "")
        t["tool"] = "CodeGen"
        if _CHECK_STEP_RE.match(name) or str(t.get("type") or "") == "validation":
            t["type"] = "action"
            test = f"test_{pre}_{_slug(_CHECK_STEP_RE.sub('', name))}"
            t["notes"] = (f"Python test module `tests/{test}.py`: pytest tests that prove it -- " + name.rstrip(".") + "."
                          " Mock `async_session`, HTTP clients and model calls; the tests run before the step passes. "
                          + str(t.get("notes") or "").strip())
            changes.append(f"check_made_a_test: {t.get('id')} writes tests/{test}.py (it was a Shell check)")
        else:
            changes.append(f"shell_made_code: {t.get('id')} writes the code that does it (it was a Shell step)")

    # 0g. §17.1772 — an LLM step that DOES the lab's work at build time is the code that does it every day (live
    #     918b6274's sixth plan: T14 [LLM] "Generate trade proposals" between the signal store and the risk checks --
    #     a model making proposals once, now, instead of the module that makes them each morning). Reading, deciding,
    #     designing, reviewing and documenting stay LLM steps.
    for t in tasks:
        if (str(t.get("tool") or "").lower() == "llm" and str(t.get("type") or "action") == "action"
                and not _LLM_WORK_RE.match(str(t.get("name") or "")) and _RUNTIME_VERB_RE.match(str(t.get("name") or ""))):
            t["tool"] = "CodeGen"
            changes.append(f"llm_work_made_code: {t.get('id')} writes the code that does it (it was an LLM step doing "
                           "the lab's work once, at build time)")

    # 0b. §17.1768 — a step that writes tests writes a test module, not a module with tests of its own
    for t in tasks:
        if (str(t.get("tool") or "").lower() == "codegen" and _TESTS_STEP_RE.search(str(t.get("name") or ""))
                and not _MODULE_RE.search(_text(t))):
            name = f"test_{pre}_{_slug(_TESTS_WORD_RE.sub('', str(t.get('name') or '')))}"
            t["notes"] = (f"Python test module `tests/{name}.py` (pytest; mock `async_session`, HTTP clients and model "
                          "calls; it runs before the step passes)." + (" " + str(t["notes"]).strip() if t.get("notes") else ""))
            changes.append(f"test_module_named: {t.get('id')} writes tests/{name}.py")

    # 0. a code step that names no module is given one, from its title (live, job 918b6274 2026-10-23: the planner
    #    wrote "Exports append_signal(), …" for every step and named no file -- nothing below could see a module, so
    #    the plan went uncompleted and each step would have guessed its own file name)
    taken = {m for t in tasks if (m := _module_of(t))}
    for t in tasks:
        if str(t.get("tool") or "").lower() != "codegen" or _module_of(t) or _MODULE_RE.search(_text(t)):
            continue
        if str(t.get("notes") or "").startswith(_STATIC_LEAD):
            continue                                       # §17.1985 — a static file, not a module
        if _MIGRATION_RE.search(_text(t)):
            continue                                       # a schema step writes an Alembic revision, not a module
        own = _carried_own(t, carried)
        if own:                                            # §17.1814 — the earlier job's module, fixed in place
            t["notes"] = (f"Python module `{own}.py` -- the earlier job's module: edit it in place (the whole file, "
                          "its public names kept)." + (" " + str(t["notes"]).strip() if t.get("notes") else ""))
            changes.append(f"carried_module_named: {t.get('id')} edits `{own}.py` in place (the earlier job wrote it)")
            continue
        base = f"{pre}_{_slug(str(t.get('name') or t.get('id') or 'step'))}"
        name, n = base, 2
        while name in taken or name in engine_leaves or name in carried:
            name, n = f"{base}_{n}", n + 1
        taken.add(name)
        t["notes"] = f"Python module `{name}.py`." + (" " + str(t["notes"]).strip() if t.get("notes") else "")
        changes.append(f"module_named: {t.get('id')} writes `{name}.py` (its text named no file)")

    # 1. a module that would take an engine module's name is renamed, in every task that names it -- §17.1985 unless
    #    the brief names that engine file as what this job extends (69fe61c4 T8 "Thin route in
    #    paper_wire_engine_entry_module.py", the lab's own router, delivered by 5b4880c0): that step edits it in place
    extends = extended_modules(brief) & engine_leaves
    for t in tasks:
        mod = _module_of(t)
        if mod and mod in extends:
            if "edit it in place" not in str(t.get("notes") or ""):
                t["notes"] = (f"Python module `{mod}.py` -- the engine's own, which this job extends: edit it in place "
                              "(the whole file, every existing public name, route and its auth kept)."
                              + (" " + str(t["notes"]).strip() if t.get("notes") else ""))
                changes.append(f"engine_module_extended: {t.get('id')} edits `{mod}.py` in place (the brief names it)")
            # §17.1985b — and is shown it whole when it runs, as a fix step is (`fixes_module`, `edited_module_block`)
            if (t.get("tool_config") or {}).get("fixes_module") != mod:
                t["tool_config"] = {**(t.get("tool_config") or {}), "fixes_module": mod}
            continue
        if mod and mod in engine_leaves:
            new = f"{pre}_{mod}"
            pat = re.compile(rf"\b{re.escape(mod)}\.py\b|\bapp\.modules\.{re.escape(mod)}\b")
            for u in tasks:
                for k in ("name", "notes", "description"):
                    if u.get(k):
                        u[k] = pat.sub(lambda m, mod=mod, new=new: m.group(0).replace(mod, new), str(u[k]))
            changes.append(f"engine_module_renamed: {t.get('id')} `{mod}.py` → `{new}.py` "
                           f"(app.modules.{mod} is the engine's own)")

    # 1b. §17.1799 — a step that wires many modules into several entry points is one step per entry point. Live (job
    #     f00ea97f T25 "Expose as a lab module with entry points for daily batch proposals, approval, execution,
    #     backtesting, dashboard"): 16 attempts over four rounds, each wiring a different subset of ~20 modules and
    #     mostly dropping its tests. Each entry point gets its own module and tests; the step itself re-exports them.
    #     An entry point whose own step was skipped is left out (T24, the dashboard, skipped by the operator).
    skipped = [str(t.get("name") or "").lower() for t in tasks if t.get("status") == "skipped"]
    for t in list(tasks):
        mod = _module_of(t)
        m = _ENTRY_POINTS_RE.search(str(t.get("notes") or "")) if mod else None
        items = [x.strip() for x in re.split(r",\s*(?:and\s+)?|\s+and\s+", m.group(1))] if m else []
        items = [x for x in items if x and len(x.split()) <= 4 and not x.lower().startswith(("with ", "in "))]
        if len(items) < 3:
            continue
        keep = [x for x in items if not any(_stem(x) and _stem(x) in n for n in skipped)]
        left_out = [x for x in items if x not in keep]
        subs: list[dict] = []
        for i, item in enumerate(keep):
            sub_mod = f"{pre}_entry_{_slug(item)}"
            # `E<n>`, never a letter: `<key>D` is §17.1793's data step
            subs.append({"id": f"{t.get('id')}E{i + 1}", "name": f"Entry point: {item}", "tool": "CodeGen",
                         "type": t.get("type") or "action", "depends_on": list(t.get("depends_on") or []),
                         "notes": (f"Python module `{sub_mod}.py`: the lab's `{item}` entry point -- one async "
                                   f"function that runs this one path end to end through the job's own modules (see "
                                   f"\"This job's modules\"), with every input it needs read from those modules or "
                                   f"the job's tables, never a placeholder. Only this path; the other entry points are "
                                   f"their own steps. " + _tests_note(sub_mod))})
        at = tasks.index(t)
        tasks[at:at] = subs
        t["notes"] = (f"Python module `{mod}.py`: the lab's single import point -- re-export the entry function of "
                      + ", ".join(f"`{x['notes'].split('`')[1][:-3]}`" for x in subs)
                      + " and nothing else (no logic of its own). " + _tests_note(mod)
                      + (f" Not exposed: {', '.join(left_out)} (its step was skipped)." if left_out else ""))
        t["depends_on"] = list(t.get("depends_on") or []) + [x["id"] for x in subs]
        changes.append(f"entry_points_split: {t.get('id')} → " + ", ".join(x["id"] for x in subs)
                       + (f" (left out: {', '.join(left_out)})" if left_out else ""))

    # 2. every module is tested in the step that writes it
    for t in tasks:
        mod = _module_of(t)
        if not mod:
            continue
        # §17.1797 — a step planned before the scratch database (§17.1783) still says to mock `async_session` and
        # that tests run "with no network, database or secrets"; live (f00ea97f T25) the verifier refused a real SQL
        # test on that sentence while the engine block said the opposite. The old sentence is replaced.
        notes = str(t.get("notes") or "")
        if _STALE_TESTS_RE.search(notes):
            t["notes"] = _STALE_TESTS_RE.sub(lambda m: _tests_note(m.group(1)), notes)
            changes.append(f"module_tests_reworded: {t.get('id')} tests use the scratch database")
            continue
        if re.search(rf"\btest_{re.escape(mod)}\.py\b", _text(t)):
            continue
        t["notes"] = (notes.rstrip() + " " if notes else "") + _tests_note(mod)
        changes.append(f"module_tests_added: {t.get('id')} writes tests/test_{mod}.py")

    # 3. approval is asked now and answered later: a step specified to return the answer cannot be written
    #    (live T14: `request_approval(proposal) -> bool`; every draft either blocked or returned before any answer)
    for t in tasks:
        # the step's own name says it asks, or it exports the asking function; a step that only mentions the
        # approval flow it is "consumed by" (live 918b6274 T6, T24) does not ask
        asks = (_ASKS_APPROVAL_RE.search(str(t.get("name") or ""))
                or re.search(r"\b(?:request|ask_for|get)_approval\b", _text(t)))
        if _module_of(t) and asks and "operator_ask" not in _text(t):
            # §17.1773 — and the sentence promising the opposite goes (live 918b6274 T8: "Blocks until operator
            # approves or rejects" beside this very note)
            t["notes"] = _BLOCKS_RE.sub(" ", str(t.get("notes") or "")).strip()
            t["notes"] = str(t.get("notes") or "").rstrip() + (
                " The operator's answer arrives later, through `app.modules.operator_ask`: this step opens the "
                "decisions (`open_decision_job`) and acts in an `@answer_handler` when each answer is recorded; no "
                "function can return the answer when it asks, so nothing here returns or waits for one.")
            changes.append(f"approval_made_asynchronous: {t.get('id')} asks through operator_ask")

    # 3b. §17.1773 — a step that requests approval and acts on it in one pass cannot be written either (live 918b6274
    #     T26 "Runs before market open: … request approval, execute approved orders"): it opens the decisions and
    #     returns; what the operator approves is acted on in the answer handler.
    for t in tasks:
        txt = _text(t)
        if (_module_of(t) and "operator_ask" not in txt
                and re.search(r"\brequests?\s+(?:operator\s+)?approval\b|\bexecutes?\s+(?:the\s+)?approved\b", txt, re.I)):
            t["notes"] = _BLOCKS_RE.sub(" ", str(t.get("notes") or "")).strip() + (
                " Approval is asynchronous (`app.modules.operator_ask`): this step opens the decisions and returns; "
                "an approved order is acted on in the `@answer_handler` when the operator's answer is recorded, "
                "never after a wait in the same call.")
            changes.append(f"approval_flow_split: {t.get('id')} acts on approvals in the answer handler")

    # 4. one step joins the parts into the engine
    modules = [t for t in tasks if _module_of(t)]
    if len(modules) >= 2 and not any(_WIRING_RE.search(_text(t)) for t in tasks):
        ids = {str(t.get("id")) for t in tasks}
        new_id, n = "WIRE", 2
        while new_id in ids:
            new_id, n = f"WIRE{n}", n + 1
        names = ", ".join(f"`{_module_of(t)}.py`" for t in modules)
        tasks.append({
            "id": new_id,
            "name": f"Wire the {pre} modules into the engine",
            "type": "action",
            "tool": "CodeGen",
            "depends_on": [str(t["id"]) for t in modules],
            "inputs": [], "outputs": [],
            "notes": (
                f"Python module `{pre}_wiring.py`: the one place the engine starts this work. It holds the entry "
                f"function that runs the flow end to end in order, calling the modules this job wrote ({names}) "
                "by their real names and signatures; registers any recurring run with `get_scheduler()`; mounts any "
                "new APIRouter; starts any stream consumer; and exposes `def install(app) -> None` doing all of it, "
                "so the engine needs ONE line where it starts (state that line exactly). Nothing a step built may be "
                f"left uncalled. In this same step also write `tests/test_{pre}_wiring.py` exercising the entry "
                "function with every module mocked at its boundary (database, HTTP, models)."),
        })
        changes.append(f"wiring_step_added: {new_id} joins {len(modules)} modules (none of the plan's steps "
                       "registered, mounted or called them)")
    # 5. §17.1774 — the job's tables exist before any of its code runs against them. Live (job 918b6274's eighth
    #     plan): T5 "Implement risk controls" had no edge to T3 (the revision), ran first, read `paper_positions` /
    #     `paper_orders` and was refused three times (§17.1759) for tables nobody had written yet. Every other code step
    #     stands on the job's revisions (never one the revision itself stands on).
    #    Last, so the steps the passes above made code (and WIRE) stand on it too.
    revisions = [str(t["id"]) for t in tasks if str(t.get("notes") or "").startswith("An Alembic revision `alembic/versions/")]
    if revisions:
        for t in tasks:
            if (str(t.get("tool") or "").lower() != "codegen" or str(t["id"]) in revisions
                    or "alembic/versions/" in _text(t)):
                continue
            missing = [r for r in revisions if r not in (t.get("depends_on") or [])
                       and str(t["id"]) not in _upstream_of(tasks, r)]
            if missing:
                t["depends_on"] = list(dict.fromkeys([*(t.get("depends_on") or []), *missing]))
                changes.append(f"schema_first: {t.get('id')} stands on {', '.join(missing)}")

    # 6. §17.1780 — an outside API a code step calls is researched first, from its own documentation, and the steps
    #    that call it stand on that research. Live (job f00ea97f T7/T8, nine attempts each): with every naming defect
    #    fixed, the drafts still parsed Form 4 / 13F XML as JSON, called a made-up `…/submissions.json`, read
    #    `formType` where the SEC's key is `form`, and T18 read Alpaca fill fields from the wrong level -- facts the
    #    model did not have, which no refusal could teach. The research step is the engine's own web research (§17.1039:
    #    pages fetched, ranked, dated, the output checked against them).
    ids = {str(t.get("id")) for t in tasks}
    for api in _APIS_NAMED(tasks):
        key = f"API_{api['key']}"
        callers = [t for t in tasks if str(t.get("tool") or "").lower() == "codegen" and api["re"].search(_text(t))
                   and not str(t.get("notes") or "").startswith("An Alembic revision")]
        if not callers:
            continue
        # one hop: a code step standing on a caller consumes what the API returns (live f00ea97f T18, the fill
        # tracker over T5's Alpaca stream, read the fill fields from the wrong level and never named Alpaca)
        # -- only over a caller that IS the API's client or stream (not every step downstream of an ingester)
        direct = {str(c["id"]) for c in callers
                  if re.search(r"\b(?:client|stream|websocket|feed|api)\b", str(c.get("name") or ""), re.I)}
        callers += [t for t in tasks if str(t.get("tool") or "").lower() == "codegen" and t not in callers
                    and direct & {str(d) for d in (t.get("depends_on") or [])}
                    and not str(t.get("notes") or "").startswith("An Alembic revision")
                    and not str(t.get("id", "")).startswith("WIRE")]
        if key not in ids:
            tasks.append(_research_step(api))
            ids.add(key)
            changes.append(f"api_research_added: {key} ({api['name']}) for {', '.join(str(c['id']) for c in callers)}")
        else:
            have = next(t for t in tasks if str(t.get("id")) == key)
            had = list((have.get("tool_config") or {}).get("urls") or [])
            more = [u for u in api.get("docs") or [] if u not in had]
            if more:            # §17.1928 — and the pages added to the API since (its reference pages), not only none
                have["tool_config"] = {**(have.get("tool_config") or {}), "urls": had + more}
                changes.append(f"api_research_docs: {key} reads {len(more)} {'more ' if had else ''}official pages")
        for c in callers:
            if key not in (c.get("depends_on") or []):
                c["depends_on"] = [*(c.get("depends_on") or []), key]
                changes.append(f"api_research_first: {c.get('id')} stands on {key}")

    # 4b. §17.1909 — the step that wires the lab in STARTS it in the running engine. Live (5b4880c0 T9 "Wire engine
    #     entry module"): its title satisfied 4 (no WIRE step added), its text asked only for "the commands to run the
    #     daily batch, the execution entry point, and the operator view", and it wrote four functions nothing calls --
    #     merged as it was, the lab would sit in the engine with no schedule, no route and no stream consumer.
    for t in tasks:
        if (str(t.get("tool") or "").lower() == "codegen" and _module_of(t)
                and (str(t.get("id", "")).startswith("WIRE") or _WIRE_STEP_RE.search(str(t.get("name") or "")))
                and _INSTALL_NOTE.format(mod=_module_of(t)) not in _text(t)):
            # §17.1911 — an earlier pass's note is replaced: live (5b4880c0 T9 a1) it named `Depends(get_principal)`
            # and not where it lives, and the draft guessed `app.api.deps`
            was = str(t.get("notes") or "")
            kept = _INSTALL_NOTE_RE.sub("", was).rstrip()
            t["notes"] = (kept + " " + _INSTALL_NOTE.format(mod=_module_of(t))).strip()
            changes.append(f"wiring_installs_the_lab: {t.get('id')} exposes install(app), listed in app/labs.py")

    # 6b. §17.1908 — what an outside API says is read again before the code is delivered, and the code is held to it:
    #     each API the job's code calls gets an audit of its callers against its research, whose findings become fix
    #     steps (§17.1818). Live (5b4880c0, 2026-11-04): five modules call the SEC, FINRA and House/Senate sources
    #     that no step of this job researched (their research ran 10-24, in the earlier job), the Alpaca research was
    #     ten days old, and nothing had compared any module with what its research said.
    audits: list[str] = []
    for api in _APIS_NAMED(tasks, sources):
        key = f"API_{api['key']}"
        if key not in {str(t.get("id")) for t in tasks}:
            tasks.append(_research_step(api))
            changes.append(f"api_research_added: {key} ({api['name']}) for the code that calls it")
        mods = sorted(m for m, code in (sources or {}).items() if api["re"].search(code)
                      and (not api.get("host") or api["host"].search(code)))
        mods = mods or sorted({m for t in tasks if (m := _module_of(t)) and api["re"].search(_text(t))})
        if not mods:
            continue
        aid = f"{key}_AUDIT"
        audits.append(aid)
        have = next((t for t in tasks if str(t.get("id")) == aid), None)
        # §17.1912 — each module with the step that wrote it last: the coverage guard (§17.377) wants every code step
        # the audit reads cited by its key on a verdict line; live API_REDDIT_AUDIT a1-a3 cited `paper_reddit_ingestion`
        # and never `T6U7`, which the note did not name
        # §17.1928 — a skipped step wrote nothing: the module is its last writer that was not skipped
        owner = {m: str(t["id"]) for t in tasks if (m := _module_of(t)) in mods and t.get("status") != "skipped"}
        owner.update({m: str(t["id"]) for t in tasks if (m := _module_of(t)) in mods and t.get("status") == "done"
                      and aid in _upstream_of(tasks, owner.get(m, ""))})   # its own fix not run: the code it reads
        # §17.1913 — and it stands on those writers alone: an earlier writer's code is not what it reads, and the guard
        # wanted it cited too (live API_ALPACA_AUDIT a1: "MISSING: ['T1F2', 'T3', 'T5U4']" -- T3 and T5U4 both wrote
        # the SPY tracker)
        # §17.1928 — and never on a step after it (its own fix steps depend on it): live (5b4880c0, the plan re-applied
        # 2026-11-05) the Alpaca audit was to stand on API_ALPACA_AUDITF1–F6, each standing on the audit -- a cycle,
        # harmless while the audit was done (never edited), written the moment its research was read again
        code_steps = list(dict.fromkeys(owner[m] for m in mods if m in owner and aid not in _upstream_of(tasks, owner[m])))
        notes = _AUDIT_NOTE.format(key=key, api=api["name"], mods=", ".join(
            f"`{m}` (step {owner[m]})" if m in owner else f"`{m}`" for m in mods))
        if have is None:
            tasks.append({"id": aid, "name": f"Audit the code that calls the {api['name']} against its research",
                          "type": "action", "tool": "LLM", "depends_on": [key, *code_steps], "inputs": [], "outputs": [],
                          "notes": notes})
            changes.append(f"api_audit_added: {aid} holds {', '.join(mods)} to {key}")
        else:
            if list(have.get("depends_on") or []) != [key, *code_steps]:
                have["depends_on"] = [key, *code_steps]
                changes.append(f"api_audit_stands_on: {aid} on {key}"
                               + (f" and the current writers {', '.join(code_steps)}" if code_steps else " alone"))
            if have.get("notes") != notes:
                have["notes"] = notes
                changes.append(f"api_audit_reworded: {aid} names each module's step")

    # 4c. §17.2000 — every module the job writes is reached from the lab's entry: a step the entry does not stand on
    #     (or whose finished code it does not import) gets a step that edits the entry to use it
    changes += reach_the_entry(tasks, extends, carried, engine_leaves, sources)

    # 7. §17.1905 — a job that writes code for the engine is delivered into it before anything runs that code: the
    #    engine exports the files (`GET /jobs/{id}/code`), the operator merges the pull request and redeploys, and the
    #    answer is checked against the running engine -- whenever the plan runs the code for real (the keys question,
    #    the run); a plan that only writes code ends with it written, which is what its completion says. Live (5b4880c0, 2026-11-04): T10 asked for the keys of an
    #    end-to-end trade while every one of the job's 29 modules lived only in its output.
    live = [t for t in tasks if _KEYS_QUESTION_RE.match(str(t.get("name") or ""))
            or _RUN_QUESTION_RE.match(str(t.get("name") or ""))]
    deliver = next((t for t in tasks if _DELIVER_QUESTION_RE.match(str(t.get("name") or ""))), None)
    if live or deliver is not None:      # §17.1985 — a delivery the plan asks for (0f') waits on the code too
        before = [str(t["id"]) for t in tasks if (str(t.get("tool") or "").lower() == "codegen" or str(t["id"]) in audits)
                  and t is not deliver and t not in live]
        if deliver is None:
            ids = {str(t.get("id")) for t in tasks}
            did, n = "DELIVER", 2
            while did in ids:
                did, n = f"DELIVER{n}", n + 1
            deliver = {"id": did, "name": "Is this job's code merged into the engine and running?", "type": "decision",
                       "tool": "LLM", "depends_on": before, "inputs": [], "outputs": [], "notes": _DELIVER_NOTE}
            at = min([tasks.index(t) for t in live] or [len(tasks)])
            tasks.insert(at, deliver)
            changes.append(f"delivery_added: {did} -- the code is merged and running before anything runs it")
        else:
            missing = [d for d in before if d not in (deliver.get("depends_on") or [])]
            if missing:
                deliver["depends_on"] = list(deliver.get("depends_on") or []) + missing
                changes.append(f"delivery_waits: {deliver['id']} waits on {', '.join(missing)}")
        for t in live:
            if (deliver["id"] not in _upstream_of(tasks, str(t["id"]))
                    and str(t["id"]) not in _upstream_of(tasks, deliver["id"])):
                t["depends_on"] = list(t.get("depends_on") or []) + [deliver["id"]]
                changes.append(f"delivered_first: {t.get('id')} waits on {deliver['id']}")

    # the operator's credentials come after the code that reads them, wired (0e)
    wires = [str(t["id"]) for t in tasks if str(t.get("id", "")).startswith("WIRE")]
    for t in secret_steps:
        want = wires or [str(m["id"]) for m in modules]
        t["depends_on"] = list(dict.fromkeys([*(t.get("depends_on") or []), *want]))
    return changes


#: §17.2000 — the step that makes the lab's entry use the modules nothing else reaches
_REACH_NOTE = ("Python module `{entry}.py` -- {whose}: edit it in place (the whole file, every existing public name, "
               "route and its auth kept). It is the lab's entry, and nothing imports {names}: {why}, so none of it "
               "runs. Import each by its real name and use it where its step says it belongs ({uses}) -- mount what "
               "it serves in `install(app)`, run the route's queries through what it provides -- calling what that "
               "module defines, never re-implementing it here. Nothing else changes. ")
_REACH_ENGINE = "the engine's own, which this job extends"
_REACH_OWN = "the lab's entry module, which this job wrote"


def _edits(t: dict) -> str | None:
    """The module a code step writes or edits in place (`fixes_module` first)."""
    return (t.get("tool_config") or {}).get("fixes_module") or _module_of(t)


def _entry_modules(tasks: list[dict], extends: set[str], carried: list[str]) -> list[str]:
    """§17.2000 — the lab's entry modules: an engine module the brief extends, a lab `app/labs.py` lists that this
    plan or the job it builds on writes, and the module of a wiring step (§17.1909), in plan order."""
    from app.labs import LABS
    written = [m for t in tasks if (m := _module_of(t))]
    wiring = [m for t in tasks if (m := _module_of(t)) and (str(t.get("id", "")).startswith("WIRE")
                                                         or _WIRE_STEP_RE.search(str(t.get("name") or "")))]
    out = sorted(extends) + [m for m in LABS if m in written or m in carried] + wiring
    return list(dict.fromkeys(out))


def _unreached_steps(tasks: list[dict], entries: list[str], roots: list[dict], skip: set[str],
                     sources: dict[str, str] | None) -> list[dict]:
    """§17.2000 — the code steps whose NEW module the entry can never import, one per module (its last writer): a
    step not yet run whose module no step the entry's writers stand on writes; a finished one whose module the
    entry's finished code does not import, transitively (`module_reach`) -- judged only once every writer of the
    entry has finished and its code is read. A fix step, a revision, the job it builds on and the engine's own are
    not new."""
    from app.modules.module_reach import reached
    up = {str(r["id"]) for r in roots}.union(*(_upstream_of(tasks, str(r["id"])) for r in roots))
    planned = {_module_of(t) for t in tasks if str(t["id"]) in up}
    code = None
    if sources and all(r.get("status") == "done" for r in roots) and all(e in sources for e in entries):
        code = reached(sources, entries)
    out: dict[str, dict] = {}
    for t in tasks:
        mod = _module_of(t)
        if (not mod or mod in skip or t in roots or t.get("status") == "skipped"
                or (t.get("tool_config") or {}).get("fixes_module") or "alembic/versions/" in _text(t)):
            continue
        if (t.get("status") != "done" and mod not in planned) or (
                t.get("status") == "done" and code is not None and mod in (sources or {}) and mod not in code):
            out.pop(mod, None)
            out[mod] = t
    return list(out.values())


def reach_the_entry(tasks: list[dict], extends: set[str], carried: list[str], engine_leaves: set[str],
                    sources: dict[str, str] | None = None) -> list[str]:
    """§17.2000 — a module nothing reaches is not done: each module the plan writes is imported, transitively, from
    the lab's entry. One step (`REACH`) edits the entry to import and use the modules that steps after it wrote (or
    that its finished code leaves out), standing on them and on the entry's own steps; whatever waited on them waits
    on it too. Live (69fe61c4, 2026-11-22): T9 "Serve static asset under router" and T10 "Enforce read-only data
    access" were planned as new modules that "start from" T8, the step that edits the lab's router, and told not to
    touch it; each passed its own tests, nothing imported either, and the delivered page's Chart.js would 404."""
    entries = _entry_modules(tasks, extends, carried)
    roots = [t for t in tasks if str(t.get("tool") or "").lower() == "codegen" and _edits(t) in entries]
    if not roots:
        return []
    lost = _unreached_steps(tasks, entries, roots, set(entries) | set(carried) | engine_leaves, sources)
    if not lost:
        return []
    entry = _edits(roots[0]) or entries[0]
    ids = {str(t.get("id")) for t in tasks}
    rid, n = "REACH", 2
    while rid in ids:
        rid, n = f"REACH{n}", n + 1
    mods = [str(_module_of(t)) for t in lost]
    lost_ids = [str(t["id"]) for t in lost]
    after =[t for t in lost if any(str(r["id"]) in _upstream_of(tasks, str(t["id"])) for r in roots)]
    why = ("steps after the entry's own wrote them" if len(after) == len(lost)
           else "the entry's code does not import them")
    tasks.append({
        "id": rid, "name": f"Use {', '.join(lost_ids)} from the lab's entry", "type": "action", "tool": "CodeGen",
        "depends_on": list(dict.fromkeys([*(str(r["id"]) for r in roots), *lost_ids])), "inputs": [], "outputs": [],
        "notes": _REACH_NOTE.format(entry=entry, whose=_REACH_ENGINE if entry in engine_leaves else _REACH_OWN,
                                    names=", ".join(f"`{m}.py`" for m in mods), why=why,
                                    uses="; ".join(f"`{m}` -- {t.get('id')} {t.get('name')}"
                                                   for m, t in zip(mods, lost, strict=True)))
                 + _tests_note(entry),
        "tool_config": {"fixes_module": entry, "reaches": mods},
    })
    below = _upstream_of(tasks, rid)
    for u in tasks:                       # what waited on a module waits on its use (the checks, the delivery)
        if (u["id"] != rid and str(u["id"]) not in below and set(lost_ids) & set(map(str, u.get("depends_on") or []))
                and str(u.get("tool") or "").lower() != "codegen"):
            u["depends_on"] = [*(u.get("depends_on") or []), rid]
    return [f"entry_reaches: {rid} edits `{entry}.py` to use " + ", ".join(f"`{m}`" for m in mods)
            + f" ({', '.join(lost_ids)}: nothing imports them)"]


#: §17.2003 — what the step that makes a view answer without an operator secret is told
_NOKEY_NOTE = ("Edit `{mod}.py` in place -- the module as it is now is shown whole -- so that each view below answers "
               "when the operator has not stored the secret it reaches. A lab runs for weeks before its keys are "
               "stored, and the page is how the operator sees it: the part that needs the key says it is unavailable "
               "(and why: the secret is not stored), the rest renders as it does now. Catch the error the call raises "
               "without the secret where the view makes the call; never a 500. The engine found:\n{found}\n"
               "Keep every other route, test and behaviour as it is; in `tests/test_{mod}.py` add, beside the tests "
               "it has, a test for each view that requests it with the reader's `values_for` patched to return `{{}}` "
               "-- standing in for nothing between the view and the reader -- and checks it answers 200 and says the "
               "part is unavailable. When the view renders a page template (shown below when it does), what the "
               "browser shows is that template: it must say the part is unavailable too -- rewrite the template "
               "whole, and render the real template in the test (never stand in for it) (§17.2006).")


def views_answer_without_secrets(tasks: list[dict], files: dict[str, tuple[str, str]],
                                 reach: dict[str, str]) -> list[str]:
    """§17.2003 — each finished module of the job with a GET view that fails when an operator secret it reaches is
    not stored (`engine_contracts.views_fail_without_secrets` over the job's current files, through the engine's own
    modules) gets one step that edits it in place to answer without it, after the module's and its tests' last
    writers; the checks and the delivery that waited on those writers wait on it. Idempotent: a module that already
    has its step is left alone. Live (69fe61c4, 2026-11-23): `/labs/paper/dashboard` 500'd in the running engine with
    no Alpaca key stored, and the job's delivery question was next."""
    from app.modules.engine_contracts import views_fail_without_secrets
    code = {p: c for p, (c, _k) in files.items()}
    mods = {Path(p).stem for p in code if p.startswith("app/modules/")}
    found = views_fail_without_secrets(code, {**reach, **{Path(p).stem: c for p, c in code.items()
                                                          if p.startswith("app/modules/")}}, mods)
    by_mod: dict[str, list[str]] = {}
    for f in found:
        m = re.match(r"`app/modules/(\w+)\.py:", f)
        if m:
            by_mod.setdefault(m.group(1), []).append(f)
    changes: list[str] = []
    ids = {str(t.get("id")) for t in tasks}
    for mod, fs in by_mod.items():
        # once: a step already asked to do it and not finished yet is left to finish; §17.2006 -- one that FINISHED
        # with the view still failing (NOKEY passed with its no-key tests standing in for the page's template) gets
        # a successor, after it
        if any((t.get("tool_config") or {}).get("answers_without_secrets") == mod and t.get("status") != "done"
               for t in tasks):
            continue
        writers = list(dict.fromkeys(k for p, (_c, k) in files.items()
                                     if p in (f"app/modules/{mod}.py", f"tests/test_{mod}.py") and k in ids))
        sid, n = "NOKEY", 2
        while sid in ids:
            sid, n = f"NOKEY{n}", n + 1
        ids.add(sid)
        routes = re.findall(r"the view `GET ([^`]+)`", "\n".join(fs))
        tasks.append({
            "id": sid, "name": f"Make {', '.join(f'GET {r}' for r in routes)} answer without the secrets it reaches",
            "type": "action", "tool": "CodeGen", "depends_on": writers, "inputs": [], "outputs": [],
            "notes": _NOKEY_NOTE.format(mod=mod, found="\n".join(f"- {f}" for f in fs)),
            "tool_config": {"fixes_module": mod, "answers_without_secrets": mod},
        })
        below = _upstream_of(tasks, sid)
        for u in tasks:                   # what waited on the module's writers waits on its fix (the checks, delivery)
            if (u["id"] != sid and str(u["id"]) not in below and set(writers) & set(map(str, u.get("depends_on") or []))
                    and str(u.get("tool") or "").lower() != "codegen" and u.get("status") != "done"):
                u["depends_on"] = [*(u.get("depends_on") or []), sid]
        changes.append(f"views_answer_without_secrets: {sid} edits `{mod}.py` so "
                       + ", ".join(f"`GET {r}`" for r in routes) + " answers with no key stored")
    return changes


def _research_step(api: dict) -> dict:
    return {
        "id": f"API_{api['key']}", "name": f"Research the {api['name']} as its documentation states it",
        "type": "research", "tool": "SearXNG", "depends_on": [], "inputs": [], "outputs": [],
        # §17.1781 — its official documentation, read first (measured: each URL loads from the engine and
        # carries what the code steps guessed -- Alpaca's trade_updates fields, the SEC's User-Agent rule)
        **({"tool_config": {"urls": list(api["docs"])}} if api.get("docs") else {}),
        "notes": (f"Read the {api['name']}'s own documentation ({api['scope']}; official pages first) and state, "
                  "for what this lab calls: the base URLs; each endpoint (method, path, parameters); the headers "
                  "it requires (authentication, User-Agent / contact rules); the response FORMAT (JSON or XML) "
                  "and its exact field names and nesting, with a short real example; pagination; rate limits and "
                  "terms of use. Quote the documentation for each point and cite its URL; state nothing a "
                  "source does not say."),
    }


#: §17.1769 — what the keys question says, before the planner's own text of the step it was
_KEYS_NOTE = ("The operator stores the keys only they hold on the engine's Machines page → Secrets, under the "
              "UPPER_SNAKE names this job's code reads (`values_for(db, [...])` in its client step); the "
              "engine never asks for a value in a step and never logs one. Answer when they are stored.")
#: §17.1906 — a step's text that runs the lab for real: "Execute one end-to-end trade on the real … account"
_LIVE_WORK_RE = re.compile(r"\b(?:execute|run|place|send|submit|make)s?\b[^.]{0,60}\b(?:end-to-end|live|real)\b"
                           r"|\bend-to-end\b[^.]{0,40}\b(?:trade|order|run)\b"
                           r"|\b(?:execute|place|send|submit)s?\b[^.]{0,40}\b(?:trades?|orders?)\b", re.I)
_RUN_QUESTION_RE = re.compile(r"^Has the .+ been made on the real account\?$")
_RUN_NOTE = ("The operator's part, now that the code runs in the engine and the keys are stored: make the run through "
             "the lab's own entry points (the routes, schedule and decisions its `install(app)` started) -- no step "
             "of this job places an order or calls the outside service itself. Answer when it is done; the engine "
             "then reads the job's own tables for what the run wrote, and refuses the answer while any is empty.")
#: §17.1905 — the delivery question, and what it says
_DELIVER_QUESTION_RE = re.compile(r"^Is this job's code merged into the engine and running\?$")
_DELIVER_NOTE = ("The engine exports this job's code -- every module, its tests and its Alembic revisions, each as "
                 "its last finished step left it (`GET /jobs/{id}/code`); `scripts/deliver_job.py <job>` writes them "
                 "onto a branch with the lab's line in `app/labs.py`. The operator reviews the pull request, merges "
                 "it and redeploys. Answer when the engine runs it: the engine checks that each of this job's modules "
                 "is the engine's own, its tables exist, and its wiring module was installed when the engine started, "
                 "and refuses the answer until they are.")
#: §17.1985 — a step that ships this job's code into the engine ("Deliver dashboard via lab flow")
_DELIVERY_STEP_RE = re.compile(r"\b(?:deliver|ship|merge|deploy)\w*\b[^.]{0,80}?\b(?:into\s+the\s+(?:scaffold\s+)?engine"
                               r"|(?:lab|delivery)\s+flow|deliver_job)\b", re.I)
#: §17.1985 — a step that puts a third-party file in place ("Vendor charting asset", "Download the Chart.js bundle")
_VENDOR_STEP_RE = re.compile(r"^\s*(?:vendor\b|(?:download|fetch|pin)\b.{0,40}?(?:\b(?:assets?|librar(?:y|ies)|bundle)\b"
                             r"|\.(?:js|css)\b))", re.I)
#: §17.1985 — a step that writes a page or an asset, not a module ("Write dashboard HTML template")
_STATIC_STEP_RE = re.compile(r"\b(?:html|template|css|stylesheet|javascript)\b", re.I)
_STATIC_WORDS_RE = re.compile(r"\b(?:html|page|template|css|stylesheet|javascript|js|file)\b", re.I)
#: what the notes of a step that writes a static file start with (pass 0 names no module for it); its notes name no
#: `x.py`, or an unnamed block of its output would be read as that module (`step_module`)
_STATIC_LEAD = "A static file this job carries"
_VENDOR_NOTE = (_STATIC_LEAD + ": `{path}` -- a JSON object naming each third-party file by its file name and the "
                "https URL of its pinned release (`{{\"chart.umd.min.js\": \"https://cdn.jsdelivr.net/npm/chart.js@4.5.1/"
                "dist/chart.umd.min.js\"}}`), in one ```json block whose first line is `// {path}`. "
                "The delivery (`scripts/deliver_job`) fetches each into `app/static/{pre}/vendor/` and "
                "prints its sha256 for the review; the job's pages load it from there. No command runs on a machine.")
_STATIC_NOTE = (_STATIC_LEAD + ": `{path}`, in one fenced block whose first line is the comment `{header}`; it is "
                "delivered beside the job's modules (`GET /jobs/{{id}}/code`). It holds no Python; the module that "
                "serves it reads it from that path.")
#: §17.1909 — the step that wires the lab into the engine, by its title
_WIRE_STEP_RE = re.compile(r"\bwire[sd]?\b|\bwiring\b", re.I)
_INSTALL_NOTE = ("The engine starts the lab through this module: it exposes `def install(app) -> None`, which "
                 "registers each recurring run with `get_scheduler()` (`from app.scheduler import get_scheduler`; it "
                 "may return None: then nothing is scheduled), mounts an `APIRouter` (prefix `/labs/<lab>`, the "
                 "engine's API-key auth `Depends(get_principal)`, `from app.authz import get_principal`) with a POST "
                 "route for each on-demand entry point and a GET route for each view, and starts any stream consumer "
                 "as a task -- and nothing else (no work at import, no secrets read in `install` itself). This step "
                 "does NOT write `app/labs.py`: the delivery adds `{mod}` there, and `install_labs(app)` calls it "
                 "when the engine starts. "
                 "A GET view that calls something reading an operator secret (a broker or data client) still answers "
                 "when the operator has not stored that secret: it catches the error the call raises and shows that "
                 "part as unavailable, and a test requests it with that module's `values_for` patched to return `{{}}` "
                 "(§17.2003). "
                 "Its tests call `install` with a FastAPI app and a stand-in scheduler, patch the stream consumer it "
                 "starts (it reads the operator's secrets and the network), and read the routes and jobs it "
                 "registered (the routes from `app.openapi()[\"paths\"]`: this engine's FastAPI keeps an included "
                 "router as one `app.routes` entry with no `.path`).")
#: §17.1911 — the note as an earlier pass wrote it, replaced by the current one
_INSTALL_NOTE_RE = re.compile(r"The engine starts the lab through this module:.*?read the routes and jobs it registered"
                              r"(?: \(the routes from[^)]*\)[^)]*\))?\.", re.S)
#: §17.1908 — the audit of a module's calls against its API's research
_AUDIT_NOTE = ("Read the research step {key} -- the {api}'s documentation as fetched now -- and the modules of this "
               "job that call it ({mods}; their current source is shown). For each place the code disagrees with the "
               "documentation (a base URL, an endpoint, a parameter, a header, a field name or its nesting, the "
               "response format, pagination, a rate limit or a term of use) write one bullet `- NOT MET — "
               "<module> (<step>): …` that names the function, quotes the documentation and cites its URL. A module "
               "that agrees gets one line `- MET — <module> (<step>): …` (no fix). Where the research does not say "
               "(no page it read states the field, path or parameter), write `- UNVERIFIED — <module> (<step>): …` "
               "naming what the documentation would have to state -- never NOT MET: the research is asked it again, "
               "no code is changed for it. Every step named above gets at least one such line, by its key. State "
               "nothing the research does not say. Each module with a NOT MET bullet is fixed by its own step before "
               "the code is delivered.")


#: §17.1780 — outside services a lab calls, by what a step's text says; plus any "<Name> API" a step names
_KNOWN_APIS = (
    {"key": "SEC_EDGAR", "host": re.compile(r"\bsec\.gov\b"), "name": "SEC EDGAR APIs", "re": re.compile(r"\bedgar\b|\bform\s*4\b|\b13f\b|\bsec\s+filings?\b", re.I),
     "docs": ["https://www.sec.gov/search-filings/edgar-application-programming-interfaces", "https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data", "https://www.sec.gov/divisions/investment/13ffaq",
              # §17.1947 — a submissions document itself (one filer's): its own field names (`filings.recent.form`,
              # `accessionNumber`, `primaryDocument`, `filingDate`, `tickers`), which no guide page states (measured
              # 2026-11-19: loads, 3 kB of field outline)
              "https://data.sec.gov/submissions/CIK0000320193.json",
              # §17.1975 — one 13F-HR filing as EDGAR keeps it (one filer's, its archive folder): the folder's file
              # list, the cover page (`primary_doc.xml`) and the information table, a separate XML file whose
              # outline states its namespace and fields (`infoTable[].nameOfIssuer`, `cusip`, `value`,
              # `shrsOrPrnAmt.sshPrnamt`, `votingAuthority.Sole`) -- no guide page states them, and the spec PDFs
              # 404/403 (measured 2026-11-21 through the engine's fetch: 0.6 kB, 5.5 kB, 45 kB, all 200)
              "https://www.sec.gov/Archives/edgar/data/1067983/000119312526463399/index.json",
              "https://www.sec.gov/Archives/edgar/data/1067983/000119312526463399/primary_doc.xml",
              "https://www.sec.gov/Archives/edgar/data/1067983/000119312526463399/60471.xml"],
     "scope": "data.sec.gov submissions JSON, the Form 4 and 13F-HR filing documents, the fair-access User-Agent rule"},
    {"key": "ALPACA", "host": re.compile(r"\balpaca\.markets\b|\bAlpacaPaperClient\b"), "name": "Alpaca paper trading API", "re": re.compile(r"\balpaca\b", re.I),
     "docs": ["https://docs.alpaca.markets/docs/paper-trading", "https://docs.alpaca.markets/docs/authentication", "https://docs.alpaca.markets/docs/websocket-streaming",
              # §17.1928 — each endpoint's own reference page (measured 2026-11-05: each loads and states the order
              # fields / the data host and paths the audit could not verify from the three guides above)
              "https://docs.alpaca.markets/reference/postorder", "https://docs.alpaca.markets/reference/getallorders-1",
              "https://docs.alpaca.markets/reference/getaccount-1", "https://docs.alpaca.markets/docs/about-market-data-api",
              "https://docs.alpaca.markets/reference/stockbars", "https://docs.alpaca.markets/reference/stocklatestquotes-1",
              "https://docs.alpaca.markets/reference/stocklatesttrades-1"],
     "scope": "the paper REST API (account, orders, positions), the market data REST API (bars, latest quotes and "
              "trades) and the trade_updates websocket stream"},
    {"key": "REDDIT", "host": re.compile(r"\breddit\.com\b"), "name": "Reddit API", "re": re.compile(r"\breddit\b", re.I),
     "docs": ["https://github.com/reddit-archive/reddit/wiki/OAuth2", "https://support.reddithelp.com/hc/en-us/articles/16160319875092-Reddit-Data-API-Wiki",
              # §17.1947 — the listing endpoints' parameters (`limit`, `after`, `raw_json`) and the Listing JSON shape
              # (`kind`, `data.children[]`) (measured 2026-11-19: 71 kB and 14 kB)
              "https://www.reddit.com/dev/api/", "https://github.com/reddit-archive/reddit/wiki/JSON"],
     "scope": "OAuth app-only access, listing endpoints, User-Agent and rate-limit rules, personal-use terms"},
    {"key": "FINRA", "host": re.compile(r"\bfinra\.org\b"), "name": "FINRA data APIs", "re": re.compile(r"\bfinra\b", re.I),
     "docs": ["https://developer.finra.org/docs",
              # §17.1947 — the short-interest reporting dates, and a daily short-sale volume file itself: its header
              # states the pipe-delimited fields (`Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market`)
              # (measured 2026-11-19)
              "https://www.finra.org/filing-reporting/regulatory-filing-systems/short-interest",
              "https://cdn.finra.org/equity/regsho/daily/CNMSshvol20251103.txt"],
     "scope": "short interest and ATS / OTC transparency data: where it is published, its format and fields"},
    {"key": "CONGRESS_TRADES", "host": re.compile(r"\bhouse\.gov\b|\bsenate\.gov\b"), "name": "Congressional trade disclosures",
     "re": re.compile(r"\bcongress(?:ional)?\b|\bsenate\b.{0,30}\bdisclos|\bhouse\b.{0,30}\bdisclos", re.I),
     "docs": ["https://disclosures-clerk.house.gov/FinancialDisclosure", "https://efdsearch.senate.gov/search/home/"],
     "scope": "the official House and Senate periodic transaction report sources: URLs, formats, fields"},
)
#: only a name introduced AS an API ("via the Polygon API", "the Tiingo REST API"); a bare "<Word> API" also matched
#: sentence-initial verbs (live f00ea97f T5: "Reads API keys…" → a "Reads API")
_GENERIC_API_RE = re.compile(r"\b(?:the|via|through|using|from|with|calls?|queries)\s+(?:the\s+)?([A-Z][A-Za-z0-9.]{2,})"
                             r"\s+(?:REST\s+|public\s+|web\s+|HTTP\s+)?API\b")
#: the engine's own services are not outside APIs (shown by §17.1749 / §17.1754 instead)
_ENGINE_SERVICES = {"searxng", "ollama", "scaffold", "engine", "openai", "the", "this", "rest", "public"}


def _APIS_NAMED(tasks: list[dict], sources: dict[str, str] | None = None) -> list[dict]:
    """The outside APIs the plan's code steps name -- and (§17.1908) the ones the job's finished code calls, by the
    service's own host in the source (`data.sec.gov`, `paper-api.alpaca.markets`)."""
    code = " ".join(_text(t) for t in tasks if str(t.get("tool") or "").lower() == "codegen")
    src = "\n".join((sources or {}).values())
    found = [a for a in _KNOWN_APIS if a["re"].search(code) or (src and a["host"].search(src))]
    known = " ".join(a["name"].lower() for a in found)
    for m in _GENERIC_API_RE.finditer(code):
        name = m.group(1)
        if name.lower() in _ENGINE_SERVICES or name.lower() in known:
            continue
        key = re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")
        if not any(a["key"] == key for a in found):
            found.append({"key": key, "name": f"{name} API", "re": re.compile(rf"\b{re.escape(name)}\b"),
                          "scope": "the endpoints and data this lab uses"})
            known += " " + name.lower()
    return found


def _upstream_of(tasks: list[dict], key: str) -> set[str]:
    """Every task ``key`` stands on, transitively."""
    deps = {str(t["id"]): [str(d) for d in (t.get("depends_on") or [])] for t in tasks}
    seen: set[str] = set()
    todo = list(deps.get(key, []))
    while todo:
        k = todo.pop()
        if k not in seen:
            seen.add(k)
            todo.extend(deps.get(k, []))
    return seen


def _drop(tasks: list[dict], gone: dict) -> None:
    """Remove ``gone``; each task that depended on it depends on what it depended on."""
    tasks.remove(gone)
    for u in tasks:
        if gone["id"] in (u.get("depends_on") or []):
            u["depends_on"] = list(dict.fromkeys(
                [d for d in u["depends_on"] if d != gone["id"]] + list(gone.get("depends_on") or [])))


# ── §17.1780 applying completion to a plan that has already started ─────────────────────────────────────────────

_OUTCOME_RE = re.compile(r"^\s*(?:validate|verify|confirm|check|inspect|review)\b", re.I)


_KEYS_QUESTION_RE = re.compile(r"^Are the .+ keys stored in the engine's secrets\?$")


def _checks_the_outcome(t: dict) -> bool:
    """§17.1902 — a step that reads what running the lab produced (an LLM or checkpoint step named for a check), as
    opposed to code that will produce it: it waits on the operator's keys."""
    tool = str(t.get("tool") or "").lower()
    return tool == "llm" and bool(_OUTCOME_RE.match(str(t.get("name") or "")))   # a Shell check becomes a test (0f)


_TYPE_OF_NODE = {"decision": "decision", "checkpoint": "validation"}


def new_in_dependency_order(tasks: list[dict], existing: set[str]) -> list[dict]:
    """§17.1910 — the steps a plan pass added, each after the new steps it depends on (plan order otherwise):
    `insert_node` refuses a dependency the job does not have yet. Live (5b4880c0, 2026-11-04 21:31 UTC): DELIVER,
    placed before T10, came before the five audits it waits on -- "node DELIVER depends on unknown node
    API_SEC_EDGAR_AUDIT", nothing applied."""
    new = [t for t in tasks if t["id"] not in existing]
    ids = {t["id"] for t in new}
    out: list[dict] = []
    done: set[str] = set()
    while len(out) < len(new):
        ready = [t for t in new if t["id"] not in done
                 and all(d in done or d not in ids for d in (t.get("depends_on") or []))]
        if not ready:                                     # a cycle among new steps: plan order, insert_node says why
            ready = [t for t in new if t["id"] not in done][:1]
        for t in ready:
            out.append(t)
            done.add(t["id"])
    return out


async def apply_to_job(db, job_id: str, *, edited_by: str | None = None, only_reviews: bool = False) -> dict:
    """Run `complete_engine_plan` over a job's stored plan and apply what it adds to the steps that have not passed:
    new steps are inserted, and a pending or failed step takes its new text and dependencies; a finished step is
    never touched. Live (job f00ea97f): §17.1780 arrived with twelve steps done -- re-planning would have thrown
    them away. Returns the changes and what was applied."""
    import json as _json

    from sqlalchemy import text as _text_sql

    from app.modules import engine_source, node_editor
    job = (await db.execute(_text_sql("SELECT refined_brief, input_text FROM jobs WHERE id = :j"),
                            {"j": job_id})).mappings().first()
    if not job:
        return {"error": f"job {job_id} not found", "http_status": 404}
    brief = job["refined_brief"]
    brief = brief if isinstance(brief, dict) else (_json.loads(brief) if brief else {})
    # §17.1813 — a job refined before the stamp: its operator's words decide, and the stamp is kept on the job
    stamped = engine_source.brief_for_the_engine(brief, job.get("input_text"))
    if stamped.get("targets_engine") and not brief.get("targets_engine"):
        await db.execute(_text_sql(
            "UPDATE jobs SET refined_brief = jsonb_set(COALESCE(refined_brief, '{}'::jsonb), '{targets_engine}', "
            "'true'::jsonb) WHERE id = :j"), {"j": job_id})
        await db.commit()
    brief = stamped
    if not engine_source.targets_the_engine(brief):
        return {"error": "this job does not write code for the engine", "http_status": 409}
    rows = (await db.execute(_text_sql(
        "SELECT node_key, title, prompt_template, tool, node_type, status, depends_on, tool_config, completed_at, "
        "output_text FROM dag_nodes WHERE job_id = :j ORDER BY execution_order"), {"j": job_id})).mappings().all()
    status = {r["node_key"]: r["status"] for r in rows}
    outputs = {r["node_key"]: r.get("output_text") for r in rows}                                # §17.1993
    tasks = [{"id": r["node_key"], "name": r["title"], "notes": r["prompt_template"] or "", "tool": r["tool"],
              "status": r["status"],                                              # §17.1799 skipped entry points
              "_done_at": r.get("completed_at"),                                   # §17.1928
              "type": _TYPE_OF_NODE.get(r["node_type"] or "", "action"), "depends_on": list(r["depends_on"] or []),
              **({"tool_config": (r["tool_config"] if isinstance(r["tool_config"], dict)
                                  else _json.loads(r["tool_config"]))} if r["tool_config"] else {})}
             for r in rows]
    before = {t["id"]: dict(t) for t in tasks}
    carried = await engine_source.carried_modules(db, job_id)
    sources = await engine_source.current_code(db, job_id)                                        # §17.1908
    changes = [] if only_reviews else complete_engine_plan(tasks, brief, carried, sources)        # §17.1814
    if carried or sources:                                                                          # §17.1818
        reviews = {r[0]: r[1] for r in (await db.execute(_text_sql(
            "SELECT node_key, output_text FROM dag_nodes WHERE job_id = :j AND status = 'done' "
            "AND lower(tool) = 'llm' AND output_text IS NOT NULL ORDER BY execution_order"), {"j": job_id})).all()
            if _REVIEW_STEP_RE.match(next((t["name"] for t in tasks if t["id"] == r[0]), "") or "")}
        reviewed_at = {t["id"]: t.get("_done_at") for t in tasks if t["id"] in reviews}
        changes += add_review_fixes(tasks, reviews, carried, own=sorted(sources), reviewed_at=reviewed_at)
        _gc, _gaps_reset = ask_research_gaps(tasks, reviews, [*carried, *sorted(sources)])     # §17.1928
        changes += _gc
        from app.modules.lab_together import RERAN_KEY, narrow_stale_test_steps            # §17.1934
        _crows: list[dict] | None = None
        if any((t.get("tool_config") or {}).get(RERAN_KEY) for t in tasks):
            _crows = [dict(r) for r in await engine_source.code_rows(db, job_id)]
            changes += narrow_stale_test_steps(tasks, _crows, engine_source.job_files(_crows))
        if sources and not only_reviews:                    # §17.2003 — a job with finished modules of its own
            if _crows is None:
                _crows = [dict(r) for r in await engine_source.code_rows(db, job_id)]
            changes += views_answer_without_secrets(tasks, engine_source.job_files(_crows),
                                                    {**engine_source.engine_module_sources(), **sources})
    else:
        _gaps_reset = []
    # §17.1928 — the research read again and its audit, and the fix steps a review finds wanting again, go back to
    # pending first: the edits below apply only to steps that have not passed
    _reopen = [t["id"] for t in tasks if t.get("status") == "pending" and before.get(t["id"], {}).get("status") == "skipped"]
    if _gaps_reset or _reopen:
        await node_editor._reset_keys(db, job_id, [*_gaps_reset, *_reopen],
                                      edited_by="engine §17.1928" + (f" for {edited_by}" if edited_by else ""))
        for k in [*_gaps_reset, *_reopen]:
            status[k] = "pending"
    inserted, edited, kept, named = [], [], [], []
    for t in new_in_dependency_order(tasks, set(before)):   # new steps first: an edit may depend on one
        out = await node_editor.insert_node(job_id, {
            "node_key": t["id"], "title": t["name"], "tool": t.get("tool") or "LLM",
            "node_type": {"decision": "decision", "validation": "checkpoint"}.get(str(t.get("type")), "task"),
            "depends_on": [d for d in t.get("depends_on") or [] if d in status or d in {x["id"] for x in tasks}],
            "prompt_template": t.get("notes") or "",
            **({"tool_config": t["tool_config"]} if t.get("tool_config") is not None else {})}, edited_by=edited_by, db=db)
        if out.get("error"):
            return {**out, "changes": changes, "inserted": inserted}
        inserted.append(t["id"])
        status[t["id"]] = "pending"
    for t in tasks:
        b = before.get(t["id"])
        if not b:
            continue
        fields = {}
        # §17.1818b — the title too: live (5b4880c0 T10), the first pass made "Run end-to-end paper trade" the operator's
        # "Are the … keys stored …?" step but kept the old title, so a second pass read "Run …" as runtime work and made
        # it a CodeGen module -- re-applying plan completion was not a no-op
        if (t.get("name") or "") != (b.get("name") or "") and t.get("name"):
            fields["title"] = t.get("name")
        if (t.get("notes") or "") != (b.get("notes") or ""):
            fields["prompt_template"] = t.get("notes") or ""
        if list(t.get("depends_on") or []) != list(b.get("depends_on") or []):
            fields["depends_on"] = list(t.get("depends_on") or [])
        if (t.get("tool") or "") != (b.get("tool") or ""):
            fields["tool"] = t.get("tool")
        if t.get("tool_config") != b.get("tool_config"):
            fields["tool_config"] = t.get("tool_config")
        # §17.1902 — and the type: live (5b4880c0 T10, 2026-10-25), §17.1769 made "Run end-to-end paper trade" the
        # operator's "Are the … keys stored …?" `decision`, the edit carried title, text, tool and dependencies but
        # not the type, the node stayed a `task`, and on 2026-11-04 it ran as an LLM step, wrote a runbook, and
        # passed -- with neither Alpaca key in the engine's secrets; the job reported `completed`
        _nt = {"decision": "decision", "validation": "checkpoint"}.get(str(t.get("type")), "task")
        if str(t.get("type") or "") != str(b.get("type") or "") and _nt in ("decision", "checkpoint", "task"):
            fields["node_type"] = _nt
        if not fields:
            continue
        if status.get(t["id"]) not in ("pending", "failed"):
            if status.get(t["id"]) == "done" and await _record_planned_name(
                    db, job_id, t, b, fields, outputs.get(t["id"]), edited_by):
                named.append(t["id"])
                continue
            kept.append(t["id"])
            continue
        out = await node_editor.edit_node(job_id, t["id"], fields, edited_by=edited_by, db=db)
        if out.get("error"):
            return {**out, "changes": changes, "inserted": inserted, "edited": edited}
        edited.append(t["id"])
    for t in tasks:                                     # §17.1928 a fix step no review finds anything left for
        if t.get("status") == "skipped" and status.get(t["id"]) in ("pending", "failed"):
            await db.execute(_text_sql(
                "UPDATE dag_nodes SET status = 'skipped', completed_at = NOW(), updated_at = NOW(), "
                "last_verification_reason = :why, status_reason = :why "                     # §17.2208
                "WHERE job_id = :j AND node_key = :k AND status IN ('pending', 'failed')"),
                {"j": job_id, "k": t["id"], "why": "§17.1928 no review finds anything left to fix in its module"})
            await node_editor._audit(db, job_id, t["id"], "skipped", {"status": status[t["id"]]},
                                     {"status": "skipped"}, edited_by)
            status[t["id"]] = "skipped"
            edited.append(t["id"])
            # §17.1989 — a step settled here takes its parked question with it (`edit_node` and `_reset_keys` do so
            # for the steps this pass rewrote or reset)
            await node_editor._drop_parked_frame(db, job_id, [t["id"]], "skipped")
    if _gaps_reset or named or any(status.get(t["id"]) == "skipped" for t in tasks if t["id"] in edited):
        await db.commit()
    refreshed = [] if only_reviews else await refresh_stale_research(db, job_id, tasks, edited_by=edited_by)
    changes += [f"research_refreshed: {k} (read more than {RESEARCH_FRESH_DAYS} days ago; its audit reads it again)"
                for k in refreshed if not k.endswith("_AUDIT")]
    return {"changes": changes, "inserted": inserted, "edited": edited, "kept_finished": kept, "refreshed": refreshed,
            "named_finished": named}


async def _record_planned_name(db, job_id: str, t: dict, b: dict, fields: dict, output: str | None,
                               edited_by: str | None) -> bool:
    """§17.1993 — a finished code step the plan names a module (`module_named`) keeps that name: its text takes the
    plan's, with no reset, when its code names no module of its own (no `# app/modules/x.py` header) -- what it wrote
    IS that module, and a reset later runs it told so. Live (69fe61c4 T5, 2026-11-21 21:55): complete-plan named T5
    `paper_write_metrics_computation_module.py`, T5 was done so the name was kept out, the operator reset T5 13 s
    later, and it ran naming no module -- it called itself `app.modules.paper_dashboard` in its docstring, which
    no step owned, and its siblings could not import it. Any other change to a finished step is still kept out."""
    from sqlalchemy import text as _text_sql

    from app.modules import engine_source, node_editor
    if set(fields) != {"prompt_template"} or str(t.get("tool") or "").lower() != "codegen":
        return False
    was = {"title": b.get("name"), "prompt_template": b.get("notes"), "tool": b.get("tool"),
           "tool_config": b.get("tool_config")}
    now = {**was, "prompt_template": fields["prompt_template"]}
    if engine_source.step_module({**was, "output_text": output}) or not engine_source.step_module(now):
        return False
    await db.execute(_text_sql(
        "UPDATE dag_nodes SET prompt_template = :p, updated_at = NOW() WHERE job_id = :j AND node_key = :k "
        "AND status = 'done'"), {"p": fields["prompt_template"], "j": job_id, "k": t["id"]})
    await node_editor._audit(db, job_id, t["id"], "edit", {"prompt_template": b.get("notes")},
                             {"prompt_template": fields["prompt_template"], "why": "§17.1993 planned module name"},
                             edited_by)
    return True


#: §17.1908 — an API's research older than this is read again before the code that calls it is delivered
RESEARCH_FRESH_DAYS = 7


async def refresh_stale_research(db, job_id: str, tasks: list[dict], *, edited_by: str | None = None,
                                 now=None) -> list[str]:
    """§17.1908 — while the job's code is not yet delivered, an API research step finished more than
    `RESEARCH_FRESH_DAYS` ago is reset to read the documentation again, and its audit with it (so the code is held to
    what the service says now). Nothing else is reset: the code steps that stood on the old research stay done, and
    what the new research contradicts in them is the audit's finding, fixed by its own step. Returns the keys reset."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import text as _text_sql

    from app.modules import node_editor
    deliver = next((t for t in tasks if _DELIVER_QUESTION_RE.match(str(t.get("name") or ""))), None)
    if deliver is None or deliver.get("status") == "done":
        return []
    rows = (await db.execute(_text_sql(
        "SELECT node_key, status, completed_at FROM dag_nodes WHERE job_id = :j AND node_key LIKE 'API\\_%' "
        "ORDER BY execution_order, node_key"),                         # §17.2075 — the keys reset, in plan order
        {"j": job_id})).mappings().all()
    by_key = {r["node_key"]: r for r in rows}
    cut = (now or datetime.now(timezone.utc)) - timedelta(days=RESEARCH_FRESH_DAYS)
    keys: list[str] = []
    for k, r in by_key.items():
        if k.endswith("_AUDIT") or r["status"] != "done" or not r["completed_at"] or r["completed_at"] >= cut:
            continue
        keys.append(k)
        if f"{k}_AUDIT" in by_key and by_key[f"{k}_AUDIT"]["status"] != "pending":
            keys.append(f"{k}_AUDIT")
    if keys:
        await node_editor._reset_keys(db, job_id, keys, edited_by="engine §17.1908" + (f" for {edited_by}" if edited_by else ""))
        await db.commit()
        logger.info("research_refreshed job=%s keys=%s", job_id, keys)
    return keys


# ── §17.1831 a step whose tests fail inside an earlier module gets that module fixed first ──────────────────

_GAP_KEYS = ("producer", "consumer", "param", "missing", "carries")


def _callers(current: dict[str, str], mod: str) -> list[str]:
    """The finished modules that import `mod`, each with what it imports: "`paper_x` (`f`, `g`)"."""
    import ast as _ast
    out: list[str] = []
    for m, code in sorted(current.items()):
        try:
            tree = _ast.parse(code)
        except SyntaxError:
            continue
        names = sorted({a.name for n in tree.body if isinstance(n, _ast.ImportFrom) and n.module == f"app.modules.{mod}"
                        for a in n.names})
        if names:
            out.append(f"`{m}` ({', '.join(f'`{x}`' for x in names)})")
    return out


def _contract_prompt(mod: str, owner: str, found_by: str, gaps: list[dict], callers: list[str]) -> str:
    """§17.1833 — the text of a fix step for a module whose dicts lack a key the function they are handed to requires.

    §17.1835 — and the item is saved ONCE. Live (5b4880c0 T6U6, 2026-10-26): told to "save the item ... and carry the
    id", the generator saved a new `signal` row for every item on every call -- and the walk-forward backtester calls
    it once per window, `paper_entry_approval` once per run. The text never said an item already saved keeps its row,
    nor that other modules call the function. The operator's rule: save once per item; every caller reuses the row."""
    lines = "".join(
        f"- `{g['consumer']}` requires each item of its `{g['param']}` to carry "
        + " and ".join(" or ".join(f"`{k}`" for k in m) for m in g["missing"])
        + f" (it skips or fails an item without); step {found_by} hands it what `{g['producer']}` returns, and "
        f"every dict this module builds for that carries only {', '.join(f'`{k}`' for k in g['carries'])}.\n"
        for g in gaps)
    return (f"Python module `{mod}.py` -- step {owner}'s module: edit it in place (the whole file, its public names "
            f"kept). What it returns is handed on to a function that cannot use it:\n{lines}Make every dict it returns "
            "carry the key, from where the value really comes from: an id names a saved row -- save the item with the "
            "finished module that writes that table and carry the id it returns, with whatever that write needs; never "
            "a made-up value. A value no finished module's function returns (the module listings say what each returns) "
            "is read in this module with `async_session` + `text` -- never assumed to be in what a function returns. "
            "Save each item ONCE: an item already saved keeps its row and its id (look it up before "
            "writing), so calling this again -- the next run, a backtest -- writes no second row. "
            + (f"Other finished modules call it and get the same: {', '.join(callers)} -- each must keep working. "
               if callers else "")
            + "Its tests include one that calls it twice over the same items and finds one row per item. "
            + _tests_note(mod))


def _payload_writer_prompt(mod: str, owner: str, pw: dict) -> str:
    """§17.1840 — the text of a fix step for a module whose items lack a field another module requires of them.

    §17.1842 — the field is the item's OWN. Live (5b4880c0 T6U8, 2026-10-27): told to record `ticker` "read from the
    item's own data", the 13F ingester recorded the filer's ticker -- the fund manager's (BRK.A for Berkshire's 13F) --
    on a filing about the securities it holds: every 13F signal would trade the manager. The verifier passed it. The
    operator's rule: an item about no single one gets none."""
    took = (f"from {', '.join(f'`{k}`' for k in pw['reads'])}" if pw["reads"] else "from nothing (it gives every one an "
            "empty one)")
    return (f"Python module `{mod}.py` -- step {owner}'s module: edit it in place (the whole file, its public names "
            f"kept). The `{pw['kind']}` items it writes into `{pw['table']}.{pw['column']}` carry "
            f"{', '.join(f'`{k}`' for k in pw['keys'])} -- and `{pw['reader']}` ({pw['reader'].split('.')[0]}) takes "
            f"an item's `{pw['field']}` {took}, so every one of them is dropped where `{pw['field']}` is required. "
            f"Record `{pw['key']}` in each item's {pw['column']}: the {pw['field']} of the very thing the item is "
            "about, read from the item's own data (the document or record it came from) -- never one of whoever filed "
            "or published it, nor of something it merely mentions, and never made up. An item about no single one "
            f"(several, or none) gets none. Keep every key it writes now. " + _tests_note(mod))


_PAYLOAD_WRITER_RE = re.compile(
    r"^Python module `(?P<mod>\w+)\.py` -- step (?P<owner>[\w:]+)'s module: edit it in place \(the whole file, its "
    r"public names kept\)\. The `(?P<kind>[\w.-]+)` items it writes into `(?P<table>\w+)\.(?P<column>\w+)` carry "
    r"(?P<keys>.+?) -- and `(?P<reader>[\w.]+)` \(\w+\) takes an item's `(?P<field>\w+)` (?P<took>from .+?), so "
    r"every one of them is dropped where `\w+` is required\. Record `(?P<key>\w+)`", re.S)


_CONTRACT_HEAD_RE = re.compile(r"^Python module `(?P<mod>\w+)\.py` -- step (?P<owner>[\w:]+)'s module: edit it in "
                               r"place \(the whole file, its public names kept\)\. What it returns is handed on")
_CONTRACT_LINE_RE = re.compile(r"^- `(?P<consumer>[\w.]+)` requires each item of its `(?P<param>\w+)` to carry "
                               r"(?P<alts>.+?) \(it skips or fails an item without\); step (?P<step>[\w:]+) hands it "
                               r"what `(?P<producer>[\w.]+)` returns, and every dict this module builds for that "
                               r"carries only (?P<carries>.+?)\.$", re.M)


async def _refresh_payload_writer(db, job_id: str, node_key: str, prompt: str, cfg: dict,
                                  asked_by: str) -> dict | None:
    """§17.1842 — a payload writer's fix step asked again: its text re-rendered from the current template (the gap from
    its `tool_config`, or read back from the text of a step made before it was kept there)."""
    from app.modules import node_editor
    pw = cfg.get("payload_writer")
    m = _PAYLOAD_WRITER_RE.match(prompt)
    if not pw and m:
        took = m["took"]
        pw = {"table": m["table"], "column": m["column"], "kind": m["kind"], "field": m["field"],
              "reader": m["reader"], "keys": [k.strip(" `") for k in m["keys"].split(",")], "key": m["key"],
              "reads": [] if took.startswith("from nothing") else [k.strip(" `") for k in took[5:].split(",")]}
    if not pw or not m and not cfg.get("owner"):
        return None
    mod, owner = cfg.get("fixes_module") or m["mod"], cfg.get("owner") or m["owner"]       # type: ignore[index]
    new = _payload_writer_prompt(str(mod), str(owner), pw)
    if new == prompt:
        return {"node_key": node_key, "refreshed": False}
    out = await node_editor.edit_node(job_id, node_key, {"prompt_template": new, "tool_config": {
        **cfg, "owner": owner, "payload_writer": pw}}, edited_by=asked_by, db=db)
    if out.get("error"):
        logger.warning("payload_refresh_failed job=%s node=%s err=%s", job_id, node_key, out)
        return None
    return {"node_key": node_key, "refreshed": True}


async def refresh_contract_fix(db, job_id: str, node_key: str, asked_by: str) -> dict | None:
    """§17.1835 — asked again (reset) for a contract fix step: its text re-rendered from the current template and the
    module's current callers, so a corrected template reaches a fix step made before it. None when the step is not
    one; the gaps come from its `tool_config`, or -- a step made before they were kept there -- from its own text."""
    from sqlalchemy import text as _t

    from app.modules import engine_source, node_editor
    row = (await db.execute(_t("SELECT prompt_template, tool_config FROM dag_nodes WHERE job_id = :j AND node_key = :k"),
                            {"j": job_id, "k": node_key})).mappings().first()
    cfg = (row["tool_config"] if row and isinstance(row["tool_config"], dict) else {}) or {}
    if not cfg.get("contract"):
        return None
    if str(cfg["contract"]).startswith("payload:"):                       # §17.1842 — a payload writer's fix
        return await _refresh_payload_writer(db, job_id, node_key, str(row["prompt_template"] or ""), cfg, asked_by)
    prompt = str(row["prompt_template"] or "")
    head = _CONTRACT_HEAD_RE.match(prompt)
    gaps = cfg.get("gaps") or [
        {"producer": m["producer"], "consumer": m["consumer"], "param": m["param"],
         "missing": [[k.strip(" `") for k in alt.split(" or ")] for alt in m["alts"].split(" and ")],
         "carries": [k.strip(" `") for k in m["carries"].split(",")]}
        for m in _CONTRACT_LINE_RE.finditer(prompt)]
    mod, owner = cfg.get("fixes_module") or (head and head["mod"]), cfg.get("owner") or (head and head["owner"])
    if not (gaps and mod and owner and cfg.get("found_by")):
        return None
    rows = [r for r in await engine_source.code_rows(db, job_id) if r.get("node_key") != node_key]
    current = {m: c for m, (_p, c, _k) in engine_source.current_sources(rows).items()}
    new = _contract_prompt(str(mod), str(owner), str(cfg["found_by"]), gaps, _callers(current, str(mod)))
    if new == prompt:
        return {"node_key": node_key, "refreshed": False}
    out = await node_editor.edit_node(job_id, node_key, {"prompt_template": new, "tool_config": {
        **cfg, "owner": owner, "gaps": gaps}}, edited_by=asked_by, db=db)
    if out.get("error"):
        logger.warning("contract_refresh_failed job=%s node=%s err=%s", job_id, node_key, out)
        return None
    return {"node_key": node_key, "refreshed": True}


async def fix_upstream_defect(db, job_id: str, node_key: str, *, edited_by: str = "engine §17.1831") -> dict | None:
    """When a code step written for the engine has used its attempts and its sandbox refusals fail INSIDE another
    finished module -- a fault of that module (`engine_tests.CALLEE_CAUSES`), at its deepest frame -- the module gets a
    fix step (`<step>U<n>`: that module edited in place, with its tests, told the frame and the cause), and the step
    waits for it and starts again. A defect in an earlier module is fixed there, not worked around or retried
    forever: live (follow-up 5b4880c0 T6), f00ea97f:T4's `write_risk_check` bound a dict to a JSONB column and every
    attempt of the batch failed in it. §17.1833 — and when its code hands one finished module's dicts to another that
    requires a key none of them can carry (`engine_contracts.contract_gaps`), the module that builds those dicts gets
    the fix step, once per gap. None when nothing points at another module."""
    import json as _json

    from sqlalchemy import text as _t

    from app.modules import engine_source, node_editor
    from app.modules.engine_contracts import contract_gaps, payload_gaps
    from app.sandbox.engine_tests import callee_defects, files_of
    row = (await db.execute(_t(
        "SELECT n.id, n.title, n.prompt_template, n.tool, n.depends_on, n.output_text, j.refined_brief "
        "FROM dag_nodes n JOIN jobs j ON j.id = n.job_id WHERE n.job_id = :j AND n.node_key = :k"),
        {"j": job_id, "k": node_key})).mappings().first()
    if not row or str(row["tool"] or "").lower() != "codegen":
        return None
    brief = row["refined_brief"] if isinstance(row["refined_brief"], dict) else _json.loads(row["refined_brief"] or "{}")
    if not engine_source.targets_the_engine(brief):
        return None
    # §17.1832 — only the refusals since its last fix step finished: those before it are the defect already fixed.
    # Live (5b4880c0 T6, 2026-10-26): T6U1 fixed `write_risk_check`'s JSON bind; T6's next exhaustion re-read the
    # refusals from before it and added T6U2, then T6U3, T6U4 and T6U5 -- the same fixed frame, five times.
    # §17.2075 — oldest first, as the attempts ran: `found` keeps each module's defects (and so the fix steps U1, U2,
    # their frames and their first four tests) in the order it reads them; in heap order they were not repeatable.
    # `id` (a random UUID) only breaks a tie of `created_at` -- rows logged in one transaction -- deterministically.
    reasons = (await db.execute(_t(
        "SELECT details->>'reason' FROM execution_logs WHERE job_id = :j AND node_id = :n AND message LIKE :f "
        "AND created_at > COALESCE((SELECT max(l.created_at) FROM execution_logs l JOIN dag_nodes u ON u.id = l.node_id "
        " WHERE u.job_id = :j AND u.tool_config->>'found_by' = :k AND l.message LIKE '%-> done'), '-infinity') "
        "ORDER BY created_at, id"),
        {"j": job_id, "n": row["id"], "k": node_key, "f": "%-> failed"})).scalars().all()
    own = {engine_source.step_module({"prompt_template": row["prompt_template"], "title": row["title"]})} | \
        engine_source._written_modules(str(row["output_text"] or ""))
    owner: dict[str, str] = {}
    rows = await engine_source.code_rows(db, job_id)
    for r in rows:                                               # a finished module and the step that wrote it last
        if r.get("status") == "done" and r.get("node_key") != node_key:
            for m in engine_source._written_modules(str(r.get("output_text") or "")):
                owner[m] = str(r["node_key"])
    found: dict[str, list[dict]] = {}
    for reason in reasons:
        for d in callee_defects(reason or ""):
            # §17.1889 — the deepest frame may be the engine's own (`operator_ask.json.dumps` refusing a Decimal the
            # approval gate handed it): the module to fix is the deepest frame that is one of the job's
            mod = next((m for m in reversed(d.get("modules") or [d["module"]]) if m in owner and m not in own), None)
            if mod is not None:
                d = {**d, "module": mod}
                if d not in found.get(mod, []):
                    found.setdefault(mod, []).append(d)
    existing_rows = (await db.execute(_t("SELECT node_key, tool_config FROM dag_nodes WHERE job_id = :j"),
                                      {"j": job_id})).mappings().all()
    existing = {r["node_key"] for r in existing_rows}
    # §17.1833 — and the dicts its code hands one finished module from another that cannot carry a key the second
    # requires: fixed where those dicts are built, once per gap
    asked = {str((r["tool_config"] or {}).get("contract")) for r in existing_rows if isinstance(r["tool_config"], dict)}
    gaps: dict[str, list[dict]] = {}
    current = {m: c for m, (_p, c, k) in engine_source.current_sources(
        [r for r in rows if r.get("node_key") != node_key]).items()}
    for path, code in files_of({**dict(row), "node_key": node_key}).items():
        if not path.startswith("app/"):
            continue
        for g in contract_gaps(code, current):
            target = g["origin"][0] if len(g["origin"]) == 1 else g["producer"].split(".")[0]
            g["key"] = f"{g['consumer']}.{g['param']}:{'|'.join('/'.join(m) for m in g['missing'])}"
            if target in owner and target not in own and g["key"] not in asked:
                gaps.setdefault(target, []).append(g)
    # §17.1840 — and the kinds of item one finished module writes into a JSON column that another can never take a
    # field it requires from: the writers record it, then the reader reads it
    pgaps = [g for g in payload_gaps(current)
             if not any(a.startswith(f"payload:{g['table']}.{g['column']}:{g['by']}={g['kind']}:{g['field']}:")
                        for a in asked)
             and all(w in owner and w not in own for w in g["writers"])
             and g["reader"].split(".")[0] in owner and g["reader"].split(".")[0] not in own]
    if not found and not gaps and not pgaps:
        return None
    added: list[str] = []

    def _next_key() -> str:
        n = 1
        while f"{node_key}U{n}" in existing:
            n += 1
        existing.add(f"{node_key}U{n}")
        return f"{node_key}U{n}"

    for g in pgaps:
        contract = f"payload:{g['table']}.{g['column']}:{g['by']}={g['kind']}:{g['field']}"
        key = g["field"] if g["field"] in g["reads"] or not g["reads"] else g["reads"][0]
        rmod, rfn = g["reader"].split(".")
        took = (f"from {', '.join(f'`{k}`' for k in g['reads'])}" if g["reads"] else "from nothing (it gives every one "
                "an empty one)")
        wsteps: list[str] = []
        for wmod, wkeys in sorted(g["writers"].items()):
            fid = _next_key()
            pw = {"table": g["table"], "column": g["column"], "kind": g["kind"], "field": g["field"],
                  "reader": g["reader"], "reads": g["reads"], "keys": wkeys, "key": key}
            out = await node_editor.insert_node(job_id, {
                "node_key": fid, "title": f"Fix {wmod} (its {g['kind']} items lack {key})", "tool": "CodeGen",
                "node_type": "task", "depends_on": [],
                "tool_config": {"fixes_module": wmod, "found_by": node_key, "contract": f"{contract}:{wmod}",
                                "owner": owner[wmod], "payload_writer": pw},
                "prompt_template": _payload_writer_prompt(wmod, owner[wmod], pw),
            }, edited_by=edited_by, db=db)
            if out.get("error"):
                logger.warning("upstream_fix_insert_failed job=%s node=%s err=%s", job_id, node_key, out)
                return None
            wsteps.append(fid)
            added.append(fid)
        if key not in g["reads"]:
            fid = _next_key()
            out = await node_editor.insert_node(job_id, {
                "node_key": fid, "title": f"Fix {rmod} (read {g['kind']} items' {key})", "tool": "CodeGen",
                "node_type": "task", "depends_on": wsteps,
                "tool_config": {"fixes_module": rmod, "found_by": node_key, "contract": f"{contract}:{rmod}",
                                "owner": owner[rmod]},
                "prompt_template": (
                    f"Python module `{rmod}.py` -- step {owner[rmod]}'s module: edit it in place (the whole file, its "
                    f"public names kept). `{rfn}` takes a `{g['kind']}` item's `{g['field']}` {took}; its writers "
                    f"({', '.join(f'`{w}`' for w in sorted(g['writers']))}) now record it in the item's "
                    f"`{g['column']}` under `{key}` -- read it from there for `{g['kind']}` items, and keep every "
                    "other kind's rule. " + _tests_note(rmod)),
            }, edited_by=edited_by, db=db)
            if out.get("error"):
                logger.warning("upstream_fix_insert_failed job=%s node=%s err=%s", job_id, node_key, out)
                return None
            added.append(fid)
    for mod, gs in gaps.items():
        fid = _next_key()
        kept = [{k: g[k] for k in _GAP_KEYS} for g in gs]
        out = await node_editor.insert_node(job_id, {
            "node_key": fid, "title": f"Fix {mod} (what {node_key} hands on lacks a key)", "tool": "CodeGen",
            "node_type": "task", "depends_on": [],
            "tool_config": {"fixes_module": mod, "found_by": node_key, "contract": gs[0]["key"], "owner": owner[mod],
                            "gaps": kept},
            "prompt_template": _contract_prompt(mod, owner[mod], node_key, kept, _callers(current, mod)),
        }, edited_by=edited_by, db=db)
        if out.get("error"):
            logger.warning("upstream_fix_insert_failed job=%s node=%s err=%s", job_id, node_key, out)
            return None
        added.append(fid)
    for mod, defects in found.items():
        fid = _next_key()
        by_frame: dict[tuple[str, str], list[str]] = {}       # §17.1832 — one line per frame, its tests named once
        for d in defects:
            by_frame.setdefault((d["frame"], d["cause"]), []).append(d["test"])
        frames = "".join(f"- `{f}` (tests {', '.join(f'`{t}`' for t in tests[:4])}"
                         f"{f' and {len(tests) - 4} more' if len(tests) > 4 else ''}): {c}\n"
                         for (f, c), tests in list(by_frame.items())[:5])
        out = await node_editor.insert_node(job_id, {
            "node_key": fid, "title": f"Fix {mod} (found by {node_key}'s tests)", "tool": "CodeGen",
            "node_type": "task", "depends_on": [],
            "tool_config": {"fixes_module": mod, "found_by": node_key},
            "prompt_template": (
                f"Python module `{mod}.py` -- step {owner[mod]}'s module: edit it in place (the whole file, its public "
                f"names kept). Step {node_key}'s tests failed inside it, at its own code:\n{frames}Fix it there, in "
                f"every function of the module with the same fault. " + _tests_note(mod)),
        }, edited_by=edited_by, db=db)
        if out.get("error"):
            logger.warning("upstream_fix_insert_failed job=%s node=%s err=%s", job_id, node_key, out)
            return None
        added.append(fid)
    out2 = await node_editor.edit_node(job_id, node_key, {
        "depends_on": list(dict.fromkeys([*list(row["depends_on"] or []), *added]))}, edited_by=edited_by, db=db)
    if out2.get("error"):
        logger.warning("upstream_fix_edit_failed job=%s node=%s err=%s", job_id, node_key, out2)
        return None
    mods = sorted({*found, *gaps, *(w for g in pgaps for w in g["writers"]),
                   *(g["reader"].split(".")[0] for g in pgaps if (g["field"] if g["field"] in g["reads"]
                                                                 or not g["reads"] else g["reads"][0])
                     not in g["reads"])})
    logger.warning("engine_upstream_fix job=%s node=%s fixes=%s modules=%s", job_id, node_key, added, mods)
    return {"node_key": node_key, "fix_steps": added, "modules": mods}


# ── §17.1848 a code step that keeps repeating one refusal runs its next round on the other code model ──────────

#: the kinds of engine refusal a round can repeat -- one per line of a §17.1749 refusal
_REFUSAL_KINDS = (("stand-in", re.compile(r"\breplaces `\w+` \(`\w+`, a finished module that never leaves")),
                  ("delete", re.compile(r"\bdeletes from `\w+`, an append-only table")),
                  ("dict bind", re.compile(r"\bbinds a dict to `:\w+` through `text\(\)`")),
                  ("missing name", re.compile(r"\bhas no (?:parameter|attribute|name) `|\bnot written yet\b")),
                  ("syntax", re.compile(r"Python-syntax gate")))


#: §17.1923 — the sandbox's own count line: "3 failed, 19 passed in 2.42s", "1 failed, 23 errors in 2.55s"
#: §17.2445 — pytest's summary line, every outcome in any order: '3 failed, 19 passed, 4 warnings in 2.42s',
#: '19 passed, 1 skipped in 1.0s', '2 failed, 5 passed, 1 warning, 2 errors in 1.1s'. The fixed-order pattern knew no
#: warnings (routine: the sandbox ignores only DeprecationWarning), so those runs read "not a sandbox verdict" and the
#: §17.2002 kept-tests drop was skipped. Group 1 is the counts.
_PYTEST_OUTCOMES = r"failed|passed|errors?|skipped|warnings?|xfailed|xpassed|deselected|rerun"
_PYTEST_COUNTS_RE = re.compile(rf"(\d+ (?:{_PYTEST_OUTCOMES})(?:, \d+ (?:{_PYTEST_OUTCOMES}))*) in [\d.]+s\b")
_PYTEST_COUNT_RE = re.compile(rf"(\d+) ({_PYTEST_OUTCOMES})")
CONVERGING_ROUNDS = 2
#: §17.1925 — a round whose best sandbox run failed at most this many tests (or 5%) was near passing
NEAR_PASS_FAILS = 3


def sandbox_counts(reason: str) -> tuple[int, int] | None:
    """(failing, passing) from a sandbox refusal's pytest count line -- failed and errors both fail; None when the
    reason is not a sandbox run (a gate's refusal)."""
    out = None
    for m in _PYTEST_COUNTS_RE.finditer(reason or ""):           # §17.2445 — the LAST summary is the run's verdict
        n = {"failed": 0, "passed": 0, "error": 0}
        for num, kind in _PYTEST_COUNT_RE.findall(m.group(1)):
            k = "error" if kind.startswith("error") else kind
            if k in n:
                n[k] += int(num)
        if n["failed"] or n["passed"] or n["error"]:
            out = (n["failed"] + n["error"], n["passed"])
    return out


async def extend_converging_step(db, job_id: str, node_key: str, *, asked_by: str = "engine §17.1923") -> dict | None:
    """§17.1923 — a code step that used its attempts while CONVERGING -- its last sandbox run failed fewer tests than
    the first of the round, and passed at least as many as it failed -- gets another round (fresh attempts; what
    passed is kept, §17.1891), at most `CONVERGING_ROUNDS` times. Live (5b4880c0 API_ALPACA_AUDITF3, 2026-11-05
    03:4x UTC): a round ended at 3 failed / 19 passed, the step was marked failed, and the operator's agent reset it
    by hand. None when it does not apply."""
    import json as _json

    from sqlalchemy import text as _t

    from app.modules import node_editor
    row = (await db.execute(_t("SELECT id, tool, tool_config, max_retries FROM dag_nodes "
                               "WHERE job_id = :j AND node_key = :k"), {"j": job_id, "k": node_key})).mappings().first()
    if not row or str(row["tool"] or "").lower() != "codegen":
        return None
    cfg = row["tool_config"] if isinstance(row["tool_config"], dict) else _json.loads(row["tool_config"] or "{}")
    rounds = int(cfg.get("converging_rounds") or 0)
    if rounds >= CONVERGING_ROUNDS:
        return None
    reasons = (await db.execute(_t(
        "SELECT details->>'reason' FROM execution_logs WHERE job_id = :j AND node_id = :n AND message LIKE :f "
        "ORDER BY created_at DESC, id DESC LIMIT :m"),                 # §17.2075 — a tie at the cut-off, repeatable
        {"j": job_id, "n": row["id"], "f": "%-> failed", "m": int(row["max_retries"] or 3) + 1})).scalars().all()
    runs = [c for r in reversed(reasons) if (c := sandbox_counts(r or ""))]          # oldest first
    if len(runs) < 2:
        return None
    (first_fail, _p0), (last_fail, last_pass) = runs[0], runs[-1]
    # §17.1925 — or the round came within a few tests of passing at its best (live: API_ALPACA_AUDITF1, 2026-11-05
    # 04:28-04:36 UTC, 1 -> 5 -> 15 -> 8 failing of 76: the first draw nearly passed, the redraws regressed; last
    # against first said "not converging")
    best_fail, best_pass = min(runs, key=lambda r: (r[0], -r[1]))
    near = best_fail <= max(NEAR_PASS_FAILS, int(0.05 * (best_fail + best_pass)))
    if not ((last_fail < first_fail and last_pass >= last_fail) or near):
        return None
    out = await node_editor.edit_node(job_id, node_key, {
        "tool_config": {**cfg, "converging_rounds": rounds + 1,
                        "converging_from": [f"{f} failed / {p} passed" for f, p in runs]}},
        edited_by=asked_by, db=db)
    if out.get("error"):
        logger.warning("converging_round_failed job=%s node=%s err=%s", job_id, node_key, out)
        return None
    logger.warning("engine_converging_round job=%s node=%s round=%d runs=%s", job_id, node_key, rounds + 1, runs)
    return {"node_key": node_key, "round": rounds + 1, "runs": runs}


async def switch_code_model(db, job_id: str, node_key: str, *, asked_by: str = "engine §17.1848") -> dict | None:
    """When a CodeGen step has used its attempts and at least two of its last round's refusals are the same kind of
    engine refusal, its next round runs on another code model (§17.1953: from the coder, `model_cloud_heavy`), with fresh
    attempts. Live (follow-up 5b4880c0 T6, 2026-10-27): deepseek-v4-pro (pinned by the planner) stood in for a finished
    data module in its tests in every attempt of four rounds -- through exact refusals (§17.1836, verbatim since
    §17.1845) and the list of what may be mocked (§17.1839). Operator choice: switch the model. Once per step: a step
    that already switched is left to the next escalation. None when it does not apply."""
    import json as _json

    from sqlalchemy import text as _t

    from app.config import get_model
    from app.modules import node_editor
    row = (await db.execute(_t("SELECT id, tool, assigned_model, tool_config, max_retries FROM dag_nodes "
                               "WHERE job_id = :j AND node_key = :k"), {"j": job_id, "k": node_key})).mappings().first()
    if not row or str(row["tool"] or "").lower() != "codegen":
        return None
    cfg = row["tool_config"] if isinstance(row["tool_config"], dict) else _json.loads(row["tool_config"] or "{}")
    if cfg.get("model_switched_from"):
        return None
    reasons = (await db.execute(_t(
        "SELECT details->>'reason' FROM execution_logs WHERE job_id = :j AND node_id = :n AND message LIKE :f "
        "ORDER BY created_at DESC, id DESC LIMIT :m"),                 # §17.2075 — a tie at the cut-off, repeatable
        {"j": job_id, "n": row["id"], "f": "%-> failed", "m": int(row["max_retries"] or 3) + 1})).scalars().all()
    counts: dict[str, int] = {}
    for r in reasons:
        for kind, rx in _REFUSAL_KINDS:
            if rx.search(r or ""):
                counts[kind] = counts.get(kind, 0) + 1
    repeated = sorted(k for k, n in counts.items() if n >= 2)
    if not repeated:
        return None
    current = str(row["assigned_model"] or "").strip() or get_model("model_coder", None)
    coder, general = get_model("model_coder", None), get_model("model_general", None)
    heavy = get_model("model_cloud_heavy", None)
    # §17.1953 — from the coder, the step escalates to the HEAVY model (then general): the coder is the cheap first
    # draw, the heavy one is paid for only by the steps that keep being refused. With coder and general on one model
    # (2026-11-19: both deepseek-v4.1-flash) the old coder <-> general swap had nowhere to go. A step on another model
    # (pinned) goes to the coder first, as before.
    order = (heavy, general) if current == coder else (coder, heavy, general)
    other = next((m for m in order if m and m != current), None)
    if not other:
        return None
    out = await node_editor.edit_node(job_id, node_key, {
        "assigned_model": other, "tool_config": {**cfg, "model_switched_from": current, "switched_for": repeated}},
        edited_by=asked_by, db=db)
    if out.get("error"):
        logger.warning("model_switch_failed job=%s node=%s err=%s", job_id, node_key, out)
        return None
    logger.warning("engine_model_switch job=%s node=%s %s -> %s for=%s", job_id, node_key, current, other, repeated)
    return {"node_key": node_key, "from": current, "to": other, "for": repeated}


# ── §17.1793 a step too big for one output is split ──────────────────────────────────────────────────────────

#: a refusal that says the step left out a part of its OWN task
#: §17.1795 — never "is missing required argument(s)" (a call-shape refusal, §17.1756): live (f00ea97f T25, the
#: integration step) its signature refusals read as omissions and split a wiring step into a "data" half
_OMISSION_RE = re.compile(r"\b(?:entirely absent|is absent|are absent|was not written|were not written|not written at "
                          r"all|never (?:written|implemented|rendered)|missing the (?:explicitly )?required [^.]{0,60}?\b(?:export|"
                          r"deliverable|tests?|file)|required (?:export|deliverable|tests?)[^.]{0,80}\babsent)\b", re.I)


def _entry_prompt(own: str, data_mod: str, data_key: str, task: str) -> str:
    """The text of a split step's entry half.

    §17.1828 — it used to say "import every query and data function from the data module; never re-implement them
    here", absolutely. Live (follow-up 5b4880c0 T6, 2026-10-26): the data step was finished, the task needed proposals
    written "with model and data timestamps" and the only writer (an earlier job's ``write_proposal``) takes neither;
    the verifier failed the attempts that left them out, the name check refused the one that passed them to
    ``write_proposal``, and the text forbade the query the name check's own advice names. What the data module HAS
    is imported; what it does not have is written here.

    §17.1829 — its tests used to "mock the data module's functions". Live (same step, next run): it PASSED reading
    ``context["equity"]``, a key ``load_batch_context`` never returns, and ``signal["id"]``, a key no signal has --
    in production it proposes nothing -- because a mocked data module returns whatever the test says. The split's
    boundary is exactly the contract the tests must cross, so they run through the real data functions against the
    scratch database the sandbox provides (§17.1783).

    §17.1834 — model calls are mocked too. Live (same step, tenth run): `propose_trades` writes its rationale with a
    model; the text allowed mocking only the broker, network and clock, so attempts mocked `propose_trades` -- and the
    data functions with it -- wholesale, and the verifier refused every one."""
    return (
        f"Python module `{own}.py`: the part of this task that USES the data -- rendering / the exported entry "
        f"points. Import every query and data function `{data_mod}.py` (step {data_key}) has; never re-implement "
        f"those here. A query or write the task needs that neither it nor another finished module offers is "
        f"written in this module with `async_session` + `text` -- never by passing a function parameters it does "
        f"not take. The task: {task} In this same step also write `tests/test_{own}.py`: pytest tests of the "
        f"rendering / entry points that run through the real `{data_mod}` functions against the scratch database "
        f"(insert the rows they read, call the entry point, check what it returns and the rows it writes); mock only "
        f"what reaches outside the engine -- the broker, the network, model calls, the clock.")


_ENTRY_RE = re.compile(r"^Python module `(?P<own>[\w]+)\.py`: the part of this task that USES the data\b.*?"
                       r"`(?P<data>[\w]+)\.py` \(step (?P<key>[\w:]+)\).*?The task: (?P<task>.*?) In this same step "
                       r"also write `tests/", re.S)


async def _refresh_split_entry(db, job_id: str, node_key: str, prompt: str, asked_by: str) -> dict | None:
    """§17.1828 — asked again for a step that is already split: its entry text re-rendered from the current
    template (the data step and the task kept), so a corrected template reaches a split made before it."""
    from app.modules import node_editor
    m = _ENTRY_RE.match(prompt.strip())
    if not m:
        return None
    new = _entry_prompt(m["own"], m["data"], m["key"], m["task"].strip())
    if new == prompt.strip():
        return {"node_key": node_key, "data_step": m["key"], "data_module": m["data"], "refreshed": False}
    out = await node_editor.edit_node(job_id, node_key, {"prompt_template": new}, edited_by=asked_by, db=db)
    if out.get("error"):
        logger.warning("split_refresh_failed job=%s node=%s err=%s", job_id, node_key, out)
        return None
    return {"node_key": node_key, "data_step": m["key"], "data_module": m["data"], "refreshed": True}


async def split_oversized_step(db, job_id: str, node_key: str, *, min_omissions: int = 2,
                               asked_by: str | None = None) -> dict | None:
    """When a code step written for the engine has used its attempts and its refusals keep saying it LEFT OUT part of
    its own task, split it: a new data step (`<module>_data.py`: every query and data function the task needs) and the
    step itself as the part that uses them (rendering / entry point), standing on the data step. Live (job f00ea97f T24
    "Implement operator dashboard", 23 attempts): six queries, an HTML/CLI view and tests in one output -- every draw
    dropped `render_dashboard()` or the tests ("entirely absent"). Returns the split, or None when it does not apply
    (not engine code, already split, too few omissions). The step keeps its key and its dependents; edit_node resets it."""
    import json as _json

    from sqlalchemy import text as _t

    from app.modules import engine_source, node_editor
    row = (await db.execute(_t(
        "SELECT n.id, n.title, n.prompt_template, n.tool, n.tool_config, n.depends_on, j.refined_brief "
        "FROM dag_nodes n JOIN jobs j ON j.id = n.job_id WHERE n.job_id = :j AND n.node_key = :k"),
        {"j": job_id, "k": node_key})).mappings().first()
    if not row or str(row["tool"] or "").lower() != "codegen":
        return None
    brief = row["refined_brief"] if isinstance(row["refined_brief"], dict) else _json.loads(row["refined_brief"] or "{}")
    cfg = row["tool_config"] if isinstance(row["tool_config"], dict) else _json.loads(row["tool_config"] or "{}")
    if cfg.get("split") and asked_by and engine_source.targets_the_engine(brief):
        return await _refresh_split_entry(db, job_id, node_key, str(row["prompt_template"] or ""), asked_by)
    if not engine_source.targets_the_engine(brief) or cfg.get("split") or cfg.get("split_from"):
        return None
    reasons = (await db.execute(_t(
        "SELECT details->>'reason' FROM execution_logs WHERE job_id = :j AND node_id = :n AND message LIKE :f"),
        {"j": job_id, "n": row["id"], "f": "%-> failed"})).scalars().all()
    omissions = sum(1 for r in reasons if r and _OMISSION_RE.search(r))
    # §17.1821 — the operator may ask for the split whatever the refusals say. Live (follow-up 5b4880c0 T6, the daily
    # batch over six freshly fixed modules): ~15 attempts, each failing differently (an old parameter name, a patched
    # function that does not exist, a dict into a JSON column, wrong counts) -- never "left out", so the engine's own
    # trigger never fired; the operator chose "split T6 into smaller steps".
    if omissions < min_omissions and not asked_by:
        return None
    own = engine_source.step_module({"prompt_template": row["prompt_template"], "title": row["title"]})
    if not own:
        return None
    data_mod, data_key = f"{own}_data", f"{node_key}D"
    task = re.sub(r"\s*In this same step also write `tests/[^`]+`:.*?(?=(?: The operator|$))", " ",
                  str(row["prompt_template"] or ""), flags=re.S).strip()
    task = re.sub(r"^Python module `[^`]+`\.\s*", "", task)
    out = await node_editor.insert_node(job_id, {
        "node_key": data_key, "title": f"{row['title']} -- data", "tool": "CodeGen", "node_type": "task",
        "depends_on": list(row["depends_on"] or []),
        "tool_config": {"split_from": node_key},
        "prompt_template": (
            f"Python module `{data_mod}.py`: the DATA part of this task -- every query and data function it needs, "
            f"returning plain values; nothing that renders, formats or presents. The task: {task} In this same step "
            f"also write `tests/test_{data_mod}.py`: pytest tests of each function against the scratch database "
            "(insert the rows, call the function, check the result)."),
    }, edited_by=asked_by or "engine §17.1793", db=db)
    if out.get("error"):
        logger.warning("split_insert_failed job=%s node=%s err=%s", job_id, node_key, out)
        return None
    out2 = await node_editor.edit_node(job_id, node_key, {
        "depends_on": [*list(row["depends_on"] or []), data_key],
        "tool_config": {**cfg, "split": True},
        "prompt_template": _entry_prompt(own, data_mod, data_key, task),
    }, edited_by=asked_by or "engine §17.1793", db=db)
    if out2.get("error"):
        logger.warning("split_edit_failed job=%s node=%s err=%s", job_id, node_key, out2)
        return None
    logger.warning("engine_step_split job=%s node=%s data_step=%s omissions=%d", job_id, node_key, data_key, omissions)
    return {"node_key": node_key, "data_step": data_key, "data_module": data_mod, "omissions": omissions}


# ── §17.1907 the operator's three answers are checked against the engine ─────────────────────────────────────

_TABLE_RE = re.compile(r"\bop\.create_table\(\s*[\"'](\w+)[\"']")


def answered_by_the_engine(title: str) -> str | None:
    """Which of the questions whose answer the engine reads for itself `title` is: delivered | keys | run."""
    if _DELIVER_QUESTION_RE.match(title or ""):
        return "delivered"
    if _KEYS_QUESTION_RE.match(title or ""):
        return "keys"
    if _RUN_QUESTION_RE.match(title or ""):
        return "run"
    return None


def job_tables(files: dict[str, tuple[str, str]]) -> list[str]:
    """The tables a job's own Alembic revisions create, in order."""
    out: list[str] = []
    for path, (code, _k) in files.items():
        if path.startswith("alembic/versions/"):
            out += [t for t in _TABLE_RE.findall(code) if t not in out]
    return out


def wiring_modules(files: dict[str, tuple[str, str]]) -> list[str]:
    """§17.1905/§17.2004 — the job's lab entries: its modules that expose `install(app)` and that no other such module
    of the job imports (a helper the entry calls is part of it)."""
    from app.modules.module_reach import entries
    codes = {Path(p).stem: code for p, (code, _k) in files.items() if p.startswith("app/modules/")}
    return entries(codes, [m for m, c in codes.items() if re.search(r"^def install\(", c, re.M)])


def secrets_the_code_reads(files: dict[str, tuple[str, str]]) -> list[str]:
    """Every operator secret the job's modules read through `values_for` (§17.1857), from any public function or
    class -- what the keys question is answered by.

    §17.2003 — through the engine's own modules too (the job's copy winning), and from the route handlers a module
    function mounts. Live (69fe61c4, 2026-11-23): the dashboard calls the lab's `get_spy_benchmark`, which is in the
    engine, not the job, and reads the Alpaca keys; the delivery said "secrets read: -" and the page 500'd live."""
    import ast as _ast

    from app.modules.engine_contracts import secrets_read, view_routes
    from app.modules.engine_source import engine_module_sources
    mods = {Path(p).stem: code for p, (code, _k) in files.items() if p.startswith("app/modules/")}
    reach = {**engine_module_sources(), **mods}
    names: set[str] = set()
    for mod, code in mods.items():
        try:
            tree = _ast.parse(code)
        except SyntaxError:
            continue
        for _path, handler, _ln in view_routes(code):
            names |= set(secrets_read(reach, mod, handler))
        for n in tree.body:
            if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                names |= set(secrets_read(reach, mod, n.name))
            elif isinstance(n, _ast.ClassDef):
                for m in n.body:
                    if isinstance(m, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                        names |= set(secrets_read(reach, mod, f"{n.name}.{m.name}"))
    return sorted(k for k in names if k)


async def answer_unmet(db, job_id: str, title: str) -> dict | None:
    """§17.1907 — what the engine does not see yet for a question it reads the answer of itself: None when it sees
    it all, else {"evidence", "verdicts"} (the `not_yet` refusal of §17.1458). Live (5b4880c0 T10, 2026-11-04):
    "Are the … keys stored?" was a question any answer closed -- with no Alpaca key stored and no module in the engine
    -- and the check after it would have read an audit trail nothing had written.

    - delivered: each of the job's modules is in the running engine (importable from `app.modules`), each table its
      revisions create exists, and its wiring module was installed when the engine started (`app.labs`);
    - keys: every secret the job's code reads is stored (names only -- never a value);
    - run: every table the job created holds a row."""
    import importlib.util

    from sqlalchemy import text as _text_sql

    from app import labs
    from app.modules import engine_source
    from app.utils.sql_safe import ident
    kind = answered_by_the_engine(title)
    if kind is None:
        return None
    rows = await engine_source.code_rows(db, job_id)
    files = engine_source.job_files(rows)
    tables = job_tables(files)
    verdicts: list[str] = []
    if kind == "delivered":
        mods = [Path(p).stem for p in files if p.startswith("app/modules/")]
        verdicts += [f"`app.modules.{m}` is not in the running engine" for m in mods
                     if importlib.util.find_spec(f"app.modules.{m}") is None]
        have = {r[0] for r in (await db.execute(_text_sql(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"))).all()}
        verdicts += [f"table `{t}` does not exist (the job's revision has not run)" for t in tables if t not in have]
        # §17.1985 — and each static file it carries is in the engine's tree
        verdicts += [f"`{p}` is not in the running engine" for p in engine_source.job_static_files(rows)
                     if not (engine_source.ENGINE_PKG.parent / p).is_file()]
        wiring = wiring_modules(files)                                                    # §17.2004
        if not wiring:
            verdicts.append("no module of this job exposes `install(app)` -- nothing would start the lab")
        for m in wiring:
            state = labs.INSTALLED.get(m)
            if state != "installed":
                verdicts.append(f"`{m}` was not installed when the engine started ("
                                + (state or "not listed in `app/labs.py`") + ")")
    elif kind == "keys":
        stored = {r[0] for r in (await db.execute(_text_sql("SELECT name FROM runner_secrets"))).all()}
        verdicts += [f"secret `{k}` is not stored (Machines → Secrets)" for k in secrets_the_code_reads(files)
                     if k not in stored]
    else:
        for t in tables:
            try:
                async with db.begin_nested():
                    # §17.3260 — the name came out of the job's (model-written) revision: quoted only when plain
                    n = (await db.execute(_text_sql(f"SELECT count(*) FROM {ident(t)}"))).scalar_one()  # noqa: S608 — ident()-checked
            except Exception as exc:
                verdicts.append(f"table `{t}` cannot be read: {type(exc).__name__}")
                continue
            if not n:
                verdicts.append(f"table `{t}` holds no row -- the run has not written it")
    if not verdicts:
        return None
    return {"evidence": "; ".join(verdicts), "verdicts": verdicts}
