"""§17.4100 — a finished code step that imports a name whose interface changed is reopened.

A step reset on its own (`cascade: false`, §17.1284) keeps its finished dependents as they are. When it finishes again
with a different interface, a dependent that imports from it is left built on a module that no longer exists. Live (job
62bcf026): T11's `cli.py` finished 2026-12-27 01:25 on T9's harness; T9's scoring review then changed
`score_with_ollama` to return `{"scores", "no_preference"}` and added `load_or_score` (which saves after every
question). T11 stayed done: `cli.py score` printed "Scored 2 questions" (the new dict's two keys) and saved nothing until
the end. Measured on every finished code step stored (59 importing pairs, 2026-12-31): this was the only one whose
imported interface had changed after it finished.

The rule, when a code step finishes: for each finished code step that depends on it directly and imports names from its
modules, compare those names' interfaces (`code_interface.python_interface`: signature, what it reads, returns and
writes) in the version the dependent finished on with the new one; if any changed, reset the dependent (`reset_node`,
no cascade) so it is rebuilt on the module as it now is. Its rerun revises its last version (§17.3810) and is told which
steps it builds on finished again (§17.3990).
"""
from __future__ import annotations

import ast
import logging
import re
from typing import Optional

from sqlalchemy import text

logger = logging.getLogger("scaffold")

_BLOCK_RE = re.compile(r"```(?:python|py)[ \t]*\n(.*?)```", re.S)


def _modules(row: dict) -> set[str]:
    """The importable module names of the files a code step writes."""
    from app.sandbox.engine_tests import files_of
    return {p.rsplit("/", 1)[-1].removesuffix(".py") for p in files_of(row)}


def imported_names(output: str, modules: set[str]) -> set[str]:
    """The names `output`'s code imports from any of `modules` (`from m import a, b`; `import m` then `m.a`)."""
    names: set[str] = set()
    for src in _BLOCK_RE.findall(output or ""):
        try:
            tree = ast.parse(src)
        except (SyntaxError, ValueError, MemoryError, RecursionError):
            continue
        aliases = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.module and n.module.split(".")[-1] in modules:
                names |= {a.name for a in n.names if a.name != "*"}
            elif isinstance(n, ast.Import):
                aliases |= {a.asname or a.name for a in n.names if a.name.split(".")[-1] in modules}
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in aliases:
                names.add(n.attr)
    return names


def _entry(iface: Optional[str], name: str) -> Optional[str]:
    """One name's entry in a rendered interface (a `def` line, or a class with its members); None when absent."""
    m = re.search(rf"\n((?:async )?def {re.escape(name)}\(.*?|class {re.escape(name)}\b.*?|{re.escape(name)}(?:: [^\n]*)? = [^\n]*)"
                  r"(?=\n(?:async )?def |\nclass |\n\w+(?:: [^\n]*)? = |\n```|\Z)", "\n" + (iface or ""), re.S)
    return m.group(1).strip() if m else None


def changed_names(old: str, new: str, names: set[str]) -> list[str]:
    """The `names` whose interface differs between the two outputs of a code step."""
    from app.modules.code_interface import python_interface
    a, b = python_interface(old), python_interface(new)
    if a is None or b is None:
        return []
    return sorted(n for n in names if _entry(a, n) != _entry(b, n))


async def reopen_stale_importers(db, job_id: str, node_key: str, *, tool: object, status: str) -> list[str]:
    """§17.4100 — after `node_key` finished: reset each finished code step directly on it whose imported interface
    changed since it finished. Returns the keys reset (none for another tool or a step that did not finish)."""
    if str(tool or "").lower() != "codegen" or status != "done":
        return []
    from app.modules.node_editor import reset_node
    from app.utils.savepoint import savepoint
    reopened: list[str] = []
    try:
        async with savepoint(db):       # optional work on the settling step's session: a failure rolls back only this
            rows = (await db.execute(text(
                "SELECT * FROM dag_nodes WHERE job_id = :j AND superseded_by IS NULL AND (node_key = :k OR "
                "(:k = ANY(depends_on) AND status = 'done' AND lower(COALESCE(tool, '')) = 'codegen'))"),
                {"j": job_id, "k": node_key})).mappings().all()
            me = next((dict(r) for r in rows if r["node_key"] == node_key), None)
            mods = _modules(me) if me else set()
            for d in (dict(r) for r in rows if r["node_key"] != node_key):
                names = imported_names(str(d.get("output_text") or ""), mods) if mods else set()
                if not names or not d.get("completed_at"):
                    continue
                # the version it finished on: the first finished pre-image saved after it finished
                old = (await db.execute(text(
                    "SELECT before->>'output_text' FROM dag_node_edits WHERE job_id = :j AND node_key = :k "
                    "AND op = 'reset' AND before->>'status' = 'done' AND COALESCE(before->>'output_text', '') <> '' "
                    "AND created_at > :t ORDER BY id LIMIT 1"), {"j": job_id, "k": node_key, "t": d["completed_at"]})
                       ).scalar()
                changed = changed_names(str(old), str((me or {}).get("output_text") or ""), names) if old else []
                if changed:
                    await reset_node(job_id, d["node_key"], edited_by="engine:interface_changed", db=db, commit=False)
                    logger.warning("importer_reopened job=%s node=%s on=%s changed=%s", job_id, d["node_key"],
                                   node_key, changed)
                    reopened.append(d["node_key"])
    except Exception as exc:                       # noqa: BLE001 — the finished step stands; the check is logged
        logger.error("stale_importers_check_failed job=%s node=%s err=%r", job_id, node_key, exc)
        return []
    return reopened
