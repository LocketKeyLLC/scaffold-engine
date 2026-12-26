"""§17.3640 — a code step's sandbox check runs with the job's other code files beside it.

Live (job 62bcf026, 2026-12-26): five CodeGen steps wrote a benchmark program as modules that import each other by
name (`from engine import infer`, `from baseline import baseline_answer`, `from harness import generate_scores`, `from
reporter import write_report`). The §17.434 exec-smoke ran each step's code ALONE, so every module that imported a
sibling was a "skip: sibling module not present" — the harness's `main()` and the CLI never ran. A run of the files
together would have failed at once: the harness read a `task_set.jsonl` no step writes, treated every consistency
row as a failure and refused to run, and scored two methods whose answers had different shapes. The design said the
program runs end to end; nothing checked it.

The files carry no names of their own (no `# path.py` header), so each finished code step's module name is read off
how the other steps import it: `from X import a, b` names the step whose top level defines `a` and `b`; `import X` and
`X.f(…)` the step that defines `f`. A step named nowhere keeps no file name and is not carried.
"""
from __future__ import annotations

import ast
import logging
import re
import sys
from typing import Optional

from app.modules.execution_codegen_gate import PYTHON_LANGS, extract_code_blocks

logger = logging.getLogger("scaffold")

_HEADER_RE = re.compile(r"^#\s*([A-Za-z_][\w]*)\.py\s*$")


def _source(output: str) -> str:
    """A step's Python, joined as the exec-smoke joins it (each `__future__` import once, at the top)."""
    blocks = [code for lang, code in extract_code_blocks(output or "") if lang in PYTHON_LANGS]
    futures = sorted({ln.strip() for b in blocks for ln in b.splitlines() if ln.strip().startswith("from __future__ import")})
    bodies = ["\n".join(ln for ln in b.splitlines() if not ln.strip().startswith("from __future__ import")) for b in blocks]
    return "\n".join(futures) + ("\n\n" if futures else "") + "\n\n".join(bodies)


def _tree(src: str) -> Optional[ast.Module]:
    try:
        return ast.parse(src)
    except (SyntaxError, ValueError):
        return None


def _defined(tree: ast.Module) -> set[str]:
    out: set[str] = set()
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, ast.Assign):
            out |= {t.id for t in n.targets if isinstance(t, ast.Name)}
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            out.add(n.target.id)
    return out


def _wanted(tree: ast.Module) -> dict[str, set[str]]:
    """The local modules a source imports, each with the names it takes from it."""
    out: dict[str, set[str]] = {}
    aliases: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module and not n.level and "." not in n.module:
            if n.module not in sys.stdlib_module_names:
                out.setdefault(n.module, set()).update(a.name for a in n.names if a.name != "*")
        elif isinstance(n, ast.Import):
            for a in n.names:
                if "." not in a.name and a.name not in sys.stdlib_module_names:
                    out.setdefault(a.name, set())
                    aliases[a.asname or a.name] = a.name
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in aliases:
            out[aliases[n.value.id]].add(n.attr)
    return out


def module_names(steps: list[dict]) -> dict[str, str]:
    """{node_key: module name} for the job's code steps, read off how the steps import each other."""
    trees: dict[str, ast.Module] = {}
    names: dict[str, str] = {}
    for s in steps:
        src = _source(str(s.get("output_text") or ""))
        tree = _tree(src) if src.strip() else None
        if tree is None:
            continue
        trees[str(s["node_key"])] = tree
        first = src.lstrip().splitlines()[0] if src.strip() else ""
        if m := _HEADER_RE.match(first):
            names[str(s["node_key"])] = m.group(1)
    defined = {k: _defined(t) for k, t in trees.items()}
    for k, t in trees.items():
        for mod, wanted in _wanted(t).items():
            if mod in names.values() or not wanted:
                continue
            fits = [o for o, d in defined.items() if o != k and o not in names and wanted <= d]
            if len(fits) == 1:
                names[fits[0]] = mod
    return names


def sibling_files(steps: list[dict], node_key: str, own_output: str) -> tuple[dict[str, str], Optional[str]]:
    """The files to put beside a step's code: every other named code step's module, and (when the job names it) the
    step's own code under its own name too, so its tests' `from <own> import …` resolves. Returns (files, own name)."""
    rows = [s for s in steps if str(s.get("node_key")) != node_key] + [{"node_key": node_key, "output_text": own_output}]
    names = module_names(rows)
    files = {f"{names[str(s['node_key'])]}.py": _source(str(s.get("output_text") or ""))
             for s in rows if str(s["node_key"]) in names and str(s["node_key"]) != node_key}
    own = names.get(node_key)
    if own:
        files[f"{own}.py"] = _source(own_output)
    return files, own


async def job_exec_smoke(job_id: str, node_key: str, output: str):
    """§17.3640 — the §17.434 exec-smoke of one code step, run with the job's other finished code steps beside it."""
    from sqlalchemy import text

    from app.database import async_session
    from app.modules import execution_agent as _ea      # its name, so a test's patch of the executor's check holds
    files: dict[str, str] = {}
    try:
        async with async_session() as db:
            rows = (await db.execute(text(
                "SELECT node_key, output_text FROM dag_nodes WHERE job_id = :j AND lower(coalesce(tool, '')) = 'codegen' "
                "AND status = 'done' AND output_text IS NOT NULL ORDER BY execution_order"), {"j": job_id})).mappings().all()
        files, own = sibling_files([dict(r) for r in rows], node_key, output)
        if files:
            logger.info("job_exec_smoke_files job=%s node=%s own=%s files=%s", job_id, node_key, own or "-", sorted(files))
    except Exception as exc:                          # the step's own run still happens, alone, as before
        logger.warning("job_exec_smoke_files_failed job=%s node=%s err=%r", job_id, node_key, exc)
    return await _ea.codegen_exec_smoke(output, siblings=files) if files else await _ea.codegen_exec_smoke(output)
