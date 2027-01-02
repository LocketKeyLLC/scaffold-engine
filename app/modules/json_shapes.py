"""§17.4340 — the shape of the JSON a held program writes, read from its source, and a reader checked against it.

A shape is a plain dict:
  ``{"kind": "object", "keys": {name: shape}, "complete": bool}`` -- a literal's string keys (and `x["k"] = …` stores);
  ``{"kind": "keyed", "by": "<source of the key>", "of": shape}`` -- ``x = {}`` filled by ``x[<expr>] = …`` (or a
  dict comprehension): JSON turns every key into a string, so a loop over it gives the keys;
  ``{"kind": "list", "of": shape}``; ``{"kind": "value"}``; and, for a reader, ``{"kind": "key", "of": <keyed>}``.

Live (job c937f020 T12 "Run harness scoring", 2027-01-02): twice the drafter printed the results with
``[print('tau', e['tau'], …) for e in r['engine_by_tau']]``; job 62bcf026's harness.py writes ``"engine_by_tau":
engine_results`` with ``engine_results[tau] = {…}`` -- keyed by cut-off, so the loop gives the keys and ``e['tau']``
stops with a TypeError after the whole scoring run.
"""
from __future__ import annotations

import ast
from pathlib import PurePosixPath
from typing import Optional

_VALUE: dict = {"kind": "value"}
_DEPTH = 6


def _const_str(node) -> Optional[str]:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class _Scope:
    """What one function (or the module) binds: first value per name, subscript stores, appends, `with open`."""

    def __init__(self, body_owner, module_consts: dict[str, str], params: dict[str, ast.AST]):
        self.consts = module_consts
        self.params = params
        self.values: dict[str, ast.AST] = {}
        self.stores: dict[str, list[tuple[ast.AST, ast.AST]]] = {}
        self.appends: dict[str, list[ast.AST]] = {}
        #: each `json.dump` call -> the path of the `with open(<path>) as <its file>` that encloses it
        self.dump_paths: dict[int, ast.AST] = {}
        self.dumps: list[ast.Call] = []
        for n in ast.walk(body_owner):
            if isinstance(n, ast.Assign) and len(n.targets) == 1:
                t = n.targets[0]
                if isinstance(t, ast.Name):
                    self.values.setdefault(t.id, n.value)
                elif isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name):
                    self.stores.setdefault(t.value.id, []).append((t.slice, n.value))
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
                self.values.setdefault(n.target.id, n.value)
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                if n.func.attr == "append" and isinstance(n.func.value, ast.Name) and n.args:
                    self.appends.setdefault(n.func.value.id, []).append(n.args[0])
                elif n.func.attr == "dump" and getattr(n.func.value, "id", "") == "json" and len(n.args) >= 2:
                    self.dumps.append(n)
            elif isinstance(n, ast.With):
                for item in n.items:
                    ce = item.context_expr
                    if (isinstance(ce, ast.Call) and getattr(ce.func, "id", "") == "open" and ce.args
                            and isinstance(item.optional_vars, ast.Name)):
                        for inner in (x for stmt in n.body for x in ast.walk(stmt)):
                            if (isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute)
                                    and inner.func.attr == "dump" and len(inner.args) >= 2
                                    and getattr(inner.args[1], "id", None) == item.optional_vars.id):
                                self.dump_paths.setdefault(id(inner), ce.args[0])   # the innermost `with` is walked last

    def file_name(self, expr, seen=frozenset()) -> str:
        """The file a path expression names, when it can be told: a literal, a module constant, a parameter's
        default, ``Path(x)``."""
        s = _const_str(expr)
        if s is not None:
            return s
        if isinstance(expr, ast.Call) and getattr(expr.func, "id", "") in ("Path", "PurePath") and expr.args:
            return self.file_name(expr.args[0], seen)
        if isinstance(expr, ast.Name) and expr.id not in seen:
            seen = seen | {expr.id}
            if expr.id in self.values:
                return self.file_name(self.values[expr.id], seen)
            if expr.id in self.params:
                return self.file_name(self.params[expr.id], seen)
            return self.consts.get(expr.id, "")
        return ""

    def shape(self, expr, depth: int = 0, seen=frozenset()) -> dict:
        if depth > _DEPTH or expr is None:
            return _VALUE
        if isinstance(expr, ast.Dict):
            keys: dict[str, dict] = {}
            complete = True
            for k, v in zip(expr.keys, expr.values, strict=True):
                ks = _const_str(k) if k is not None else None
                if ks is None:
                    complete = False
                    continue
                keys[ks] = self.shape(v, depth + 1, seen)
            return {"kind": "object", "keys": keys, "complete": complete}
        if isinstance(expr, ast.DictComp):
            return {"kind": "keyed", "by": ast.unparse(expr.key), "of": self.shape(expr.value, depth + 1, seen)}
        if isinstance(expr, (ast.List, ast.ListComp)):
            elt = expr.elt if isinstance(expr, ast.ListComp) else (expr.elts[0] if expr.elts else None)
            return {"kind": "list", "of": self.shape(elt, depth + 1, seen)}
        if isinstance(expr, ast.Name) and expr.id not in seen and expr.id in self.values:
            name, seen = expr.id, seen | {expr.id}
            base = self.shape(self.values[name], depth + 1, seen)
            stores = self.stores.get(name, [])
            empty_dict = (isinstance(self.values[name], ast.Dict) and not self.values[name].keys) or (
                isinstance(self.values[name], ast.Call) and getattr(self.values[name].func, "id", "") == "dict"
                and not self.values[name].args and not self.values[name].keywords)
            if empty_dict and stores and all(_const_str(s) is None for s, _ in stores):
                return {"kind": "keyed", "by": ast.unparse(stores[0][0]), "of": self.shape(stores[0][1], depth + 1, seen)}
            if base.get("kind") == "object" or empty_dict:
                keys = dict(base.get("keys") or {})
                complete = bool(base.get("complete", True))
                for s, v in stores:
                    ks = _const_str(s)
                    if ks is None:
                        complete = False
                    else:
                        keys.setdefault(ks, self.shape(v, depth + 1, seen))
                return {"kind": "object", "keys": keys, "complete": complete}
            if isinstance(self.values[name], ast.List) and not self.values[name].elts and self.appends.get(name):
                return {"kind": "list", "of": self.shape(self.appends[name][0], depth + 1, seen)}
            return base
        return _VALUE


def _module_consts(tree) -> dict[str, str]:
    out: dict[str, str] = {}
    for n in tree.body:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            s = _const_str(n.value)
            if s is not None:
                out[n.targets[0].id] = s
    return out


def written_shapes(source: str) -> list[dict]:
    """``[{"file": <basename or "">, "shape": shape, "function": <the function that writes it>}]`` for each ``json.dump(X, f)`` in ``source`` whose X is a shape
    worth knowing (an object, a keyed map or a list); [] when it does not parse."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    consts = _module_consts(tree)
    out: list[dict] = []
    owners = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for fn in owners:
        a = fn.args
        pos = a.posonlyargs + a.args
        params = {p.arg: d for p, d in zip(pos[len(pos) - len(a.defaults):], a.defaults, strict=True)}
        params.update({p.arg: d for p, d in zip(a.kwonlyargs, a.kw_defaults, strict=True) if d is not None})
        scope = _Scope(fn, consts, params)
        for call in scope.dumps:
            shape = scope.shape(call.args[0])
            if shape.get("kind") == "value":
                continue
            path = scope.dump_paths.get(id(call))
            name = PurePosixPath(scope.file_name(path)).name if path is not None else ""
            if not any(o["file"] == name and o["shape"] == shape for o in out):
                out.append({"file": name, "shape": shape, "function": fn.name})
    return out


def render(shape: dict, depth: int = 0) -> str:
    kind = shape.get("kind")
    if depth > 3:
        return "…"
    if kind == "object":
        parts = []
        for k, v in (shape.get("keys") or {}).items():
            parts.append(k if v.get("kind") == "value" else f"{k}: {render(v, depth + 1)}")
        return "{" + ", ".join(parts) + ("" if shape.get("complete", True) else ", …") + "}"
    if kind == "keyed":
        return f"keyed by `{shape.get('by')}` (each key a JSON string) → {render(shape.get('of') or _VALUE, depth + 1)}"
    if kind == "list":
        return f"a list of {render(shape.get('of') or _VALUE, depth + 1)}"
    return "a value"


# ── the reader ──────────────────────────────────────────────────────────────────────────────────────────────────────

def _loaded_file(expr, opened: dict[str, str]) -> str:
    """The file a ``json.load(open(X))`` / ``json.load(f)`` / ``json.loads(Path(X).read_text())`` reads."""
    if not (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
            and getattr(expr.func.value, "id", "") == "json" and expr.func.attr in ("load", "loads") and expr.args):
        return ""
    arg = expr.args[0]
    if isinstance(arg, ast.Name):
        return opened.get(arg.id, "")
    if isinstance(arg, ast.Call):
        if getattr(arg.func, "id", "") == "open" and arg.args:
            return _const_str(arg.args[0]) or ""
        if isinstance(arg.func, ast.Attribute) and arg.func.attr in ("read_text", "read"):
            inner = arg.func.value
            if isinstance(inner, ast.Call) and getattr(inner.func, "id", "") in ("Path", "open") and inner.args:
                return _const_str(inner.args[0]) or ""
    return ""


def reads_against(source: str, shapes: dict[str, tuple[str, dict]]) -> list[dict]:
    """Findings where a reader of a written file goes against the writer's shape. ``shapes`` maps a file's basename
    to ``(the program that writes it, shape)``. Each finding: ``{file, program, code, problem, key?, by?, keys?}``,
    ``problem`` one of ``"loops over keys"`` (a keyed map looped over as records) and ``"no such key"``."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    opened: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.With):
            for item in n.items:
                ce = item.context_expr
                if (isinstance(ce, ast.Call) and getattr(ce.func, "id", "") == "open" and ce.args
                        and isinstance(item.optional_vars, ast.Name) and _const_str(ce.args[0])):
                    opened[item.optional_vars.id] = _const_str(ce.args[0])
    env: dict[str, tuple[str, dict]] = {}          # name -> (file, shape)
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            f = PurePosixPath(_loaded_file(n.value, opened)).name
            if f and f in shapes:
                env[n.targets[0].id] = (f, shapes[f][1])
    if not env:
        return []
    out: list[dict] = []
    seen: set[str] = set()

    def shape_of(expr, local: dict) -> Optional[tuple[str, dict]]:
        if isinstance(expr, ast.Name):
            return local.get(expr.id) or env.get(expr.id)
        if isinstance(expr, ast.Subscript):
            base = shape_of(expr.value, local)
            if base is None:
                return None
            f, sh = base
            k = _const_str(expr.slice)
            kind = sh.get("kind")
            if kind == "key" and k is not None:
                _note(f, expr, "loops over keys", key=k, by=(sh.get("of") or {}).get("by"),
                      keys=list(((sh.get("of") or {}).get("of") or {}).get("keys") or {}))
                return None
            if kind == "object" and k is not None:
                if k in (sh.get("keys") or {}):
                    return (f, sh["keys"][k])
                if sh.get("complete", True):
                    _note(f, expr, "no such key", key=k, keys=list(sh.get("keys") or {}))
                return None
            if kind == "keyed":
                return (f, sh.get("of") or _VALUE)
            if kind == "list" and not isinstance(expr.slice, ast.Slice):
                return (f, sh.get("of") or _VALUE)
            return None
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and not expr.args:
            base = shape_of(expr.func.value, local)
            if base and base[1].get("kind") == "keyed" and expr.func.attr == "values":
                return (base[0], {"kind": "list", "of": base[1].get("of") or _VALUE})
        return None

    def element(iter_expr, local: dict) -> Optional[tuple[str, dict]]:
        sh = shape_of(iter_expr, local)
        if sh is None:
            return None
        f, s = sh
        if s.get("kind") == "keyed":
            return (f, {"kind": "key", "of": s})
        if s.get("kind") == "list":
            return (f, s.get("of") or _VALUE)
        return None

    def _note(f, expr, problem, **extra):
        code = ast.unparse(expr)
        if code in seen:
            return
        seen.add(code)
        out.append({"file": f, "program": shapes[f][0], "code": code, "problem": problem, **extra})

    def visit(node, local: dict):
        if isinstance(node, (ast.For, ast.AsyncFor)):
            el = element(node.iter, local)
            inner = dict(local)
            if el and isinstance(node.target, ast.Name):
                inner[node.target.id] = el
            for child in node.body + node.orelse:
                visit(child, inner)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            inner = dict(local)
            for gen in node.generators:
                el = element(gen.iter, inner)
                if el and isinstance(gen.target, ast.Name):
                    inner[gen.target.id] = el
            for part in ([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]):
                visit(part, inner)
            return
        if isinstance(node, ast.Subscript):
            shape_of(node, local)
        for child in ast.iter_child_nodes(node):
            visit(child, local)

    visit(tree, {})
    return out


# ── the files a program writes ─────────────────────────────────────────────────────────────────────────────────────

_WRITE_MODES = ("w", "a", "x")


def files_written(source: str) -> set[str]:
    """§17.4380 — the basenames a program writes: ``open(X, "w"/"a"/"x")``, ``Path(X).write_text/write_bytes``,
    ``os.replace/os.rename/shutil.copy*/shutil.move(_, X)``. X is followed through names (their first assignment),
    ``os.path.join(…, "name")``, ``Path(…) / "name"`` and ``X + ".tmp"`` (the file it stands in for)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    values: dict[str, ast.AST] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            values.setdefault(n.targets[0].id, n.value)

    def name_of(expr, seen=frozenset()) -> str:
        s = _const_str(expr)
        if s is not None:
            return PurePosixPath(s).name
        if isinstance(expr, ast.Name) and expr.id in values and expr.id not in seen:
            return name_of(values[expr.id], seen | {expr.id})
        if isinstance(expr, ast.Call):
            fn = ast.unparse(expr.func)
            if fn in ("os.path.join", "join", "Path", "PurePath", "pathlib.Path", "str") and expr.args:
                return name_of(expr.args[-1], seen)
        if isinstance(expr, ast.BinOp):
            if isinstance(expr.op, ast.Div):
                return name_of(expr.right, seen)
            if isinstance(expr.op, ast.Add) and _const_str(expr.right) is not None:
                return name_of(expr.left, seen)        # `SCORES + ".tmp"` stands in for SCORES
        if isinstance(expr, ast.JoinedStr) and expr.values:
            return name_of(expr.values[-1], seen) if _const_str(expr.values[-1]) is not None else ""
        return ""

    out: set[str] = set()
    for c in ast.walk(tree):
        if not isinstance(c, ast.Call):
            continue
        fn = ast.unparse(c.func)
        if fn in ("open", "io.open") and c.args:
            mode = _const_str(c.args[1]) if len(c.args) > 1 else next(
                (_const_str(k.value) for k in c.keywords if k.arg == "mode"), None)
            if mode and mode[0] in _WRITE_MODES:
                out.add(name_of(c.args[0]))
        elif isinstance(c.func, ast.Attribute) and c.func.attr in ("write_text", "write_bytes"):
            out.add(name_of(c.func.value))
        elif isinstance(c.func, ast.Attribute) and c.func.attr == "open" and c.args and (
                (_const_str(c.args[0]) or " ")[0] in _WRITE_MODES):
            out.add(name_of(c.func.value))
        elif fn in ("os.replace", "os.rename", "shutil.copy", "shutil.copy2", "shutil.copyfile", "shutil.move") \
                and len(c.args) >= 2:
            out.add(name_of(c.args[1]))
    out.discard("")
    return out
