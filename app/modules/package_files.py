"""§17.3820 — the job's final deliverable carries the program files the code steps built, word for word.

Live (job 62bcf026 T16 "Emit final deliverable package", 2026-12-27 03:20): asked to assemble "the self-contained
program, the benchmark harness", the step -- its only dependency T15, a check -- had never been shown the code, and
wrote a different program from nothing: one `binary_collapse.py`, 40 invented questions, a logistic-regression
baseline, seed 42. That text became the job's deliverable; the five files T7–T11 built and checked were in none of it.

Now the deliverable step places a finished file with a line `<<file engine.py>>` (it is told so, §17.1565's report
instruction), and the engine puts the file there. Program code in the deliverable that no step built is taken out,
and a finished file it left out is added at the end: the program in the package is always the program the job built.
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
)
_MARK_RE = re.compile(r"^[ \t]*<<\s*file\s+([\w./-]+?)\s*>>[ \t]*$", re.M)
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


def assemble(output: str, files: dict[str, str]) -> tuple[str, dict]:
    """``output`` with each `<<file NAME>>` replaced by that finished file, program code no step built taken out, and
    every finished file it does not carry added at the end. Returns (text, what was done)."""
    done = {"placed": [], "unknown": [], "removed": 0, "added": []}
    if not files:
        return output, done

    def place(m: re.Match) -> str:
        name = m.group(1)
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
        files, _own = sibling_files([dict(r) for r in rows], node_key, "")
        out, done = assemble(output, files)
    except Exception as exc:                        # noqa: BLE001 — the step's own text stands; loud
        logger.error("package_files_failed job=%s node=%s err=%r", job_id, node_key, exc)
        return output
    if files:
        (logger.warning if (done["removed"] or done["added"] or done["unknown"]) else logger.info)(
            "package_files job=%s node=%s placed=%s added=%s removed=%d unknown=%s", job_id, node_key,
            done["placed"], done["added"], done["removed"], done["unknown"])
    return out
