"""§17.3820 — the job's final deliverable carries the program files the code steps built, word for word.

Live (job 62bcf026 T16 "Emit final deliverable package", 2026-12-27 03:20): asked to assemble "the self-contained
program, the benchmark harness", the step -- its only dependency T15, a check -- had never been shown the code, and
wrote a different program from nothing: one `binary_collapse.py`, 40 invented questions, a logistic-regression
baseline, seed 42. That text became the job's deliverable; the five files T7–T11 built and checked were in none of it.

Now the deliverable step places a finished file with a line `<<file engine.py>>` (it is told so, §17.1565's report
instruction), and the engine puts the file there. Program code in the deliverable that no step built is taken out,
and a finished file it left out is added at the end: the program in the package is always the program the job built.

§17.3860 — and the documents. Live (job 62bcf026 T16, 2026-12-27 15:25): the package said the design document and the
run instructions were "reproduced in full in the upstream outputs above" -- outputs a reader of the package never
sees -- where the run before had named `design_document.md` and `README.md`. A finished step whose planned output is
a document (a design-doc section, run instructions, a guide …) is placed with `<<step T14>>` the same way, and one the
deliverable left out is added at the end, in plan order. §17.3870 — one the deliverable restated in its own words
replaces that section instead, so no document is in the package twice.
"""
from __future__ import annotations

import logging
import re

from sqlalchemy import text

logger = logging.getLogger("scaffold")

INSTRUCTION = (
    "\n\nTHE PROGRAM FILES ARE THE FINISHED ONES. Where this deliverable includes a file a code step built (its first "
    "line names it, e.g. `# engine.py`), write the line `<<file engine.py>>` by itself instead of the code: the engine "
    "puts the finished file there word for word. Do not write, shorten, rename or invent program code. Describe the "
    "program -- its files, its task set, its settings, how it is run -- only as the upstream steps above show them."
    "\n\nTHE DOCUMENTS ARE THE FINISHED ONES TOO. Where this deliverable includes a document an earlier step wrote (a "
    "design-document section, the run instructions, a guide), give it its heading or file name and write the line "
    "`<<step T14>>` (that step's key) by itself: the engine puts that step's finished text there word for word. Only "
    "a step that wrote a document can be placed this way -- not one that produced data, code, a check or a decision; "
    "a marker for any other step is removed with its heading. Never "
    "say a document is \"in the upstream outputs above\" -- the reader of this deliverable sees only this deliverable."
)
#: §17.4110 — a marker may sit in a pair of backticks, as the instruction above itself shows it (live, job 62bcf026 T16,
#: 2027-01-01 10:43: all ten markers written `<<step T2>>` / `<<file cli.py>>`, placed=[] for both, ten left raw)
_MARK_RE = re.compile(r"^[ \t]*(?P<tick>`?)<<\s*file\s+(?P<name>[\w./-]+?)\s*>>(?P=tick)[ \t]*$", re.M)
#: §17.3860 — a planned output that is a document the reader is meant to have
_DOCUMENT_RE = re.compile(r"\b(?:doc(?:ument(?:ation)?)?s?|section|instructions|readme|guide|manual|runbook|"
                          r"write-?up)\b", re.I)
_PY_BLOCK_RE = re.compile(r"```(?:python|py)[ \t]*\n(.*?)```", re.S)
#: a python block shorter than this many lines is an example or a snippet, not a program file
_PROGRAM_LINES = 12
REMOVED = "_[program code removed by the engine: no step of this job built it -- the finished files are in this package]_"


def wants_files(node: dict) -> bool:
    """The job's deliverable step (the output node, or a step marked deliverable), written by the model."""
    n = node or {}
    return bool(n.get("is_output_node") or n.get("is_deliverable")) and str(n.get("tool") or "LLM").lower() in ("llm", "")


def _norm(src: str) -> str:
    return "\n".join(ln.rstrip() for ln in (src or "").strip().splitlines())


def _block(src: str) -> str:
    return f"```python\n{src.strip()}\n```"


def is_document(row: dict) -> bool:
    """§17.3860 — a finished model step that wrote a document: a task (not a decision or a check) whose planned output
    says so. Over the 32 stored jobs with a model-written deliverable this picks one job's T2, T3, T4, T13, T14."""
    r = row or {}
    planned = r.get("planned_outputs") or []
    planned = " ".join(planned) if isinstance(planned, list) else str(planned)
    return (str(r.get("tool") or "LLM").lower() in ("llm", "") and str(r.get("node_type") or "task") == "task"
            and not (r.get("is_output_node") or r.get("is_deliverable")) and bool(_DOCUMENT_RE.search(planned)))


#: §17.4030 — a `<<step …>>` line with the heading the deliverable wrote right above it (blank lines between)
_HEADED_STEP_MARK_RE = re.compile(
    r"^(?:(?P<head>[ \t]*#{1,6}[ \t]+(?P<htext>[^\n]+?)[ \t]*\n(?:[ \t]*\n)*))?"
    r"[ \t]*(?P<tick>`?)<<\s*step\s+(?P<key>T\d+[A-Za-z0-9]*)\s*>>(?P=tick)[ \t]*$", re.M | re.I)   # §17.4110
_FIRST_HEADING_RE = re.compile(r"(?P<hashes>#{1,6})[ \t]+([^\n]+)")
_HEADING_WORD_RE = re.compile(r"[a-z0-9]+")
#: words that number or join a heading, not name it: "Part 2" and "Part 3" are not the same section
_GENERIC_HEADING_WORDS = frozenset({"part", "section", "chapter", "appendix", "the", "and", "of", "a", "an", "to", "for"})


def same_heading(above: str, own: str) -> bool:
    """§17.4030 — the heading the deliverable wrote above a marker (``above``) names the same section as the placed
    document's own opening heading (``own``). Words compared without case, punctuation, bare numbers (the deliverable
    renumbers parts) or words that only number or join ("part", "and"). Same: the same words; the document's heading words all in the one above; or the one above's words
    (two or more) all in the document's -- one generic word ("Design" over "… Design Document, Part 1") is not.
    Live (job 62bcf026 T16, 2026-12-28): "### Limits" over T3's "## Limits"; then, §17.4031, a draw that wrote
    "### Part 2 — Limits: what the method cannot do, …" over it and "### Part 4 — Test record: smoke test and measured
    run" over T13's "## Part 3 — Test Record: Smoke Test and Measured Run". Not the same: "Plain-language run
    instructions" over T14's "Before you start"."""
    wa = {w for w in _HEADING_WORD_RE.findall(above.lower()) if not w.isdigit() and w not in _GENERIC_HEADING_WORDS}
    wb = {w for w in _HEADING_WORD_RE.findall(own.lower()) if not w.isdigit() and w not in _GENERIC_HEADING_WORDS}
    if not wa or not wb:
        return False
    return wa == wb or wb <= wa or (len(wa) >= 2 and wa <= wb)


def assemble_documents(output: str, docs: dict[str, tuple[str, str]]) -> tuple[str, dict]:
    """§17.3860 — ``output`` with each `<<step KEY>>` replaced by that step's finished text, and every document it
    does not carry word for word added at the end (``docs``: key -> (title, text), in plan order)."""
    done: dict = {"placed": [], "unknown": [], "added": []}
    if not docs:
        return output, done
    upper = {k.upper(): k for k in docs}

    def place(m: re.Match) -> str:
        key = upper.get(m.group("key").upper())
        if key is None:
            # §17.4040 — nothing goes there: the marker and the heading written for it are removed, never left raw
            done["unknown"].append(m.group("key"))
            return ""
        done["placed"].append(key)
        body = docs[key][1].strip()
        own = _FIRST_HEADING_RE.match(body)
        if m.group("head") and own and (len(own.group("hashes")) == 1 or same_heading(m.group("htext"), own.group(2))):
            # §17.4030 — the document's own heading stays; §17.4031 — always over a titled document (a level-1 `#`
            # heading: live, "### Part 3 — Benchmark protocol …" over T4's "# … Design Document, Part 2")
            done.setdefault("heading_dropped", []).append(key)
            return body
        return (m.group("head") or "") + body

    out = _HEADED_STEP_MARK_RE.sub(place, output or "")
    present = _norm(out)
    out = _replace_restated(out, {k: v for k, v in docs.items() if _norm(v[1]) not in present},
                            [b.strip() for _t, b in docs.values()], done)
    have = _norm(out)
    missing = [k for k, (_t, body) in docs.items() if _norm(body) not in have]
    if missing:
        done["added"] = missing
        out = out.rstrip() + "\n\n## Documents (as the job's steps wrote them)\n\n" + "\n\n".join(
            f"### {k} — {docs[k][0]}\n\n{docs[k][1].strip()}" for k in missing) + "\n"
    return out, done


_HEADING_RE = re.compile(r"(?m)^(#{1,3}) [^\n]*\n")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{3,}")
#: §17.3870 — a section restates a document when this share of its words are the document's, and no other document
#: comes within the margin; a section shorter than the floor (distinct words) is never judged
_RESTATED, _RESTATED_MARGIN, _RESTATED_FLOOR = 0.85, 0.15, 60


def _words(s: str) -> set[str]:
    return {w.lower() for w in _WORD_RE.findall(s or "")}


def _sections(out: str) -> list[tuple[int, int, int]]:
    """(heading start, body start, end) of every `#`-`###` section; a section runs to the next heading of its level
    or a higher one, so a `##` part holds its `###` parts."""
    heads = [(m.start(), m.end(), len(m.group(1))) for m in _HEADING_RE.finditer(out)]
    spans = []
    for i, (a, body, level) in enumerate(heads):
        end = next((h[0] for h in heads[i + 1:] if h[2] <= level), len(out))
        spans.append((a, body, end))
    return spans


def _replace_restated(out: str, docs: dict[str, tuple[str, str]], finished: list[str], done: dict) -> str:
    """§17.3870 — a section the deliverable wrote in its own words for a document (it used no `<<step>>`) gets that
    document's finished text under its own heading, instead of the document being added a second time at the end.
    Live (job 62bcf026 T16, 2026-12-27 16:00): `##` Parts 1-4 and 6 restated T2, T3, T4, T13 and T14 (91-100% of each
    section's words are its document's; the next document's at most 76%), and the finished five followed in full.
    §17.3871 — at `###` too (16:40: Parts 1-3 under "## Design Document" restated T2, T4, T13 at 99/88/99%). The
    sections chosen are the largest that qualify, never overlap, and none lies inside a finished document already in
    the text."""
    if not docs:
        return out
    held: list[tuple[int, int]] = []                              # where finished documents already stand
    for f_raw in finished:
        at = out.find(f_raw) if f_raw else -1
        if at >= 0:
            held.append((at, at + len(f_raw)))
    vocab = {k: _words(body) for k, (_t, body) in docs.items()}
    best: dict[str, tuple[int, tuple[int, int, int]]] = {}        # doc -> (distinct words, section)
    for span in _sections(out):
        a, body, end = span
        sec = out[body:end]
        if "```" in sec or any(h0 < end and a < h1 for h0, h1 in held):
            continue                                              # code, or a finished document's own text
        ws = _words(sec)
        if len(ws) < _RESTATED_FLOOR:
            continue
        shares = sorted(((len(ws & v) / len(ws), k) for k, v in vocab.items()), reverse=True)
        top, key = shares[0]
        second = shares[1][0] if len(shares) > 1 else 0.0
        # the WHOLE restatement: of the sections that qualify for a document, the one with the most words -- a
        # `##` part over its own `###` children (live 16:00, Part 1's "### 1. What the program is given …")
        if top >= _RESTATED and top - second >= _RESTATED_MARGIN and len(ws) > best.get(key, (0, (0, 0, 0)))[0]:
            best[key] = (len(ws), span)
    chosen: list[tuple[tuple[int, int, int], str]] = []
    for key, (_size, span) in sorted(best.items(), key=lambda kv: -kv[1][0]):
        if all(span[2] <= c[0] or c[2] <= span[0] for c, _k in chosen):
            chosen.append((span, key))
    for (_a, body, end), key in sorted(chosen, key=lambda c: -c[0][0]):    # from the end, so offsets hold
        out = out[:body] + f"\n{docs[key][1].strip()}\n\n" + out[end:]
        done.setdefault("replaced", []).append(key)
    done["replaced"] = sorted(done.get("replaced", []), key=list(docs).index) if chosen else done.get("replaced", [])
    return out


def assemble(output: str, files: dict[str, str]) -> tuple[str, dict]:
    """``output`` with each `<<file NAME>>` replaced by that finished file, program code no step built taken out, and
    every finished file it does not carry added at the end. Returns (text, what was done)."""
    done = {"placed": [], "unknown": [], "removed": 0, "added": []}
    if not files:
        return output, done

    def place(m: re.Match) -> str:
        name = m.group("name")
        if name in files:
            done["placed"].append(name)
            return _block(files[name])
        done["unknown"].append(name)
        return m.group(0)

    out = _MARK_RE.sub(place, output or "")
    finished = {_norm(src) for src in files.values()}

    def keep(m: re.Match) -> str:
        body = m.group(1)
        if _norm(body) in finished or len(body.strip().splitlines()) < _PROGRAM_LINES:
            return m.group(0)
        done["removed"] += 1
        return REMOVED

    out = _PY_BLOCK_RE.sub(keep, out)
    carried = {_norm(b) for b in _PY_BLOCK_RE.findall(out)}
    missing = [name for name, src in sorted(files.items()) if _norm(src) not in carried]
    if missing:
        done["added"] = missing
        out = out.rstrip() + "\n\n## Program files (as the job's code steps built and checked them)\n\n" + "\n\n".join(
            f"### {name}\n\n{_block(files[name])}" for name in missing) + "\n"
    return out, done


async def with_finished_files(output: str, *, job_id: str, node_key: str) -> str:
    """`assemble` for the job's deliverable step; any other step's output is returned as it is. Never raises."""
    if not output:
        return output
    try:
        from app.database import async_session
        from app.sandbox.job_files import sibling_files
        async with async_session() as db:
            me = (await db.execute(text(
                "SELECT is_output_node, is_deliverable, tool FROM dag_nodes WHERE job_id = :j AND node_key = :k"),
                {"j": job_id, "k": node_key})).mappings().first()
            if not me or not wants_files(dict(me)):
                return output
            rows = (await db.execute(text(
                "SELECT node_key, output_text FROM dag_nodes WHERE job_id = :j AND lower(coalesce(tool, '')) = 'codegen' "
                "AND status = 'done' AND output_text IS NOT NULL ORDER BY execution_order"), {"j": job_id})).mappings().all()
            texts = (await db.execute(text(                                   # §17.3860 — the finished documents
                "SELECT node_key, title, tool, node_type, is_output_node, is_deliverable, planned_outputs, output_text "
                "FROM dag_nodes WHERE job_id = :j AND node_key <> :k AND status = 'done' AND output_text IS NOT NULL "
                "ORDER BY execution_order, node_key"), {"j": job_id, "k": node_key})).mappings().all()
        files, _own = sibling_files([dict(r) for r in rows], node_key, "")
        out, done = assemble(output, files)
        docs = {str(r["node_key"]): (str(r["title"] or ""), str(r["output_text"])) for r in texts if is_document(dict(r))}
        out, done_docs = assemble_documents(out, docs)
    except Exception as exc:                        # noqa: BLE001 — the step's own text stands; loud
        logger.error("package_files_failed job=%s node=%s err=%r", job_id, node_key, exc)
        return output
    if files:
        (logger.warning if (done["removed"] or done["added"] or done["unknown"]) else logger.info)(
            "package_files job=%s node=%s placed=%s added=%s removed=%d unknown=%s", job_id, node_key,
            done["placed"], done["added"], done["removed"], done["unknown"])
    if docs:
        (logger.warning if (done_docs["added"] or done_docs["unknown"]) else logger.info)(
            "package_documents job=%s node=%s placed=%s replaced=%s added=%s unknown=%s", job_id, node_key,
            done_docs["placed"], done_docs.get("replaced", []), done_docs["added"], done_docs["unknown"])
    return out
