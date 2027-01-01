"""§17.1758 — when upstream code must shrink, a code step is given its interface, not its middle cut out.

Live (job 2772acae T22 "Write integration tests", 2026-10-23): its fourteen upstream modules came to ~147,000 chars and
the upstream block was cut to fit -- each module kept its head and tail with "[...truncated 17,636 chars...]" between.
So the test writer never saw `BacktestResult`'s fields or what `approval_step` imports, wrote
`result.orders`, `BacktestResult(strategy_name, model_name, …)` and `patch("app.modules.approval_step.pending_decision")`,
and failed all three attempts on names that do not exist. What a step that imports, calls or tests a module needs is
exactly what the cut threw away: every name and its signature. This renders that, from the code itself (ast): imports,
module constants, functions with their signatures and first docstring line, classes with their decorators, fields and
method signatures. Bodies are dropped. A text with no parseable Python block yields None, and the caller cuts as before.
"""
from __future__ import annotations

import ast
import re

from app.modules.engine_contracts import query_return, returned_keys
from app.modules.execution_codegen_gate import python_code_blocks


def _doc(node: ast.AST) -> str:
    try:
        d = ast.get_docstring(node)  # type: ignore[arg-type]
    except TypeError:
        return ""
    first = (d or "").strip().splitlines()
    return first[0][:120] if first else ""


def _fn(fn: ast.FunctionDef | ast.AsyncFunctionDef, indent: str, code: str = "", funcs: dict | None = None) -> list[str]:
    out = [f"{indent}@{ast.unparse(d)}" for d in fn.decorator_list]
    ret = f" -> {ast.unparse(fn.returns)}" if fn.returns else ""
    head = f"{indent}{'async ' if isinstance(fn, ast.AsyncFunctionDef) else ''}def {fn.name}({ast.unparse(fn.args)}){ret}: ..."
    doc = _doc(fn)
    # §17.1834 — and the keys the dicts it returns carry: a signature says `dict[str, Any]`, a first docstring line
    # can say "the equity" of a dict that has no `equity`
    keys = returned_keys(code, fn.name) if code and not indent else []
    query = query_return(code, fn.name) if code and not indent and not keys else ""          # §17.1837
    reads = _reads(fn, funcs) if not indent else ""                                           # §17.3690
    writes = _writes(fn, funcs) if not indent else ""                                         # §17.3730
    nested = _returned_shape(fn, funcs or {}) if keys else ""                                   # §17.3770
    keys = [nested[1:-1]] if "{" in nested[1:] or "[" in nested else keys
    notes = ([f"reads: {reads}"] if reads else []) + ([f"returns keys: {', '.join(keys)}"] if keys else []) + (
        [f"returns {query}"] if query else []) + ([f"writes {writes}"] if writes else []) + ([doc] if doc else [])
    out.append(head + (f"  # {' -- '.join(notes)}" if notes else ""))
    return out


_READS_KEEP = 800
_READS_DEPTH = 4


def _root(path: str) -> str:
    """The parameter a path starts at: "questions[].candidates[]" -> "questions"."""
    return re.split(r"[.\[]", path, maxsplit=1)[0]


def _loop_over(n: ast.For | ast.comprehension) -> tuple[str, str]:
    """(loop variable, the name it runs over) for `for x in XS` and `for i, x in enumerate(XS)`; ('', '') otherwise."""
    target, it = n.target, n.iter
    if (isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "enumerate" and it.args
            and isinstance(target, ast.Tuple) and len(target.elts) == 2):
        target, it = target.elts[1], it.args[0]
    if isinstance(target, ast.Name) and isinstance(it, ast.Name):
        return target.id, it.id
    return "", ""


def _callees(name: str, funcs: dict, each: dict[str, str]) -> list:
    """The module's functions a call by `name` reaches: the function itself, or every function of the module-level
    list a loop variable runs over (`for rule in RULES: rule(g, c)`)."""
    got = funcs.get(each.get(name, name))
    if isinstance(got, list):
        return got
    return [got] if isinstance(got, (ast.FunctionDef, ast.AsyncFunctionDef)) else []


def _collect(fn, funcs: dict, rename: dict[str, str], add, seen: set) -> None:
    """The reads of `fn`, its parameters named as the caller's paths (`rename`), and of the module's own functions it
    hands them to (`infer(givens, candidates)` -> `collapse_candidates(givens, candidates, tau)`, up to 4 deep)."""
    if fn.name in seen or len(seen) >= _READS_DEPTH:
        return
    seen = seen | {fn.name}
    paths = {name: rename[_root(path)] + path[len(_root(path)):]
             for name, path in _paths(fn).items() if _root(path) in rename}
    each = {t: it for n in ast.walk(fn) if isinstance(n, (ast.For, ast.comprehension))   # `for rule in RULES:`
            for t, it in [_loop_over(n)] if t and isinstance(funcs.get(it), list)}
    for n in ast.walk(fn):
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load) and isinstance(n.value, ast.Name) \
                and n.value.id in paths:
            k = _str_key(n.slice)
            if k:
                add(paths[n.value.id], k, True)
            elif not isinstance(n.slice, ast.Slice):
                add(paths[n.value.id], "[position]", True)
        elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and n.args
              and isinstance(n.func.value, ast.Name) and n.func.value.id in paths and (k := _str_key(n.args[0]))):
            add(paths[n.func.value.id], k, False)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            for callee in _callees(n.func.id, funcs, each):
                names = _params(callee)
                handed = {names[i]: paths[a.id] for i, a in enumerate(n.args)
                          if i < len(names) and isinstance(a, ast.Name) and a.id in paths}
                handed.update({kw.arg: paths[kw.value.id] for kw in n.keywords
                               if kw.arg and isinstance(kw.value, ast.Name) and kw.value.id in paths})
                if handed:
                    _collect(callee, funcs, handed, add, seen)


def _str_key(sl: ast.AST) -> str | None:
    return sl.value if isinstance(sl, ast.Constant) and isinstance(sl.value, str) else None


def _paths(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, str]:
    """{local name: the path into a parameter it stands for}: `for q in questions` -> q = "questions[]", `for c in
    q["candidates"]` -> c = "questions[].candidates[]", `g = q["givens"]` -> g = "questions[].givens"."""
    paths = {a.arg: a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs if a.arg not in ("self", "cls")}

    def of(e: ast.AST) -> str | None:
        if isinstance(e, ast.Name):
            return paths.get(e.id)
        if isinstance(e, ast.Subscript) and (base := of(e.value)) and (k := _str_key(e.slice)):
            return f"{base}.{k}"
        if (isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr == "get" and e.args
                and (base := of(e.func.value)) and (k := _str_key(e.args[0]))):
            return f"{base}.{k}"
        return None

    for _ in range(4):                                   # nested loops resolve outer first
        before = dict(paths)
        for n in ast.walk(fn):
            if isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
                target, it = n.target, n.iter
                if (isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "enumerate"
                        and it.args and isinstance(target, ast.Tuple) and len(target.elts) == 2):
                    target, it = target.elts[1], it.args[0]               # `for i, c in enumerate(candidates)`
                if isinstance(target, ast.Name) and (base := of(it)) and target.id not in paths:
                    paths[target.id] = base + "[]"
            elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                if (base := of(n.value)) and n.targets[0].id not in paths:
                    paths[n.targets[0].id] = base
        if paths == before:
            break
    return paths


def _params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    return [a.arg for a in fn.args.posonlyargs + fn.args.args if a.arg not in ("self", "cls")]


def _reads(fn: ast.FunctionDef | ast.AsyncFunctionDef, funcs: dict | None = None) -> str:
    """§17.3690 — the keys a function reads from the dicts it is handed, grouped by where they sit:
    `questions[]: givens, key, candidates; questions[].candidates[]: value, stated_outcome?` (`?` read with `.get`).
    Live (job 62bcf026 T9, 2026-12-26): T9 was given T7's engine as its interface -- `collapse_candidates(givens:
    Dict, candidates: List[Dict], tau: float)` -- and learnt `key`, `value` and `label` one sandbox crash at a time,
    three rounds of three attempts, each refusal naming the next."""
    found: dict[str, dict[str, bool]] = {}

    def add(base: str, key: str, required: bool) -> None:
        keys = found.setdefault(base, {})
        keys[key] = keys.get(key, False) or required

    _collect(fn, funcs or {}, {a: a for a in _params(fn) + [a.arg for a in fn.args.kwonlyargs]}, add, set())
    parts = [f"{base}: " + ", ".join(k + ("" if req else "?") for k, req in keys.items())
             for base, keys in found.items()]
    out = "; ".join(parts)
    return out if len(out) <= _READS_KEEP else out[:_READS_KEEP] + " …"


_WRITES_KEEP = 1600
_WRITES_DEPTH = 4


def _dicts_assigned(name: str, fn) -> list[tuple[str, ast.Dict]]:
    """The dict literals ``fn`` assigns to ``name`` (``""``) or to an item of it (``"[…]"``)."""
    out: list[tuple[str, ast.Dict]] = []
    for n in ast.walk(fn):
        targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []
        if not isinstance(getattr(n, "value", None), ast.Dict):
            continue
        for t in targets:
            if isinstance(t, ast.Name) and t.id == name:
                out.append(("", n.value))
            elif isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == name:
                out.append(("[…]", n.value))
    return out


def _arg_for(call: ast.Call, fn, name: str) -> ast.AST | None:
    """The expression ``call`` passes for ``fn``'s parameter ``name``."""
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    params = _params(fn)
    i = params.index(name) if name in params else -1
    return call.args[i] if 0 <= i < len(call.args) else None


def _own_returns(fn) -> list[ast.AST]:
    """The values ``fn`` itself returns (not those of functions nested in it)."""
    out: list[ast.AST] = []
    todo = list(fn.body)
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(n, ast.Return) and n.value is not None:
            out.append(n.value)
        todo.extend(ast.iter_child_nodes(n))
    return out


def _returned_shape(fn, funcs: dict, depth: int = _WRITES_DEPTH, seen: frozenset = frozenset()) -> str:
    """§17.3770 — the nested keys of what ``fn`` returns, the widest of its returns."""
    got = [_shape(v, fn, funcs, depth, seen | {fn.name}) for v in _own_returns(fn)]
    return max(got, key=len, default="")


def _shape(expr: ast.AST | None, fn, funcs: dict, depth: int, seen: frozenset = frozenset()) -> str:
    """The keys of the dict ``expr`` holds, nested: ``{a, b{c, d}, e[…]{f}}`` -- followed through the names ``fn``
    assigns and, for a parameter, through what the module's own callers pass for it.

    §17.3770 — and through what a list is built from and what a call returns: ``mismatches[…]{letter, rule}`` for
    ``mismatches.append({"letter": …, "rule": …})``, the returned dict's keys for ``r = run_engine_at_tau(…)``.
    Live (job 62bcf026 T10, 2026-12-26): the reporter was told the harness writes ``engine_by_tau[…]{…, mismatches,
    results}`` and nothing of what a mismatch is -- it joined them as strings, ``', '.join(r["mismatches"])``, and
    crashed on the harness's real output: each mismatch is a dict ``{letter, rule, expected}``."""
    if expr is None or depth < 0:
        return ""
    if isinstance(expr, ast.Dict):
        keys = [f"{k.value}{_shape(v, fn, funcs, depth - 1, seen)}" for k, v in zip(expr.keys, expr.values, strict=True)
                if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        return "{" + ", ".join(keys) + "}" if keys else ""
    if isinstance(expr, (ast.ListComp, ast.GeneratorExp)):
        item = _shape(expr.elt, fn, funcs, depth, seen)
        return "[…]" + item if item else ""
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        callee = funcs.get(expr.func.id)
        if isinstance(callee, (ast.FunctionDef, ast.AsyncFunctionDef)) and callee.name not in seen:
            return _returned_shape(callee, funcs, depth, seen)
        return ""
    if not isinstance(expr, ast.Name):
        return ""
    found = _dicts_assigned(expr.id, fn)
    if found:
        where, d = found[-1]
        return where + _shape(d, fn, funcs, depth, seen)
    item = _item_of(expr.id, fn, funcs, depth, seen | {f"{fn.name}.{expr.id}"}) if f"{fn.name}.{expr.id}" not in seen else ""
    if item:
        return item
    if expr.id in _params(fn) + [a.arg for a in fn.args.kwonlyargs]:
        for caller in (f for f in funcs.values() if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))):
            for c in ast.walk(caller):
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == fn.name:
                    got = _shape(_arg_for(c, fn, expr.id), caller, funcs, depth - 1, seen)
                    if got:
                        return got
    return ""


def _item_of(name: str, fn, funcs: dict, depth: int, seen: frozenset, before: int | None = None) -> str:
    """``[…]{…}`` for a list ``fn`` builds by ``name.append(x)``, or ``{…}`` for ``name = call(…)`` -- the last such
    assignment before line ``before`` when given: a harness's baseline loop and engine loop both bind ``r``."""
    for n in ast.walk(fn):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "append"
                and isinstance(n.func.value, ast.Name) and n.func.value.id == name and n.args):
            arg = n.args[0]
            got = (_item_of(arg.id, fn, funcs, depth, seen | {f"{fn.name}.{arg.id}"}, n.lineno)
                   if isinstance(arg, ast.Name) and not _dicts_assigned(arg.id, fn)
                   and f"{fn.name}.{arg.id}" not in seen else _shape(arg, fn, funcs, depth, seen))
            if got:
                return "[…]" + got
    binds = sorted((n for n in ast.walk(fn) if isinstance(n, ast.Assign) and isinstance(n.value, (ast.Call, ast.ListComp))
                    and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
                    and (before is None or n.lineno <= before)), key=lambda n: n.lineno, reverse=True)
    for n in binds:
        got = _shape(n.value, fn, funcs, depth, seen)
        if got:
            return got
    return ""


def _writes(fn, funcs: dict | None = None) -> str:
    """§17.3730 — what a function writes to a file as JSON, and the keys of what it writes:
    `output_path (JSON): {smoke_run, baseline{accuracy, correct, total}, engine_by_tau[…]{accuracy, refusal_rate}}`.
    Live (job 62bcf026 T10, 2026-12-26): the reporter was given the harness as its interface; `emit_report(...)
    -> None` says nothing of the file it writes, so T10 read `comparison["methods"]` -- a layout from an older harness
    -- and crashed with `KeyError: 'methods'` on the harness's real output, while its own sandbox run found no file and
    exited cleanly."""
    files = {}
    for n in ast.walk(fn):
        if isinstance(n, (ast.With, ast.AsyncWith)):
            for it in n.items:
                if (isinstance(it.context_expr, ast.Call) and isinstance(it.context_expr.func, ast.Name)
                        and it.context_expr.func.id == "open" and it.context_expr.args
                        and isinstance(it.optional_vars, ast.Name)):
                    files[it.optional_vars.id] = ast.unparse(it.context_expr.args[0])
    named = {t.id: ast.unparse(n.value) for n in ast.walk(fn) if isinstance(n, ast.Assign)
             for t in n.targets if isinstance(t, ast.Name)}                   # `p = Path(SCORES_PATH)`
    files = {k: named.get(v, v) for k, v in files.items()}
    parts = []
    for n in ast.walk(fn):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "dump"
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "json" and len(n.args) >= 2):
            target = files.get(ast.unparse(n.args[1]), ast.unparse(n.args[1]))
            shape = _shape(n.args[0], fn, funcs or {}, _WRITES_DEPTH)
            parts.append(f"{target} (JSON)" + (f": {shape}" if shape else ""))
    out = "; ".join(parts)
    return out if len(out) <= _WRITES_KEEP else out[:_WRITES_KEEP] + " …"


def _value(node: ast.AST | None, limit: int = 100) -> str:
    if node is None:
        return ""
    s = ast.unparse(node)
    return s if len(s) <= limit else s[:limit] + " …"


def _class(cls: ast.ClassDef) -> list[str]:
    out = [f"@{ast.unparse(d)}" for d in cls.decorator_list]
    bases = ", ".join(ast.unparse(b) for b in cls.bases + cls.keywords) if (cls.bases or cls.keywords) else ""
    doc = _doc(cls)
    out.append(f"class {cls.name}{'(' + bases + ')' if bases else ''}:" + (f"  # {doc}" if doc else ""))
    body = 0
    for n in cls.body:
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            out.append(f"    {n.target.id}: {ast.unparse(n.annotation)}" + (f" = {_value(n.value)}" if n.value else ""))
            body += 1
        elif isinstance(n, ast.Assign):
            out.append(f"    {', '.join(ast.unparse(t) for t in n.targets)} = {_value(n.value)}")
            body += 1
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.extend(_fn(n, "    "))
            body += 1
    if not body:
        out.append("    ...")
    return out


def python_interface(text: str) -> str | None:
    """The interface of every Python block in ``text``; None when there is no parseable Python."""
    rendered: list[str] = []
    for code in python_code_blocks(text or ""):            # §17.3690 — a bare module too
        try:
            tree = ast.parse(code)
        except (SyntaxError, ValueError, MemoryError, RecursionError):   # §17.4090 — a parser overflow is no module
            continue
        lines: list[str] = []
        doc = _doc(tree)
        if doc:
            lines.append(f'"""{doc}"""')
        funcs: dict = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for n in tree.body:                                # `RULES = [R1, R2, …]`: a list of the module's functions
            if (isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                    and isinstance(n.value, (ast.List, ast.Tuple)) and n.value.elts
                    and all(isinstance(e, ast.Name) and e.id in funcs for e in n.value.elts)):
                funcs[n.targets[0].id] = [funcs[e.id] for e in n.value.elts]
        for n in tree.body:
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                lines.append(ast.unparse(n))
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                lines.extend(_fn(n, "", code, funcs))
            elif isinstance(n, ast.ClassDef):
                lines.extend(_class(n))
            elif isinstance(n, ast.Assign):
                lines.append(f"{', '.join(ast.unparse(t) for t in n.targets)} = {_value(n.value)}")
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                lines.append(f"{n.target.id}: {ast.unparse(n.annotation)}" + (f" = {_value(n.value)}" if n.value else ""))
        if lines:
            rendered.append("```python\n" + "\n".join(lines) + "\n```")
    return "\n\n".join(rendered) if rendered else None


def shrink_code(text: str, share: int, truncate) -> tuple[str, bool]:
    """Fit ``text`` into ``share`` chars: its interface when it has Python (cut further only if even that is too
    long), else ``truncate(text, share)``. Returns (text, used_interface)."""
    iface = python_interface(text)
    if iface is None:
        return truncate(text, share), False
    omitted = max(0, len(text) - len(iface))
    note = f"[interface only, names and signatures exact; {omitted} chars of bodies omitted (§17.1758)]\n"
    body = note + iface
    return (body if len(body) <= share else truncate(body, share)), True
