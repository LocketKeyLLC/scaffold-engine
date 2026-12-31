"""§17.4080 — a code step revising its last version keeps the data it was not asked to change.

A revision is written out whole, so every line of the old version is drawn again -- and lines nobody asked about change
with it. Live (job 62bcf026 T9, 2026-12-27): two operator reviews asked only how the scores are requested from Ollama
("fix how the scores are asked for and read, keep everything else as it is"); both revisions also rewrote `TASK_SET`,
the embedded benchmark questions -- six records (Q5-Q7, Q15-Q17) the second time, on the same inputs. The prompt
already said to keep it; a guard after the draw is what holds.

The rule, after the draw and before any check reads it: on a revision that carries an ask -- text added to the step
since the version it revises, such as an operator review -- written on the SAME inputs as that version, a top-level
data definition (`NAME = ...`) the new draft changed is put back as it was, unless the ask -- the
text added to the step since that version, and a refusal it carries -- names it, or something it is built from changed
too (a helper it calls, a constant it reads). Functions are left as drawn: an asked change can need its callers to move
with it, and a data value rarely does. Added and removed definitions are left as drawn.

A rerun with no ask is left as drawn: it is asked to do the step again, not to keep it. Measured on every same-input
code revision stored (15, 2026-12-29): the guard without this condition also fired on two plain reruns -- one of them
T9's 2026-12-26 19:55 rerun, which replaced twelve invented questions with the 20 approved ones; it would have put the
invented ones back.
"""
from __future__ import annotations

import ast
import difflib
import json
import logging
import re
from typing import Optional

from sqlalchemy import text

logger = logging.getLogger("scaffold")

_BLOCK_RE = re.compile(r"```(?:python|py)[ \t]*\n(.*?)```", re.S)
_PATH_RE = re.compile(r"#\s*([\w./-]+\.py)\s*$")


def _blocks(output: str) -> dict[str, str]:
    """The Python blocks of an output by the path their `# path.py` first line names, else by position."""
    out: dict[str, str] = {}
    for i, code in enumerate(_BLOCK_RE.findall(output or "")):
        first = code.lstrip().splitlines()[0] if code.strip() else ""
        m = _PATH_RE.match(first)
        out.setdefault(m.group(1) if m else f"#{i}", code)
    return out


def _top(tree: ast.Module, src: str) -> dict[str, tuple[ast.stmt, str]]:
    """Each top-level definition of a module by name: functions, classes, and single-name assignments."""
    out: dict[str, tuple[ast.stmt, str]] = {}
    for n in tree.body:
        name = None
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = n.name
        elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            name = n.targets[0].id
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
            name = n.target.id
        if name:
            out[name] = (n, ast.get_source_segment(src, n) or "")
    return out


def _restore(base: str, new: str, ask: str) -> tuple[str, list[str]]:
    """`new` with each changed, unasked data definition of `base` put back (one module)."""
    try:
        bt, nt = ast.parse(base), ast.parse(new)
    except SyntaxError:
        return new, []
    btop, ntop = _top(bt, base), _top(nt, new)
    lines = new.splitlines()
    spans: list[tuple[int, int, str, str]] = []
    for name, (bnode, btext) in btop.items():
        if not isinstance(bnode, (ast.Assign, ast.AnnAssign)) or name not in ntop:
            continue
        nnode, ntext = ntop[name]
        if btext == ntext or not isinstance(nnode, (ast.Assign, ast.AnnAssign)):
            continue
        if re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", ask):
            continue                                            # the ask names it
        refs = {x.id for x in ast.walk(bnode.value) if isinstance(x, ast.Name)} if bnode.value else set()
        if any(r in btop and (r not in ntop or ntop[r][1] != btop[r][1]) for r in refs - {name}):
            continue                                            # what it is built from moved too
        spans.append((nnode.lineno, nnode.end_lineno or nnode.lineno, btext, name))
    for a, b, btext, _ in sorted(spans, key=lambda s: -s[0]):
        lines[a - 1:b] = btext.splitlines()
    out = "\n".join(lines) + ("\n" if new.endswith("\n") else "")
    try:
        ast.parse(out)
    except SyntaxError:
        return new, []
    return out, [s[3] for s in sorted(spans)]


def keep_unasked_data(base: str, new: str, ask: str) -> tuple[str, list[str]]:
    """§17.4080 — the draft `new` with every top-level data definition it changed from `base` and the `ask` does not
    name put back as `base` had it, file by file. Returns the output and the names restored (as `path:NAME`); with
    no ask, the draft as it is."""
    if not (ask or "").strip():
        return new, []
    bblocks, restored = _blocks(base), []
    done: dict[str, str] = {}
    for key, code in _blocks(new).items():
        if key in bblocks:
            fixed, names = _restore(bblocks[key], code, ask)
            if names:
                done[code] = fixed
                restored += [f"{key}:{n}" for n in names]
    if not done:
        return new, []
    return _BLOCK_RE.sub(lambda m: m.group(0).replace(m.group(1), done.get(m.group(1), m.group(1)), 1), new), restored


def added_text(before: str, after: str) -> str:
    """The text `after` adds to `before` (what an edit of the step asked for)."""
    sm = difflib.SequenceMatcher(None, before or "", after or "", autojunk=False)
    return "\n".join((after or "")[j1:j2] for op, _, _, j1, j2 in sm.get_opcodes() if op in ("insert", "replace"))


async def _base_and_ask(db, job_id: str, node_key: str) -> tuple[str, str, str]:
    """The version the step revises (as `decision_pause.previous_version` picks it), the input fingerprint of the run
    that wrote it, and the text added to the step since."""
    named = (await db.execute(text(
        "SELECT after->>'base_edit' FROM dag_node_edits WHERE job_id = :j AND node_key = :k AND op = 'reset' "
        "AND after ? 'cascade' ORDER BY id DESC LIMIT 1"), {"j": job_id, "k": node_key})).scalar()
    row = (await db.execute(text(
        "SELECT id, created_at, before->>'output_text' FROM dag_node_edits WHERE job_id = :j AND node_key = :k "
        "AND op = 'reset' AND before->>'status' = 'done' AND COALESCE(before->>'output_text', '') <> '' "
        "AND (CAST(:b AS bigint) IS NULL OR id = CAST(:b AS bigint)) ORDER BY id DESC LIMIT 1"),
        {"j": job_id, "k": node_key, "b": int(named) if named and str(named).isdigit() else None})).first()
    if not row or not row[2]:
        return "", "", ""
    inputs = (await db.execute(text(
        "SELECT COALESCE(l.details->>'inputs', '') FROM execution_logs l JOIN dag_nodes n ON n.id = l.node_id "
        "WHERE n.job_id = :j AND n.node_key = :k AND l.message LIKE '%-> done' AND l.created_at <= :at "
        "ORDER BY l.created_at DESC LIMIT 1"), {"j": job_id, "k": node_key, "at": row[1]})).scalar() or ""
    edits = (await db.execute(text(
        "SELECT before, after FROM dag_node_edits WHERE job_id = :j AND node_key = :k AND op = 'edit' AND id > :id "
        "ORDER BY id"), {"j": job_id, "k": node_key, "id": row[0]})).all()
    asks = []
    for b, a in edits:
        b, a = (json.loads(x) if isinstance(x, str) else (x or {}) for x in (b, a))
        if "prompt_template" in a:
            asks.append(added_text(str(b.get("prompt_template") or ""), str(a.get("prompt_template") or "")))
    return str(row[2]), str(inputs), "\n".join(asks)


async def keep_unasked(output: str, *, tool: object, node_snapshot: dict, job_id: str, node_key: str) -> str:
    """§17.4080 — `keep_unasked_data` on a code step revising its last finished version on the same inputs with an
    ask; the output unchanged otherwise (another tool, a retry carrying its own refused draft, no such version, other
    inputs, no ask)."""
    if str(tool or "").lower() != "codegen" or node_snapshot.get("prior_draft") or not job_id:
        return output
    try:
        from app.database import async_session
        async with async_session() as db:
            base, inputs, ask = await _base_and_ask(db, job_id, node_key)
    except Exception as exc:                       # noqa: BLE001 — the draft stands as drawn
        logger.warning("revision_guard_unreadable job=%s node=%s err=%r", job_id, node_key, exc)
        return output
    now = str(node_snapshot.get("inputs_sig") or "")
    if not base or not inputs or inputs != now or not ask.strip():
        return output
    ask += "\n" + str(node_snapshot.get("last_verification_reason") or "")
    out, restored = keep_unasked_data(base, output, ask)
    if restored:
        logger.warning("revision_kept_unasked job=%s node=%s restored=%r", job_id, node_key, restored)
    return out
