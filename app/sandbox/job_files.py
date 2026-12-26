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

§17.3650 — and a failure raised inside a sibling's file is named as such. Live (job 62bcf026 T9, 2026-12-26): the
harness's run ended in `engine.py` line 283, `key = q["key"]` (T7's `check_consistency` reads a field the harness's
question records do not have). The refusal was the bare traceback; the three attempts, each handed its draft and told
to correct it, returned it byte for byte (md5 f262f349…, 29,314 chars) -- nothing said the failing line was another
step's code, nor what it reads. Now the refusal names the step that owns the file, the line, the caller's line, and
the sibling function's code.
"""
from __future__ import annotations

import ast
import logging
import re
import sys
from typing import Optional

from app.modules.execution_codegen_gate import python_code_blocks

logger = logging.getLogger("scaffold")

_HEADER_RE = re.compile(r"^#\s*([A-Za-z_][\w]*)\.py\s*$")
_FRAME_RE = re.compile(r'^\s*File "[^"\n]*/([A-Za-z_]\w*\.py)", line (\d+), in (\S+)\s*$', re.M)
_SIBLING_CODE_KEEP = 4000


def _source(output: str) -> str:
    """A step's Python, joined as the exec-smoke joins it (each `__future__` import once, at the top)."""
    blocks = python_code_blocks(output or "")              # §17.3690 — a bare module too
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


def _function_name_at(src: str, line: int) -> str:
    """§17.3680 — the name of the innermost function holding `line` ('' if none): a traceback frame of a generator
    expression, comprehension or lambda is named `<genexpr>`; the refusal names the function it is written in."""
    tree = _tree(src)
    best = None
    for n in ast.walk(tree) if tree else ():
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno <= line <= (n.end_lineno or n.lineno):
            if best is None or n.lineno >= best.lineno:
                best = n
    return best.name if best is not None else ""


def _function_at(src: str, line: int) -> str:
    """The source of the innermost top-level function or method holding `line`, else the lines around it."""
    tree = _tree(src)
    best = None
    for n in ast.walk(tree) if tree else ():
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno <= line <= (n.end_lineno or n.lineno):
            if best is None or n.lineno >= best.lineno:
                best = n
    lines = src.splitlines()
    if best is not None:
        start = min([d.lineno for d in best.decorator_list] + [best.lineno])
        out = "\n".join(lines[start - 1:best.end_lineno])
    else:
        out = "\n".join(lines[max(0, line - 8):line + 4])
    return out if len(out) <= _SIBLING_CODE_KEEP else out[:_SIBLING_CODE_KEEP] + "\n# … (cut)"


_EXC_RE = re.compile(r"^(\w+(?:\.\w+)*)(?::\s?(.*))?$")


def _what_failed(reason: str) -> str:
    """§17.3700 — what the raising line found wrong with the data, by the exception it raised. Live (job 62bcf026 T9,
    2026-12-26, 13:36): `StopIteration` from `next(c for c in q["candidates"] if c["value"] == key …)` -- T9's keys
    were strings ('50.0') and the values numbers (50.0) -- was told "the data this step hands it does not have that";
    T9 had both fields, kept the data, and failed three times on the same line."""
    last = next((ln.strip() for ln in reversed((reason or "").splitlines())
                 if ln.strip() and not ln.startswith((" ", "\t")) and _EXC_RE.match(ln.strip())), "")
    m = _EXC_RE.match(last)
    exc, msg = (m.group(1).rsplit(".", 1)[-1], (m.group(2) or "").strip()) if m else ("", "")
    if exc == "KeyError":
        return f"what this step passes has no key {msg}" if msg else "what this step passes lacks a key that line reads"
    if exc == "StopIteration":
        return ("it looks for a match in what this step passes and finds none: no item passes the test on that line. "
                "Every field is there -- compare the values: they must be equal in type as well as value (a number "
                "such as 50.0 never equals a string such as '50.0')")
    if exc == "TypeError":
        return f"a value this step passes has the wrong type ({msg})" if msg else "a value this step passes has the wrong type"
    if exc == "IndexError":
        return "it reads past the end of a sequence this step passes (too few items)"
    if exc == "AttributeError":
        return f"a value this step passes is not the kind of object that line expects ({msg})"
    if exc == "ValueError":
        return f"a value this step passes is the right type but not a value that line accepts ({msg})"
    return f"it fails on what this step passes it ({exc}: {msg})" if exc else "it fails on what this step passes it"


def name_the_sibling(reason: str, files: dict[str, str], owners: dict[str, tuple[str, str]],
                     own: Optional[str], own_src: str = "") -> str:
    """§17.3650 — a refusal whose traceback ends in another step's file, told so: which step wrote that file, the line
    that raised, the step's own line that called into it, and the sibling function's code. `owners`: {file name:
    (node_key, title)}. Any other refusal is returned as it is."""
    frames = _FRAME_RE.findall(reason or "")
    if not frames:
        return reason
    fname, line, func = frames[-1]
    if fname == "solution.py" or fname == f"{own}.py" or fname not in files or fname not in owners:
        return reason
    key, title = owners[fname]
    src = files[fname]
    if func.startswith("<"):                                  # `<genexpr>`, `<listcomp>`, `<lambda>`
        func = _function_name_at(src, int(line)) or func
    lines = src.splitlines()
    at = lines[int(line) - 1].strip() if 0 < int(line) <= len(lines) else ""
    mine = [int(ln) for f, ln, _fn in frames if f == "solution.py" or f == f"{own}.py"]
    caller = ""
    if mine:                                   # the step's own code ran as solution.py: its lines are the step's
        said = (own_src or "").splitlines()
        text = said[mine[-1] - 1].strip() if 0 < mine[-1] <= len(said) else ""
        caller = f" Your code calls into it at its line {mine[-1]}" + (f", `{text}`." if text else ".")
    return (
        f"{reason}\n\n§17.3650 the error is raised in `{fname}`, the code of step {key} (\"{title}\") -- not this "
        f"step's code, and not yours to change: `{func}` at its line {line} runs `{at}`, and "
        f"{_what_failed(reason)}.{caller} Change THIS step's code so what it passes is what `{func}` reads. "
        f"`{func}` as step {key} wrote it:\n```python\n{_function_at(src, int(line))}\n```"
    )


async def job_exec_smoke(job_id: str, node_key: str, output: str):
    """§17.3640 — the §17.434 exec-smoke of one code step, run with the job's other finished code steps beside it."""
    from sqlalchemy import text

    from app.database import async_session
    from app.modules import execution_agent as _ea      # its name, so a test's patch of the executor's check holds
    files: dict[str, str] = {}
    owners: dict[str, tuple[str, str]] = {}
    own: Optional[str] = None
    drafts: dict[str, str] = {}
    try:
        async with async_session() as db:
            rows = (await db.execute(text(
                "SELECT node_key, title, output_text, status FROM dag_nodes WHERE job_id = :j "
                "AND lower(coalesce(tool, '')) = 'codegen' AND output_text IS NOT NULL ORDER BY execution_order"),
                {"j": job_id})).mappings().all()
        every = [dict(r) for r in rows]
        steps = [s for s in every if s.get("status", "done") == "done"]
        drafts = {f: src for f, src in sibling_files(every, node_key, output)[0].items()}   # §17.3770 for the writer
        files, own = sibling_files(steps, node_key, output)
        titles = {str(s["node_key"]): str(s.get("title") or "") for s in steps}
        names = module_names([s for s in steps if str(s["node_key"]) != node_key]
                             + [{"node_key": node_key, "output_text": output}])
        owners = {f"{m}.py": (k, titles.get(k, "")) for k, m in names.items() if k != node_key}
        if files:
            logger.info("job_exec_smoke_files job=%s node=%s own=%s files=%s", job_id, node_key, own or "-", sorted(files))
    except Exception as exc:                          # the step's own run still happens, alone, as before
        logger.warning("job_exec_smoke_files_failed job=%s node=%s err=%r", job_id, node_key, exc)
    if not files:
        return await _ea.codegen_exec_smoke(output)
    res = await _ea.codegen_exec_smoke(output, siblings=files)
    plan = reader_run({f: s for f, s in files.items() if f != f"{own}.py"}, _source(output)) if res.verdict == "pass" else None
    if plan:                                                # §17.3770 — and on the file a sibling writes for it
        from app.sandbox.codegen_check import reader_smoke
        # a module the writer imports whose step is being redone (reset, retrying) is lent its latest draft, so the
        # writer can run and write the file; the step's own check never sees it. Live (62bcf026, 21:31): T7 was
        # rerun beside T10, engine.py was missing, harness.py could not run, and the check skipped twice.
        lent = sorted(f for f in drafts if f not in files)
        read = await reader_smoke(output, {**drafts, **files}, *plan)
        logger.info("job_reader_smoke job=%s node=%s producer=%s data=%s funcs=%s lent=%s verdict=%s", job_id,
                    node_key, plan[0], plan[1], plan[2], lent or "-", read.verdict)
        res = read if read.verdict != "skip" else res
    if res.verdict == "fail":
        res.reason = name_the_sibling(res.reason, files, owners, own, _source(output))
    return res


def reviewer_modules(steps: list[dict], node_key: str, output: str) -> list[str]:
    """§17.3710 — the job's other code files as the sandbox runs them (`engine.py`, imported as `engine`), each with
    its step and public names, for the code reviewer. Live (job 62bcf026 T9, 2026-12-26 14:12): the harness ran clean
    in the sandbox with `from engine import infer, check_consistency`, and the reviewer refused it because "the real
    modules are 'app.modules.engine' and 'app.modules.baseline' … these would raise at import time" -- the engine had
    listed this job's modules under the `app.modules.` names of a job that writes code for the engine itself."""
    from app.modules.engine_source import _public_api
    rows = [s for s in steps if str(s.get("node_key")) != node_key] + [{"node_key": node_key, "output_text": output}]
    names = module_names(rows)
    src = {str(s["node_key"]): _source(str(s.get("output_text") or "")) for s in rows}
    return [f"`{m}` -- the file `{m}.py`, imported as `import {m}` / `from {m} import …` (step {k}): "
            f"{_public_api(src[k], 1200) or '-'}" for k, m in names.items() if k != node_key]


# ── §17.3770 a step that reads a file another step writes is run on that file ────────────────────────────────────

_DATA_FILE_RE = re.compile(r"""['"]([\w./-]+\.(?:json|jsonl|csv))['"]""")
_WRITES_RE = re.compile(r"json\.dump\(|\.write\(|\.write_text\(|to_csv\(")
_READS_RE = re.compile(r"json\.load|\.read_text\(|\.read\(|read_csv\(|open\(")


def _main_guarded(tree: ast.Module) -> bool:
    return any(isinstance(n, ast.If) and "__main__" in ast.unparse(n.test) for n in tree.body)


def reader_run(files: dict[str, str], own_src: str) -> Optional[tuple[str, str, list[str]]]:
    """§17.3770 — (the sibling file that writes it, the data file, the step's functions that read it) when this step's
    module reads a data file a sibling module writes; else None. The functions are the module's public ones that need
    no argument and name the file: in their defaults, their body, or through a module constant that holds it.

    Live (job 62bcf026 T10, 2026-12-26): reporter.py reads `benchmark_comparison.json`, which harness.py writes. Its
    sandbox run only defined its functions -- it has no `__main__` -- so it passed, and `produce_report()` crashed on
    the harness's real output (`', '.join(...)` over a list of dicts). The crash surfaced two steps later, in T11's
    run, inside reporter.py, and was blamed on T11."""
    tree = _tree(own_src)
    if tree is None or not _READS_RE.search(own_src):
        return None
    mine = set(_DATA_FILE_RE.findall(own_src))
    for fname, src in sorted(files.items()):
        sib = _tree(src)
        if sib is None or not _main_guarded(sib) or not _WRITES_RE.search(src):
            continue
        shared = sorted(mine & set(_DATA_FILE_RE.findall(src)))
        for data in shared:
            consts = {t.id for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
                      and n.value.value == data for t in n.targets if isinstance(t, ast.Name)}
            funcs = []
            for n in tree.body:
                if not isinstance(n, ast.FunctionDef) or n.name.startswith("_"):
                    continue
                a = n.args
                if len(a.defaults) < len(a.posonlyargs) + len(a.args) or any(d is None for d in a.kw_defaults):
                    continue
                body = ast.unparse(n)
                if data in body or any(re.search(rf"\b{re.escape(c)}\b", body) for c in consts):
                    funcs.append(n.name)
            if funcs:
                return fname, data, funcs
    return None
