"""§17.1749 — code written FOR the engine is written against the engine.

Live (job 2772acae "Paper-trading research lab in scaffold engine", 2026-10-22): the brief said "add a paper-trading
research lab to the scaffold engine itself (this repository's code)", and every CodeGen step was given the brief, a
knowledge-base search and its siblings' output -- never one line of the engine it was extending. So it guessed:

    T7   from app.clients.searxng import search          # no such module
         from app.utils.searxng import searxng_search    # no such module
         getattr(settings, "SEARXNG_BASE_URL", ...)      # the field is `searxng_url`
    T9   from engine.secrets_store import get_secret     # no package `engine`
    T12  import psycopg2 ... CREATE TABLE ...             # the engine is async SQLAlchemy + Alembic

each wrapped in try/except, so a wrong guess fell through to a made-up default (`localhost:8080`) instead of failing.
The sandbox smoke cannot see it either: the engine's package is not in the sandbox, so a missing `app.*` import is a
skip (§17.434).

Both ends, from the running engine's own source (`app/` is the code that is executing this step):
  - `block_for` -- the step is SHOWN the engine: conventions, the package layout, the modules its subject touches with
    their real signatures, and the settings fields it may read;
  - `unresolved_refs` -- the output is REFUSED when it imports an engine module or name that does not exist, reads a
    settings field that does not exist, or imports a package the engine does not have -- unless one of this job's own
    steps writes it (a sibling module, a new function, a new settings field).
Only for a brief that targets the engine's own code (`targets_the_engine`); any other job's `app` is its own.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import logging
import re
import sys
import threading
from functools import lru_cache
from pathlib import Path

from app.modules.execution_codegen_gate import PYTHON_LANGS, extract_code_blocks

logger = logging.getLogger("scaffold")

#: the package that is running -- read, never imported module by module
ENGINE_PKG = Path(__file__).resolve().parent.parent

#: "the scaffold engine itself", "this repository's code", "the engine's own codebase"; §17.1985 — and a job that
#: ships its code INTO the engine: "Deliver the dashboard into the engine through the lab's existing delivery flow"
#: (live 69fe61c4, 2026-11-21: read as a homelab job, its vendoring, static serving, read-only guard and delivery
#: were Shell steps on the Proxmox host against a guessed `pct exec <ENGINE_GUEST_ID>`). "The scaffold engine itself
#: on the Proxmox server" places the engine, it writes none of its code (0fb4ea7f, 171 Shell steps).
_TARGETS_RE = re.compile(
    r"\bscaffold[- ]engine(?:'s)?\s+(?:itself(?!\s+(?:on|onto)\b)|own\s+(?:code|codebase|source|repo(?:sitory)?)"
    r"|code(?:base)?|source|repo(?:sitory)?)\b"
    r"|\bdeliver(?:s|ed|ing)?\b[^.;:]{0,60}?\binto\s+the\s+(?:scaffold\s+)?engine\b"
    r"|\b(?:the\s+lab's|the\s+engine's|the\s+existing\s+engine)\s+(?:existing\s+)?delivery\s+flow\b"
    r"|\b(?:to|in|into|of)\s+this\s+(?:repository|repo|codebase)\b"
    r"|\bthis\s+(?:repository|repo|codebase)'s\s+code\b"
    r"|\bthe\s+engine's\s+own\s+(?:code|codebase|source|repo(?:sitory)?)\b",
    re.I)


def targets_the_engine(brief: dict | None) -> bool:
    """Is this job writing code that becomes part of the engine itself?"""
    if not isinstance(brief, dict):
        return False
    if brief.get("targets_engine") is True:         # §17.1813 — decided once, at refinement
        return True
    parts = [brief.get("title"), brief.get("description"), *(brief.get("goals") or []),
             *(brief.get("outputs_expected") or [])]
    return bool(_TARGETS_RE.search(" ".join(str(p) for p in parts if p)))


def idea_targets_the_engine(idea_text: str | None) -> bool:
    """The operator's own words name the engine's code ("this repository's code")."""
    return bool(_TARGETS_RE.search(idea_text or ""))


def brief_for_the_engine(brief, input_text: str | None) -> dict:
    """§17.1813 — a brief refined before `targets_engine` was stamped: the operator's own words decide. Used by every
    reader of an existing job's brief (planner, plan completion, executor), so all three answer alike."""
    b = brief if isinstance(brief, dict) else {}
    if "targets_engine" not in b and idea_targets_the_engine(input_text):
        return {**b, "targets_engine": True}
    return b


async def job_targets_the_engine(db, job_id, idea_text: str | None, brief: dict | None) -> bool:
    """§17.1813 — whether a job writes the engine's own code, from the operator's words, the brief, or a job it
    builds on. Live (follow-up 5b4880c0, 2026-10-25): the idea said "in the scaffold engine itself (this repository's
    code)"; the refiner wrote "inside this repository's scaffold engine", which no pattern reads -- so its CodeGen
    steps ran with no engine block, no name checks and no engine-test sandbox, and passed unchecked."""
    if targets_the_engine(brief) or idea_targets_the_engine(idea_text):
        return True
    import json

    from sqlalchemy import text
    rows = (await db.execute(text(
        "SELECT p.refined_brief, p.input_text FROM jobs j CROSS JOIN LATERAL jsonb_array_elements_text("
        " CASE WHEN jsonb_typeof(j.metadata->'builds_on') = 'array' THEN j.metadata->'builds_on' ELSE '[]'::jsonb END)"
        " AS b(prior) JOIN jobs p ON p.id::text = b.prior WHERE j.id = :j"), {"j": str(job_id)})).all()
    for rb, it in rows:
        if isinstance(rb, str):
            try:
                rb = json.loads(rb)
            except ValueError:
                rb = None
        if targets_the_engine(rb) or idea_targets_the_engine(it):
            return True
    return False


def _dotted(path: Path) -> str:
    rel = path.relative_to(ENGINE_PKG.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _kind_note(ann: ast.AST | None) -> str:
    """§17.1862 — ": dict" / ": str | None": the kind a parameter takes, exactly as §17.1761 checks a call against it,
    so a step is shown what the gate refuses on. Live (5b4880c0 T5, every round on both models): the index read
    `handle_approval_answer(job_id, node_key, answer, payload)`; the tests passed a string for `answer`; the gate
    refused "`answer` is `dict`; it was given a `str`" -- the annotation was never shown. Empty when the
    annotation is one the gate does not read."""
    k = _kinds(ann)
    return ": " + _kinds_text(k) if k else ""


def _kinds_text(k: frozenset[str] | set[str]) -> str:
    """`dict | None`, `date`: one spelling for a signature and for the finding that checks a call against it (what a
    kind admits besides itself -- an int for a float, a datetime for a date -- is not spelled out)."""
    k = set(k)
    for kind, also in _KIND_ALSO.items():
        if kind in k:
            k -= also
    return " | ".join(sorted(k, key=lambda x: (x == "None", x)))


def _signature(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    a = fn.args
    names = [x.arg + _kind_note(x.annotation) for x in a.posonlyargs + a.args]
    if a.vararg:
        names.append("*" + a.vararg.arg)
    elif a.kwonlyargs:
        names.append("*")
    names += [x.arg + _kind_note(x.annotation) for x in a.kwonlyargs]
    if a.kwarg:
        names.append("**" + a.kwarg.arg)
    return f"{'async ' if isinstance(fn, ast.AsyncFunctionDef) else ''}def {fn.name}({', '.join(names)})"


def _str_items(v: ast.AST) -> list[str] | None:
    """§17.1855 — the string members of a literal collection: a dict's keys, a set/list/tuple's elements, or those
    wrapped in `frozenset(...)` / `set(...)` / `tuple(...)` / `list(...)`; None when any member is not a string."""
    if (isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id in ("frozenset", "set", "tuple", "list")
            and len(v.args) == 1 and not v.keywords):
        v = v.args[0]
    items = list(v.keys) if isinstance(v, ast.Dict) else v.elts if isinstance(v, (ast.Set, ast.List, ast.Tuple)) else None
    if not items:
        return None
    out: list[str] = []
    for e in items:
        if not (isinstance(e, ast.Constant) and isinstance(e.value, str)):
            return None
        out.append(e.value)
    return out


def _local_functions(tree: ast.Module) -> dict[str, ast.AST]:
    return {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def module_values(tree: ast.Module) -> dict[str, list[str]]:
    """§17.1855 — each module-level name bound to a literal collection of strings, with its members (a dict's keys)."""
    out: dict[str, list[str]] = {}
    for n in tree.body:
        targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []
        items = _str_items(n.value) if targets and getattr(n, "value", None) is not None else None
        if items:
            for t in targets:
                if isinstance(t, ast.Name):
                    out[t.id] = items
    return out


def _param_values(fn: ast.FunctionDef | ast.AsyncFunctionDef, consts: dict[str, list[str]] | None,
                  local: dict[str, ast.AST] | None = None, _depth: int = 0) -> dict[str, list[str]]:
    """§17.1855 — the only values a parameter takes, read from the function's own refusal: `if p not in X: raise …`
    or `assert p in X`, X a literal collection of strings (or `.keys()` of one) or a module constant bound to one.
    Live (5b4880c0 T5, 2026-10-28): `ingest_finra_file` refuses `source not in PARSERS` -- `short_interest`,
    `ats_volume` -- and three attempts' tests passed `source="test"`, then `"finra"`; the step was shown the
    signature and the docstring, never the values. A parameter handed straight to a function of the same module
    (`local`) inherits that function's values (live: `ingest_finra_files(*, source, …)` passes it on), two hops."""
    params = {x.arg for x in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs}
    out: dict[str, list[str]] = {}

    def members(c: ast.AST) -> list[str] | None:
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "keys" and not c.args:
            c = c.func.value
        return (consts or {}).get(c.id) if isinstance(c, ast.Name) else _str_items(c)

    for n in ast.walk(fn):
        if isinstance(n, ast.If) and any(isinstance(b, ast.Raise) for b in n.body):
            test, op = n.test, ast.NotIn
        elif isinstance(n, ast.Assert):
            test, op = n.test, ast.In
        else:
            continue
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], op)
                and isinstance(test.left, ast.Name) and test.left.id in params):
            continue
        vals = members(test.comparators[0])
        if vals and test.left.id not in out:
            out[test.left.id] = vals
    if local and _depth < 2:
        for n in ast.walk(fn):
            callee = local.get(n.func.id) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) else None
            if callee is None or callee is fn:
                continue
            theirs = _param_values(callee, consts, local, _depth + 1)
            if not theirs:
                continue
            pos = [x.arg for x in callee.args.posonlyargs + callee.args.args]
            handed = [(pos[i], a) for i, a in enumerate(n.args) if i < len(pos)] + [(k.arg, k.value) for k in n.keywords if k.arg]
            for their_param, a in handed:
                if isinstance(a, ast.Name) and a.id in params and a.id not in out and their_param in theirs:
                    out[a.id] = theirs[their_param]
    return out


#: §17.1865 — a method only a date/datetime or a Decimal has: calling it on a key's value says the kind the key takes
_DATE_METHODS = frozenset({"isoformat", "strftime", "weekday", "isoweekday", "toordinal", "isocalendar"})
_DATETIME_METHODS = frozenset({"timestamp", "astimezone", "utcoffset", "tzname", "utctimetuple"})
_DECIMAL_METHODS = frozenset({"quantize", "as_tuple", "normalize", "to_integral_value", "to_eng_string"})
_KEY_HOPS = 2
_MAX_KEYS = 8
_DB_PARAMS = frozenset({"db", "session", "conn", "connection"})


def _own_statements(fn: ast.AST) -> list[ast.AST]:
    """A function's own nodes in source order (not those of the functions and classes defined inside it)."""
    cached = getattr(fn, "_es_statements", None)
    if cached is None:
        from app.modules.engine_contracts import _own_nodes
        cached = sorted(_own_nodes(fn), key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)))
        fn._es_statements = cached                                            # type: ignore[attr-defined]
    return cached


def _parents(fn: ast.AST) -> dict[int, ast.AST]:
    cached = getattr(fn, "_es_parents", None)
    if cached is None:
        cached = {}
        for p in ast.walk(fn):
            for c in ast.iter_child_nodes(p):
                cached[id(c)] = p
        fn._es_parents = cached                                               # type: ignore[attr-defined]
    return cached


def _handed(call: ast.Call, callee: ast.AST) -> list[tuple[str, ast.AST]]:
    """(their parameter, the argument) of each argument a call hands to a local function."""
    a = callee.args                                                           # type: ignore[attr-defined]
    pos: list[str] = [str(x.arg) for x in a.posonlyargs + a.args]
    out: list[tuple[str, ast.AST]] = [(pos[i], v) for i, v in enumerate(call.args)
                                      if i < len(pos) and not isinstance(v, ast.Starred)]
    return out + [(str(k.arg), k.value) for k in call.keywords if k.arg]


def _param_to(callee: ast.AST, param: str) -> str | None:
    """§17.1887 — the column a plain parameter of `callee` is written to: `proposal_id = payload.get("proposal_id")`,
    then `_record_approval(db, proposal_id=proposal_id, …)` whose INSERT binds `:proposal_id` to `approval.proposal_id`.
    Live (5b4880c0 T5 a3, 2026-10-31): the payload nested the id under `proposal`, the top-level key the approve path
    reads absent -- `null value in column "proposal_id" of relation "approval"` in the sandbox, unread by the gate."""
    parents = {id(c): p for p in ast.walk(callee) for c in ast.iter_child_nodes(p)}
    for d in ast.walk(callee):
        if not isinstance(d, ast.Dict):
            continue
        for kn, kv in zip(d.keys, d.values, strict=False):
            if (isinstance(kv, ast.Name) and kv.id == param and isinstance(kn, ast.Constant)
                    and isinstance(kn.value, str) and (cols := _insert_columns(callee, d, parents)) and kn.value in cols):
                return cols[kn.value]
    return None


def _merge_keys(dst: dict, src: dict) -> None:
    for k, info in src.items():
        d = dst.setdefault(k, {})
        for f in ("kinds", "to", "values"):
            if info.get(f) and not d.get(f):
                d[f] = info[f]
        if info.get("req"):
            d["req"] = True
        if info.get("needed"):
            d["needed"] = True
        if info.get("or"):
            d["or"] = list(info["or"])
        if info.get("sub"):
            _merge_keys(d.setdefault("sub", {}), info["sub"])


def _insert_columns(fn: ast.AST, dict_node: ast.Dict, parents: dict[int, ast.AST]) -> dict[str, str]:
    """The dict of parameters of `db.execute(text("INSERT INTO t (a, b) VALUES (:x, :y)"), {...})`: parameter name ->
    `t.column`; empty when the dict is not that."""
    from app.modules.engine_contracts import _insert_parts, _sql_of
    call = parents.get(id(dict_node))
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "execute"
            and (dict_node in call.args or any(k.value is dict_node for k in call.keywords))):
        return {}
    parts = _insert_parts(_sql_of(call, fn) or "")
    if not parts:
        return {}
    table, cols, vals = parts[0].lower(), [c.strip().lower() for c in parts[1]], parts[2]
    out: dict[str, str] = {}
    for c, v in zip(cols, vals, strict=False):
        m = re.fullmatch(r"(?:CAST\s*\(\s*)?:(\w+)(?:\s+AS\s+\w+\s*\))?", v.strip(), re.I)
        if m:
            out[m.group(1)] = f"{table}.{c}"
    return out


def _param_keys(fn: ast.AST, local: dict[str, ast.AST] | None = None, _depth: int = 0,
                _seen: frozenset[str] = frozenset()) -> dict[str, dict]:
    """§17.1866 — the keys a function reads from each dict parameter, and what it does with each:
    ``{"payload": {"proposal": {"sub": {"proposal_id": {"to": "approval.proposal_id"}}}, "proposal_id": {}}}``.
    `kinds`: the kind the value is used as -- handed to a function of the same module whose parameter has one, or a
    date/Decimal method called on it; `to`: the INSERT column it is bound to; `req`: read as `p["k"]`, which raises
    without it. Followed through the module's own functions the dict (or a key's dict) is handed to, two hops.
    Live (5b4880c0 T5, 2026-10-29): `handle_approval_answer(…, payload)` reads `payload["proposal"]["proposal_id"]`
    into `approval.proposal_id` (not null, a foreign key); three attempts passed `{"proposal": {"id": …}}` and the
    sandbox refused the null. `request_approval(proposal)` formats `proposal["quantity"]` as a Decimal; the tests
    passed `"1"`."""
    memo = getattr(fn, "_es_keys", None)
    if _depth == 0 and memo is not None:
        return memo
    a = fn.args                                                               # type: ignore[attr-defined]
    params = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]
    paths: dict[str, tuple[str, ...]] = {p: (p,) for p in params if p not in ("self", "cls")}
    out: dict[str, dict] = {}
    parents = _parents(fn)

    def entry(path: tuple[str, ...]) -> dict:
        cur = out.setdefault(path[0], {})
        for k in path[1:]:
            cur = cur.setdefault(k, {}).setdefault("sub", {})
        return cur

    def read_of(n: ast.AST) -> tuple[tuple[str, ...], str] | None:
        """`x.get("k", …)` / `x["k"]` on a known dict -> (its path, "k"); §17.1879 -- chained too:
        `x.get("filings", {}).get("recent")` -> ((x, filings), "recent")."""
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and n.args
                and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str)
                and not isinstance(parents.get(id(n)), ast.Await)):     # §17.1885 `await client.get("url")` is no dict read
            base, key = n.func.value, n.args[0].value
        elif (isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load) and isinstance(n.slice, ast.Constant)
              and isinstance(n.slice.value, str)):
            base, key = n.value, n.slice.value
        else:
            return None
        if isinstance(base, ast.Name) and base.id in paths:
            return paths[base.id], key
        if (inner := read_of(base)) is not None:
            return inner[0] + (inner[1],), key
        return None

    stmts = _own_statements(fn)
    for n in stmts:                                      # §17.1881 `for signal in signals:` -- each item, read on
        if (isinstance(n, (ast.For, ast.AsyncFor)) and isinstance(n.target, ast.Name) and isinstance(n.iter, ast.Name)
                and n.iter.id in paths and n.target.id not in paths):
            paths[n.target.id] = paths[n.iter.id] + ("[]",)
    alts: dict[str, list[str]] = {}                      # §17.1893 the other keys an alias may come from
    for _ in range(2):                                   # aliases of aliases: `p = payload.get("proposal", {})`
        for n in stmts:
            if (isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                    and n.targets[0].id not in paths):
                v = n.value
                if isinstance(v, ast.BoolOp) and isinstance(v.op, ast.Or) and v.values:   # §17.1881 `x.get("a") or x.get("b")`
                    others = [rr[1] for rr in (read_of(x) for x in v.values[1:]) if rr]
                    v = v.values[0]
                    if others:
                        alts[n.targets[0].id] = others
                if (r := read_of(v)):
                    paths[n.targets[0].id] = r[0] + (r[1],)
    # §17.1883 — an alias of a `.get(…)` read that the function refuses without: `execution_id = data.get("execution_id")`
    # then `if not execution_id: raise ValueError(…)` -- as required as `data["execution_id"]`. Live (5b4880c0 T5 a4,
    # 2026-10-31): two fill envelopes with every other key, "fill event missing execution_id"
    from app.modules.engine_contracts import _gives_up
    def _refused_name(t: ast.AST) -> str | None:
        return (t.operand.id if isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not) and isinstance(t.operand, ast.Name)
                else t.left.id if (isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], ast.Is)
                                   and isinstance(t.left, ast.Name) and isinstance(t.comparators[0], ast.Constant)
                                   and t.comparators[0].value is None) else None)
    for n in stmts:
        if not (isinstance(n, ast.If) and _gives_up(n.body)):
            continue
        # §17.1893 — `if not symbol or not side or quantity is None: raise` refuses without each of them. Live
        # (5b4880c0 T5, 2026-11-03 21:40 UTC): `execute_order` with the proposal's fields at the top level and no
        # `proposal` -- "Proposal 1 missing symbol/side/quantity", nothing said before the sandbox
        tests = n.test.values if isinstance(n.test, ast.BoolOp) and isinstance(n.test.op, ast.Or) else [n.test]
        for name in (_refused_name(t) for t in tests):
            if name and len(paths.get(name, ())) >= 2:
                pth = paths[name]
                info = entry(pth[:-1]).setdefault(pth[-1], {})
                info["needed"] = True
                if alts.get(name):
                    info["or"] = alts[name]                      # `symbol` -- or `ticker`
    # §17.1881 — an alias bound into an INSERT: `signal_id = signal.get("signal_id") …` then `{"signal_id": signal_id}`
    for n in stmts:
        if (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and len(paths.get(n.id, ())) >= 2
                and isinstance((par := parents.get(id(n))), ast.Dict) and n in par.values):
            cols = _insert_columns(fn, par, parents)
            kname = par.keys[par.values.index(n)]
            if cols and isinstance(kname, ast.Constant) and kname.value in cols:
                pth = paths[n.id]
                entry(pth[:-1]).setdefault(pth[-1], {}).setdefault("to", cols[kname.value])
    # §17.1887 — an alias handed to a function of the same module that writes it to a column: `proposal_id =
    # payload.get("proposal_id")`, then `_record_approval(db, proposal_id=proposal_id, …)` -> `approval.proposal_id`
    for n in stmts:
        if not (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and len(paths.get(n.id, ())) >= 2 and local):
            continue
        par = parents.get(id(n))
        if isinstance(par, ast.keyword):
            par = parents.get(id(par))
        if (isinstance(par, ast.Call) and isinstance(par.func, ast.Name) and par.func.id in local
                and local[par.func.id] is not fn):
            their = next((p for p, v in _handed(par, local[par.func.id]) if v is n), None)
            if their and (col := _param_to(local[par.func.id], their)):
                pth = paths[n.id]
                entry(pth[:-1]).setdefault(pth[-1], {}).setdefault("to", col)
    for n in stmts:
        # §17.1880 — a name bound to a read, gated: `event = data.get("event")` … `if event not in ("fill", …): return`
        if (isinstance(n, ast.Compare) and isinstance(n.left, ast.Name) and len(paths.get(n.left.id, ())) >= 2
                and (vals := _gate_values(n, parents))):                             # §17.1881 a gate, not a branch
            p = paths[n.left.id]
            entry(p[:-1]).setdefault(p[-1], {}).setdefault("values", vals)
        r = read_of(n)
        if not r:
            continue
        path, key = r
        info = entry(path).setdefault(key, {})
        if isinstance(n, ast.Subscript):
            info["req"] = True
        par = parents.get(id(n))
        # §17.1880 — the values a key is compared with: `data.get("event") not in ("fill", "partial_fill")`,
        # `envelope.get("stream") == "trade_updates"`. Live (5b4880c0 T5, 2026-10-31): fill envelopes with every
        # other key right and no `event`, `parse_fill_event` returning None, two tests a run
        if isinstance(par, ast.Compare) and par.left is n and (vals := _gate_values(par, parents)):   # §17.1881
            info.setdefault("values", vals)
        if isinstance(par, ast.Attribute) and par.attr in _DATE_METHODS | _DATETIME_METHODS | _DECIMAL_METHODS:
            k = "date" if par.attr in _DATE_METHODS else "datetime" if par.attr in _DATETIME_METHODS else "Decimal"
            info.setdefault("kinds", frozenset({k} | _KIND_ALSO.get(k, set())))
        elif isinstance(par, ast.Call) and isinstance(par.func, ast.Name) and local and par.func.id in local \
                and local[par.func.id] is not fn:
            callee = local[par.func.id]
            their = next((p for p, v in _handed(par, callee) if v is n), None)
            if their:
                ca = callee.args                                              # type: ignore[attr-defined]
                ann = next((x.annotation for x in ca.posonlyargs + ca.args + ca.kwonlyargs if x.arg == their), None)
                if (k := _kinds(ann)):
                    info.setdefault("kinds", k)
                if (col := _param_to(callee, their)):                         # §17.1887 a scalar written to a column
                    info.setdefault("to", col)
                if _depth < _KEY_HOPS and callee.name not in _seen:          # type: ignore[attr-defined]
                    sub = _param_keys(callee, local, _depth + 1, _seen | {fn.name}).get(their)   # type: ignore[attr-defined]
                    if sub:
                        _merge_keys(info.setdefault("sub", {}), sub)
        elif isinstance(par, ast.Dict) and n in par.values:
            cols = _insert_columns(fn, par, parents)
            i = par.values.index(n)
            kname = par.keys[i]
            if cols and isinstance(kname, ast.Constant) and kname.value in cols:
                info.setdefault("to", cols[kname.value])
    # §17.1881 — an alias put into a NEW dict that is handed to a function of the same module: what that function
    # does with the key (`entry = {"signal_id": signal_id, …}; await _record_proposal(db, entry)` -> `entry["signal_id"]`
    # into `proposal.signal_id`, a foreign key). Live (5b4880c0 T5, five rounds): `signals=[{"signal_id": 1, …}]`
    # into `propose_trades`, the made-up id refused by the scratch database every time, never by the gate
    if local and _depth < _KEY_HOPS:
        built: dict[str, ast.Dict] = {n.targets[0].id: n.value for n in stmts
                                      if isinstance(n, ast.Assign) and len(n.targets) == 1
                                      and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Dict)}
        # -- and through a list: `rejected.append({…})` then `for entry in rejected:` hands each one
        appended = {n.func.value.id: n.args[0] for n in stmts
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "append"
                    and isinstance(n.func.value, ast.Name) and len(n.args) == 1 and isinstance(n.args[0], ast.Dict)}
        for n in stmts:
            if (isinstance(n, (ast.For, ast.AsyncFor)) and isinstance(n.target, ast.Name) and isinstance(n.iter, ast.Name)
                    and n.iter.id in appended and n.target.id not in built):
                built[n.target.id] = appended[n.iter.id]
        for n in stmts:
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in local
                    and local[n.func.id] is not fn and n.func.id not in _seen):
                continue
            callee = local[n.func.id]
            for their, v in _handed(n, callee):
                d = built.get(v.id) if isinstance(v, ast.Name) else v if isinstance(v, ast.Dict) else None
                if d is None:
                    continue
                theirs = _param_keys(callee, local, _depth + 1, _seen | {fn.name}).get(their) or {}   # type: ignore[attr-defined]
                for kn, kv in zip(d.keys, d.values, strict=False):
                    if (isinstance(kn, ast.Constant) and isinstance(kn.value, str) and isinstance(kv, ast.Name)
                            and len(paths.get(kv.id, ())) >= 2 and theirs.get(kn.value)):
                        pth = paths[kv.id]
                        info = entry(pth[:-1]).setdefault(pth[-1], {})
                        for f in ("to", "kinds"):
                            if theirs[kn.value].get(f) and not info.get(f):
                                info[f] = theirs[kn.value][f]
    # the dict itself (or a key's dict) handed whole to a function of the same module
    if local and _depth < _KEY_HOPS:
        for n in stmts:
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in local
                    and local[n.func.id] is not fn and n.func.id not in _seen):
                continue
            callee = local[n.func.id]
            for their, v in _handed(n, callee):
                if isinstance(v, ast.Name) and v.id in paths:
                    sub = _param_keys(callee, local, _depth + 1, _seen | {fn.name}).get(their)    # type: ignore[attr-defined]
                    if sub:
                        path = paths[v.id]
                        _merge_keys(entry(path[:1]) if len(path) == 1 else entry(path[:-1]).setdefault(path[-1], {}).setdefault("sub", {}), sub)
    done = {p: ks for p, ks in out.items() if ks}
    if _depth == 0:
        fn._es_keys = done                                                    # type: ignore[attr-defined]
    return done


def _keys_text(keys: dict) -> str:
    """`{proposal_id, quantity: Decimal, proposal{proposal_id}}` -- what a dict parameter is read for."""
    parts = []
    if set(keys) == {"[]"} and keys["[]"].get("sub"):                       # §17.1881 a list, read item by item
        return "[" + _keys_text(keys["[]"]["sub"]) + "]"
    for k in sorted(keys)[:_MAX_KEYS]:
        info = keys[k]
        t = k + (": " + _kinds_text(info["kinds"]) if info.get("kinds") else "")
        if info.get("values"):
            t += ":" + "|".join(info["values"][:4]) + ("|…" if len(info["values"]) > 4 else "")     # §17.1880
        if info.get("sub"):
            t += _keys_text(info["sub"])
        parts.append(t)
    if len(keys) > _MAX_KEYS:
        parts.append("…")
    return "{" + ", ".join(parts) + "}"


_DICT_READS = frozenset({"get", "keys", "items", "values", "pop", "setdefault"})
_USE_HOPS = 3


def _gate_values(n: ast.Compare, parents: dict[int, ast.AST]) -> list[str] | None:
    """§17.1881 — the strings a compare admits when it GATES the function: `if x not in ("P", "S"): return None`,
    `if x != "fill": raise …`, `if x in (…): … else: return`, `assert x in (…)`. A compare that merely chooses a branch
    (`if raw.get("chamber") == "house": … else: …`) admits nothing and says nothing."""
    from app.modules.engine_contracts import _gives_up
    if len(n.ops) != 1 or not isinstance(n.ops[0], (ast.Eq, ast.NotEq, ast.In, ast.NotIn)):
        return None
    c = n.comparators[0]
    vals = [c.value] if isinstance(c, ast.Constant) and isinstance(c.value, str) else _str_items(c)
    if not vals:
        return None
    par = parents.get(id(n))
    negative = isinstance(n.ops[0], (ast.NotEq, ast.NotIn))
    if isinstance(par, ast.Assert) and par.test is n:
        return vals if not negative else None
    if isinstance(par, ast.If) and par.test is n:
        if negative and _gives_up(par.body):
            return vals
        if not negative and par.orelse and _gives_up(par.orelse):
            return vals
    return None


def _unwrapped_read(e: ast.AST) -> ast.AST:
    """§17.1881 — `str(x.get("k", "")).strip().upper()` -> `x.get("k", "")`: the read under the casts and the string
    methods a module applies before comparing it."""
    while True:
        if isinstance(e, ast.Await):
            e = e.value
        elif (isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in ("str", "int", "float", "Decimal")
              and len(e.args) == 1 and not e.keywords):
            e = e.args[0]
        elif (isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and not e.args and not e.keywords
              and e.func.attr in ("strip", "upper", "lower", "title", "casefold", "lstrip", "rstrip")):
            e = e.func.value
        else:
            return e


def _new_use() -> dict:
    return {"attrs": set(), "calls": {}, "called": None, "as": None, "keys": {}, "bound": set(), "item": None,
            "tested": set(), "values": None, "shown": set()}


def _read_keys_text(u: dict) -> str:
    """§17.1876 — `{results|data|filings}`: the keys a value read as a dict is read for (`.get("k")`, `["k"]`);
    §17.1879 — nested where a key's value is read on: `{filings{recent}|tickers}`."""
    if u.get("as") == "list" and (item := u.get("item")) is not None and (item.get("keys") or item.get("as")):
        return "[" + (("dict" + _read_keys_text(item)) if item.get("as") == "dict" or item.get("keys") else item["as"]) + "]"
    if not (u.get("as") == "dict" and u.get("keys")):
        return ""
    return "{" + "|".join(k + (":" + "|".join(sub["values"][:4]) if sub.get("values") else "") + _read_keys_text(sub)
                          for k, sub in sorted(u["keys"].items())) + "}"


def _is_tested(e: ast.AST, parents: dict[int, ast.AST]) -> bool:
    """§17.1881 — whether an expression is read for its truth: the test of an `if` / `while` / `assert` / `x if c
    else y`, an operand of `and` / `or` / `not` there. Live (5b4880c0 T5, 2026-10-31): `client._client = AsyncMock()`
    on a real `AlpacaPaperClient`, whose `_ensure_client` reads `if self._client is None or self._client.is_closed:`
    -- a mock attribute is truthy, so it opened a real `httpx.AsyncClient` and three tests reached the network."""
    cur = e
    while True:
        par = parents.get(id(cur))
        if par is None:
            return False
        if isinstance(par, (ast.If, ast.While, ast.IfExp)) and par.test is cur:
            return True
        if isinstance(par, ast.Assert) and par.test is cur:
            return True
        if isinstance(par, ast.comprehension) and cur in par.ifs:
            return True
        if isinstance(par, ast.BoolOp) or (isinstance(par, ast.UnaryOp) and isinstance(par.op, ast.Not)):
            cur = par
            continue
        return False


def _is_ordered(e: ast.AST, parents: dict[int, ast.AST]) -> bool:
    """§17.1944 — whether an expression is ordered against something (`<`, `<=`, `>`, `>=`): read as a number. A
    mock cannot be ordered -- "'>=' not supported between instances of 'AsyncMock' and 'int'"."""
    par = parents.get(id(e))
    return (isinstance(par, ast.Compare) and (par.left is e or e in par.comparators)
            and any(isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for op in par.ops))


def _merge_uses(dst: dict, src: dict) -> None:
    dst["attrs"] |= src["attrs"]
    for m, info in src["calls"].items():
        d = dst["calls"].setdefault(m, {"await": info["await"], "then": _new_use(), "line": info.get("line", 0),
                                        "sig": (0, frozenset())})
        d["await"] = d["await"] or info["await"]
        a, b = d.get("sig") or (0, frozenset()), info.get("sig") or (0, frozenset())
        d["sig"] = (max(a[0], b[0]), a[1] | b[1])
        d["line"] = min(d.get("line") or info.get("line", 0), info.get("line", 0)) or d.get("line", 0)
        _merge_uses(d["then"], info["then"])
    if src["called"]:
        if not dst["called"]:
            dst["called"] = {"await": src["called"]["await"], "then": _new_use()}
        dst["called"]["await"] = dst["called"]["await"] or src["called"]["await"]
        _merge_uses(dst["called"]["then"], src["called"]["then"])
    dst["as"] = dst["as"] or src["as"]
    for k, sub in (src.get("keys") or {}).items():                                            # §17.1876/1879
        _merge_uses(dst.setdefault("keys", {}).setdefault(k, _new_use()), sub)
    if src.get("item") is not None:                                                             # §17.1880
        if dst.get("item") is None:
            dst["item"] = _new_use()
        _merge_uses(dst["item"], src["item"])
    dst["tested"] = (dst.get("tested") or set()) | (src.get("tested") or set())                 # §17.1881
    dst["ordered"] = (dst.get("ordered") or set()) | (src.get("ordered") or set())              # §17.1944
    dst["shown"] = (dst.get("shown") or set()) | (src.get("shown") or set())                     # §17.1886
    if src.get("optional"):
        dst["optional"] = True
    if src.get("none"):                                                                         # §17.1913
        dst["none"] = (dst.get("none") or set()) | src["none"]
    if src.get("alt") and not dst.get("alt"):
        dst["alt"] = src["alt"]
    for k in src.get("same_as") or []:
        if k not in (dst.get("same_as") or []):
            dst.setdefault("same_as", []).append(k)
    if src.get("values") and not dst.get("values"):
        dst["values"] = src["values"]
    dst["bound"] = (dst.get("bound") or set()) | (src.get("bound") or set())                   # §17.1878


def _uses_empty(u: dict) -> bool:
    return not (u["attrs"] or u["calls"] or u["called"] or u["as"])


def _is_shown(e: ast.AST, parents: dict[int, ast.AST]) -> bool:
    """§17.1886 — the read is only SHOWN: inside a `raise …(…)`, an f-string or a `logger.…(…)` call, where a mock
    attribute does as well as a value. Live (5b4880c0 T5 a1, 2026-10-31): `response.text[:500]` in the Alpaca client's
    error message made every response fake "a fake with `json`, `status_code` set, where the module reads `.text`"."""
    cur = e
    while (par := parents.get(id(cur))) is not None and not isinstance(par, ast.stmt):
        if isinstance(par, ast.JoinedStr) or (isinstance(par, ast.Call) and isinstance(par.func, ast.Attribute)
                                              and isinstance(par.func.value, ast.Name) and par.func.value.id in ("logger", "log")):
            return True
        cur = par
    return isinstance(par, ast.Raise)


def _refused_unless(call: ast.AST, parents: dict[int, ast.AST]) -> bool:
    """§17.1886 — `call` is the `isinstance(x, T)` of an `if not isinstance(x, T): raise …` (or `return …`) guard: the
    function requires a T. Live (5b4880c0 T5 a1, 2026-10-31): `get_account`'s `if not isinstance(data, dict): raise
    AlpacaPaperClientError("Unexpected account response shape")` -- the shape the test's fake had to answer, unread."""
    n = parents.get(id(call))
    if not (isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not)):
        return False
    i = parents.get(id(n))
    return isinstance(i, ast.If) and i.test is n and bool(i.body) and isinstance(i.body[0], (ast.Raise, ast.Return))


def _uses(fn: ast.AST, name: str, local: dict[str, ast.AST] | None = None, result: dict | None = None,
          _depth: int = 0, _seen: frozenset[str] = frozenset()) -> dict:
    """§17.1867 — what a function does with the value named `name` (a parameter, or any local): the attributes it
    reads, the methods it calls (and whether it awaits them, and what it does with what they return), whether it
    calls the value itself, and whether it reads it as a dict or a list. Followed into the module's own functions the
    value is handed to, and back out along their `return`s (`result`: what the caller does with the call's result).
    Live (5b4880c0 T5, 2026-10-29, every attempt): `http_get` fakes returned a `str` or a `(200, text)` tuple where
    `_download_file` calls `.raise_for_status()` and reads `.text`; `client.get().json()` fakes returned a list where
    `_fetch_house_disclosures` reads `data.get("results")`; a patched `_ensure_client` returned a `MagicMock` whose
    `.request(…)` the module awaits."""
    memo = getattr(fn, "_es_uses", None)
    if result is None and memo is not None and name in memo:
        return memo[name]
    root = _new_use()
    names: dict[str, dict] = {name: root}
    parents = _parents(fn)
    # a statement under `if <name> is None:` / `if not <name>:` (or a flag bound to that) acts on the module's own
    # object, never on what a test handed it; one under `if <name> is not None:` acts on the fake alone
    flags: dict[str, bool] = {}                          # `own_client = client is None` -> own_client: True (None side)

    def none_test(t: ast.AST) -> bool | None:
        """True: the branch runs when `name` is None/falsy; False: when it is given; None: unrelated."""
        if isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.left, ast.Name) and t.left.id == name \
                and isinstance(t.comparators[0], ast.Constant) and t.comparators[0].value is None:
            return isinstance(t.ops[0], ast.Is) if isinstance(t.ops[0], (ast.Is, ast.IsNot)) else None
        if isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not):
            inner = none_test(t.operand)
            return None if inner is None else not inner
        if isinstance(t, ast.BoolOp) and isinstance(t.op, ast.And):      # `if own_client and client is not None:`
            sides = [none_test(v) for v in t.values]
            return True if any(x is True for x in sides) else False if all(x is False for x in sides) else None
        if isinstance(t, ast.Name):
            return flags.get(t.id) if t.id in flags else (False if t.id == name else None)
        return None

    skip: set[int] = set()
    guarded = False
    for st in _own_statements(fn):
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name) \
                and (side := none_test(st.value)) is not None:
            flags[st.targets[0].id] = side
        elif isinstance(st, ast.If) and (side := none_test(st.test)) is not None:
            for b in (st.body if side else st.orelse):
                skip.update(id(x) for x in ast.walk(b))
            guarded = True
    # §17.1913 — whether this function tests the value for None before it acts on it: then None is a value it takes
    # (live 5b4880c0 T9: `scheduler = get_scheduler()`, `if scheduler is not None: scheduler.add_job(…)` -- a test's
    # `get_scheduler` returning None was refused as "the module calls `.add_job()` on it")
    root["none"] = {guarded}

    def node_of(e: ast.AST) -> dict | None:
        e = e.value if isinstance(e, ast.Await) else e
        if isinstance(e, ast.Name):
            return names.get(e.id)
        if isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name) and e.value.id == "self" \
                and f"self.{e.attr}" in names:                                   # §17.1869 `self._client`
            return names[f"self.{e.attr}"]
        if isinstance(e, ast.BoolOp):                    # `getter = http_get or _default_http_get`
            found = [b for v in e.values if (b := node_of(v)) is not None]
            if len(found) > 1 and isinstance(e.op, ast.Or):   # §17.1881 `data.get("results") or data.get("data")`:
                for other in found[1:]:                        # one value under either key -- the first node speaks
                    if other.get("key") and other["key"] not in (found[0].get("same_as") or []):
                        found[0].setdefault("same_as", []).append(other["key"])
            return found[0] if found else None
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add):          # §17.1880 `house + senate`: one list
            return next((b for v in (e.left, e.right) if (b := node_of(v)) is not None), None)
        if isinstance(e, ast.Call):
            awaited = isinstance(parents.get(id(e)), ast.Await)
            f = e.func
            if isinstance(f, ast.Attribute):
                base = node_of(f.value)
                if base is None:
                    # §17.1880 `results.extend(records)`: `results` carries the same items from here on
                    if (f.attr == "extend" and len(e.args) == 1 and isinstance(f.value, ast.Name)
                            and f.value.id not in names and (src := node_of(e.args[0])) is not None):
                        names[f.value.id] = src
                    return None
                if (f.attr in _DICT_READS and 1 <= len(e.args) <= 2 and not e.keywords and not awaited) \
                        or (f.attr in ("keys", "items", "values") and not e.args):     # `await client.get(u)`: a call
                    base["as"] = base["as"] or "dict"
                    if e.args and isinstance(e.args[0], ast.Constant) and isinstance(e.args[0].value, str):
                        # §17.1876 `.get("results")`; §17.1879 what is read on THAT value follows (`.get("recent")`)
                        sub = base.setdefault("keys", {}).setdefault(e.args[0].value, _new_use())
                        sub["key"] = e.args[0].value
                        if len(e.args) == 2:                  # §17.1881 `raw.get("filing_type", raw.get("type"))`
                            d = e.args[1]
                            if (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "get"
                                    and d.args and isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str)):
                                sub["alt"] = d.args[0].value  # read from the other key when this one is absent
                            elif isinstance(d, (ast.Call, ast.Subscript, ast.Name)):
                                sub["optional"] = True
                        return sub
                    return None
                c = base["calls"].setdefault(f.attr, {"await": awaited, "then": _new_use(), "line": e.lineno,
                                                      "sig": (0, frozenset())})
                c["await"] = c["await"] or awaited
                npos, kws = c.get("sig") or (0, frozenset())            # §17.1870 -- how the module calls it
                c["sig"] = (max(npos, len([a for a in e.args if not isinstance(a, ast.Starred)])),
                            kws | {str(k.arg) for k in e.keywords if k.arg})
                return c["then"]
            if isinstance(f, ast.Name) and f.id in names:
                base = names[f.id]
                if not base["called"]:
                    base["called"] = {"await": awaited, "then": _new_use()}
                base["called"]["await"] = base["called"]["await"] or awaited
                return base["called"]["then"]
            if isinstance(f, ast.Name) and f.id == "len" and e.args and (b := node_of(e.args[0])) is not None:
                b["as"] = b["as"] or "list"
            if (isinstance(f, ast.Name) and f.id == "isinstance" and len(e.args) == 2 and isinstance(e.args[1], ast.Name)
                    and e.args[1].id in ("dict", "list") and _refused_unless(e, parents)
                    and (b := node_of(e.args[0])) is not None):
                b["as"] = b["as"] or e.args[1].id        # §17.1886 `if not isinstance(data, dict): raise …`
            return None
        if isinstance(e, ast.Attribute):
            base = node_of(e.value)
            if base is None:
                return None
            par = parents.get(id(e))
            if isinstance(par, ast.Call) and par.func is e:
                return None                              # the call records it
            base["attrs"].add(e.attr)
            if _is_tested(e, parents):                   # §17.1881 `if self._client.is_closed:` -- a flag
                base["tested"].add(e.attr)
            if _is_ordered(e, parents):                  # §17.1944 `if response.status_code >= 400:` -- a number
                base.setdefault("ordered", set()).add(e.attr)
            if _is_shown(e, parents):                    # §17.1886 `raise X(response.text[:500])` -- only shown
                base.setdefault("shown", set()).add(e.attr)
            return None
        if isinstance(e, ast.Subscript):
            base = node_of(e.value)
            if base is not None:
                base["as"] = base["as"] or ("dict" if isinstance(e.slice, ast.Constant) and isinstance(e.slice.value, str)
                                            else "list" if isinstance(e.slice, ast.Constant) and isinstance(e.slice.value, int) else None)
                if isinstance(e.slice, ast.Constant) and isinstance(e.slice.value, str):
                    return base.setdefault("keys", {}).setdefault(e.slice.value, _new_use())   # §17.1876/1879
                if isinstance(e.slice, ast.Constant) and isinstance(e.slice.value, int):      # §17.1880 `rows[0]`
                    if base.get("item") is None:
                        base["item"] = _new_use()
                    return base["item"]
            return None
        return None

    hops: list[tuple[ast.AST, dict | None, list[tuple[str, dict]]]] = []
    returns: list[tuple[dict, dict]] = []
    consumed: set[int] = set()                           # §17.1871 -- an expression read through its statement once
    attr_alias: dict[str, tuple[dict, str]] = {}         # §17.1878 `broker_id = order.id` -> ("order" node, "id")
    dict_names: dict[str, ast.Dict] = {}                 # `params = {…}` handed to `db.execute(…)`
    for n in _own_statements(fn):
        if id(n) in skip:
            continue
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            # read once: visited again as a bare expression after `raw = raw.decode()` rebinds `raw` to its own
            # result, the call would hang a second `decode()` under the first (live: `raw{decode()->{decode()}}`)
            consumed.update(id(x) for x in (n.value, getattr(n.value, "value", None)) if x is not None)
            v = n.value.value if isinstance(n.value, ast.Await) else n.value
            if isinstance(v, ast.Attribute) and (ab := node_of(v.value)) is not None:
                attr_alias[n.targets[0].id] = (ab, v.attr)
            elif isinstance(v, ast.Dict):
                dict_names[n.targets[0].id] = v
            node = node_of(n.value)
            if node is None and (inner := _unwrapped_read(v)) is not v:       # §17.1881 `str(raw.get("k")).upper()`
                node = node_of(inner)
            if node is not None:
                names[n.targets[0].id] = node
        elif isinstance(n, ast.Compare) and (vals := _gate_values(n, parents)):
            # §17.1881 — the values a key is gated on: `if raw.get("type") not in ("P", "S"): return None`
            left = _unwrapped_read(n.left)
            lnode = names.get(left.id) if isinstance(left, ast.Name) else node_of(left) if isinstance(left, (ast.Call, ast.Subscript)) else None
            if vals and lnode is not None and not lnode.get("values"):
                lnode["values"] = vals
        elif isinstance(n, (ast.For, ast.AsyncFor)) and (b := node_of(n.iter)) is not None:
            b["as"] = b["as"] or "list"
            if isinstance(n.target, ast.Name):                                  # §17.1880 each item, read on
                if b.get("item") is None:
                    b["item"] = _new_use()
                names[n.target.id] = b["item"]
        elif isinstance(n, (ast.With, ast.AsyncWith)):   # §17.1869 `async with X() as c:` enters what X() returns
            for item in n.items:
                b = node_of(item.context_expr)
                if b is None:
                    continue
                enter = "__aenter__" if isinstance(n, ast.AsyncWith) else "__enter__"
                c = b["calls"].setdefault(enter, {"await": isinstance(n, ast.AsyncWith), "then": _new_use(), "line": n.lineno})
                if isinstance(item.optional_vars, ast.Name):
                    names[item.optional_vars.id] = c["then"]
        elif isinstance(n, ast.Return) and n.value is not None and result is not None:
            node = node_of(n.value)
            if node is not None:
                returns.append((node, result))
            elif isinstance(n.value, ast.Dict):
                # §17.1887 — the value returned under a KEY: `return {"order": order, …}` then, in the caller,
                # `order_obj = send_result["order"]` handed to `_record_fill_from_order(order=…)` -> `order.filled_qty`
                # (live, 5b4880c0 T5 a3, 2026-10-31: "'<=' not supported between instances of 'MagicMock' and 'int'")
                for kn, kv in zip(n.value.keys, n.value.values, strict=False):
                    if (isinstance(kn, ast.Constant) and isinstance(kn.value, str) and (sub := (result.get("keys") or {}).get(kn.value))
                            and (b := node_of(kv)) is not None):
                        returns.append((b, sub))
        elif isinstance(n, (ast.Attribute, ast.Call, ast.Subscript)) and id(n) not in consumed:
            node_of(n)
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and local and n.func.id in local
                and local[n.func.id] is not fn and n.func.id not in _seen and _depth < _USE_HOPS):
            callee = local[n.func.id]
            par = parents.get(id(n))
            par = parents.get(id(par)) if isinstance(par, ast.Await) else par
            res = None
            if isinstance(par, ast.Assign) and len(par.targets) == 1 and isinstance(par.targets[0], ast.Name):
                res = names.setdefault(par.targets[0].id, _new_use())
            handed = [(their, names[v.id]) for their, v in _handed(n, callee) if isinstance(v, ast.Name) and v.id in names]
            if handed:
                hops.append((callee, res, handed))
    # §17.1878 — what the function binds into its SQL: `db.execute(text(…), {"broker_order_id": order.id})`, or
    # through a name (`bid = order.id`) or a dict name (`params = {…}`): that attribute must be a real value. Live
    # (5b4880c0 T5, 2026-10-30): `submit_order = AsyncMock()` with no return value, `order.id` an AsyncMock bound to
    # a str column -- twelve sandbox failures over two attempts, every one past the gate
    for c in (x for x in _own_statements(fn) if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute)
              and x.func.attr == "execute"):
        for arg in list(c.args) + [k.value for k in c.keywords]:
            d = dict_names.get(arg.id) if isinstance(arg, ast.Name) else arg if isinstance(arg, ast.Dict) else None
            for v in (d.values if d is not None else []):
                if isinstance(v, ast.Attribute) and (ab := node_of(v.value)) is not None:
                    ab["bound"].add(v.attr)
                elif isinstance(v, ast.Name) and v.id in attr_alias:
                    attr_alias[v.id][0]["bound"].add(attr_alias[v.id][1])
    # the hops run once the walk is done, so what this function does with each call's result (`data.get(…)` after
    # `data = await _fetch_json(client, …)`) is known when the callee's `return response.json()` takes it.
    # §17.1878 — and twice when a hop's result is handed to a later hop: `submissions = await _fetch_submissions(…)`
    # then `_find_13f_hr_rows(submissions)` -- the first hop's `return response.json()` took an empty `submissions`
    # and the dict read (`.get("filings")`) never reached `json()`. Live (5b4880c0 T5 a3, 2026-10-30): a fake
    # `json()` returning a list passed the gate; "'list' object has no attribute 'get'" in the sandbox, twice.
    # -- and the returns FIRST: `return response.json()` fills the `json()` node with what the caller does with the
    # result, and only then does the hop into `_rate_limited_request` copy `response` (json() included) under `get()`;
    # the other way round the copy was taken before the fill (live: `client{get()->{json()}}`, no dict)
    for node, res in returns:
        _merge_uses(node, res)
    # §17.1880 — any later hop may fill what an earlier hop's return copied (an item node under a key of the
    # result, not only the result itself): two rounds whenever there is more than one hop
    for _ in range(2 if len(hops) > 1 else 1):
        for callee, res, handed in hops:
            for their, node in handed:
                _merge_uses(node, _uses(callee, their, local, res, _depth + 1, _seen | {fn.name}))    # type: ignore[attr-defined]
    if result is None:
        if memo is None:
            memo = fn._es_uses = {}                                           # type: ignore[attr-defined]
        memo[name] = root
    return root


def _uses_text(u: dict, _depth: int = 0) -> str:
    """`{get()->{json(): dict, raise_for_status(), status_code}, aclose()}`; a value that is called: `()->{…}`."""
    parts: list[str] = []
    if u["called"]:
        then = u["called"]["then"]
        t = _uses_text(then, _depth + 1) if not _uses_empty(then) else ""
        return "()" + ("->" + (t[2:] if t.startswith(": ") else t) if t else "")
    for m, info in sorted(u["calls"].items()):
        if m in ("__aenter__", "__enter__"):               # §17.1869 rendered as what it is
            then = info["then"]
            t = ("async with" if m == "__aenter__" else "with") + (" -> " + _uses_text(then, _depth + 1) if not _uses_empty(then) and _depth < 3 else "")
            parts.append(t)
            continue
        t = m + "()"
        then = info["then"]
        if then["as"] and _uses_empty({**then, "as": None}):
            t += ": " + then["as"] + _read_keys_text(then)
        elif not _uses_empty(then) and _depth < 3:
            t += "->" + _uses_text(then, _depth + 1)
        parts.append(t)
    parts += sorted(u["attrs"])
    if len(parts) > 6:
        parts = parts[:6] + ["…"]
    if not parts:
        return ": " + u["as"] + _read_keys_text(u) if u["as"] else ""
    return "{" + ", ".join(parts) + "}"


def _call_time_imports(fn: ast.AST) -> list[str]:
    """§17.1875 — the names a function imports inside its own body, as `module.name` (`from app.modules.gt_extractor
    import search_searxng` -> `app.modules.gt_extractor.search_searxng`; `import httpx` -> `httpx`): the code looks
    them up on THEIR module at call time, never on this one. Live (5b4880c0 T5, 2026-10-30, four attempts, eight
    redraws): the news ingester reaches SearXNG through such an import; the test patched `httpx` on it every time."""
    from app.modules.engine_contracts import _own_nodes
    out: list[str] = []
    for n in _own_nodes(fn):
        if isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
            out += [f"{n.module}.{a.name}" for a in n.names]
        elif isinstance(n, ast.Import):
            out += [a.name for a in n.names]
    return sorted(set(out))


def _opens_own_session(fn: ast.AST) -> bool:
    """§17.1866 — a function that opens its own `async_session()` (no session parameter): it sees only rows the
    caller has committed."""
    a = fn.args                                                               # type: ignore[attr-defined]
    if {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs} & _DB_PARAMS:
        return False
    from app.modules.engine_contracts import _own_nodes
    return any(isinstance(n, ast.Call) and (getattr(n.func, "id", None) or getattr(n.func, "attr", None)) == "async_session"
               for n in _own_nodes(fn))


def _call_shape(fn: ast.FunctionDef | ast.AsyncFunctionDef, consts: dict[str, list[str]] | None = None,
                local: dict[str, ast.AST] | None = None, deep: bool = True) -> dict:
    """§17.1756 — what a call to this function must look like. §17.1855 — `values`: the only values a parameter
    takes, where the function itself refuses others. §17.1866 — `keys`: what it reads from each dict parameter;
    §17.1867 — `uses`: what it does with each parameter that has no kind."""
    a = fn.args
    pos = [x.arg for x in a.posonlyargs + a.args]
    n_def = len(a.defaults)
    required_pos = pos[:len(pos) - n_def] if n_def else pos
    kwonly = [x.arg for x in a.kwonlyargs]
    kw_required = [x.arg for x, d in zip(a.kwonlyargs, a.kw_defaults, strict=True) if d is None]
    # an `async def` that yields is an async generator (iterated, or entered as an async context manager) -- never awaited
    agen = isinstance(fn, ast.AsyncFunctionDef) and any(
        isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(fn)
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) or n is fn)
    kinds = {x.arg: k for x in a.posonlyargs + a.args + a.kwonlyargs if (k := _kinds(x.annotation))}
    values = _param_values(fn, consts, local)
    keys = _param_keys(fn, local) if deep else {}
    uses = {p: u for p in pos + kwonly if deep and p not in kinds and p not in values and p not in keys
            and p not in ("self", "cls") and p not in _DB_PARAMS and not _uses_empty(u := _uses(fn, p, local))}
    return {"async": isinstance(fn, ast.AsyncFunctionDef) and not agen, "pos": pos, "required_pos": required_pos,
            "posonly": [x.arg for x in a.posonlyargs], "kwonly": kwonly, "kw_required": kw_required,
            "varargs": a.vararg is not None, "varkw": a.kwarg is not None, "kinds": kinds,
            "values": values, "returns_tuple": _is_tuple_annotation(fn.returns), "keys": keys, "uses": uses}


def _is_tuple_annotation(ann: ast.AST | None) -> bool:
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            ann = ast.parse(ann.value, mode="eval").body
        except SyntaxError:
            return False
    return (isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Name) and ann.value.id in ("tuple", "Tuple"))


#: §17.1763 — parameters whose values are a closed set the engine defines. Live (T13): `generate_json(…,
#: role="research")` (no such role -- get_model raises) with `model=` too (refused: one or the other); T9 asked
#: `values_for` for `"alpaca_paper_api_key"`, a name `set_secret` refuses, so the keys could never be stored.
def _role_ok(v: str) -> bool:
    from app.config import ROLE_FIELDS
    return v in ROLE_FIELDS


def _secret_name_ok(v: str) -> bool:
    return bool(re.match(r"^[A-Z][A-Z0-9_]{0,63}$", v))


_DOMAINS: dict[tuple[str, str], tuple] = {
    ("app.model_router", "role"): (_role_ok, "a model ROLE (`model_general`, `model_coder`, … from "
                                             "`app.config.ROLE_FIELDS`)"),
    ("app.modules.runner_secrets", "name"): (_secret_name_ok, "an UPPER_SNAKE secret name (`set_secret` refuses "
                                                              "any other)"),
    ("app.modules.runner_secrets", "wanted"): (_secret_name_ok, "UPPER_SNAKE secret names (`set_secret` refuses "
                                                                "any other)"),
}


def _domain_mismatches(call: ast.Call, mod: str, name: str, shape: dict, consts: dict | None) -> list[str]:
    out: list[str] = []
    given = {shape["pos"][i]: a for i, a in enumerate(call.args) if i < len(shape["pos"])}
    given.update({k.arg: k.value for k in call.keywords if k.arg})
    if mod == "app.model_router" and "role" in given and "model" in given:
        out.append(f"`{name}(…)`: pass `role=` or `model=`, never both (the router refuses the pair)")
    for param, val in given.items():
        rule = _DOMAINS.get((mod, param))
        if not rule:
            continue
        if isinstance(val, ast.Name) and consts and val.id in consts:
            val = consts[val.id]
        literals = ([e for e in val.elts] if isinstance(val, (ast.List, ast.Tuple, ast.Set)) else [val])
        literals = [consts[e.id] if isinstance(e, ast.Name) and consts and e.id in consts else e for e in literals]
        bad = [e.value for e in literals if isinstance(e, ast.Constant) and isinstance(e.value, str) and not rule[0](e.value)]
        if bad:
            out.append(f"`{name}(…)`: `{param}` takes {rule[1]}; {', '.join(repr(b) for b in bad)} is not one")
    return out


def _tuples_used_whole(tree: ast.AST, engine_funcs: dict, engine_mods: dict, index: dict) -> list[str]:
    """§17.1763 — a result the engine returns as a tuple, kept whole and never unpacked. Live (T13):
    `llm_output = await generate_json(…)` then `isinstance(llm_output, list)` -- always False (it is `(parsed,
    response)`), so every batch came back empty."""
    out: list[str] = []
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)):
            continue
        call = n.value.value if isinstance(n.value, ast.Await) else n.value
        if not isinstance(call, ast.Call):
            continue
        t = _engine_target(call, engine_funcs, engine_mods, index)
        if not t or not index[t[0]]["funcs"][t[1]].get("returns_tuple"):
            continue
        var = n.targets[0].id
        unpacked = any(
            (isinstance(m, ast.Assign) and isinstance(m.value, ast.Name) and m.value.id == var
             and isinstance(m.targets[0], (ast.Tuple, ast.List)))
            or (isinstance(m, ast.Subscript) and isinstance(m.value, ast.Name) and m.value.id == var
                and isinstance(m.slice, ast.Constant) and isinstance(m.slice.value, int))
            or (isinstance(m, ast.Return) and isinstance(m.value, ast.Name) and m.value.id == var)
            for m in ast.walk(tree))
        if not unpacked:
            sig = _signature_of(t[0], t[1]) or t[1]
            out.append(f"`{var} = {'await ' if isinstance(n.value, ast.Await) else ''}{t[1]}(…)`: `{t[1]}` returns a "
                       f"tuple ({sig.split(')')[0]}) -> tuple); unpack it (`parsed, resp = …`) before using it")
    return out


#: §17.1761 — the builtin kinds an annotation admits; only plain ones are read (anything else admits everything).
#: §17.1865 — and a date, a datetime, a Decimal. Live (5b4880c0 T5, every attempt of three rounds, 2026-10-29): the
#: tests passed `release_date="20261015"` where `ingest_finra_file` takes a `date` (`.strftime`), built a
#: `FinraRecord(release_date="2026-10-15")` (`.isoformat`), and handed `"quantity": "1"` where the approval gate
#: formats a `Decimal` -- `'str' object has no attribute 'strftime'`, `Unknown format code 'f' for object of type
#: 'str'`; the table knew six kinds and the index showed these parameters bare.
_KIND_NAMES = {"str": "str", "bytes": "bytes", "dict": "dict", "list": "list", "int": "int", "float": "float", "bool": "bool",
               "Dict": "dict", "List": "list", "None": "None",
               "datetime": "datetime", "date": "date", "Decimal": "Decimal"}
#: what a kind admits besides itself: an int is a float to a type checker, a datetime is a date, an int is a Decimal
_KIND_ALSO = {"float": {"int"}, "date": {"datetime"}, "Decimal": {"int"}}
_TEMPORAL = ("datetime", "date", "Decimal")


def _kinds(ann: ast.AST | None) -> frozenset[str] | None:
    if ann is None:
        return None
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):       # a string annotation (`from __future__`)
        try:
            ann = ast.parse(ann.value, mode="eval").body
        except SyntaxError:
            return None
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        left, right = _kinds(ann.left), _kinds(ann.right)
        return left | right if left is not None and right is not None else None
    if isinstance(ann, ast.Subscript):
        base = ann.value.id if isinstance(ann.value, ast.Name) else getattr(ann.value, "attr", "")
        if base == "Optional":
            inner = _kinds(ann.slice)
            return inner | {"None"} if inner is not None else None
        return frozenset({_KIND_NAMES[base]}) if base in _KIND_NAMES else None
    if isinstance(ann, ast.Constant) and ann.value is None:
        return frozenset({"None"})
    if isinstance(ann, ast.Attribute) and ann.attr in _TEMPORAL:          # §17.1865 `datetime.date`, `decimal.Decimal`
        ann = ast.Name(id=ann.attr, ctx=ast.Load())
    if isinstance(ann, ast.Name) and ann.id in _KIND_NAMES:
        return frozenset({_KIND_NAMES[ann.id]} | _KIND_ALSO.get(ann.id, set()))
    return None


def _return_kind_note(fn: ast.AST) -> str:
    """§17.1876 — `None`, `list`, `dict | None`, `FetchResult`: what a function's annotation says it returns, shown
    when its return lines say nothing more (no dict keys, no query). Live (5b4880c0 T5, 2026-10-30, a3/a4): eleven
    tests asserted `isinstance(result, dict)` on `handle_approval_answer(…)`, which is `-> None`; two compared
    `ingest_news_for_ticker(…)`, a list, with a number -- the index had shown no return at all."""
    ann = getattr(fn, "returns", None)
    if ann is None:
        return ""
    k = _kinds(ann)
    if k:
        return _kinds_text(k)
    from app.modules.engine_contracts import _returned_class
    return _returned_class(fn) or ""


def _literal_kind(v: ast.AST, consts: dict | None = None) -> str | None:
    """The builtin kind of a literal argument (or of a module constant bound to one)."""
    if isinstance(v, ast.Name) and consts and v.id in consts:
        v = consts[v.id]
    if isinstance(v, (ast.Dict, ast.DictComp)):
        return "dict"
    if isinstance(v, (ast.List, ast.ListComp)):
        return "list"
    if isinstance(v, ast.JoinedStr):
        return "str"
    if isinstance(v, ast.Constant):
        return {str: "str", bool: "bool", int: "int", float: "float", type(None): "None"}.get(type(v.value))
    if isinstance(v, ast.Call):                      # §17.1865 `date(2026, 1, 1)`, `Decimal("1")`, `datetime.now(…)`
        f = v.func
        head = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        base = (f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else
                f.value.attr if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Attribute) else "")
        if head in _TEMPORAL:
            return head
        if base in ("date", "datetime") and head in ("today", "now", "utcnow", "fromisoformat", "fromtimestamp",
                                                     "strptime", "combine", "fromordinal"):
            return base
        if not base and head in ("str", "int", "float", "bool", "dict", "list"):
            return head
    return None


def _shape_signature(name: str, shape: dict) -> str:
    """`write_order(*, proposal_id, approval_id, broker_order_id=…)` from a call shape (§17.1785); §17.1855 -- a
    parameter that takes only certain values shows them: `ingest_finra_file(source:short_interest|ats_volume, *, db)`;
    §17.1862 -- one the gate checks the kind of shows it: `handle_approval_answer(job_id, node_key, answer: dict, …)`."""
    req = set(shape.get("required_pos") or []) | set(shape.get("kw_required") or [])
    vals = shape.get("values") or {}
    kinds = shape.get("kinds") or {}
    keys = shape.get("keys") or {}
    uses = shape.get("uses") or {}

    def _p(p: str) -> str:
        if p in vals:
            return p + ":" + "|".join(vals[p])
        if p in kinds:                                                        # §17.1862
            return p + ": " + _kinds_text(kinds[p]) + (_keys_text(keys[p]) if p in keys and "dict" in kinds[p] else "")
        if p in keys:                                                         # §17.1866 `payload: dict{proposal_id}`
            return p + ": dict" + _keys_text(keys[p])
        if p in uses:                                                         # §17.1867 `client{get()->{json(): dict}}`
            return p + _uses_text(uses[p])
        return p

    def _d(p: str) -> str:              # with a default: `n=…`, `n: str = …`
        return _p(p) if p in req else _p(p) + (" = …" if (p in kinds or p in keys or p in uses) and p not in vals else "=…")
    pos = [_d(p) for p in shape.get("pos") or []]
    kw = [_d(p) for p in shape.get("kwonly") or []]
    parts = pos + (["*args"] if shape.get("varargs") else (["*"] if kw else [])) + kw + (["**kwargs"] if shape.get("varkw") else [])
    return f"{'async ' if shape.get('async') else ''}{name}({', '.join(parts)})"


def _at(code: str, n: ast.AST) -> str:
    """§17.1861 — "`tests/x.py:304` calls " when the block declares its path, else "": a call-shape finding names
    the file and line of the call, so one in a test file is a test-file finding (§17.1859) and costs a redraw.
    Live (5b4880c0 T5, 2026-10-29): attempt 2 was spent on two findings, both `handle_approval_answer(…)`:
    `answer` is `dict`; it was given a `str`, both in the test file, neither saying so."""
    p = _header_path(code)
    return f"`{p}:{n.lineno}` calls " if p else ""


def _call_mismatches(call: ast.Call, name: str, shape: dict, coroutine_misused: bool,
                     consts: dict | None = None, fks: dict | None = None, rules: dict | None = None) -> list[str]:
    """§17.1756 — a call to an engine function that cannot work as written. §17.1785 — each finding ends with the
    whole signature: live (job f00ea97f T17, three attempts) "takes at most 0 positional argument(s)" / "missing
    `approval_id`" fixed one argument per attempt and broke another."""
    found = _call_mismatches_bare(call, name, shape, coroutine_misused, consts, fks, rules)
    return [f"{m} -- the signature is `{_shape_signature(name, shape)}`" for m in found]


def _required_column(to: str, fks: dict | None, rules: dict | None) -> str:
    """Why `t.c` must be given: "references `proposal`" / "has no default"; empty when nothing says it must."""
    table, _, col = to.partition(".")
    parent = (fks or {}).get(table, {}).get(col)
    if parent:
        return f"references `{parent.split('.')[0]}`"
    if col in ((rules or {}).get(table) or {}).get("required", []):
        return "has no default"
    return ""


_CONTROL_KEYS = frozenset({"approved", "decision", "status", "rejected", "enabled", "dry_run", "force", "allowed"})


def _dict_mismatches(label: str, where: str, lit: ast.Dict, keys: dict, consts: dict | None,
                     fks: dict | None, rules: dict | None) -> list[str]:
    """§17.1865/1866 — what a dict literal lacks or mis-kinds, against the keys the function reads from it."""
    out: list[str] = []
    given: dict[str, ast.AST] = {k.value: v for k, v in zip(lit.keys, lit.values, strict=False)
                                 if isinstance(k, ast.Constant) and isinstance(k.value, str)}
    spread = any(k is None for k in lit.keys)
    # §17.1879 — a dict with none of the keys the function reads at this level says nothing it will hear. Live
    # (5b4880c0 T5, 2026-10-31, every attempt): `is_trade_update({"T": "trade_updates"})` where it reads `stream`;
    # `parse_fill_event({"T": …, "msg": {…}})` where it reads `data` -- four failures a run, three runs
    none_given = bool(given and keys and not spread and not set(given) & set(keys))
    for key in sorted(keys):
        info = keys[key]
        if key not in given and any(a in given for a in info.get("or") or ()):     # §17.1893 `symbol` or `ticker`
            continue
        if key in given:
            v = given[key]
            v = consts[v.id] if isinstance(v, ast.Name) and consts and v.id in consts else v
            want, got = info.get("kinds"), _literal_kind(v, consts)
            if info.get("sub") and got in ("list", "str", "int", "float", "bool", "None"):        # §17.1879
                out.append(f'{label}: {where}["{key}"] is read as a dict (its '
                           f'{", ".join(f"`{k}`" for k in sorted(info["sub"]))}); it was given a `{got}`')
                continue
            if (info.get("values") and isinstance(v, ast.Constant) and isinstance(v.value, str)
                    and v.value not in info["values"]):                                       # §17.1880
                out.append(f'{label}: {where}["{key}"] is one of {", ".join(f"`{x}`" for x in info["values"])}; '
                           f'it was given {v.value!r}')
                continue
            table, _, col = (info.get("to") or "").partition(".")
            parent = (fks or {}).get(table, {}).get(col) if info.get("to") else None
            # §17.1898 — None given for a key the function writes to a column the database refuses NULL in. Live
            # (5b4880c0 T5, 2026-11-03 23:46 UTC): `{"approval_id": None, …}` into `execute_order`, which writes it to
            # `broker_order_id.approval_id` -- "null value in column "approval_id" … violates not-null constraint"
            if isinstance(v, ast.Constant) and v.value is None and info.get("to") and (
                    (why0 := _required_column(info["to"], fks, rules))
                    or col in ((rules or {}).get(table) or {}).get("not_null", [])):
                out.append(f'{label}: {where}["{key}"] is written to `{info["to"]}`, which '
                           f'{why0 or "is NOT NULL"}; it was given None -- the database refuses the row'
                           + ("; pass the id its parent's writer returned" if why0.startswith("references") else ""))
                continue
            if want and got and got not in want:
                out.append(f'{label}: {where}["{key}"] is `{_kinds_text(want)}`; it was given a `{got}`')
            elif parent and isinstance(v, ast.Constant) and isinstance(v.value, int) and not isinstance(v.value, bool):
                # §17.1869 — a made-up id under a dict key (live: `{"proposal": {"proposal_id": 1}}` into the gate)
                out.append(f'{label}: {where}["{key}"] is written to `{info["to"]}`, which references '
                           f'`{parent.split(".")[0]}`; it was given the number {v.value} -- a made-up id the scratch '
                           "database refuses: pass the id its parent's writer returned")
            elif info.get("sub") and isinstance(v, ast.Dict):
                out += _dict_mismatches(label, f'{where}["{key}"]', v, info["sub"], consts, fks, rules)
            continue
        if spread:
            continue
        why = _required_column(info["to"], fks, rules) if info.get("to") else ""
        below = _required_below(info.get("sub") or {}, fks, rules)           # §17.1870
        needed_below = _needed_below(info.get("sub") or {}) if not below else None   # §17.1893
        if info.get("req") or why or below or needed_below or info.get("values") or info.get("needed"):
            has = ", ".join(f"`{k}`" for k in given) or "no keys"
            out.append(f'{label}: {where} is read for `{key}`'
                       + (f" (written to `{info['to']}`, which {why})" if why else
                          f" (its `{below[0]}` is written to `{below[1]}`, which {below[2]})" if below else
                          f" (its {needed_below} the function refuses without)" if needed_below else
                          " (as `[\"" + key + "\"]`, which raises without it)" if info.get("req") else
                          " (and refused without it)" if info.get("needed") and not info.get("values") else
                          f" (one of {', '.join(f'`{x}`' for x in info['values'])}; without it the function takes the other way)")
                       + f" -- the dict given has {has} and no `{key}`"
                       + ("; pass the id its parent's writer returned"
                          if (why or (below[2] if below else "")).startswith("references") else ""))
    if none_given and not out:                           # nothing more specific to say about any key
        out.append(f"{label}: {where} has none of the keys the function reads ({', '.join(f'`{k}`' for k in sorted(keys))}): "
                   f"it has {', '.join(f'`{k}`' for k in given)}")
    return out


def _needed_below(sub: dict) -> str | None:
    """§17.1893 — the keys under a dict key the function refuses without, as "`symbol` (or `ticker`), `side`,
    `quantity`"; None when there are none. The key above them must be given too."""
    parts = [f"`{k}`" + (" (or " + ", ".join(f"`{a}`" for a in info["or"]) + ")" if info.get("or") else "")
             for k, info in sorted(sub.items()) if info.get("needed") or info.get("req")]
    return ", ".join(parts) if parts else None


def _required_below(sub: dict, fks: dict | None, rules: dict | None) -> tuple[str, str, str] | None:
    """§17.1870 — (key path, column, why) of the first key under a dict key that must be given, so the key above it
    must be too. Live (5b4880c0 T5, 2026-10-30): `payload={"proposal_id": 1}` with no `proposal` -- the gate reads
    `payload.get("proposal", {})["proposal_id"]` into `approval.proposal_id` and wrote the null."""
    for k in sorted(sub):
        info = sub[k]
        if info.get("to") and (why := _required_column(info["to"], fks, rules)):
            return k, info["to"], why
        if (deeper := _required_below(info.get("sub") or {}, fks, rules)):
            return f"{k}.{deeper[0]}", deeper[1], deeper[2]
    return None


def _call_mismatches_bare(call: ast.Call, name: str, shape: dict, coroutine_misused: bool,
                          consts: dict | None = None, fks: dict | None = None, rules: dict | None = None) -> list[str]:
    out: list[str] = []
    label = f"`{name}(…)`"
    # §17.1761 — live (T14): `frame_decision(node, brief=…, upstream={"proposal": …})` (upstream: str) and
    # `park_awaiting_decision(db, job_id, APPROVAL_NODE_KEY, frame)` (node: dict, given the string "paper_trade_approval")
    kinds = shape.get("kinds") or {}
    given = [(shape["pos"][i], a) for i, a in enumerate(call.args) if i < len(shape["pos"]) and not isinstance(a, ast.Starred)]
    given += [(k.arg, k.value) for k in call.keywords if k.arg]
    for param, val in given:
        want, got = kinds.get(param), _literal_kind(val, consts)
        if want and got and got not in want:
            out.append(f"{label}: `{param}` is `{_kinds_text(want)}`; it was given a `{got}`"
                       + (f" (`{val.id}`)" if isinstance(val, ast.Name) else ""))
    # §17.1865/1866 — a dict literal handed for a parameter the function reads keys from: each key the kind it takes,
    # and the keys it must carry (read as `p["k"]`, or written to a column that has no default or references a parent)
    keys = shape.get("keys") or {}
    for param, val in given:
        lit = consts[val.id] if isinstance(val, ast.Name) and consts and val.id in consts else val
        if (isinstance(val, ast.Call) and isinstance(val.func, ast.Name) and not val.args and not val.keywords
                and consts and f"{val.func.id}()" in consts):                       # §17.1883 a helper's literal
            lit = consts[f"{val.func.id}()"]
        # §17.1881 — a list handed for a parameter the function iterates: each item's keys (`signals=[{"signal_id": 1,
        # …}]` into `propose_trades`, whose loop writes `signal_id` to `proposal.signal_id`, a foreign key)
        if (param in keys and isinstance(lit, ast.List) and lit.elts and isinstance(lit.elts[0], ast.Dict)
                and (item := keys[param].get("[]", {}).get("sub"))):
            out += _dict_mismatches(label, f"`{param}`[0]", lit.elts[0], item, consts, fks, rules)
            continue
        if param in keys and isinstance(lit, ast.Dict):
            out += _dict_mismatches(label, f"`{param}`", lit, keys[param], consts, fks, rules)
            # §17.1879 — a key that would steer the function, which it never reads. Live (5b4880c0 T5, 2026-10-31,
            # six tests an attempt): `execute_order({"decision": "rejected", …})` asserted a refusal; the executor
            # reads `approval_id`, `proposal`, `proposal_id` and executes what it is given
            names = {k.value for k in lit.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
            for k in sorted((names & _CONTROL_KEYS) - set(keys[param])):
                out.append(f'{label}: `{param}["{k}"]` is never read by `{name}` (it reads '
                           f'{", ".join(f"`{x}`" for x in sorted(keys[param]))}): it does what it does whatever `{k}` '
                           "says -- a refusal lives in the function that reads such a key (the index shows each "
                           "function's keys)")
    # §17.1855 — a literal the function itself refuses (live: `ingest_finra_file(source="test", …)`)
    vals = shape.get("values") or {}
    for param, val in given:
        if isinstance(val, ast.Name) and consts and val.id in consts:
            val = consts[val.id]
        if param in vals and isinstance(val, ast.Constant) and isinstance(val.value, str) and val.value not in vals[param]:
            out.append(f"{label}: `{param}` is one of {', '.join('`' + v + '`' for v in vals[param])}; "
                       f"it was given `{val.value!r}`")
    if shape["async"] and coroutine_misused:
        out.append(f"{label} is `async def` in the engine: `await` it (called bare, it returns a coroutine, not a result)")
    if any(isinstance(x, ast.Starred) for x in call.args) or any(k.arg is None for k in call.keywords):
        return out                                       # *args / **kwargs at the call site: shapes unknowable
    n_pos = len(call.args)
    if n_pos > len(shape["pos"]) and not shape["varargs"]:
        out.append(f"{label} takes at most {len(shape['pos'])} positional argument(s) ({', '.join(shape['pos']) or 'none'}); "
                   f"it was given {n_pos}")
    given_kw = [k.arg for k in call.keywords if k.arg]
    allowed = set(shape["pos"]) - set(shape["posonly"]) | set(shape["kwonly"])
    unknown = [k for k in given_kw if k not in allowed]
    if unknown and not shape["varkw"]:
        out.append(f"{label} has no parameter {', '.join('`' + k + '`' for k in unknown)} "
                   f"(it takes {', '.join(shape['pos'] + ['*'] * bool(shape['kwonly']) + shape['kwonly'])})")
    filled = set(shape["pos"][:n_pos]) | set(given_kw)
    missing = [p for p in shape["required_pos"] + shape["kw_required"] if p not in filled]
    if missing:
        out.append(f"{label} is missing required argument(s) {', '.join('`' + m + '`' for m in missing)}")
    return out


def _engine_target(call: ast.Call, engine_funcs: dict, engine_mods: dict, index: dict) -> tuple[str, str] | None:
    if isinstance(call.func, ast.Name) and call.func.id in engine_funcs:
        return engine_funcs[call.func.id]
    if (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)
            and call.func.value.id in engine_mods and call.func.attr in index[engine_mods[call.func.value.id]].get("funcs", {})):
        return engine_mods[call.func.value.id], call.func.attr
    return None


def _coroutines_used_as_values(tree: ast.AST, engine_funcs: dict, engine_mods: dict, index: dict) -> set[int]:
    """§17.1756 — the bare calls to an engine coroutine function whose coroutine is used as if it were the result.

    Live (T14): `frame = frame_decision(…)` then `park_awaiting_decision(db, job_id, KEY, frame)` -- never awaited.
    NOT flagged (measured on the engine's own source, 50 such calls, all correct): a coroutine handed to another
    function (`wait_for(f())`, `gather(f(), g())`, a heartbeat wrapper), returned, put in a collection, or assigned to a
    name that is later awaited or handed to a non-engine function. Flagged: a discarded call; an assignment whose
    name is never awaited and only reaches engine functions (which want values) or nothing; a direct argument to an
    engine function."""
    parent: dict[int, ast.AST] = {}
    for p in ast.walk(tree):
        for c in ast.iter_child_nodes(p):
            parent[id(c)] = p
    awaited_names = {n.value.id for n in ast.walk(tree) if isinstance(n, ast.Await) and isinstance(n.value, ast.Name)}

    def is_engine_coroutine(call: ast.AST) -> bool:
        if not isinstance(call, ast.Call):
            return False
        t = _engine_target(call, engine_funcs, engine_mods, index)
        return bool(t and index[t[0]]["funcs"][t[1]]["async"])

    def receiver(node: ast.AST) -> ast.Call | None:
        """The call this node is an argument (or keyword value) of."""
        p = parent.get(id(node))
        if isinstance(p, ast.keyword):
            p = parent.get(id(p))
        return p if isinstance(p, ast.Call) and node is not p.func else None

    out: set[int] = set()
    for call in ast.walk(tree):
        if not is_engine_coroutine(call):
            continue
        p = parent.get(id(call))
        if isinstance(p, ast.Await):
            continue
        if isinstance(p, ast.Expr):
            out.add(id(call))                                        # discarded
            continue
        # §17.1787 — indexed, an attribute read, compared, iterated or computed with: a coroutine has none of that
        if ((isinstance(p, (ast.Subscript, ast.Attribute)) and p.value is call)
                or isinstance(p, (ast.Compare, ast.BinOp, ast.BoolOp))
                or (isinstance(p, (ast.For, ast.comprehension)) and p.iter is call)):
            out.add(id(call))
            continue
        r = receiver(call)
        if r is not None:
            if _engine_target(r, engine_funcs, engine_mods, index):
                out.add(id(call))                                    # an engine function wants the value
            continue
        if isinstance(p, (ast.Assign, ast.AnnAssign)):
            targets = p.targets if isinstance(p, ast.Assign) else [p.target]
            if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                continue
            name = targets[0].id
            if name in awaited_names:
                continue
            uses = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)]
            handed_on = [u for u in uses if (rc := receiver(u)) is not None
                         and not _engine_target(rc, engine_funcs, engine_mods, index)]
            if not handed_on:
                out.add(id(call))                                    # never awaited, never handed to a consumer
    return out


def engine_module_sources() -> dict[str, str]:
    """§17.2003 — the source of each module of the running engine's `app/modules/`, by module name."""
    out: dict[str, str] = {}
    for path in sorted((ENGINE_PKG / "modules").glob("*.py")):
        try:
            out[path.stem] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return out


@lru_cache(maxsize=1)
def module_index() -> dict[str, dict]:
    """``{"app.modules.x": {"doc": first docstring line, "names": every top-level name, "public": [signatures]}}``."""
    out: dict[str, dict] = {}
    for path in sorted(ENGINE_PKG.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        names: set[str] = set()
        public: list[str] = []
        values: list[str] = []
        funcs: dict[str, dict] = {}
        _consts, _local = module_values(tree), _local_functions(tree)   # §17.1855
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
                funcs[node.name] = _call_shape(node, _consts, _local, deep=False)   # §17.1866 -- the job's modules only
                if not node.name.startswith("_"):
                    public.append(_signature(node))
            elif isinstance(node, ast.ClassDef):
                names.add(node.name)
                if not node.name.startswith("_"):
                    public.append(f"class {node.name}")
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                for t in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                    for n in ast.walk(t):
                        if isinstance(n, ast.Name):
                            names.add(n.id)
                            if not n.id.startswith("_") and n.id != "logger":
                                values.append(n.id)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names.update((al.asname or al.name).split(".")[0] for al in node.names)
            elif isinstance(node, (ast.If, ast.Try)):
                # a name bound under `if TYPE_CHECKING:` / `try: import x` is still importable
                for n in ast.walk(node):
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        names.add(n.name)
                    elif isinstance(n, ast.alias):
                        names.add((n.asname or n.name).split(".")[0])
                    elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                        names.add(n.id)
        doc = (ast.get_docstring(tree) or "").strip().splitlines()
        out[_dotted(path)] = {"doc": doc[0][:160] if doc else "", "names": names, "public": public, "values": values,
                              "funcs": funcs}
    return out


def engine_table_users() -> dict[str, dict]:
    """§17.1990 — every `app/modules` module by leaf: the tables its SQL writes and reads, and its functions. Over
    the modules `module_index` has (the engine's tests see it without its delivered labs, §17.1935)."""
    return dict(_table_users_of(tuple(sorted(m.rsplit(".", 1)[1] for m in module_index()
                                             if m.startswith("app.modules.") and m.count(".") == 2))))


@lru_cache(maxsize=4)
def _table_users_of(leaves: tuple[str, ...]) -> dict[str, dict]:
    from app.modules.engine_schema import tables_used
    out: dict[str, dict] = {}
    for leaf in leaves:
        try:
            code = (ENGINE_PKG / "modules" / f"{leaf}.py").read_text(encoding="utf-8")
            body = ast.parse(code).body
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        w, r = tables_used(code)
        out[leaf] = {"writes": w, "reads": r,
                     "funcs": sorted(n.name for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))}
    return out


def table_users(rows: list[dict] = ()) -> dict[str, dict]:
    """§17.1990 — `engine_table_users`, with the job's finished modules (`code_rows` rows) as they are now."""
    from app.modules.engine_schema import tables_used
    out = dict(engine_table_users())
    for mod, (_p, code, _k) in current_sources(list(rows)).items():
        try:
            body = ast.parse(code).body
        except SyntaxError:
            continue
        w, r = tables_used(code)
        out[mod] = {"writes": w, "reads": r,
                    "funcs": sorted(n.name for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))}
    return out


def output_uses(output: str) -> set[str]:
    """§17.1990 — the `app.modules` leaves an output imports or writes."""
    out = set(_written_modules(output))
    for lang, code in extract_code_blocks(output or ""):
        if lang in PYTHON_LANGS:
            out |= set(re.findall(r"\bapp\.modules\.(\w+)", code))
            out |= {a for grp in re.findall(r"from\s+app\.modules\s+import\s+\(?([\w\s,]+)\)?", code)
                    for a in re.findall(r"\b(\w+)\b(?:\s+as\s+\w+)?", grp) if a != "as"}
    return out


@lru_cache(maxsize=1)
def settings_fields() -> dict[str, str]:
    """Every field of the engine's `Settings`, with its default -- blank for anything secret-shaped."""
    from app.config import SECRET_NAME_RE, masked_setting, settings
    out: dict[str, str] = {}
    for name, f in type(settings).model_fields.items():
        # §17.2079 — a URL default's password (database_url) goes through the shared mask too
        out[name] = "" if SECRET_NAME_RE.search(name) else repr(masked_setting(name, f.default))[:80]
    for name in dir(type(settings)):
        if not name.startswith("_"):
            out.setdefault(name, "")
    return out


#: installed (other packages pull them in) but never used by the engine: both block the event loop it runs on
NOT_IN_THE_ENGINE = {
    "requests": "blocking HTTP on the engine's event loop; use `httpx.AsyncClient`",
    "psycopg2": "a blocking database driver; use `app.database.async_session`",
}


#: §17.1757 — the engine's test tooling (requirements-dev.txt), by import name. Not installed in the production image
#: this check runs in, and not readable there (no requirements files ship); live (job 2772acae T22 "Write integration
#: tests") was refused for `import pytest`. tests/test_codegen_for_the_engine_reads_the_engine.py keeps it equal to the
#: pinned test tools in requirements-dev.txt.
TEST_TOOLING = frozenset({"pytest", "pytest_asyncio", "pytest_timeout", "pytest_cov", "hypothesis", "mutmut"})


def _installed(top: str) -> bool:
    if top in sys.stdlib_module_names or top in sys.builtin_module_names or top in TEST_TOOLING:
        return True
    try:
        return importlib.util.find_spec(top) is not None
    except (ImportError, ValueError):
        return False


_SIBLING_FILE_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\.py\b")


def job_own_code(texts: list[str]) -> tuple[set[str], set[str]]:
    """What this job's own steps write: module names (``risk_controls.py``) and the top-level names their Python
    defines -- so a step may import a sibling, or a function or settings field a sibling adds."""
    modules: set[str] = set()
    names: set[str] = set()
    for t in texts:
        if not t:
            continue
        modules.update(_SIBLING_FILE_RE.findall(t))
        for lang, code in extract_code_blocks(t):
            if lang not in PYTHON_LANGS:
                continue
            try:
                tree = ast.parse(code)
            except SyntaxError:
                continue
            for n in ast.walk(tree):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(n.name)
                elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                    names.add(n.target.id)
                elif isinstance(n, ast.Assign):
                    names.update(x.id for x in n.targets if isinstance(x, ast.Name))
    return modules, names


_MODULE_OF_STEP_RE = re.compile(r"^\s*#\s*((?:[\w.-]+/)*)([A-Za-z_]\w*)\.py\b")


def writes_code(row: dict) -> bool:
    """§17.1993 — a step that writes the job's code: a CodeGen step (a row whose tool is not known counts). A survey,
    a check, a delivery question or a command (Milvus, LLM, Shell, …) writes no module, whatever its output quotes.
    Live (69fe61c4 T2, 2026-11-22): the read-only survey "Inspect existing lab modules" suggested a block headed
    `# app/modules/paper_dashboard.py`; T2 was taken to own that module, T6 was told so and copied T5's math rather
    than import it, and T8's import of it was refused as "step T2's and is not written yet"."""
    tool = row.get("tool")
    return not tool or str(tool).lower() == "codegen"


def step_module_path(row: dict) -> str:
    """The dotted module a step writes (`app.modules.x` unless its header names another folder)."""
    if not writes_code(row):
        return ""                                                                           # §17.1993
    for lang, code in extract_code_blocks(str(row.get("output_text") or "")):
        m = _MODULE_OF_STEP_RE.match(code.lstrip().splitlines()[0]) if lang in PYTHON_LANGS and code.strip() else None
        if m:
            folder = m.group(1).strip("/").replace("/", ".")
            return f"{folder}.{m.group(2)}" if folder else f"app.modules.{m.group(2)}"
    leaf = step_module(row)
    return f"app.modules.{leaf}" if leaf else ""


def step_module(row: dict, known: set[str] | frozenset[str] = frozenset()) -> str:
    """The module a step writes: its code's `# app/modules/x.py` header, else the module it fixes (§17.1983), else
    the first `x.py` its own text names. `known`: the modules the job's other steps write. §17.1993 — none for a step
    that writes no code (`writes_code`)."""
    if not writes_code(row):
        return ""
    for lang, code in extract_code_blocks(str(row.get("output_text") or "")):
        m = _MODULE_OF_STEP_RE.match(code.lstrip().splitlines()[0]) if lang in PYTHON_LANGS and code.strip() else None
        if m and not re.match(r"(?:test_\w+|\w+_test|conftest)$", m.group(2)):     # a step's tests are not its module
            return m.group(2)
    if fixed := fixed_module(row, known):
        return fixed
    m = _SIBLING_FILE_RE.search(" ".join(str(row.get(k) or "") for k in ("prompt_template", "title", "description")))
    return m.group(1) if m else ""


#: §17.1983 — a step that LEADS with "Fix <module>": its title or text names the one module it edits. A name written
#: plain must look like a module (`paper_13f_holdings_ingestion`, not "the scheduler"); in backticks or as `x.py`, any.
_FIX_LEAD_RE = re.compile(r"^\W*(?:fix|repair|correct|update|patch)\s+(?:the\s+)?(`?)([A-Za-z_]\w*)(\.py)?`?(?![\w.])",
                          re.I)


def fixed_module(row: dict, known: set[str] | frozenset[str] = frozenset()) -> str:
    """§17.1983 — the module a step fixes in place: its `tool_config.fixes_module` (the engine's own fix steps), else
    a module its title or text leads with -- "Fix paper_13f_holdings_ingestion (holdings are in …)" -- when that module
    exists (`app/modules`, or `known`: written by another step of the job). Live (5b4880c0 F13F1, 2026-11-21): an
    operator-added fix named no `x.py`, so it "named no module of its own"; each attempt that edited the module in
    place was refused as writing step API_SEC_EDGAR_AUDITF1's file, and one that wrote a new file importing it was
    refused for that import."""
    cfg = row.get("tool_config")
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except ValueError:
            cfg = None
    if isinstance(cfg, dict) and cfg.get("fixes_module"):
        return str(cfg["fixes_module"])
    have = {k.rpartition(".")[2] for k in module_index() if k.startswith("app.modules.")} | set(known)
    for k in ("title", "prompt_template", "description"):
        m = _FIX_LEAD_RE.match(str(row.get(k) or ""))
        if (m and m.group(2) in have and (m.group(1) or m.group(3) or "_" in m.group(2))
                and not re.match(r"(?:test_\w+|\w+_test|conftest)$", m.group(2))):
            return m.group(2)
    return ""


def fixed_tests_of(row: dict, known: set[str] | frozenset[str] = frozenset()) -> str:
    """§17.2001 — the module whose TEST file a step fixes in place (and not the module): its `tool_config.fixes_tests_of`
    (the engine's own tests-only fix step, §17.1942), else a test file its title leads with -- "Fix
    test_paper_wire_engine_entry_module (its tests fail with the job's)" -- when the module exists (`app/modules`, or
    `known`). "" otherwise."""
    cfg = row.get("tool_config")
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except ValueError:
            cfg = None
    if isinstance(cfg, dict) and cfg.get("fixes_tests_of"):
        return str(cfg["fixes_tests_of"])
    have = {k.rpartition(".")[2] for k in module_index() if k.startswith("app.modules.")} | set(known)
    m = _FIX_LEAD_RE.match(str(row.get("title") or ""))
    t = re.fullmatch(r"test_(\w+)", m.group(2)) if m else None
    return t.group(1) if t and t.group(1) in have else ""


#: §17.2002 — tool_config keys naming the tests a step is there to change: `fails_together` (the engine's tests-only fix
#: step, §17.1942) and `stale_tests_reran` (`lab_together.RERAN_KEY`, a writer reset for its stale tests, §17.1933)
FAILS_TOGETHER_KEY = "fails_together"
_TESTS_TO_FIX_KEYS = (FAILS_TOGETHER_KEY, "stale_tests_reran")
_THESE_FAIL_RE = re.compile(r"these fail:\n((?:- `[\w:\[\]./-]+`\n?)+)")


def tests_to_fix(row: dict) -> set[str]:
    """§17.2002 — the tests a step is there to change: the ones that failed run with the job's tests (each passes alone,
    so the step's own sandbox records it as passing). By their top-level name (a class for `TestX::test_y`); from the
    step's tool_config, else the "these fail:" list of a §17.1942 fix step's own text (one added before this)."""
    cfg = row.get("tool_config")
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except ValueError:
            cfg = None
    names: list[str] = []
    if isinstance(cfg, dict):
        for k in _TESTS_TO_FIX_KEYS:
            names += [str(n) for n in (cfg.get(k) or []) if isinstance(n, str)]
    if not names and (m := _THESE_FAIL_RE.search(str(row.get("prompt_template") or ""))):
        names = re.findall(r"`([^`]+)`", m.group(1))
    return {n.split("::", 1)[0].split("[", 1)[0] for n in names if n}


def without_tests_to_fix(kept: dict | None, fix: set[str]) -> dict:
    """§17.2002 — the keep-list (§17.1891 / §17.1992) less the tests the step is there to change: those stay held by
    name (dropping one is still refused), but the answer's version of each is the one that runs -- splicing back the
    copy that "passed" (alone) would undo every fix. Live (69fe61c4 T12L1, 2026-11-22 23:58–00:01 UTC): the step's
    sandbox recorded `test_load_series_reads_committed_pnl_rows_oldest_first` as passed, each later draft's rewrite
    of it was replaced by the old body (`kept_passing_tests_spliced n=45`), and the verifier refused three times:
    "the failing test … was never actually changed"."""
    if not kept or not fix:
        return kept or {}
    return {p: {k: v for k, v in d.items() if k not in fix} for p, d in kept.items()}


def sibling_definitions(rows: list[dict]) -> dict[str, dict]:
    """§17.1762 — what each module this job's steps have already written defines: its top-level names and the call
    shape of each function, ``{"alpaca_stream": {"node": "T10", "names": {...}, "funcs": {...}}}``. A step not yet
    written is absent (nothing to check against). §17.1822 — each file is its own module: a block headed
    `# app/modules/y.py` defines `y`, not the step's first module. Live (follow-up 5b4880c0): T6D's output also held a
    rewrite of `paper_audit_trail_writer.py`; its `write_approval` was credited to T6D's data module, the check told T6
    the data module "has write_approval", and T6's import of it failed in the sandbox twice."""
    out: dict[str, dict] = {}
    codes: dict[str, str] = {}                  # §17.1863 -- each module's source, for the secrets its functions read
    for r in rows:
        if not writes_code(r):
            continue                                        # §17.1993 — a survey's suggested code defines nothing
        first = step_module(r)
        acc: dict[str, dict] = {}
        for lang, code in extract_code_blocks(str(r.get("output_text") or "")):
            if lang not in PYTHON_LANGS:
                continue
            head = _MODULE_OF_STEP_RE.match(code.lstrip().splitlines()[0]) if code.strip() else None
            if head and re.match(r"(?:test_\w+|\w+_test|conftest)$", head.group(2)):
                continue        # §17.1784 — a step's test file is not its module (live: T21 "had" FakeSecretStore)
            try:
                tree = ast.parse(code)
            except SyntaxError:
                continue
            mod = head.group(2) if head else first
            if not mod:
                continue
            codes[mod] = code
            a = acc.setdefault(mod, {"names": set(), "defined": set(), "funcs": {}, "classes": {}, "own_session": set(),
                                     "call_imports": {}})
            names, defined, funcs, classes = a["names"], a["defined"], a["funcs"], a["classes"]
            _consts, _local = module_values(tree), _local_functions(tree)       # §17.1855
            for n in tree.body:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names.add(n.name)
                    defined.add(n.name)
                    funcs[n.name] = _call_shape(n, _consts, _local)
                    if _opens_own_session(n):                                # §17.1866
                        a["own_session"].add(n.name)
                    if (ci := _call_time_imports(n)):                       # §17.1875
                        a["call_imports"][n.name] = ci
                    if not n.name.startswith("_"):                       # §17.1834 — what its dicts carry
                        from app.modules.assist_gates import run_gate
                        from app.modules.engine_contracts import return_note
                        # §17.2400 — a hint, through the registry's runner: a crash is counted and logged, and this
                        # module's other functions (and every other module) are still read
                        a.setdefault("returns", {})[n.name] = (run_gate("engine.return_note", return_note, code, n.name,
                                                                        default="") or _return_kind_note(n))  # §17.1837/1876
                elif isinstance(n, ast.ClassDef):
                    names.add(n.name)
                    defined.add(n.name)
                    classes[n.name] = _class_shape(n, _consts)            # §17.1798
                elif isinstance(n, (ast.Assign, ast.AnnAssign)):
                    for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                        ids = {x.id for x in ast.walk(t) if isinstance(x, ast.Name)}
                        names.update(ids)
                        defined.update(ids)
                elif isinstance(n, (ast.Import, ast.ImportFrom)):
                    names.update((al.asname or al.name).split(".")[0] for al in n.names)
                elif isinstance(n, (ast.If, ast.Try)):
                    for x in ast.walk(n):
                        if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            names.add(x.name)
                        elif isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store):
                            names.add(x.id)
        for mod, a in acc.items():
            out[mod] = {"node": r.get("node_key"), **a,
                        "ctors": {k: v["init"] for k, v in a["classes"].items() if v.get("init")}}     # §17.1803
    # §17.1863 — the operator secrets each public function (and class) reads through `values_for`, itself or through
    # the job functions it calls, by the secret's own name: shown next to its signature, so a test's `values_for`
    # stand-in returns each by that name. Live (5b4880c0 T5): the 13F ingester names its secret only through a
    # constant, `SEC_USER_AGENT_SECRET = "SEC_CONTACT_EMAIL"`; the test returned `{"SEC_USER_AGENT": …}`.
    from app.modules.assist_gates import run_gate
    from app.modules.engine_contracts import secrets_read as _secrets_read

    def secrets_read(codes: dict[str, str], mod: str, name: str) -> dict[str, str]:
        return run_gate("engine.secrets_read", _secrets_read, codes, mod, name, default={})    # §17.2400
    for mod, a in out.items():
        sec: dict[str, list[str]] = {}
        for f in a["funcs"]:
            if not f.startswith("_"):
                names = sorted(k for k in secrets_read(codes, mod, f) if k)
                if names:
                    sec[f] = names
        for c, shape in a["classes"].items():
            if not c.startswith("_"):
                names = {k for k in secrets_read(codes, mod, c) if k}
                for m in shape.get("methods") or {}:
                    names |= {k for k in secrets_read(codes, mod, f"{c}.{m}") if k}
                if names:
                    sec[c] = sorted(names)
        if sec:
            a["secrets"] = sec
    return out


def _class_shape(c: ast.ClassDef, consts: dict[str, list[str]] | None = None) -> dict:
    """§17.1798 — a class's public surface: how it is built, its public methods (without `self`), and the fields of a
    data class. Live (job f00ea97f T25): the module index showed module-level functions only, so the whole
    `AlpacaPaperClient` API (get_account, get_position, list_orders, get_latest_trade) was invisible and the
    integration hard-coded a price of 100.00 and day-start equity equal to equity."""
    init: dict | None = None
    methods: dict[str, dict] = {}
    fields: list[str] = []
    props: list[str] = []
    ann: list[tuple[str, bool]] = []                     # every annotated field, and whether it has a default
    ann_kinds: dict[str, frozenset[str]] = {}            # §17.1865 -- and the kind each takes
    for x in c.body:
        if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)):
            deco = {getattr(d, "id", None) or getattr(d, "attr", None) for d in x.decorator_list}
            sh = _call_shape(x, consts)
            if "staticmethod" not in deco:
                for k in ("pos", "required_pos", "posonly"):
                    sh[k] = sh[k][1:] if sh[k] and sh[k][0] in ("self", "cls") else sh[k]
            if x.name == "__init__":
                init = sh
            elif "property" in deco:
                # §17.1803 — a property is read, never passed: live (f00ea97f T25E3) `RiskState(daily_pnl=…)` after
                # the index listed `daily_pnl` among RiskState's fields
                if not x.name.startswith("_"):
                    props.append(x.name)
            elif not x.name.startswith("_"):
                methods[x.name] = sh
        elif isinstance(x, ast.AnnAssign) and isinstance(x.target, ast.Name):
            if "ClassVar" not in ast.unparse(x.annotation):
                ann.append((x.target.id, x.value is not None))
                if (k := _kinds(x.annotation)):
                    ann_kinds[x.target.id] = k
            if not x.target.id.startswith("_"):
                fields.append(x.target.id)
    # §17.1803 — a data class is built from its fields: its constructor is checked like any call
    is_dc = any((getattr(d, "id", None) or getattr(d, "attr", None)
                 or getattr(getattr(d, "func", None), "id", None) or getattr(getattr(d, "func", None), "attr", None))
                == "dataclass" for d in c.decorator_list)
    if init is None and is_dc:
        names = [n for n, _ in ann]
        init = {"async": False, "pos": names, "required_pos": [n for n, has in ann if not has], "posonly": [],
                "kwonly": [], "kw_required": [], "varargs": False, "varkw": False, "kinds": ann_kinds, "values": {},
                "returns_tuple": False}
    return {"init": init, "methods": methods, "fields": fields, "props": props, "dataclass": is_dc}


def _literal_bindings_before(assigns: list[ast.Assign], line: int) -> dict[str, ast.AST]:
    """§17.1882 — name -> the literal (or `date(…)`/`Decimal(…)` call) last bound to it above `line`."""
    out: dict[str, ast.AST] = {}
    for n in assigns:
        if n.lineno >= line or len(n.targets) != 1 or not isinstance(n.targets[0], ast.Name):
            continue
        if isinstance(n.value, (ast.Constant, ast.Dict, ast.List, ast.Tuple, ast.JoinedStr, ast.Call)):
            out[n.targets[0].id] = n.value
        else:
            out.pop(n.targets[0].id, None)
    return out


def _literal_bindings(nodes) -> dict[str, ast.AST]:
    """§17.1866 — each name bound exactly once, to a literal (or a `date(…)`/`Decimal(…)` call), among `nodes`."""
    seen: dict[str, int] = {}
    vals: dict[str, ast.AST] = {}
    for n in nodes:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            name = n.targets[0].id
            seen[name] = seen.get(name, 0) + 1
            if isinstance(n.value, (ast.Constant, ast.Dict, ast.List, ast.Tuple, ast.JoinedStr, ast.Call)):
                vals[name] = n.value
        elif isinstance(n, (ast.AnnAssign, ast.AugAssign)) and isinstance(n.target, ast.Name):
            seen[n.target.id] = seen.get(n.target.id, 0) + 1
    return {k: v for k, v in vals.items() if seen.get(k) == 1}


def sibling_refs(output: str, defs: dict[str, dict], fks: dict | None = None, rules: dict | None = None) -> list[str]:
    """§17.1762 — an import of a name a sibling module does not define, or a call that does not fit its signature.

    Live (job 2772acae): T12 imported six names from T10's `alpaca_stream` that T10 never wrote and called T16's
    `append_audit_event(…, runner_id=…)` (no such parameter); T17 imported `ProposalGenerator` and
    `SimulatedOrderExecutor`, which neither T13 nor T15 defines. §17.1749 let any name through once some sibling
    defined it anywhere."""
    found: list[str] = []
    for lang, code in extract_code_blocks(output or ""):
        if lang not in PYTHON_LANGS:
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        imported: dict[str, tuple[str, str]] = {}
        # §17.2028 — every job class a name imports, with or without an `__init__`: `imported` holds what is CALLED
        # against a shape (functions, constructors), so an instance of a class with no `__init__` (`Client()`) was
        # never recognised and its methods' calls went unchecked
        classes_imported: dict[str, tuple[str, str]] = {}
        mods: dict[str, str] = {}
        from app.modules.engine_contracts import _own_nodes as _own_nodes_
        owned_imports = {id(x) for f_ in ast.walk(tree) if isinstance(f_, (ast.FunctionDef, ast.AsyncFunctionDef))
                         for x in _own_nodes_(f_) if isinstance(x, (ast.Import, ast.ImportFrom))}   # §17.1888
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module == "app.modules":
                # §17.1866 — `from app.modules import paper_x` (live: every call of 5b4880c0 T5's fourth attempt
                # went unchecked -- the file imported its twelve modules this way)
                if id(n) not in owned_imports:                 # §17.1888 a function's own alias is not the file's
                    mods.update({al.asname or al.name: al.name for al in n.names if al.name in defs})
                continue
            if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                leaf = n.module.split(".")[-1]
                if leaf not in defs or (n.module.startswith("app.") and n.module in module_index()):
                    continue
                d = defs[leaf]
                for al in n.names:
                    if al.name == "*":
                        continue
                    if al.name not in d["names"]:
                        # §17.1796 — functions first (what a caller needs), constants after
                        pub = [x for x in d["defined"] if not x.startswith("_") and x not in ("logger", "__all__")]
                        have = ", ".join(sorted(pub, key=lambda x: (x not in d["funcs"], x))[:24])
                        msg = (f"`from {n.module} import {al.name}`: `{leaf}` (step {d['node']}) has no `{al.name}`"
                               + (f" (it has {have})" if have else "")
                               # §17.1776 — live (f00ea97f T7/T8/T12): every ingestion step invented T4's
                               # `write_ingested_item`; what a sibling does not have, this step writes itself
                               + " -- use what it has, or write what this step needs in this step's own module "
                                 "(a table the job's migration creates is written with `async_session` + `text`)")
                        if msg not in found:
                            found.append(msg)
                    elif (al.name in d["funcs"] or al.name in d.get("ctors", {})) and id(n) not in owned_imports:
                        imported[al.asname or al.name] = (leaf, al.name)
                    if al.name in d.get("classes", {}) and id(n) not in owned_imports:
                        classes_imported[al.asname or al.name] = (leaf, al.name)              # §17.2028
            elif isinstance(n, ast.Import) and id(n) not in owned_imports:
                for al in n.names:
                    leaf = al.name.split(".")[-1]
                    if leaf in defs and not al.name in module_index():
                        mods[al.asname or leaf] = leaf
        # §17.1787 — a sibling's coroutine used as a value, the same rule §17.1756 applies to the engine's own. Live
        # (job f00ea97f T18): `… = client.get_order(…)["filled_qty"]` -- "'coroutine' object is not subscriptable"
        # in the sandbox, every attempt.
        pseudo = {leaf: {"funcs": {**d.get("ctors", {}), **d["funcs"]}} for leaf, d in defs.items()}
        misused = _coroutines_used_as_values(tree, imported, mods, pseudo) if (imported or mods) else set()
        # §17.1866 — the literals a call's arguments name: the module's, and the enclosing function's own
        from app.modules.engine_contracts import _own_nodes
        mod_consts = _literal_bindings(tree.body)
        # §17.1883 — `is_trade_update(_make_fill_envelope())`: a module-level helper that returns one literal and
        # takes nothing stands in for it (keyed `name()`). Live (5b4880c0 T5 a1, 2026-10-31): two envelopes never read
        for f in tree.body:
            if isinstance(f, ast.FunctionDef) and not f.args.args and not f.args.kwonlyargs and not f.args.posonlyargs:
                rets = [r.value for r in ast.walk(f) if isinstance(r, ast.Return) and r.value is not None]
                if len(rets) == 1 and isinstance(rets[0], (ast.Dict, ast.List, ast.Constant)):
                    mod_consts[f"{f.name}()"] = rets[0]
        local_assigns: dict[int, list[ast.Assign]] = {}
        owner: dict[int, int] = {}
        # §17.1888 — an alias a function imports for itself (`from app.modules import paper_x as mod` inside each
        # test) names THAT module within the function. Live (5b4880c0 T5 a4, 2026-10-31): five tests, five modules,
        # one alias -- the file-wide map kept the last, and every other test's `mod.f(…)` was "a name it has no"
        local_mods: dict[int, dict[str, str]] = {}
        local_imported: dict[int, dict[str, tuple[str, str]]] = {}
        local_classes: dict[int, dict[str, tuple[str, str]]] = {}                               # §17.2028
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                own = list(_own_nodes(fn))
                local_assigns[id(fn)] = sorted((x for x in own if isinstance(x, ast.Assign)), key=lambda x: x.lineno)
                owner.update({id(x): id(fn) for x in own if isinstance(x, ast.Call)})
                lm: dict[str, str] = {}
                li: dict[str, tuple[str, str]] = {}
                lc: dict[str, tuple[str, str]] = {}
                for x in own:
                    if isinstance(x, ast.ImportFrom) and x.level == 0 and x.module == "app.modules":
                        lm.update({al.asname or al.name: al.name for al in x.names if al.name in defs})
                    elif isinstance(x, ast.ImportFrom) and x.level == 0 and x.module and x.module.split(".")[-1] in defs:
                        leaf = x.module.split(".")[-1]
                        li.update({al.asname or al.name: (leaf, al.name) for al in x.names
                                   if al.name in defs[leaf]["funcs"] or al.name in defs[leaf].get("ctors", {})})
                        lc.update({al.asname or al.name: (leaf, al.name) for al in x.names
                                   if al.name in defs[leaf].get("classes", {})})
                    elif isinstance(x, ast.Import):
                        lm.update({al.asname or al.name.split(".")[-1]: al.name.split(".")[-1] for al in x.names
                                   if al.name.split(".")[-1] in defs})
                if lm:
                    local_mods[id(fn)] = lm
                if li:
                    local_imported[id(fn)] = li
                if lc:
                    local_classes[id(fn)] = lc
        # §17.1874 — a call the test expects to raise is meant to fail before any write: the row a parent key points
        # at is not required of it. Live (5b4880c0 T5 a2/a3, 2026-10-30): every finding left after the redraws was
        # `execute_order(approval)` under `with pytest.raises(ValueError):` -- "`approval` is read for `approval_id`"
        # -- seven, then ten; the §17.1870 exemption covered the fakes gate only.
        from app.modules.engine_contracts import _expects_a_raise
        raises = _expects_a_raise(tree)
        parents = {id(c): p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}       # §17.1893
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            # §17.1882 — the LAST literal bound to a name above the call, not only a name bound once: live (5b4880c0
            # T5 a4, 2026-10-31) `envelope = {"T": …}` … `envelope = {"T": "subscription"}` -- two calls, neither read
            consts = {**mod_consts, **_literal_bindings_before(local_assigns.get(owner.get(id(n), 0), []), n.lineno)}
            in_raise = any(a <= n.lineno <= b for a, b in raises)
            target = None
            fmods = {**mods, **local_mods.get(owner.get(id(n), 0), {})}           # §17.1888 the function's own aliases
            fimported = {**imported, **local_imported.get(owner.get(id(n), 0), {})}
            if isinstance(n.func, ast.Name) and n.func.id in fimported:
                target = fimported[n.func.id]
            elif (isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id in fmods):
                leaf = fmods[n.func.value.id]
                if n.func.attr in defs[leaf]["funcs"] or n.func.attr in defs[leaf].get("ctors", {}):
                    target = (leaf, n.func.attr)
                elif n.func.attr not in defs[leaf]["names"]:
                    found.append(f"`{n.func.value.id}.{n.func.attr}(…)`: `{leaf}` (step {defs[leaf]['node']}) has no "
                                 f"`{n.func.attr}`")
            elif isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name):
                # §17.1889 — a method called on an instance of a job class the function built (`client =
                # AlpacaPaperClient()` … `client.submit_order(…)`) is checked against the method's signature. Live
                # (5b4880c0 T5 a4, 2026-11-02): two tests called `submit_order(symbol=…, qty=…, side=…)` without the
                # required `order_type`; the constructor was checked, the method never was
                inst = _instance_of(n.func.value.id, local_assigns.get(owner.get(id(n), 0), []), n.lineno,
                                    {**classes_imported, **local_classes.get(owner.get(id(n), 0), {})}, fmods, defs)
                sh = (defs[inst[0]].get("classes", {}).get(inst[1], {}).get("methods", {}).get(n.func.attr)
                      if inst else None)
                if inst and sh:
                    if (aw := _await_mismatch(n, f"{inst[1]}.{n.func.attr}", sh, parents)) and (_at(code, n) + aw) not in found:
                        found.append(_at(code, n) + aw + f" (`{inst[0]}`, step {defs[inst[0]]['node']})")
                    for m in _call_mismatches(n, f"{inst[1]}.{n.func.attr}", sh, id(n) in misused, consts, fks, rules):
                        if in_raise and any(k in m for k in _RAISE_EXEMPT):               # `side="hold"` to make it raise
                            continue
                        m = _at(code, n) + m.replace("in the engine", f"in `{inst[0]}`")
                        if m not in found:
                            found.append(m + f" (`{inst[0]}`, step {defs[inst[0]]['node']})")
            if target:
                leaf, fname = target
                shape = defs[leaf]["funcs"].get(fname) or defs[leaf].get("ctors", {}).get(fname)
                if not shape:
                    continue
                if (aw := _await_mismatch(n, fname, shape, parents)) and (_at(code, n) + aw) not in found:
                    found.append(_at(code, n) + aw + f" (`{leaf}`, step {defs[leaf]['node']})")         # §17.1893
                for m in _call_mismatches(n, fname, shape, id(n) in misused, consts, fks, rules):
                    if in_raise and any(k in m for k in _RAISE_EXEMPT):                   # §17.1874
                        continue
                    m = _at(code, n) + m.replace("in the engine", f"in `{leaf}`")          # §17.1861
                    if m not in found:
                        found.append(m + f" (`{leaf}`, step {defs[leaf]['node']})")
    return found


#: §17.1874 — under `with pytest.raises(…)`, a call meant to fail before any write: a key or a value the function
#: refuses is one way to make it raise, and is not refused. §17.1879 a missing key; §17.1889 a literal the function
#: takes only certain values of (`side="hold"` into `submit_order`), or of the wrong kind. A missing required
#: argument stays refused: that is a `TypeError`, not the error the test expects.
_RAISE_EXEMPT = ("is read for `", "a made-up id the scratch database refuses", "has none of the keys the function reads",
                 "is read as a dict (its", " is one of `", "; it was given a `")


def _await_mismatch(call: ast.Call, name: str, shape: dict, parents: dict[int, ast.AST]) -> str | None:
    """§17.1893 — `await f(…)` on a plain `def` ("'RiskDecision' object can't be awaited"). Live (5b4880c0 T5,
    2026-11-03 21:40 UTC): the risk module's `evaluate_proposal` awaited, one of five sandbox failures."""
    par = parents.get(id(call))
    if isinstance(par, ast.Await) and not shape.get("async"):
        return f"`{name}(…)` under `await`: a plain `def`, whose result cannot be awaited -- drop the `await`"
    return None                              # a bare call on an `async def` is §17.1757's (`coroutine_misused`)


def _instance_of(name: str, assigns: list[ast.Assign], line: int, imported: dict[str, tuple[str, str]],
                 mods: dict[str, str], defs: dict[str, dict]) -> tuple[str, str] | None:
    """§17.1889 — (module, class) when `name` was last bound above `line` to `Cls(…)` / `mod.Cls(…)` of a job class."""
    bound = None
    for a in assigns:
        if a.lineno >= line or len(a.targets) != 1 or not isinstance(a.targets[0], ast.Name) or a.targets[0].id != name:
            continue
        v = a.value.value if isinstance(a.value, ast.Await) else a.value
        bound = None
        if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id in imported:
            leaf, cls = imported[v.func.id]
            if cls in defs.get(leaf, {}).get("classes", {}):
                bound = (leaf, cls)
        elif (isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) and isinstance(v.func.value, ast.Name)
              and v.func.value.id in mods and v.func.attr in defs.get(mods[v.func.value.id], {}).get("classes", {})):
            bound = (mods[v.func.value.id], v.func.attr)
    return bound


def imports_an_unwritten_sibling(output: str, others: list[dict], written: dict[str, dict]) -> list[str]:
    """§17.1787 — an import of a module another step has not written yet. Live (job f00ea97f T20, 16 attempts): the
    backtester imported T22's `paper_performance_metrics_calculator`, which a reset had emptied and T20 does not stand
    on -- §17.1749 allowed any module the plan names, so it passed the static check and every sandbox run failed with
    `No module named …`."""
    planned = {step_module(r): r.get("node_key") for r in others if step_module(r)}
    found: list[str] = []
    for lang, code in extract_code_blocks(output or ""):
        if lang not in PYTHON_LANGS:
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            mods = ([n.module] if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module else
                    [a.name for a in n.names] if isinstance(n, ast.Import) else [])
            for m in mods:
                leaf = m.split(".")[-1]
                if leaf in planned and leaf not in written and m not in module_index():
                    msg = (f"`{m}`: that module is step {planned[leaf]}'s and is not written yet -- this step cannot "
                           "import it; use the modules that exist (listed above), or compute what it needs here")
                    if msg not in found:
                        found.append(msg)
    return found


def writes_a_siblings_module(output: str, row: dict, others: list[dict]) -> list[str]:
    """§17.1775 — an output whose code is headed with another step's module: it would overwrite that step's file."""
    planned = {step_module(r) for r in others} - {""}
    own = step_module({k: v for k, v in row.items() if k != "output_text"}, planned)          # §17.1983
    # §17.1812 — a module the earlier job finished is not a sibling's file when this step fixes it; §17.1822 — only
    # then: a step whose own text never names it (live: T6D, the batch's data step, rewrote the audit trail writer in
    # passing, and its copy replaced the finished one for every later step) is held to it like any sibling's
    mine = " ".join(str(row.get(k) or "") for k in ("title", "description", "prompt_template"))
    theirs = {step_module(r): r.get("node_key") for r in others if step_module(r)
              and not (is_carried(r) and re.search(rf"\b{re.escape(step_module(r))}\b", mine))}
    found: list[str] = []
    for lang, code in extract_code_blocks(output or ""):
        m = _MODULE_OF_STEP_RE.match(code.lstrip().splitlines()[0]) if lang in PYTHON_LANGS and code.strip() else None
        if not m:
            continue
        leaf = m.group(2)
        if leaf in theirs and leaf != own and not re.match(r"(?:test_\w+|\w+_test|conftest)$", leaf):
            found.append(f"`# {m.group(1)}{leaf}.py`: that module is step {theirs[leaf]}'s; "
                         + (f"this step writes `{own}.py` -- import what it needs from it" if own else
                            "this step names no module of its own -- write its own file and import what it needs "
                            "from that one"))
    return found


#: §17.1993 — a module docstring that opens with the module's dotted name: `"""app.modules.paper_dashboard — …`
_DOC_NAMES_MODULE_RE = re.compile(r'^\s*[rRuU]?("""|\'\'\')\s*app\.modules\.([A-Za-z_]\w*)\b')


def calls_itself_another_module(output: str, row: dict, others: list[dict]) -> list[str]:
    """§17.1993 — the step's own module (its unheaded code, which is delivered as the module the plan names) whose
    docstring calls it another module. Live (69fe61c4 T5): run naming no module, T5's code opened with the docstring
    "app.modules.paper_dashboard — read-only series math"; T8 read that and imported
    `app.modules.paper_dashboard`, a module no step writes. The planned name wins: the step heads its block with it."""
    own = step_module({k: v for k, v in row.items() if k != "output_text"}, {step_module(r) for r in others} - {""})
    if not own:
        return []
    for lang, code in extract_code_blocks(output or ""):
        if lang not in PYTHON_LANGS or not code.strip():
            continue
        if _MODULE_OF_STEP_RE.match(code.lstrip().splitlines()[0]):
            continue                                    # a headed block is the file its header names
        m = _DOC_NAMES_MODULE_RE.match(code)
        if m and m.group(2) != own:
            return [f"`app.modules.{m.group(2)}`: the code's docstring names that module, but this step writes "
                    f"`app/modules/{own}.py` -- its siblings import it by that name; head the block "
                    f"`# app/modules/{own}.py` and name it `app.modules.{own}`"]
        return []                                       # only the first unheaded block is the step's module
    return []


def replaces_an_engine_module(output: str, row: dict) -> list[str]:
    """§17.1762 — a step whose module has the name of an engine module it does not keep. Live: T12 wrote
    `kill_switch.py`; `app/modules/kill_switch.py` is the engine's VPN kill switch (§17.1670), imported by
    supervised_runs -- the lab's file would have replaced it."""
    path = step_module_path({**row, "output_text": output})
    index = module_index()
    if not path or path not in index:
        return []
    mod, hits = path.split(".")[-1], [path]
    existing = index[path]
    pub = {sig.split("(")[0].split()[-1] for sig in existing["public"]}
    if not pub:
        return []
    _, names = job_own_code([output])
    if len(pub & names) * 2 >= len(pub):
        return []                                       # the step extends the engine's module, keeping what it has
    return [f"`{mod}.py`: the engine already has `{hits[0]}` ({existing['doc'][:90] or 'in use'}); this step's file "
            f"would replace it. Name the new module for what it is (for example `paper_{mod}.py`), and import it "
            "under that name everywhere"]


#: §17.1988b — when a delivery question was answered, kept through a reset: its own finish, the operator's answer
#: (`jobs.metadata.decisions[key].at`, which no reset drops) and the finish a reset wrote down (`dag_node_edits`)
_DELIVERED_MARK = (
    "CASE WHEN d.title ~ '^Is this job''s code merged into the engine and running\\?$' THEN GREATEST(d.completed_at,"
    " (SELECT (jj.metadata->'decisions'->d.node_key->>'at')::timestamptz FROM jobs jj WHERE jj.id = d.job_id),"
    " (SELECT max((e.before->>'completed_at')::timestamptz) FROM dag_node_edits e"
    "   WHERE e.job_id = d.job_id AND e.node_key = d.node_key AND e.op = 'reset')) END")


async def code_rows(db, job_id: str) -> list[dict]:
    """§17.1811 — the steps whose code this job's code stands on: the finished steps of each job it `builds_on`
    (keyed `<job>:<key>` so they never meet this job's own keys), then this job's own steps, which win any file
    both write. A follow-up job is written against the modules its earlier job finished, not a guess at them.

    §17.1832 — this job's own steps in plan order too (they came back in heap order). Live (5b4880c0 T6, 2026-10-26):
    four steps had rewritten `paper_audit_trail_writer`; the name check, which keeps the last writer, cited T6U4's
    `write_proposal(proposal)` after T6U5 had finished with `write_proposal(*, signal_id, …)`."""
    from sqlalchemy import text
    rows = (await db.execute(text(
        "SELECT * FROM ("  # noqa: S608 — _DELIVERED_MARK constant
        " SELECT 0 AS src, d.execution_order AS ord, left(d.job_id::text, 8) || ':' || d.node_key AS node_key,"
        "        d.title, d.description, d.prompt_template, d.output_text, d.status, d.id AS node_id, d.completed_at,"
        "        d.tool, d.tool_config,"
        f"       {_DELIVERED_MARK} AS delivered_at"
        "   FROM jobs j CROSS JOIN LATERAL jsonb_array_elements_text("
        "        CASE WHEN jsonb_typeof(j.metadata->'builds_on') = 'array' THEN j.metadata->'builds_on'"
        "             ELSE '[]'::jsonb END) AS b(prior)"
        "   JOIN dag_nodes d ON d.job_id::text = b.prior"
        "  WHERE j.id = :j AND d.status = 'done' AND d.output_text IS NOT NULL"
        " UNION ALL"
        " SELECT 1, execution_order, node_key, title, description, prompt_template, output_text, status, id,"
        f"       completed_at, tool, tool_config, {_DELIVERED_MARK}"
        "   FROM dag_nodes d WHERE job_id = :j"
        ") r ORDER BY src, ord NULLS LAST, node_key"),
        {"j": job_id})).mappings().all()
    return [{k: v for k, v in dict(r).items() if k not in ("src", "ord")} for r in rows]


async def carried_modules(db, job_id: str) -> list[str]:
    """§17.1814 — the modules the jobs this one builds on finished (`paper_order_executor`, …), in plan order."""
    return carried_from(await code_rows(db, job_id))


async def current_code(db, job_id: str) -> dict[str, str]:
    """§17.1908 — each finished module's code as it is now (module -> code), for the plan pass that reads what the
    code calls."""
    return {m: code for m, (_p, code, _k) in current_sources(await code_rows(db, job_id)).items()}


def carried_from(rows: list[dict]) -> list[str]:
    """`carried_modules` over `code_rows` already read."""
    out: list[str] = []
    for r in rows:
        m = step_module(r) if is_carried(r) else ""
        if m and m not in out:
            out.append(m)
    return out


def _written_modules(output: str) -> set[str]:
    """The (non-test) modules an output's code blocks are headed with: `# app/modules/x.py` -> `x`."""
    out: set[str] = set()
    for lang, code in extract_code_blocks(output or ""):
        m = _MODULE_OF_STEP_RE.match(code.lstrip().splitlines()[0]) if lang in PYTHON_LANGS and code.strip() else None
        if m and not re.match(r"(?:test_\w+|\w+_test|conftest)$", m.group(2)):
            out.add(m.group(2))
    return out


def is_carried(row: dict) -> bool:
    """A `code_rows` row from a job this one builds on (keyed `<job>:<key>`); this job's own keys never hold a colon."""
    return ":" in str(row.get("node_key") or "")


def _names_module(leaf: str, text: str, words: set[str]) -> bool:
    """The step names this module: `paper_order_executor` itself, or every word of it ("SPY benchmark tracker")."""
    toks = {t for t in leaf.lower().split("_") if t and t != "paper" and not t.isdigit()}     # `0010_paper_audit_trail`
    return leaf.lower() in text or (len(toks) >= 2 and toks <= words)


def _public_api(code: str, limit: int = 600) -> str:
    """§17.1830 — a module's public names as call shapes, for its manifest line: ``get_account(self)`` under its
    class, ``write_proposal(*, signal_id, ticker, …)``. Empty when the code does not parse."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return ""
    fns: list[str] = []
    callers: list[str] = []         # classes with public methods: the client a step calls
    bare: list[str] = []            # exceptions, records -- named last, so a long list cuts these first
    from app.modules.engine_contracts import return_note, secrets_read

    def _sec(name: str) -> str:                   # §17.1863 -- the secrets it reads within this module
        names = sorted(k for k in secrets_read({"_": code}, "_", name) if k)
        return f" [secrets: {', '.join(names)}]" if names else ""
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_"):
            note = return_note(code, n.name) or _return_kind_note(n)   # §17.1834, §17.1837, §17.1876
            fns.append(_signature(n).split("def ", 1)[1] + (f" -> {note}" if note else "") + _sec(n.name)
                       + (" [own session]" if _opens_own_session(n) else "")              # §17.1866
                       + (f" [imports at call time: {', '.join(ci)}]" if (ci := _call_time_imports(n)) else ""))  # §17.1875
        elif isinstance(n, ast.ClassDef) and not n.name.startswith("_"):
            meths = [m for m in n.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and not m.name.startswith("_")]
            init = next((m for m in n.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and m.name == "__init__"), None)
            if meths:
                shown = ([_signature(init).split("def ", 1)[1].replace("__init__", n.name, 1)] if init else []) + [
                    _signature(m).split("def ", 1)[1] for m in meths]
                callers.append(n.name + " {" + ", ".join(shown) + "}")
            else:
                bare.append(n.name)
    out = "; ".join(fns + callers + bare)
    return out if len(out) <= limit else out[:limit].rsplit(";", 1)[0] + "; …"


def rewritten_here(rows: list[dict]) -> dict[str, str]:
    """§17.1830 — the earlier job's modules this job's own finished steps rewrote: module -> that step's key."""
    out: dict[str, str] = {}
    for r in rows:
        if not is_carried(r) and r.get("status") == "done" and writes_code(r):                 # §17.1993
            for m in _written_modules(str(r.get("output_text") or "")):
                out[m] = str(r.get("node_key") or "")
    return out


def current_sources(rows: list[dict]) -> dict[str, tuple[str, str, str]]:
    """§17.1832 — each finished module as it is now: module -> (path, code, step), the last finished writer winning
    (`code_rows` order: the earlier jobs, then this job's steps in plan order)."""
    from app.sandbox.engine_tests import files_of, is_test
    out: dict[str, tuple[str, str, str]] = {}
    for r in rows:
        if r.get("status") != "done":
            continue
        for path, code in files_of(r).items():
            if path.startswith("app/") and not is_test(path):
                out[Path(path).stem] = (path, code, str(r.get("node_key") or ""))
    return out


#: §17.1905 — the files a delivery may write: the job's modules, their tests and its Alembic revisions
_DELIVERABLE_RE = re.compile(r"^(?:app/modules/[a-z_][a-z0-9_]*\.py|tests/test_[a-z0-9_]+\.py|alembic/versions/\w+\.py)$")


def job_files(rows: list[dict]) -> dict[str, tuple[str, str]]:
    """§17.1905 — the code a job delivers into the engine: path -> (code, step), each file as its last finished writer
    left it (`code_rows` order, as `current_sources`), tests and Alembic revisions included. A path outside the job's
    own modules, tests and revisions is never delivered (a step that wrote `app/main.py` does not edit the engine's
    start by delivery; the lab registry line is the delivery's own)."""
    from app.sandbox.engine_tests import files_of
    out: dict[str, tuple[str, str]] = {}
    for r in rows:
        if r.get("status") != "done":
            continue
        for path, code in files_of(r).items():
            if _DELIVERABLE_RE.match(path):
                out[path] = (code if code.endswith("\n") else code + "\n", str(r.get("node_key") or ""))
    return dict(sorted(out.items()))


def delivered_at(rows: list[dict], job: str = ""):
    """§17.1988 — when this job's code was last delivered: the latest answered delivery question of its own
    ("Is this job's code merged into the engine and running?"), else None (never delivered). `job`: the 8-character
    prefix of a job it builds on, for that job's delivery instead.

    §17.1988b — a question reset since (asked again, its `completed_at` cleared) keeps the delivery: `code_rows` reads
    its mark (`delivered_at`) from the operator's recorded answer and the reset's pre-image too."""
    from app.modules.engine_plan import _DELIVER_QUESTION_RE
    mine = (lambda k: ":" not in k) if not job else (lambda k: k.startswith(job + ":"))
    done = [r.get("delivered_at") or (r.get("completed_at") if r.get("status") == "done" else None) for r in rows
            if mine(str(r.get("node_key") or "")) and _DELIVER_QUESTION_RE.match(str(r.get("title") or ""))]
    return max((t for t in done if t is not None), default=None)


def as_delivered(rows: list[dict], at) -> list[dict]:
    """§17.1988 — the rows as they stood at the delivery: each step that had finished by then (a step finished
    later, or reset since, is not part of what was delivered)."""
    return [r for r in rows if r.get("completed_at") is not None and r["completed_at"] <= at]


def since_delivery(rows: list[dict]) -> tuple:
    """§17.1988 — (delivered_at, path -> (state, delivered)) for each file the job delivers now: "unchanged" (no
    step rewrote it since the delivery: the engine's tree holds the reviewed copy, which a re-delivery keeps),
    "changed" (with the file as delivered, the base a re-delivery merges the reviewed copy from) or "new". Empty
    for a job never delivered. Live (5b4880c0, 2026-11-21): re-delivering to ship F13F1/F13F2 re-wrote
    `paper_entry_backtesting` and `paper_p_l_calculator` as the job held them -- the review of #1161 had edited
    both by hand, and the job's records never learn a review."""
    at = delivered_at(rows)
    if at is None:
        return None, {}
    was = as_delivered(rows, at)
    then = {**job_files(was), **job_static_files(was)}
    out: dict[str, tuple[str, str]] = {}
    for p, (code, _k) in {**job_files(rows), **job_static_files(rows)}.items():
        if p not in then:
            out[p] = ("new", "")
        else:
            out[p] = ("unchanged", "") if then[p][0] == code else ("changed", then[p][0])
    return at, out


#: §17.1985 — a static file a job for the engine carries: a page template or the lab's own asset, in its own folder
STATIC_PATH_RE = re.compile(r"^app/(?:static|templates)/[a-z][a-z0-9_]*/[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:html|css|js|json|svg)$")
#: its block's first line names it: `<!-- app/templates/paper/dashboard.html -->`, `// app/static/paper/vendor.json`
_STATIC_HEADER_RE = re.compile(r"^\s*(?:<!--|//|/\*|\{#|#)\s*(app/\S+?)\s*(?:-->|\*/|#\})?\s*$")


def static_files_of(row: dict, keep_empty: bool = False) -> dict[str, str]:
    """§17.1985 — the static files one step writes: each fenced block whose first line is a comment naming a path
    under `app/static/<lab>/` or `app/templates/<lab>/` -- the file is the rest of the block. A Python block is never
    one (`files_of` reads those)."""
    from app.sandbox.engine_tests import after_reasoning
    out: dict[str, str] = {}
    for lang, code in extract_code_blocks(after_reasoning(str(row.get("output_text") or ""))):
        if lang in PYTHON_LANGS or not code.strip():
            continue
        first, _, rest = code.lstrip().partition("\n")
        m = _STATIC_HEADER_RE.match(first)
        if m and STATIC_PATH_RE.match(m.group(1)) and (rest.strip() or keep_empty):
            out[m.group(1)] = rest
    return out


def job_static_files(rows: list[dict]) -> dict[str, tuple[str, str]]:
    """§17.1985 — the static files a job delivers into the engine beside its code (`job_files`): path -> (content,
    step), the last finished writer winning. Live (69fe61c4): the dashboard's template and its vendored chart library
    had no place in the export, so the planner sent them to the Proxmox host as Shell steps."""
    out: dict[str, tuple[str, str]] = {}
    for r in rows:
        if r.get("status") != "done":
            continue
        for path, body in static_files_of(r).items():
            out[path] = (body if body.endswith("\n") else body + "\n", str(r.get("node_key") or ""))
    return dict(sorted(out.items()))


#: §17.1985b — the static file a step was planned to write (`engine_plan._STATIC_LEAD`)
_STATIC_ASKED_RE = re.compile(r"A static file this job carries: `(app/[^`]+)`")
#: the vendor manifest's rules, as `scripts/deliver_job.py` applies them when it fetches (kept equal by a test)
VENDOR_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:js|css|json|svg|woff2?|map)$")
PINNED_RE = re.compile(r"[@/v-]\d+\.\d+\.\d+(?:[-+][\w.]+)?(?=[/.]|$)")
#: a page that loads from another origin: the lab's pages are served under a strict `'self'` policy
_REMOTE_LOAD_RE = re.compile(r"<(?:script|link|img|iframe)\b[^>]*\b(?:src|href)\s*=\s*[\"']?(?:https?:)?//", re.I)
_CSS_REMOTE_RE = re.compile(r"@import\s+(?:url\()?\s*[\"']?(?:https?:)?//|url\(\s*[\"']?(?:https?:)?//", re.I)
_JS_REMOTE_RE = re.compile(r"\bimport\b[^;\n]*?[\"'](?:https?:)?//|\bimport\(\s*[\"'](?:https?:)?//", re.I)
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr",
              "param", "!doctype"}


def _html_balance(body: str) -> str | None:
    """The first element closed out of order or left open (the page with its Jinja tags blanked), else None."""
    from html.parser import HTMLParser
    stack: list[str] = []
    bad: list[str] = []

    class _P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag not in _VOID_TAGS:
                stack.append(tag)

        def handle_startendtag(self, tag, attrs):
            pass

        def handle_endtag(self, tag):
            if tag in _VOID_TAGS:
                return
            if tag not in stack:
                bad.append(f"`</{tag}>` closes nothing open")
                return
            while stack and stack[-1] != tag:
                left = stack.pop()
                if left not in ("p", "li", "td", "th", "tr", "option", "dt", "dd", "thead", "tbody"):   # closed implicitly
                    bad.append(f"`<{left}>` is not closed before `</{tag}>`")
            stack.pop()

    _P(convert_charrefs=True).feed(re.sub(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}", " ", body, flags=re.S))
    left = [t for t in stack if t not in ("p", "li", "td", "th", "tr", "option", "dt", "dd", "thead", "tbody",
                                          "html", "body", "head")]
    if left:
        bad.append(f"`<{left[-1]}>` is never closed")
    return bad[0] if bad else None


def static_file_findings(output: str, row: dict) -> list[str]:
    """§17.1985b — a static file a step for the engine writes is checked mechanically, as its modules are by the
    sandbox: the file it was planned to write is there; a page parses as a Jinja template and its elements balance; a
    JSON file parses, and a vendor manifest names each file by a safe name at an https URL of a pinned release; a page,
    stylesheet or script loads nothing from another origin (the lab serves its own copy). Live (69fe61c4): T4 and T7
    were planned as static files, which the sandbox skips ("no Python file to run") -- only the verifier read them."""
    files = static_files_of({"output_text": output}, keep_empty=True)       # an empty file is a finding, not absent
    found: list[str] = []
    asked = _STATIC_ASKED_RE.search(" ".join(str(row.get(k) or "") for k in ("prompt_template", "description")))
    if asked and asked.group(1) not in files:
        found.append(f"`{asked.group(1)}`: the step writes this file and the output has no block whose first line is a "
                     "comment naming it (e.g. `<!-- path -->`, `// path`, `/* path */`).")
    for path, body in files.items():
        ext = path.rsplit(".", 1)[-1]
        if not body.strip():
            found.append(f"`{path}`: the file is empty.")
            continue
        why = None
        if ext == "html":
            import jinja2
            try:
                jinja2.Environment(extensions=["jinja2.ext.do"]).parse(body)  # noqa: S701 — parse() only checks syntax; nothing is rendered
            except jinja2.TemplateSyntaxError as exc:
                found.append(f"`{path}:{exc.lineno}`: not a template that parses: {str(exc.message).rstrip('.')}.")
            else:
                why = _html_balance(body)
            if why:
                found.append(f"`{path}`: {why}.")
        if ext in ("html", "svg") and _REMOTE_LOAD_RE.search(body):
            found.append(f"`{path}`: `{_REMOTE_LOAD_RE.search(body).group(0)[:80]}` loads from another origin; the "
                         "lab's pages are served under a strict 'self' policy -- load the vendored copy it serves.")
        if ext == "css" and _CSS_REMOTE_RE.search(body):
            found.append(f"`{path}`: `{_CSS_REMOTE_RE.search(body).group(0)[:80]}` loads from another origin.")
        if ext == "js" and _JS_REMOTE_RE.search(body):
            found.append(f"`{path}`: `{_JS_REMOTE_RE.search(body).group(0)[:80]}` loads from another origin.")
        if ext == "svg":
            from app.utils import safe_xml                     # §17.3320 — a model-drafted SVG is untrusted XML
            try:
                safe_xml.fromstring(body)
            except safe_xml.ParseError as exc:
                found.append(f"`{path}`: not well-formed SVG: {exc}.")
        if ext == "json":
            import json as _json
            try:
                data = _json.loads(body)
            except ValueError as exc:
                found.append(f"`{path}`: not JSON that parses: {exc}.")
                continue
            if path.endswith("/vendor.json"):
                if not isinstance(data, dict) or not data:
                    found.append(f"`{path}`: a vendor manifest is an object of file name -> URL.")
                    continue
                for name, url in data.items():
                    if not VENDOR_NAME_RE.match(str(name)):
                        found.append(f"`{path}`: `{name}` is not a file name the delivery writes.")
                    if not isinstance(url, str) or not url.startswith("https://") or not PINNED_RE.search(url):
                        found.append(f"`{path}`: `{name}` -> `{url}` is not an https URL of a pinned release "
                                     "(an exact version, never `@latest`).")
    return found


def tested_modules(rows: list[dict]) -> set[str]:
    """§17.1862 — the modules that have a test file among the finished rows (`tests/test_<module>.py`)."""
    from app.sandbox.engine_tests import files_of, is_test
    return {Path(p).stem.removeprefix("test_") for r in rows if r.get("status") == "done"
            for p in files_of(r) if is_test(p)}


def reviewed_copy(rows: list[dict], module: str, cur: tuple[str, str, str]) -> tuple[str, str, str]:
    """§17.1988b — a module delivered and not rewritten by any step since is the engine tree's file: the copy the
    delivery's review left (it may differ from what the job's step wrote), which a step that edits it must start
    from. Live (5b4880c0): the review of #1161 edited `paper_p_l_calculator` and `paper_entry_backtesting` by hand;
    a fix step shown the job's own copy would have drafted on the pre-review code and undone the review."""
    path, _code, key = cur
    # delivered with its own job or with this one: this job's export carries the files of the jobs it builds on
    # (live: `paper_entry_backtesting` is f00ea97f:T25E4's, never delivered by f00ea97f, delivered by 5b4880c0)
    marks = [delivered_at(rows), delivered_at(rows, key.split(":", 1)[0]) if ":" in key else None]
    at = max((t for t in marks if t is not None), default=None)
    done = next((r.get("completed_at") for r in reversed(rows) if str(r.get("node_key") or "") == key), None)
    own = ENGINE_PKG / "modules" / f"{module}.py"
    if (at is None or done is None or done > at or path != f"app/modules/{module}.py"
            or not re.fullmatch(r"[a-z_][a-z0-9_]*", module or "") or not own.is_file()):
        return cur
    return path, own.read_text(encoding="utf-8"), f"{key}, as delivered and reviewed into the engine"


def edited_module_block(rows: list[dict], module: str) -> str:
    """§17.1832 — a step that edits a module in place is shown that module as it is now. Live (5b4880c0, 2026-10-26):
    T6U2-T6U4, each told "edit `paper_audit_trail_writer.py` in place, its public names kept", were shown only that
    an earlier step had rewritten it -- never its code -- and each wrote a new one: `write_ingested_item`, then every
    writer taking one record object (`write_proposal(proposal)`), every caller broken."""
    cur = current_sources(rows).get(module)
    if not cur:
        # §17.1985b — a module no step of the job (or of a job it builds on) wrote is the engine's own: a merged lab's
        # router (69fe61c4 T8 extends `paper_wire_engine_entry_module`, delivered by 5b4880c0 and merged). It is shown
        # whole from the engine's tree -- never edited from its signatures alone
        own = ENGINE_PKG / "modules" / f"{module}.py"
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", module or "") or not own.is_file():
            return ""
        cur = (f"app/modules/{module}.py", own.read_text(encoding="utf-8"), "the engine's own, as merged")
    else:
        cur = reviewed_copy(rows, module, cur)
    path, code, key = cur
    return (f"\n\n## The file this step edits: `{path}` as it is now (step {key})\n"
            "Edit THIS file: keep every public function, class and parameter it has (other modules call them), change "
            f"only what the task asks.\n```python\n{code}\n```\n")


def rendered_templates(code: str, rows: list[dict]) -> dict[str, tuple[str, str]]:
    """§17.2006 — the page templates a module renders: each `app/templates/<lab>/<file>` the job carries (its last
    writer's copy) or the engine holds, whose name under `app/templates/` the module's code spells out
    (`"paper/dashboard.html"`). path -> (content, whose)."""
    out: dict[str, tuple[str, str]] = {}
    job = {p: (c, f"step {k}") for p, (c, k) in job_static_files(rows).items() if p.startswith("app/templates/")}
    engine = {f"app/templates/{q.relative_to(ENGINE_PKG / 'templates').as_posix()}": q
              for q in (ENGINE_PKG / "templates").rglob("*.html")} if (ENGINE_PKG / "templates").is_dir() else {}
    for path in sorted(set(job) | set(engine)):
        name = path[len("app/templates/"):]
        if not re.search(r"[\"']" + re.escape(name) + r"[\"']", code):
            continue
        if path in job:
            out[path] = job[path]
        else:
            try:
                out[path] = (engine[path].read_text(encoding="utf-8"), "the engine's own, as merged")
            except (OSError, UnicodeDecodeError):
                continue
    return out


def rendered_templates_block(rows: list[dict], module: str) -> str:
    """§17.2006 — a step that edits a module in place is shown the page templates that module renders, whole, and may
    rewrite them. Live (69fe61c4 NOKEY, 2026-11-23): the view learned to mark the SPY benchmark unavailable, but only
    its built-in fallback page said so -- the step never saw `app/templates/paper/dashboard.html`, the page the engine
    actually serves, and its tests stood in for the template; the live page drew an empty SPY line with no word why."""
    cur = current_sources(rows).get(module)
    code = cur[1] if cur else ""
    if not code:
        own = ENGINE_PKG / "modules" / f"{module}.py"
        code = own.read_text(encoding="utf-8") if re.fullmatch(r"[a-z_][a-z0-9_]*", module or "") and own.is_file() else ""
    tpls = rendered_templates(code, rows) if code else {}
    if not tpls:
        return ""
    out = ["\n\n## The page templates this module renders, as they are now (§17.2006)\n"
           "This module's views render these. A change to what a view puts in the page's context (a part marked "
           "unavailable, a new figure) shows on the page only when the template uses it: rewrite a template here when "
           "the task changes what the page must show -- the WHOLE file, in a fenced block whose first line is its "
           "path as a comment (`<!-- app/templates/… -->`); the delivery ships it. Tests render this template (the "
           "sandbox has it): never stand in for the template to test the page.\n"]
    for path, (content, whose) in tpls.items():
        out.append(f"### `{path}` ({whose})\n```html\n<!-- {path} -->\n{content.rstrip()}\n```\n")
    return "".join(out)


#: §17.1992 — a sentence of the step's own text that retires a test it names: "replace `test_a` with …", "drop test_b"
_RETIRES_RE = re.compile(r"\b(?:remov|delet|drop|replac|rewrit|retir|supersed)\w*", re.I)


def _engine_test_file(module: str) -> Path | None:
    """§17.1992 — the engine tree's test file for `module`: where a delivery puts it (`tests/labs/<lab>/`, §17.1932),
    else the engine's own (`tests/`); None when the tree has none. §17.1998 — the runtime image carries the labs'
    tests (`tests/labs/`, and no other): a follow-up job's fix step, whose job never wrote the file, reads them here."""
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", module or ""):
        return None
    root = ENGINE_PKG.parent / "tests"
    for p in [root / f"test_{module}.py", *sorted(root.glob(f"labs/*/test_{module}.py"))]:
        if p.is_file():
            return p
    return None


def module_tests(rows: list[dict], node: dict) -> dict:
    """§17.1992 — the tests a step that edits a module in place (§17.1983 `fixed_module`) inherits: that module's test
    file as it is now -- the job's last finished writer of `tests/test_<module>.py`, or the engine tree's copy when the
    module was delivered since (§17.1988b) or no step of the job wrote one (§17.1985b) -- less each test the step's
    own text retires by name. {} when the step edits no module, or the module has no tests yet. Live (5b4880c0 FEX1,
    2026-11-22 00:09 UTC): "Fix paper_wire_engine_entry_module" wrote the test file with its 3 new route tests and
    dropped the 5 T9 had written, and was recorded done -- the keep-list held only its own attempts' tests."""
    from app.sandbox.engine_tests import files_of
    key = str(node.get("node_key") or "")
    others = [r for r in rows if str(r.get("node_key") or "") != key]
    known = {step_module(r) for r in others} - {""}
    mod = fixed_module(node, known)
    # §17.2001 — and a step that fixes a module's test file keeps that file's tests the same way. Live (69fe61c4
    # T12L1, 2026-11-22): told to fix the one test that failed with the job's ("every test kept"), it came back with
    # 6 of REACH's 19 -- the /dashboard and static-mount tests gone -- and was recorded done; the delivery took its file
    tests_only = not mod and bool(mod := fixed_tests_of(node, known))
    if not mod:
        return {}
    path = f"tests/test_{mod}.py"
    code, src, done = None, "", None
    for r in others:                                            # `code_rows` order: the last finished writer wins
        if r.get("status") == "done" and (c := files_of(r).get(path)) is not None:
            code, src, done = c, str(r.get("node_key") or ""), r.get("completed_at")
    own = _engine_test_file(mod)
    if own is not None:
        marks = [delivered_at(rows), delivered_at(rows, src.split(":", 1)[0]) if ":" in src else None]
        at = max((t for t in marks if t is not None), default=None)
        if code is None or (at is not None and done is not None and done <= at):
            code, src = own.read_text(encoding="utf-8"), (f"{src}, " if src else "") + "as in the engine's tree"
    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return {}
    tests: list[str] = []
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"):
            tests.append(n.name)
        elif isinstance(n, ast.ClassDef) and n.name.startswith("Test") and any(
                isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and x.name.startswith("test") for x in n.body):
            tests.append(n.name)
    text = " ".join(str(node.get(k) or "") for k in ("title", "description", "prompt_template"))
    sentences = [s for s in re.split(r"(?<=[.;!?])\s+|\n+", text) if _RETIRES_RE.search(s)]
    retired = [t for t in tests if any(re.search(rf"(?<![\w.]){re.escape(t)}(?!\w)", s) for s in sentences)]
    kept = [t for t in tests if t not in retired]
    if not kept or code is None:
        return {}
    body = code if code.lstrip().startswith(f"# {path}") else f"# {path}\n{code}"
    return {"module": mod, "path": path, "key": src, "tests": kept, "retired": retired,
            "source": f"```python\n{body.rstrip()}\n```\n", **({"tests_only": True} if tests_only else {})}


def with_module_tests(passing: dict | None, prior: dict | None, mt: dict) -> dict[str, dict[str, str]]:
    """§17.1992 — the keep-list (§17.1891 `prior_passing`) with the edited module's existing tests (`module_tests`)
    this run's own attempts have not written yet: the engine puts those back verbatim when an answer drops them
    (`splice_kept`), with the fixtures and helpers they stand on. Once an attempt has carried them, its own record
    (passed and kept, or failed and rewritten -- still held by name, §17.1864) governs them, as any test it wrote.
    Names the tests it adds in `mt["inherited"]` (`inherited_kept` splices those only where an answer drops them)."""
    out = {p: dict(d) for p, d in (passing or {}).items() if isinstance(d, dict)}
    if not mt:
        return out
    path = mt["path"]
    mt["inherited"], mt["added"] = [], []
    seen = set((prior or {}).get(path) or []) | set(out.get(path) or {})
    want = [t for t in mt["tests"] if t not in seen]
    if not want:
        return out
    from app.modules.engine_contracts import kept_test_sources
    from app.sandbox.engine_tests import files_of
    try:
        tree = ast.parse(files_of({"output_text": mt["source"]}).get(path, ""))
    except SyntaxError:
        return out
    named: list[str] = []                                       # pytest's naming, as `kept_test_sources` reads it
    for n in tree.body:
        if isinstance(n, ast.ClassDef) and n.name in want:
            named += [f"{path}::{n.name}::{x.name}" for x in n.body
                      if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and x.name.startswith("test")]
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in want:
            named.append(f"{path}::{n.name}")
    defs = kept_test_sources(mt["source"], named).get(path) or {}
    # the file's imports the kept tests and their helpers read go with each test: the answer's file may import the
    # module differently (live: FEX1 `import … as mod`, T9 `from … import install`), and `splice_definitions` adds an
    # import the file lacks once (§17.1920 would leave out a test that reads a name bound nowhere)
    reads = {x.id for v in defs.values() for x in ast.walk(ast.parse(v)) if isinstance(x, ast.Name)} | {
        x.value.id for v in defs.values() for x in ast.walk(ast.parse(v))
        if isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name)}
    imports = "\n".join(ast.unparse(n) for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))
                        and not (isinstance(n, ast.ImportFrom) and n.module == "__future__")
                        and {(a.asname or a.name).split(".")[0] for a in n.names} & reads)
    mine = out.setdefault(path, {})
    mt["added"] = [k for k in defs if k not in mine]
    for k in mt["added"]:
        mine[k] = f"{imports}\n\n\n{defs[k]}" if imports and k in want and k.startswith("test") else defs[k]
    mt["inherited"] = [k for k in want if k in defs]
    return out


def inherited_kept(output: str, passing: dict | None, mt: dict | None) -> dict[str, dict[str, str]]:
    """§17.1992 — the keep-list to splice into `output`: an inherited test (`with_module_tests`) goes back only where
    the answer DROPPED it. One the answer carries is the step's to change -- its fix may make the old one wrong --
    where a test the step's own attempt passed is put back over its namesake (§17.1891)."""
    inh = set((mt or {}).get("inherited") or [])
    if not passing or not inh:
        return passing or {}
    from app.sandbox.engine_tests import files_of
    path = mt["path"]                                                           # type: ignore[index]
    try:
        have = {n.name for n in ast.parse(files_of({"output_text": output}).get(path, "")).body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    except SyntaxError:
        return passing
    return {p: ({k: v for k, v in d.items() if not (k in inh and k in have)} if p == path else d)
            for p, d in passing.items()}


def module_tests_block(mt: dict | None) -> str:
    """§17.1992 — what a step that edits a module in place is told of that module's tests: the file is not new, and
    every test in it stays."""
    if not mt:
        return ""
    gone = (f" Your task retires {', '.join(f'`{t}`' for t in mt['retired'])}: those may go." if mt.get("retired")
            else "")
    fix = [t for t in mt["tests"] if t in set(mt.get("to_fix") or ())]                            # §17.2002
    if fix:
        gone += (f" This step is here to fix {', '.join(f'`{t}`' for t in fix)}: rewrite "
                 + ("it" if len(fix) == 1 else "them") + " (same name) -- your version is the one that runs.")
    return (f"\n\n## The tests `{mt['path']}` already holds (step {mt['key']}) -- keep every one\n"
            + (f"This step fixes `{mt['path']}` in place (the tests of `{mt['module']}`), so the file is not new. "
               if mt.get("tests_only") else                                                        # §17.2001
               f"This step edits `{mt['module']}` in place, so its test file is not new. ")
            + "Keep each of these tests, by name and as it is, unless this step's change makes it wrong (then fix "
            "it -- never drop it), and write this step's own tests beside them; a test left out is put back by the engine as it stands." + gone
            + "\n    " + ", ".join(f"`{t}`" for t in mt["tests"]) + "\n")


def carried_block(rows: list[dict], node: dict, budget: int = 40000,
                  rewritten: dict[str, str] | None = None,
                  current: dict[str, tuple[str, str, str]] | None = None) -> str:
    """§17.1812 — what a step of a follow-up job is shown of the code its earlier job finished: every file with
    whether it has tests, then the full current source of the modules the step names, then the rest by relevance,
    up to `budget`. Live (follow-up 5b4880c0, 2026-10-25): T1 "Audit existing paper modules" -- an LLM step -- was
    shown none of f00ea97f's 22 modules (only CodeGen steps got the engine block, and only signatures) and answered
    "Cannot produce the requested audit inventory ... would be fabricated"; T2 "Edit paper_order_executor in place"
    would have been given the executor's signatures, never its code."""
    from app.sandbox.engine_tests import files_of, is_test
    files: dict[str, tuple[str, str]] = {}
    for r in rows:
        for path, code in files_of(r).items():
            files[path] = (code, str(r.get("node_key") or ""))
    if not files:
        return ""
    text = " ".join(str(node.get(k) or "") for k in ("title", "description", "prompt_template")).lower()
    words = set(re.findall(r"[a-z0-9]+", text))
    tested = {Path(p).stem.removeprefix("test_") for p in files if is_test(p)}
    mods = [p for p in files if not is_test(p)]
    # §17.1830 — each module's public call shapes on its line. Live (follow-up 5b4880c0 T6, 2026-10-26): the batch
    # needs the account's current equity; the only source, f00ea97f:T5's client `get_account()`, was a bare file name
    # here and its source over the size limit, so five attempts read `context["equity"]`, a key nothing returns.
    # A module this job's own step rewrote is named with that step and shown no further: its old names (live: the risk
    # module's `evaluate_proposal(*, symbol, …)`, which T1F3 changed to `ticker`) are not the ones the sandbox runs.
    rewritten = rewritten or {}

    def _line(p: str) -> str:
        stem = Path(p).stem
        if stem in rewritten:
            # §17.1832 — and the calls it has now (callers were told to "use that step's version" and never shown it)
            now = _public_api((current or {}).get(stem, ("", "", ""))[1])
            return (f"    {p} (step {files[p][1]}) -- REWRITTEN by this job's step {rewritten[stem]}: use that "
                    "step's version, not this one" + (f"; it now has:\n        {now}" if now else "") + "\n")
        api = "" if p.startswith("alembic/") else _public_api(files[p][0])
        return (f"    {p} (step {files[p][1]})"
                + ("" if p.startswith("alembic/") else
                   f" -- {'tests: tests/test_' + stem + '.py' if stem in tested else 'NO test file'}")
                + (f"\n        {api}" if api else "") + "\n")
    manifest, n_mods = "".join(_line(p) for p in mods), len(mods)
    job = next(iter(files.values()))[1].split(":")[0]
    files = {p: v for p, v in files.items() if Path(p).stem.removeprefix("test_") not in rewritten}
    mods = [p for p in mods if p in files]
    named = [p for p in mods if _names_module(Path(p).stem, text, words)]
    named += [p for p in files if is_test(p) and Path(p).stem.removeprefix("test_") in {Path(n).stem for n in named}]
    # the rest by the step's words each file holds, a word in few files counting most (a word in every file -- "the
    # code" -- picks nothing; the largest file would otherwise come first by sheer size)
    want = _words(text)
    has = {p: want & set(re.findall(r"[a-z][a-z0-9]{3,}", files[p][0].lower())) for p in files}
    df = {w: sum(w in h for h in has.values()) for w in want}
    rest = sorted((p for p in files if p not in named),
                  key=lambda p: (-sum(1 / df[w] for w in has[p]), len(files[p][0])))
    head = (f"\n\n## The code this job builds on (job {job}, finished -- the files as they are now, §17.1812)\n"
            "These files exist. A step that fixes one of them edits it in place: the whole file under the same path, "
            "its public names kept, only what the step asks changed -- never a new module under another name.\n"
            f"### Every file ({n_mods} modules)\n{manifest}")
    out, left = [head], budget - len(head)
    shown: list[str] = []
    for p in named + rest:
        part = f"### `{p}`" + (" (this step names it)" if p in named else "") + f"\n```python\n{files[p][0]}\n```\n"
        if len(part) > left:
            continue
        out.append(part)
        shown.append(p)
        left -= len(part)
    if len(shown) < len(files):
        out.append("Not shown here (over the size limit): "
                   + ", ".join(f"`{p}`" for p in files if p not in shown) + "\n")
    return "".join(out)


async def job_code(db, job_id: str, *, except_node: str | None = None) -> tuple[set[str], set[str]]:
    """`job_own_code` over this job's steps, read from `dag_nodes`; a step's own last output is not its sibling."""
    rows = await code_rows(db, job_id)
    texts = [" ".join(str(r[k] or "") for k in ("title", "description", "prompt_template")
                      + (() if r["node_key"] == except_node else ("output_text",)))
             for r in rows if writes_code(r)]                                       # §17.1993 — a step writing code
    return job_own_code(texts)


def _sibling(module: str, siblings: set[str]) -> bool:
    return module.split(".")[-1] in siblings


def _close_fields(attr: str, fields: dict[str, str]) -> list[str]:
    """The real fields a wrong name was reaching for: `SEARXNG_BASE_URL` → `searxng_url` (shared words, most first)."""
    # §17.1753 — five letters or more: on "edgar_user_agent" the word "user" offered `multi_user_enabled`
    want = {w for w in attr.lower().split("_") if len(w) >= 5}
    # §17.1754 — fields only: `settings_fields` also holds the class's own attributes, so `backtest_model_name` was
    # offered pydantic's `model_copy` and `model_dump` (job 2772acae T17)
    from app.config import settings
    real = type(settings).model_fields
    scored = sorted((-len(want & set(f.split("_"))), len(f), f) for f in fields
                    if f in real and want & set(f.split("_")))
    return [f for _, _, f in scored[:3]]


#: §17.1764 — what only the executor calls: code that parks or resolves a decision itself reads an answer nobody gave
_EXECUTOR_ONLY = frozenset({("app.modules.decision_pause", n)
                            for n in ("park_awaiting_decision", "resolve_decision", "pending_decision")})


def rewritten_engine_modules(output: str) -> dict[str, tuple[set[str], list[str]]]:
    """§17.1990 — each engine module the output rewrites (a block headed `# app/…/x.py` for a module the engine has):
    dotted name -> (every name the rewrite binds, the ones it defines itself -- functions first)."""
    index = module_index()
    out: dict[str, tuple[set[str], list[str]]] = {}
    for lang, code in extract_code_blocks(output or ""):
        m = re.match(r"^\s*#\s*(app/(?:[\w]+/)*\w+)\.py\b", code.lstrip().splitlines()[0]) \
            if lang in PYTHON_LANGS and code.strip() else None
        if not m or m.group(1).replace("/", ".") not in index:
            continue
        names = _module_names(code)
        if names is None:
            continue
        body = ast.parse(code).body
        fns = [n.name for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        vals = [t.id for n in body if isinstance(n, (ast.Assign, ast.AnnAssign))
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)]
        out[m.group(1).replace("/", ".")] = (names, fns + [v for v in vals if v not in fns and v != "logger"])
    return out


def module_has(mod: str, name: str) -> str:
    """§17.1990 — " (it has …)" for a name an engine module lacks: its functions (public first; private ones too
    when the name asked for is private), then its constants -- and where the name, or the thing it names, is.
    Live (69fe61c4 T8): `paper_wire_engine_entry_module` was described "(it has install)" -- it also has
    `_make_router`, `_start_stream_consumer` and five constants -- and `load_audit_trail` was never pointed at
    `paper_audit_trail_writer`."""
    index = module_index()
    info = index.get(mod) or {}
    fns = sorted(info.get("funcs") or {}, key=lambda f: (f.startswith("_"), f))
    fns = [f for f in fns if not f.startswith("_") or name.startswith("_")]
    classes = [p.split()[-1] for p in info.get("public") or [] if p.startswith("class ")]
    have = fns + classes + list(info.get("values") or [])
    out = f" (it has {', '.join(have[:16])})" if have else ""
    owners = sorted(m for m, i in index.items() if m != mod and name in (i.get("funcs") or {}))
    if owners:
        return out + f"; `{name}` is in {', '.join('`' + o + '`' for o in owners[:3])}"
    from app.modules.engine_schema import modules_named_like
    users = engine_table_users()
    near = [m for m in modules_named_like(name, users) if f"app.modules.{m}" != mod]
    if near:
        out += "; " + "; ".join(f"`app.modules.{m}` has {', '.join([f for f in users[m]['funcs'] if not f.startswith('_')][:8])}"
                                for m in near[:2])
    return out


def unresolved_refs(output: str, siblings: set[str] = frozenset(), sibling_names: set[str] = frozenset()) -> list[str]:
    """Every engine module, name, settings field or package the output reaches for that does not exist."""
    index = module_index()
    fields = settings_fields()
    found: list[str] = []
    rewrites = rewritten_engine_modules(output)            # §17.1990

    def note(msg: str) -> None:
        if msg not in found:
            found.append(msg)

    for lang, code in extract_code_blocks(output or ""):
        if lang not in PYTHON_LANGS:
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue                                       # §17.428's gate owns a block that does not parse
        settings_aliases: set[str] = set()
        for n in ast.walk(tree):
            # §17.1754 — live (T14): approval drafted as `input("enter 'y' to approve")`; the engine is a server
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "input":
                note("`input(…)`: the engine is a server process with no terminal -- an operator answer comes through "
                     "the decision pause (`app.modules.decision_pause`), never a prompt that waits")
            if isinstance(n, ast.Import):
                for al in n.names:
                    mod = al.name
                    if mod.split(".")[0] == "app":
                        if mod not in index and not _sibling(mod, siblings):
                            note(f"`import {mod}`: the engine has no module `{mod}`")
                    elif mod.split(".")[0] in NOT_IN_THE_ENGINE:
                        note(f"`import {mod}`: {NOT_IN_THE_ENGINE[mod.split('.')[0]]}")
                    elif not _installed(mod.split(".")[0]) and not _sibling(mod, siblings):
                        note(f"`import {mod}`: `{mod.split('.')[0]}` is not installed in the engine")
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                mod = n.module
                if mod.split(".")[0] == "app":
                    if mod not in index:
                        if not _sibling(mod, siblings):
                            note(f"`from {mod} import …`: the engine has no module `{mod}`")
                        continue
                    for al in n.names:
                        if al.name == "*":
                            continue
                        if mod in rewrites:
                            # §17.1990 — the module this output rewrites has what the rewrite defines, not what the
                            # merged file had. Live (69fe61c4 T8): its tests' `from …paper_wire_engine_entry_module
                            # import _collect_dashboard_data, load_audit_trail` -- both defined by the rewrite -- were
                            # refused "has no … (it has install)" against the file being replaced, three attempts
                            names, defined = rewrites[mod]
                            if al.name not in names and f"{mod}.{al.name}" not in index and al.name not in sibling_names:
                                note(f"`from {mod} import {al.name}`: this output's `{mod.replace('.', '/')}.py` defines "
                                     f"no `{al.name}` (it defines {', '.join(defined[:24])})")
                        elif (al.name not in index[mod]["names"] and f"{mod}.{al.name}" not in index
                                and al.name not in sibling_names and al.name not in siblings):
                            note(f"`from {mod} import {al.name}`: `{mod}` has no `{al.name}`"
                                 + module_has(mod, al.name))
                        if (mod, al.name) in _EXECUTOR_ONLY:
                            note(f"`from {mod} import {al.name}`: the executor's own half of the decision pause -- "
                                 "code asks the operator with `app.modules.operator_ask` (open_decision_job, "
                                 "answer_handler, answer_of)")
                        if mod == "app.config" and al.name == "settings":
                            settings_aliases.add(al.asname or "settings")
                elif mod.split(".")[0] in NOT_IN_THE_ENGINE:
                    note(f"`from {mod} import …`: {NOT_IN_THE_ENGINE[mod.split('.')[0]]}")
                elif not _installed(mod.split(".")[0]) and not _sibling(mod, siblings):
                    note(f"`from {mod} import …`: `{mod.split('.')[0]}` is not installed in the engine")
        # §17.1756 — calls to engine functions, by the name they were imported under
        engine_funcs: dict[str, tuple[str, str]] = {}
        engine_mods: dict[str, str] = {}
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module in index and n.module not in rewrites:
                for al in n.names:
                    if al.name in index[n.module].get("funcs", {}):
                        engine_funcs[al.asname or al.name] = (n.module, al.name)
                    elif f"{n.module}.{al.name}" in index:
                        engine_mods[al.asname or al.name] = f"{n.module}.{al.name}"
            elif isinstance(n, ast.Import):
                for al in n.names:
                    if al.asname and al.name in index and al.name not in rewrites:
                        engine_mods[al.asname] = al.name
        if engine_funcs or engine_mods:
            misused = _coroutines_used_as_values(tree, engine_funcs, engine_mods, index)
            consts = {n.targets[0].id: n.value for n in tree.body
                      if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                      and isinstance(n.value, (ast.Constant, ast.Dict, ast.List, ast.JoinedStr))}
            for n in ast.walk(tree):
                if not isinstance(n, ast.Call):
                    continue
                target = None
                if isinstance(n.func, ast.Name) and n.func.id in engine_funcs:
                    target = engine_funcs[n.func.id]
                elif (isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
                      and n.func.value.id in engine_mods):
                    mod = engine_mods[n.func.value.id]
                    if n.func.attr in index[mod].get("funcs", {}):
                        target = (mod, n.func.attr)
                if target:
                    mod, fname = target
                    for m in _call_mismatches(n, fname, index[mod]["funcs"][fname], id(n) in misused, consts):
                        note(_at(code, n) + m)                                              # §17.1861
                    for m in _domain_mismatches(n, mod, fname, index[mod]["funcs"][fname], consts):
                        note(_at(code, n) + m)
            for m in _tuples_used_whole(tree, engine_funcs, engine_mods, index):
                note(m)
        if not settings_aliases:
            continue
        for n in ast.walk(tree):
            attr = None
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in settings_aliases:
                attr = n.attr
            elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("getattr", "hasattr")
                  and len(n.args) >= 2 and isinstance(n.args[0], ast.Name) and n.args[0].id in settings_aliases
                  and isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, str)):
                attr = n.args[1].value
            if attr and attr not in fields and attr not in sibling_names:
                close = _close_fields(attr, fields)
                note(f"`settings.{attr}`: the engine has no such setting"
                     + (f" (it has {', '.join('`' + c + '`' for c in close)})" if close else "")
                     + " -- a value the lab needs and the engine does not hold is a module constant (a fixed URL, a "
                       "limit); a value only the operator has (a contact address, an account) is read when the code "
                       "runs with `await values_for(db, [\"UPPER_SNAKE_NAME\"])` and the code refuses to run without it "
                       "(§17.1776); never `getattr(settings, …, default)`")
    return found


# ── §17.1760 a migration joins the engine's history; a value the step lacks is not a sample ─────────────────────
#
# Live (job 2772acae T2 "Define Postgres audit schema", 2026-10-22): the revision came back as `revision =
# "202410080001"`, `down_revision = None` and `APP_DB_ROLE = "scaffold_app"  # Replace with the actual role if it
# differs`, closing with "Set `down_revision` to your current Alembic head and `APP_DB_ROLE` to the engine's Postgres
# role before running". A second root makes `alembic upgrade head` fail on the engine's next start (two heads); the
# role does not exist; and both were handed to whoever reads the step. T3 shipped `research@example.com` as the SEC
# contact. Everything the step lacked the engine holds (its newest revision, its own database user), or only the
# operator has (a contact address) -- never a sample.

_REVISION_RE = re.compile(r"^\d{4}_[a-z0-9_]+$")
#: a step handing its own unfinished work to the reader: "replace with the actual role", "set X to your current head"
_HANDOFF_RE = re.compile(
    r"(?<!not )(?<!never )\b(?:replace|set|change|update|fill in)\b(?:\s+(?:this|it|`[^`\n]+`|[A-Za-z_][\w.]*)){0,2}"
    r"\s+(?:with|to)\s+(?:the\s+)?(?:actual|real|your)\b", re.I)


def revisions_in_code(texts: list[str]) -> set[str]:
    """The Alembic revision ids this job's own steps add."""
    out: set[str] = set()
    for t in texts:
        for lang, code in extract_code_blocks(t or ""):
            if lang not in PYTHON_LANGS:
                continue
            try:
                tree = ast.parse(code)
            except SyntaxError:
                continue
            for n in tree.body:
                if (isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                        and n.targets[0].id == "revision" and isinstance(n.value, ast.Constant)):
                    out.add(str(n.value.value))
    return out


def _database_role() -> str:
    from app.config import settings
    m = re.match(r"^[a-z+]+://([^:@/]+)", str(getattr(settings, "database_url", "") or ""))
    return m.group(1) if m else ""


def migration_refs(output: str, sibling_revisions: set[str] = frozenset()) -> list[str]:
    """An Alembic revision that does not chain onto the engine's newest one (or one this job adds), or is not named
    the way the engine names its revisions."""
    head = _latest_migration()
    found: list[str] = []
    for lang, code in extract_code_blocks(output or ""):
        if lang not in PYTHON_LANGS:
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        top = {n.targets[0].id: n.value for n in tree.body
               if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)}
        if "revision" not in top or "down_revision" not in top:
            continue
        rev = top["revision"].value if isinstance(top["revision"], ast.Constant) else None
        if rev and (ENGINE_PKG.parent / "alembic" / "versions" / f"{rev}.py").exists():
            continue                                       # a revision already in the engine's history, shown again
        down = top["down_revision"].value if isinstance(top["down_revision"], ast.Constant) else ...
        allowed = ({head} if head else set()) | (set(sibling_revisions) - {rev})
        if down is ... or down not in allowed:
            found.append(f"`down_revision = {down if down is ... else repr(down)}`: the engine's Alembic history ends at "
                         f"`{head}`; a new revision chains onto it (`down_revision = \"{head}\"`), or onto the revision "
                         "another step of this job adds -- a second root gives the engine two heads and "
                         "`alembic upgrade head` fails on its next start")
        if not (isinstance(rev, str) and _REVISION_RE.match(rev)):
            nxt = f"{int(head[:4]) + 1:04d}_<snake_name>" if head[:4].isdigit() else "NNNN_<snake_name>"
            found.append(f"`revision = {rev!r}`: the engine's revisions are named for their file, `{nxt}` "
                         f"(the file `alembic/versions/{nxt}.py`)")
        role = _database_role()
        for s_ in _string_literals(tree):
            m = re.search(r"\b(?:GRANT|REVOKE)\b[^;]*?\bON\b[^;]*?\b(?:TO|FROM)\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?(?![{\w])",
                          s_, re.I)
            if m and role and m.group(1).lower() not in (role.lower(), "public"):
                found.append(f"`{m.group(0)[:80]}`: the engine connects to its database as `{role}`; there is no role "
                             f"`{m.group(1)}`")
                break
    return found


def _string_literals(tree: ast.AST) -> list[str]:
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _prose_and_comments(output: str) -> str:
    """What the step says to its reader: the text around its code, and its code's comments."""
    parts: list[str] = [re.sub(r"```[\s\S]*?```", "\n", output or "")]
    for lang, code in extract_code_blocks(output or ""):
        if lang in PYTHON_LANGS:
            parts.extend(m.group(1) for m in re.finditer(r"#\s?(.*)$", code, re.M))
    return "\n".join(parts)


def placeholder_refs(output: str) -> list[str]:
    """A sample value, or a note handing the step's unfinished work to its reader, in code written for the engine.
    Test code may use sample data."""
    from app.modules.supervised_runs import _PLACEHOLDER_VALUE_RE
    found: list[str] = []
    for lang, code in extract_code_blocks(output or ""):
        if lang not in PYTHON_LANGS:
            continue
        first = code.lstrip().splitlines()[0] if code.strip() else ""
        if re.search(r"\btests?/|\btest_\w+\.py|conftest\.py", first) or re.search(r"^\s*def test_\w+", code, re.M):
            continue
        try:
            values = _string_literals(ast.parse(code))
        except SyntaxError:
            continue
        m = next((x for x in (_PLACEHOLDER_VALUE_RE.search(v) for v in values) if x), None)
        if m:
            line = m.string.strip().splitlines()[0] if m.string.strip() else m.group(0)
            found.append(f"`{line[:120]}`: `{m.group(0)}` is a sample, not a value. A value only the operator has "
                         "(a contact address, an account) is read when the code runs with "
                         "`await values_for(db, [\"UPPER_SNAKE_NAME\"])` (app.modules.runner_secrets -- the operator "
                         "stores it on the Machines page → Secrets), and the code refuses to run while it is missing "
                         "(§17.1776); a test mocks `values_for`")
    said = _prose_and_comments(output)
    for m in _HANDOFF_RE.finditer(said):
        line = said[said.rfind("\n", 0, m.start()) + 1:].split("\n", 1)[0].strip()
        found.append(f"`{line[:140]}`: the step hands its own unfinished work to the reader. What it lacked the engine "
                     "holds (its newest revision, its database user, its settings) and is shown above; what only the "
                     "operator has is read with `values_for(db, [\"UPPER_SNAKE_NAME\"])` and the code refuses to run "
                     "without it (§17.1776)")
        break
    return found


def contained(root: Path, rel: str) -> Path | None:
    """§17.2401 — `root/rel` when that stays inside `root`; None for an absolute path or one with an empty, `.` or
    `..` segment. A draft names its files (`# app/../../../code/.cache/x.py`): written as named, it landed outside
    the temporary tree, where the orchestrator's user can write, and outlived it."""
    parts = rel.split("/")
    if not rel or rel.startswith("/") or "\\" in rel or any(p in ("", ".", "..") for p in parts):
        return None
    dest = (root / rel).resolve()
    return dest if dest.is_relative_to(root.resolve()) else None


def _write_tree(root: Path, files: dict[str, str]) -> dict[str, str]:
    """§17.2401 — each file written under `root` at its own path (contained, or refused and logged); a file already
    there (a hard link into the cached engine tree) is unlinked first, never written through. The files written."""
    out: dict[str, str] = {}
    for p, c in files.items():
        dest = contained(root, p)
        if dest is None:
            logger.warning("engine_tool_path_refused path=%r", p[:200])
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink() or dest.exists():
            dest.unlink()
        dest.write_text(c)
        out[p] = c
    return out


async def _in_tmp(prefix: str):
    import asyncio
    import tempfile
    return Path(await asyncio.to_thread(tempfile.mkdtemp, prefix=prefix))


async def _rm_tmp(tmp: Path) -> None:
    import asyncio
    import shutil
    await asyncio.to_thread(shutil.rmtree, tmp, True)


#: §17.1936 — the repo's ruff rules (pyproject.toml [tool.ruff.lint]; a test holds them equal)
LINT_SELECT = ("F", "E9", "W605", "B905", "B023", "B904")
LINT_IGNORE = ("F401", "F841")
LINT_TESTS_IGNORE = ("F403", "F405", "F401", "F811", "F841")


async def lint_findings(files: dict[str, str]) -> list[str]:
    """§17.1936 — what the repo's linter refuses in the Python files a step writes, one finding per line it names:
    "`app/modules/x.py:57` ruff F601: Dictionary key literal `"k"` repeated -- ...". Fail-soft: no ruff, no findings.
    Live (follow-up 5b4880c0, 2026-11-05): the delivered paper lab passed every gate and its 370 tests, and the
    commit hook refused it -- a dict literal repeating `"spy_benchmark_return"` (the second value silently wins) and
    a `zip()` without `strict=`, in two modules carried from the earlier job that no gate had ever linted.
    §17.2401 — files are written contained in the temporary tree, off the event loop; §17.2402 — ruff runs through
    `_run_tool`, killed and reaped on a timeout."""
    import asyncio
    import json as _json
    import shutil
    py = {p: c for p, c in files.items() if p.endswith(".py") and re.match(r"^(?:app|tests|alembic)/", p)}
    exe = shutil.which("ruff")
    if not py or not exe:
        return []
    tmp = await _in_tmp("engine-lint-")
    try:
        py = await asyncio.to_thread(_write_tree, tmp, py)
        if not py:
            return []
        await asyncio.to_thread((tmp / "ruff.toml").write_text,
            'line-length = 100\ntarget-version = "py311"\n[lint]\n'
            f"select = {list(LINT_SELECT)!r}\nignore = {list(LINT_IGNORE)!r}\n[lint.per-file-ignores]\n"
            f'"tests/**" = {list(LINT_TESTS_IGNORE)!r}\n"**/__init__.py" = ["F401"]\n'.replace("'", '"'))
        args = [exe, "check", "--no-cache", "--output-format=json", *sorted(py)]
        try:
            rc, out, err = await _run_tool_split(args, str(tmp), 60)
            if rc not in (0, 1):                                   # 1: findings; anything else: ruff itself failed
                raise RuntimeError(err[:300])
            items = _json.loads(out or "[]")
        except Exception as exc:
            logger.warning("engine_lint_failed err=%r", exc)
            return []
    finally:
        await _rm_tmp(tmp)
    found = []
    for it in items:
        rel = Path(str(it.get("filename") or "")).as_posix()
        rel = rel.split(tmp.as_posix().rstrip("/") + "/", 1)[-1]
        line = (it.get("location") or {}).get("row") or 0
        found.append(f"`{rel}:{line}` ruff {it.get('code')}: {it.get('message')} -- fix it: the repo's linter "
                     "(the commit hook) refuses the file as it is")
    return found



#: §17.1939 — CI's tool-audit settings (pyrightconfig.json), held here so the engine checks what CI checks; a test
#: compares this with the repo's file
PYRIGHT_CONFIG = {"typeCheckingMode": "basic", "pythonVersion": "3.12", "reportMissingImports": False,
                  "reportMissingModuleSource": False, "reportAttributeAccessIssue": False,
                  "reportOptionalMemberAccess": False, "reportOptionalSubscript": False, "reportArgumentType": False,
                  "reportCallIssue": False, "reportIndexIssue": False, "reportOptionalIterable": False,
                  "reportUndefinedVariable": True, "reportUnusedExpression": True}


async def _run_tool(args: list[str], cwd: str, timeout: float) -> tuple[int, str]:
    """(exit code, stdout + stderr) of a tool (`_run_tool_split`)."""
    rc, out, err = await _run_tool_split(args, cwd, timeout)
    return rc, out + err


async def _run_tool_split(args: list[str], cwd: str, timeout: float) -> tuple[int, str, str]:
    """(exit code, stdout, stderr) of a tool. §17.2402 — a tool that
    outlives its timeout, or whose caller is cancelled, is killed AND reaped (`wait`): it kept running over a
    directory being deleted, and stayed a zombie in the long-lived orchestrator."""
    import asyncio
    import contextlib
    proc = await asyncio.create_subprocess_exec(*args, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.shield(proc.wait())
    return proc.returncode or 0, out.decode(), err.decode()


_ENGINE_TREE: dict[str, Path] = {}
_ENGINE_TREE_LOCK = threading.Lock()


def _engine_tree_key(engine_app: Path) -> str:
    """What the engine's app/ is now: every file's path, size and mtime (a stat walk, no read)."""
    import hashlib
    h = hashlib.sha1(usedforsecurity=False)                     # §17.3326 — a cache key, not a signature
    for p in sorted(engine_app.rglob("*")):
        if "__pycache__" in p.parts or "static" in p.relative_to(engine_app).parts or p.suffix == ".pyc":
            continue
        if p.is_file():
            st = p.stat()
            h.update(f"{p.relative_to(engine_app)}|{st.st_size}|{st.st_mtime_ns}\n".encode())
    return h.hexdigest()


def _engine_tree(engine_app: Path) -> Path:
    """§17.2403 — one copy of the engine's app/ per engine version (keyed by its files' stats), made once and kept:
    `tool_audit_findings` copied the whole tree (~9 MB) into every call, on the event loop."""
    import atexit
    import shutil
    import tempfile
    key = _engine_tree_key(engine_app)
    with _ENGINE_TREE_LOCK:
        have = _ENGINE_TREE.get(key)
        if have is not None and have.is_dir():
            return have
        for old in _ENGINE_TREE.values():
            shutil.rmtree(old, ignore_errors=True)
        _ENGINE_TREE.clear()
        base = Path(tempfile.mkdtemp(prefix="engine-app-")) / "app"
        shutil.copytree(engine_app, base, ignore=shutil.ignore_patterns("__pycache__", "static", "*.pyc"))
        _ENGINE_TREE[key] = base.parent
        atexit.register(shutil.rmtree, base.parent, True)
        return base.parent


def _link_or_copy(src: str, dst: str) -> None:
    import os
    import shutil
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _audit_tree(engine_app: Path, tmp: Path, py: dict[str, str]) -> dict[str, str]:
    """The engine's app/ (hard links into the cached copy) with the job's files over it, contained in `tmp`."""
    import shutil
    shutil.copytree(_engine_tree(engine_app) / "app", tmp / "app", copy_function=_link_or_copy)
    return _write_tree(tmp, py)


async def tool_audit_findings(files: dict[str, str]) -> list[str]:
    """§17.1939 — what CI's tool-audit gate refuses in the engine modules a step writes: pyright (basic, the repo's
    pyrightconfig) errors and vulture's 100 %-confidence dead code, one finding per line. Live (5b4880c0, the lab PR
    #1161, 2026-11-05): every engine gate and 398 tests passed, and CI went red twice -- `sum()` over Decimals typed
    `Decimal | float`, then a parameter nothing read. CI checks `app/` only, so only `app/` files are checked.
    Fail-soft: a tool missing or failing is no finding. §17.2403 — the tree is built off the event loop, from one
    cached copy of the engine's app/ (hard links); §17.2401 — the job's files contained in it."""
    import asyncio
    import json as _json
    import shutil
    py = {p: c for p, c in files.items() if p.endswith(".py") and p.startswith("app/")}
    if not py:
        return []
    found: list[str] = []
    engine_app = Path(__file__).resolve().parents[1]                 # the engine's own app/, as CI's checkout has it
    tmp = await _in_tmp("engine-audit-")
    try:
        # CI checks the job's modules AS PART OF the engine: vulture counts a name used anywhere in app/ (alone, a
        # handler's `node_key` parameter read nowhere in the job's 28 modules is "dead"), and pyright resolves the
        # engine's own imports. So the engine's app/ goes in first and the job's files over it.
        py = await asyncio.to_thread(_audit_tree, engine_app, tmp, py)
        if not py:
            return []
        names = sorted(py)
        whitelist = engine_app.parent / "scripts" / "vulture_whitelist.py"
        pyright = shutil.which("pyright")
        if pyright:
            (tmp / "pyrightconfig.json").write_text(_json.dumps({**PYRIGHT_CONFIG, "include": names}))
            try:
                rc, out = await _run_tool([pyright, "--outputjson", "--level", "error"], str(tmp), 180)
                if rc not in (0, 1):                               # 1: errors; anything else: pyright itself failed
                    raise RuntimeError(out[:300])
                diags = _json.loads(out[out.index("{"):] if "{" in out else "{}").get("generalDiagnostics") or []
            except Exception as exc:
                logger.warning("engine_pyright_failed err=%r", exc)
                diags = []
            for d in diags:
                if d.get("severity") != "error":
                    continue
                rel = Path(str(d.get("file") or "")).as_posix().split(tmp.as_posix().rstrip("/") + "/", 1)[-1]
                line = ((d.get("range") or {}).get("start") or {}).get("line", -1) + 1
                msg = " ".join(str(d.get("message") or "").split())
                found.append(f"`{rel}:{line}` pyright: {msg} -- fix it: CI's tool-audit gate (pyright, basic) refuses "
                             "the file as it is")
        vulture = shutil.which("vulture")
        if vulture:
            try:
                rc, out = await _run_tool([vulture, "app", *([str(whitelist)] if whitelist.exists() else []),
                                           "--min-confidence", "100"], str(tmp), 120)
                if rc not in (0, 3):                               # 3: dead code found
                    raise RuntimeError(out[:300])
            except Exception as exc:
                logger.warning("engine_vulture_failed err=%r", exc)
                out = ""
            for ln in out.splitlines():
                m = re.match(r"^(app/\S+\.py):(\d+): (.+?) \(100% confidence\)$", ln.strip())
                if m and m[1] in py:                               # only the job's files: the engine's are CI's
                    found.append(f"`{m[1]}:{m[2]}` vulture: {m[3]} -- remove it (or use it): CI's tool-audit gate "
                                 "(vulture, 100 % confidence) refuses dead code")
    finally:
        await _rm_tmp(tmp)
    return found


def without_repeated_names(found: list[str]) -> list[str]:
    """§17.1939 — ruff's F821 says again what the engine's own finding already says about the same line ("`p:9`
    reads `x`, which nothing in the file imports ..."): one finding per undefined name, the engine's (it carries the
    fix)."""
    own = set()
    for f in found:
        m = re.match(r"^`([^`:]+):(\d+)` reads `([^`]+)`, which nothing", f)
        if m:
            own.add((m[1], m[2], m[3]))
    out = []
    for f in found:
        m = re.match(r"^`([^`:]+):(\d+)` ruff F821: Undefined name `([^`]+)`", f)
        if m and (m[1], m[2], m[3]) in own:
            continue
        out.append(f)
    return out

def _module_names(code: str) -> set[str] | None:
    """The names a module binds at its top level (defs, classes, assignments, imports; inside a top-level `if` /
    `try` too); None when it does not parse."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    out: set[str] = set()
    todo: list[ast.stmt] = list(tree.body)
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                out |= {x.id for x in ast.walk(t) if isinstance(x, ast.Name)}
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            out |= {(a.asname or a.name).split(".")[0] for a in n.names}
        elif isinstance(n, (ast.If, ast.Try, ast.With)):
            todo += [*n.body, *getattr(n, "orelse", []), *getattr(n, "finalbody", []),
                     *[x for h in getattr(n, "handlers", []) for x in h.body]]
    return out


def entry_leaves_out(files: dict[str, str], row: dict) -> list[str]:
    """§17.2000 — a step that edits the lab's entry to use what nothing else reaches (`tool_config.reaches`, planned
    by `engine_plan.reach_the_entry`) imports each of those modules from it, transitively through the files it writes.
    Its tests pass just as well with the module re-implemented inline -- and the module stays dead (69fe61c4 T9/T10)."""
    cfg = row.get("tool_config") or {}
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except ValueError:
            return []
    want, entry = list(cfg.get("reaches") or []), cfg.get("fixes_module")
    if not want or not entry or f"app/modules/{entry}.py" not in files:
        return []
    from app.modules.module_reach import reached
    got = reached({Path(p).stem: c for p, c in files.items() if p.startswith("app/modules/")}, {entry})
    return [f"`app/modules/{entry}.py` does not import `app.modules.{m}` -- this step exists to make the lab's entry "
            f"use it (nothing else imports it, so none of it runs): import it by its real name and call what it "
            f"defines where its step says it belongs, never a copy of it here" for m in want if m not in got]


def importers_left_without(files: dict[str, str], current: dict) -> list[str]:
    """§17.1931 — a module this step rewrites keeps every name another finished module of the job imports from it.
    ``current``: `current_sources` (module -> (path, code, step)). Live (follow-up 5b4880c0, 2026-11-05):
    API_ALPACA_AUDITF6 rewrote `paper_trade_proposer` "its public names kept" and dropped `MAX_PROPOSALS_PER_BATCH`;
    its own tests passed, the step was done, and `paper_walk_forward_backtester` -- and with it the lab's wiring
    module, everything it starts -- no longer imported: found only when the delivered branch's tests were collected."""
    out: list[str] = []
    for path, code in sorted(files.items()):
        m = re.match(r"^app/modules/(\w+)\.py$", path)
        if not m:
            continue
        mod = m.group(1)
        have = _module_names(code)
        if have is None:
            continue
        old = (current.get(mod) or (None, "", None))[1] or ""
        for other, (opath, ocode, okey) in sorted(current.items()):
            if other == mod or f"app/modules/{other}.py" in files:
                continue
            try:
                tree = ast.parse(ocode or "")
            except SyntaxError:
                continue
            for n in ast.walk(tree):
                if not (isinstance(n, ast.ImportFrom) and n.module == f"app.modules.{mod}"):
                    continue
                for a in n.names:
                    if a.name == "*" or a.name in have:
                        continue
                    was = next((ln.strip() for ln in old.splitlines()
                                if re.match(rf"^(?:{re.escape(a.name)}\s*[:=]|(?:async\s+)?def\s+{re.escape(a.name)}\b"
                                            rf"|class\s+{re.escape(a.name)}\b)", ln)), "")
                    out.append(f"`{opath}:{n.lineno}` (step {okey}) imports `{a.name}` from `{mod}`, which this rewrite "
                               f"no longer defines -- keep it" + (f" (it was `{was[:120]}`)" if was else "")
                               + ": every finished module that imports from it must still import")
    return out


class _Gates:
    """§17.2400 — each static gate of `engine_findings` runs on its own, through the gate registry's runner
    (`assist_gates.run_gate`: logged with its traceback, counted, shown on /health): one gate's exception no longer
    drops the other ~45. And a crashed gate never reads as clean -- it FAILS CLOSED: the draft is refused with a
    finding that names the gate, so it cannot reach the sandbox (and `done`) unchecked. Live precedent §17.1873: a
    RecursionError in one heuristic, `engine_source_gate_error ... every §17.1749+ check skipped`, two attempts sent
    to the sandbox unchecked."""

    def __init__(self, node_key: str):
        self.node_key = node_key
        self.crashed: list[str] = []

    def _record(self, name: str) -> None:
        from app.modules import assist_gates
        err = (assist_gates.gate_health()["crashed"].get(f"engine.{name}") or {}).get("last_error") or "?"
        logger.error("engine_gate_crashed gate=%s node=%s err=%s -- the draft is held (fails closed)",
                     name, self.node_key, err)
        msg = (f"the engine's own check `{name}` crashed on this draft ({err[:200]}) -- the draft cannot pass "
               f"until every check has read it (the operator is told: it is a defect in the engine, §17.2400). If "
               f"the draft can say the same more plainly where that check reads (a name rebound from itself, a "
               f"deep chain of helpers), write it so")
        if msg not in self.crashed:
            self.crashed.append(msg)

    def run(self, fn, *args, default=None, **kwargs):
        from app.modules import assist_gates
        name = getattr(fn, "__name__", "gate")
        miss = object()
        got = assist_gates.run_gate(f"engine.{name}", fn, *args, default=miss, **kwargs)
        if got is miss:
            self._record(name)
            return [] if default is None else default
        return got

    async def run_async(self, name: str, fn, *args):
        from app.modules import assist_gates
        miss = object()
        got = await assist_gates.run_gate_async(f"engine.{name}", fn, *args, default=miss)
        if got is miss:
            self._record(name)
            return []
        return got


def _static_findings(g: _Gates, output: str, rows: list[dict], me: dict, node_key: str, tables: dict,
                     prior: dict | None, cfg) -> tuple[list[str], list[str]]:
    """§17.2400 — every pure gate of `engine_findings`, in its order, each through `g` (isolated, fails closed); run
    off the event loop (`asyncio.to_thread`), since the battery is ~1 s of CPU on a large draft. Returns (the
    findings before the linters, the findings after them)."""
    from app.modules import engine_schema
    from app.modules.engine_contracts import (
        append_only_tables,
        async_def_for_a_context,
        awaited_result_calls,
        deletes_in_tests,
        dropped_module_tests,
        dropped_tests,
        fake_attrs_missing,
        fake_sessions,
        helpers_taken_as_fixtures,
        hollowed_tests,
        import_bound_patches,
        internal_fakes,
        made_up_parent_ids,
        missing_module_attrs,
        narrow_rows,
        null_inserts,
        own_helper_calls,
        raw_dict_binds,
        redefined_test_names,
        responses_without_a_request,
        returned_compares,
        runs_secrets_for_real,
        stdlib_attrs,
        swallowing_exits,
        unawaited_session_calls,
        uncommitted_parents,
        undefined_names,
        undefined_test_names,
        unknown_patch_targets,
        unknown_result_attributes,
        unreturned_reads,
        views_fail_without_secrets,
        wrong_fakes,
        wrong_result_uses,
        wrong_secret_mocks,
    )
    from app.sandbox.engine_tests import files_of
    # §17.1872 — only a FINISHED step's output is a sibling's code: a failed step keeps its last draft in
    # `output_text`, and that draft is not what the sandbox runs (`current_sources` takes done rows). Live (5b4880c0
    # T5U2 a4, 2026-10-30): the audit writer was cited as "(step T5U1)" -- T5U1 had failed three times -- and a
    # failed draft defining a name the finished module lacks would have made the name look present. Planned-but-
    # unwritten steps still count for what they will write (`imports_an_unwritten_sibling`, `writes_a_siblings_module`).
    _all_others = [dict(r) for r in rows if r["node_key"] != node_key]
    _others = [r for r in _all_others if r.get("status") in (None, "done")]      # None: a synthetic row
    others = [str(r["output_text"] or "") for r in _others]
    texts = [" ".join(str(r[k] or "") for k in ("title", "description", "prompt_template")
                      + (("output_text",) if r["node_key"] != node_key and r.get("status") in (None, "done") else ()))
             for r in rows if writes_code(r)]                                       # §17.1993
    mods, names = g.run(job_own_code, texts, default=(set(), set()))
    found = g.run(unresolved_refs, output, mods, names)
    # §17.1816 — a module this output rewrites is checked against what the output now defines, not against the
    # earlier job's version of it. Live (5b4880c0 T2, rewriting `paper_order_executor` in place): its tests' calls to
    # its own new `execute_order(db=…, client=…)` were refused as "has no parameter `db` (it takes approval)" -- the
    # signature of the file being replaced.
    mine = _written_modules(output)
    _defs_rows = [r for r in _others if not (is_carried(r) and step_module(r) in mine)]
    if len(_defs_rows) != len(_others):
        _defs_rows.append({**me, "output_text": output})
    _defs = g.run(sibling_definitions, _defs_rows, default={})
    # §17.2008 — and so is a module of THIS job the output edits in place: live (69fe61c4 NOKEY2, 2026-11-24) four
    # attempts' tests of the new `_load_spy`/`_spy_missing` were refused as "`paper_wire_engine_entry_module` (step
    # NOKEY) has no `_load_spy`" -- NOKEY's file, the one being replaced; only a carried row was set aside above.
    _defs.update({m: d for m, d in g.run(sibling_definitions, [{**me, "output_text": output}], default={}).items()
                  if m in mine})
    _fks = g.run(engine_schema.foreign_keys_in_code, others, default={})
    _rules = g.run(engine_schema.column_rules_in_code, others, default={})
    found += g.run(sibling_refs, output, _defs, fks=_fks, rules=_rules)                              # §17.1866
    found += g.run(imports_an_unwritten_sibling, output, _all_others, _defs)
    found += g.run(replaces_an_engine_module, output, me)
    found += g.run(writes_a_siblings_module, output, me, _all_others)
    found += g.run(calls_itself_another_module, output, me, _all_others)                             # §17.1993
    jobs_own = g.run(engine_schema.tables_in_code, others, default={})
    for k, v in jobs_own.items():
        have = tables.get(k)
        tables[k] = v if have is None or v is None else have | v
    found += g.run(engine_schema.unknown_schema_refs, output, tables, set(jobs_own), _fks,
                   users=g.run(table_users, _others, default={}), using=g.run(output_uses, output, default=set()))
    found += g.run(migration_refs, output, g.run(revisions_in_code, others, default=set()))
    found += g.run(placeholder_refs, output)
    found += g.run(answers_read_where_asked, output)
    found += g.run(misnamed_required_tests, output, " ".join(str(me.get(k) or "") for k in ("title", "prompt_template")))
    found += g.run(static_file_findings, output, me)                                                 # §17.1985b
    # §17.1864 — a retry keeps every test its earlier attempts wrote
    if prior is not None:
        found += g.run(dropped_tests, output, prior)
        # §17.1992 — and a step that edits a module in place keeps the tests that module's file already holds
        _mt = g.run(module_tests, rows, {**me, "tool_config": cfg}, default={})
        found += g.run(dropped_module_tests, output, _mt, {n for ns in prior.values() for n in ns})
        # §17.2405 — and keeps every held test RUNNING: no skip / xfail mark, no skip call, its assertions kept
        found += g.run(hollowed_tests, output, {n for ns in prior.values() for n in ns} | set(_mt.get("tests") or ()),
                       files_of({"output_text": _mt["source"]}) if _mt.get("source") else None)
    fs = files_of({**me, "output_text": output})              # §17.2400 extracted once, a fresh copy per gate
    _cur = {m: c for m, (_p, c, _k) in g.run(current_sources, _others, default={}).items()}
    _own = _written_modules(output) | ({step_module(me)} - {""})
    # §17.1836 — its tests do not stand in for a finished module that never leaves the engine
    found += g.run(internal_fakes, dict(fs), _cur, _own, fks=_fks)                                  # §17.1853 parents
    # §17.1856 — and a patch target names what the module has
    found += g.run(unknown_patch_targets, dict(fs), _cur, _own)
    # §17.1857 — a test mocks the secret a module reads; §17.1858 — and never writes a child row with a made-up id
    found += g.run(runs_secrets_for_real, dict(fs), _cur, _own)
    # §17.2003 — a view that reaches a secret answers without it, through the engine's own modules too (a lab view
    # calls the lab's earlier modules, as the dashboard calls `get_spy_benchmark`)
    found += g.run(views_fail_without_secrets, dict(fs), {**engine_module_sources(), **_cur}, _own)
    # §17.1863 — and a `values_for` stand-in returns each secret by its own name
    found += g.run(wrong_secret_mocks, dict(fs), _cur, _own)
    found += g.run(made_up_parent_ids, dict(fs), _cur, _fks)
    # §17.1866 — a parent row inserted in the test's session is committed before a writer with its own session;
    # §17.1867 — a fake does what the module does with it
    found += g.run(uncommitted_parents, dict(fs), _cur, _fks)
    found += g.run(wrong_fakes, dict(fs), _cur, _own)
    found += g.run(importers_left_without, dict(fs), g.run(current_sources, _others, default={}))   # §17.1931
    found += g.run(entry_leaves_out, dict(fs), me)                                                   # §17.2000
    after: list[str] = []
    after += g.run(unknown_result_attributes, dict(fs), _cur)                                        # §17.1870
    # §17.1876 — a result is used as what its annotation says it is; every name a test uses is bound
    after += g.run(wrong_result_uses, dict(fs), _cur)
    after += g.run(undefined_test_names, dict(fs), _cur)
    # §17.1884 — a session call is awaited; a patch lands where the caller looks the name up
    after += g.run(unawaited_session_calls, dict(fs))
    after += g.run(awaited_result_calls, dict(fs))                                                   # §17.1887
    after += g.run(import_bound_patches, dict(fs), _cur)
    # §17.1889 — an exit that swallows; a returned compare / literal read against the test's values; narrow rows
    after += g.run(swallowing_exits, dict(fs))
    after += g.run(helpers_taken_as_fixtures, dict(fs))                                              # §17.1943
    after += g.run(fake_attrs_missing, dict(fs))                                                     # §17.1946
    after += g.run(redefined_test_names, dict(fs))                                                   # §17.1951
    after += g.run(returned_compares, dict(fs), _cur)
    after += g.run(narrow_rows, dict(fs), _cur)
    after += g.run(fake_sessions, dict(fs), _cur)                                                    # §17.1892
    after += g.run(own_helper_calls, dict(fs))                                                       # §17.1894
    after += g.run(missing_module_attrs, dict(fs), _cur)                                             # §17.1901
    after += g.run(async_def_for_a_context, dict(fs), _cur)                                          # §17.1901
    after += g.run(stdlib_attrs, dict(fs))                                                           # §17.1897
    after += g.run(undefined_names, dict(fs))                                                        # §17.1918
    after += g.run(null_inserts, dict(fs), _fks, _rules)                                             # §17.1895
    # §17.1872 — a fake `httpx.Response` the module calls `raise_for_status()` on carries its request
    after += g.run(responses_without_a_request, dict(fs), _cur)
    # §17.1850 — and it reads only keys a finished function returns
    after += g.run(unreturned_reads, dict(fs), _cur)
    # §17.1841 — nor delete from the job's own tables
    after += g.run(raw_dict_binds, dict(fs))                                                         # §17.1843
    after += g.run(deletes_in_tests, dict(fs), set(g.run(append_only_tables, others, default=set())) & set(jobs_own))
    return found, after


async def engine_findings(db, job_id: str, node_key: str, output: str, inherited: list[dict] | None = None, *,
                          _base: bool = False) -> list[str]:
    """Every §17.1749–1760 refusal for one CodeGen output written for the engine. §17.1991 — less what the engine's
    own copy of the file already has (`split_inherited`): those go to `inherited` when given, never refused.
    §17.2400 — the database is read first; the pure gates then run off the event loop, each isolated, and a gate
    that crashes refuses the draft by name (fails closed) instead of silently skipping every check."""
    import asyncio

    from sqlalchemy import text

    from app.modules import engine_schema
    from app.sandbox.engine_tests import files_of
    rows = await code_rows(db, job_id)                  # §17.1811
    me = next((dict(r) for r in rows if r["node_key"] == node_key), {"node_key": node_key})
    tables = dict(await engine_schema.live_tables(db))                                     # §17.1990
    prior, cfg = None, None
    if me.get("node_id"):                       # the row's own id (`code_rows`); a fake row without one: no history
        from app.modules.execution_agent import prior_tests
        prior = await prior_tests(db, job_id, str(me["node_id"]))
        cfg = (await db.execute(text("SELECT tool_config FROM dag_nodes WHERE id = CAST(:n AS uuid)"),
                                {"n": str(me["node_id"])})).scalar()
    g = _Gates(node_key)
    found, after = await asyncio.to_thread(_static_findings, g, output, rows, me, node_key, tables, prior, cfg)
    fs = files_of({**me, "output_text": output})

    async def _lint() -> list[str]:
        return await lint_findings(dict(fs))                                               # §17.1936

    async def _audit() -> list[str]:
        return await tool_audit_findings(dict(fs))                                         # §17.1939

    found += await g.run_async("lint_findings", _lint)
    found += await g.run_async("tool_audit_findings", _audit)
    found += after
    found = without_repeated_names(found)                                             # §17.1939
    found += g.crashed                                                                # §17.2400 fails closed
    if _base:
        return found
    found, theirs = await split_inherited(db, job_id, node_key, output, found,
                                          [dict(r) for r in rows if r["node_key"] != node_key], me)   # §17.1991
    if inherited is not None:
        inherited.extend(theirs)
    return found


def answers_read_where_asked(output: str) -> list[str]:
    """§17.1784 — an answer read in the same function that just opened the question. Live (job f00ea97f T16):
    `job_id = await open_decision_job(…)` then `answer = await answer_of(db, job_id, "approve_proposal")` on the next
    line -- None every time (nobody has answered), so every proposal came back "rejected"; the @answer_handler, where
    the answer actually arrives, only logged. The first lab's T14 did the same with the decision pause."""
    found: list[str] = []
    for lang, code in extract_code_blocks(output or ""):
        if lang not in PYTHON_LANGS:
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            opened: set[str] = set()
            for n in ast.walk(fn):
                if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                    call = n.value.value if isinstance(n.value, ast.Await) else n.value
                    if isinstance(call, ast.Call) and getattr(call.func, "id", getattr(call.func, "attr", "")) == "open_decision_job":
                        opened.add(n.targets[0].id)
            if not opened:
                continue
            for n in ast.walk(fn):
                if (isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) == "answer_of"
                        and any(isinstance(a, ast.Name) and a.id in opened for a in n.args)):
                    found.append(f"`{fn.name}` reads `answer_of(…)` for the decision job it has just opened: nobody "
                                 "has answered yet, so it is always None. Return once the decisions are open; act on "
                                 "the answer in the `@answer_handler` (`on_answer=`), which the engine calls when the "
                                 "operator answers -- that is where an approved order is executed")
                    break
    return found


async def adopt_imported_siblings(db, job_id: str, node_key: str, output: str) -> list[str]:
    """§17.1788 — a step that imports another step's module stands on that step. Live (job f00ea97f T20 "walk-forward
    backtester", ~20 attempts): it used T21's `paper_spy_benchmark_tracker` (prices, the SPY benchmark) and T22's
    metrics, but stood on neither -- so neither the step nor its verifier was ever shown them (a verdict said the SPY
    module "is not among the provided upstream blocks"), and T22 was not even written. The dependency is the step's own
    code's; it is added (never one that would close a cycle), so the next attempt -- and its verifier -- see the module,
    and a step waiting on an unwritten one waits for it. Returns the node keys added."""
    from sqlalchemy import text as _t
    rows = [dict(r) for r in (await db.execute(_t(
        "SELECT node_key, title, description, prompt_template, output_text, depends_on FROM dag_nodes "
        "WHERE job_id = :j ORDER BY execution_order, node_key"), {"j": job_id})).mappings().all()]
    me = next((r for r in rows if r["node_key"] == node_key), None)
    if not me:
        return []
    # §17.2075 — in plan order: a module two steps name (a step and its fix step, `T4` / `T4U1`) is owned by the
    # later one, as `code_rows` keeps the last writer -- in heap order the owner, and the dependency added, was either
    owner = {step_module(r): r["node_key"] for r in rows if r["node_key"] != node_key and step_module(r)}
    deps = {r["node_key"]: [str(d) for d in (r["depends_on"] or [])] for r in rows}
    wanted: list[str] = []
    for lang, code in extract_code_blocks(output or ""):
        if lang not in PYTHON_LANGS:
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            mods = ([n.module] if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module else
                    [a.name for a in n.names] if isinstance(n, ast.Import) else [])
            for m in mods:
                k = owner.get(m.split(".")[-1])
                if k and m not in module_index() and k not in wanted:
                    wanted.append(k)

    def upstream(key: str) -> set[str]:
        seen: set[str] = set()
        todo = list(deps.get(key, []))
        while todo:
            x = todo.pop()
            if x not in seen:
                seen.add(x)
                todo.extend(deps.get(x, []))
        return seen

    mine = upstream(node_key)
    add = [k for k in wanted if k not in mine and node_key not in upstream(k)]
    if not add:
        return []
    await db.execute(_t("UPDATE dag_nodes SET depends_on = depends_on || CAST(:add AS text[]), updated_at = NOW() "
                        "WHERE job_id = :j AND node_key = :k"), {"add": add, "j": job_id, "k": node_key})
    await db.commit()
    return add


# ── §17.1991 — a defect the engine's own copy already has is not the step's ─────────────────────────────────────

#: a finding located at a line of an engine module: "`app/modules/x.py:80` calls `f(…)` is missing …"
_FINDING_AT_RE = re.compile(r"^`(app/modules/[a-z_][a-z0-9_]*\.py):(\d+)`\s*(.*)$", re.S)


def _finding_text(msg: str) -> str:
    """A finding's words without its line numbers: the same defect wherever the step's edit moved its line."""
    return re.sub(r"(\.py):\d+|\bline \d+", lambda m: f"{m.group(1)}:N" if m.group(1) else "line N", " ".join(msg.split()))


def engine_copy(rows: list[dict], path: str) -> tuple[str, str] | None:
    """§17.1991 — (code, holder) of the copy of an engine module the ENGINE holds, when that copy is the file a step
    edits: one no step of the job (or of a job it builds on) wrote -- the engine's own, as merged (§17.1985b; holder
    "") -- or one delivered and not rewritten since, as reviewed into the engine (§17.1988b; holder the step that
    wrote it, `<job>:<key>`). None for a module the job holds undelivered (its defects are still the job's) or one
    the engine does not have."""
    m = re.fullmatch(r"app/modules/([a-z_][a-z0-9_]*)\.py", path or "")
    own = ENGINE_PKG / "modules" / f"{m.group(1)}.py" if m else None
    if own is None or not own.is_file():
        return None
    cur = current_sources(rows).get(m.group(1))
    if cur is None:
        return own.read_text(encoding="utf-8"), ""
    seen = reviewed_copy(rows, m.group(1), cur)
    return (seen[1], cur[2]) if seen is not cur and cur[0] == path else None


def _base_block(path: str, code: str) -> str:
    """The engine's copy as an output of its own (its header first), for the same gates to read."""
    body = code.lstrip("\n")
    head = "" if _header_path(body) == path else f"# {path}\n"
    return f"```python\n{head}{body}\n```\n"


def inherited_candidates(found: list[str], output: str, rows: list[dict], me: dict | None = None) -> dict[str, dict]:
    """§17.1991 — the findings that may be inherited, by path: located at a line of an engine module whose copy the
    engine holds (`engine_copy`), the line's text unchanged from that copy, and written no more often than that copy
    has it (a step that writes the same bad line again in its own new code owns the new one).
    path -> {"code", "holder", "items": [(index, line number, line text, message)]}.
    Never for a module this job delivered (holder one of its own steps: its defects are its own), nor for a step
    that FIXES the module (`me` leads with "Fix <module>", as every fix step the engine or the operator adds does):
    live (5b4880c0 FEX1, 2026-11-22) the operator's fix of this very route -- a draft that kept the line must stay
    refused for it."""
    from app.sandbox.engine_tests import files_of
    mine = files_of({"node_key": "", "output_text": output})
    fixing = {(m.group(2) if (m := _FIX_LEAD_RE.match(str((me or {}).get(k) or ""))) else "")
              for k in ("title", "prompt_template")} - {""}
    out: dict[str, dict | None] = {}
    for i, f in enumerate(found):
        m = _FINDING_AT_RE.match(f)
        if not m or m.group(1) not in mine:
            continue
        lines, n = mine[m.group(1)].splitlines(), int(m.group(2))
        line = lines[n - 1].strip() if 0 < n <= len(lines) else ""
        if not line:
            continue
        if m.group(1) not in out:
            base = engine_copy(rows, m.group(1)) if Path(m.group(1)).stem not in fixing else None
            ok = base and (not base[1] or ":" in base[1])          # the engine's own, or a job this one builds on
            out[m.group(1)] = {"code": base[0], "holder": base[1], "items": []} if ok else None
        if (c := out[m.group(1)]) is None:
            continue
        held = [x.strip() for x in c["code"].splitlines()]
        if 0 < sum(x.strip() == line for x in lines) <= held.count(line):
            c["items"].append((i, n, line, m.group(3)))
    return {p: c for p, c in out.items() if c and c["items"]}


def inherited_of(path: str, cand: dict, base_found: list[str]) -> set[int]:
    """§17.1991 — the candidates whose finding the same gates also make on the engine's copy, at a line of the same
    text: that defect is the copy's, not the step's."""
    blines = _base_block(path, cand["code"]).split("\n")[1:]
    seen: set[tuple[str, str]] = set()
    for f in base_found:
        m = _FINDING_AT_RE.match(f)
        if m and m.group(1) == path and 0 < int(m.group(2)) <= len(blines):
            seen.add((blines[int(m.group(2)) - 1].strip(), _finding_text(m.group(3))))
    return {i for i, _n, line, msg in cand["items"] if (line, _finding_text(msg)) in seen}


async def line_owner(db, job_id: str, path: str, line: str, holder: str = "") -> dict:
    """§17.1991 — the job and step whose finished copy of `path` holds `line` (its latest such writer), and the
    later steps of that job that have changed the file since (a fix not delivered yet). `holder`: the step
    `engine_copy` named, when the job builds on the owner."""
    from sqlalchemy import text

    from app.sandbox.engine_tests import files_of
    if ":" in holder:
        return {"job": holder.split(":", 1)[0], "owner_step": holder.split(":", 1)[1], "changed_by": []}
    rows = (await db.execute(text(
        "SELECT job_id::text AS job, node_key, output_text FROM dag_nodes WHERE status = 'done' "
        "AND (tool IS NULL OR lower(tool) = 'codegen') "                  # §17.2404 only steps that write code
        "AND job_id::text <> :j AND strpos(output_text, :h) > 0 ORDER BY completed_at DESC NULLS LAST LIMIT 50"),
        {"j": str(job_id), "h": f"# {path}"})).mappings().all()
    later: dict[str, list[str]] = {}
    for r in rows:
        code = files_of(dict(r)).get(path)
        if code is None:
            continue
        if line in (x.strip() for x in code.splitlines()):
            return {"job": r["job"][:8], "owner_step": r["node_key"], "changed_by": later.get(r["job"], [])}
        later.setdefault(r["job"], []).append(r["node_key"])
    return {"job": "", "owner_step": "", "changed_by": []}


async def split_inherited(db, job_id: str, node_key: str, output: str, found: list[str],
                          rows: list[dict], me: dict | None = None) -> tuple[list[str], list[dict]]:
    """§17.1991 — (the step's own findings, the inherited ones). A finding at a line the step only KEPT from the
    engine's copy of the module it edits -- the line unchanged, and the same gates making the same finding on that
    copy -- is the copy's defect: never refused (it cost the step every attempt, and the step cannot know the fix),
    told to the step as not its own, and surfaced to the operator against the job that owns the line.
    Live (69fe61c4 T8 "Add dashboard route", 2026-11-21): extending the lab's merged router, 11 of its 16 refusals
    carried `paper_wire_engine_entry_module.py:<n>` calls `run_execution_entry_point(…)` is missing required
    argument(s) `db`, `operator_id`, `timestamp` -- 5b4880c0:T9's POST /execution route (#1161), kept as it was."""
    gone: set[int] = set()
    theirs: list[dict] = []
    owners: dict[tuple[str, str, str], dict] = {}        # §17.2404 one owner lookup per line, not per finding
    for path, cand in inherited_candidates(found, output, rows, me).items():
        base_found = await engine_findings(db, job_id, node_key, _base_block(path, cand["code"]), _base=True)
        for i, n, line, msg in cand["items"]:
            if i in inherited_of(path, cand, base_found):
                gone.add(i)
                key = (path, line, cand["holder"])
                if key not in owners:
                    owners[key] = await line_owner(db, job_id, path, line, cand["holder"])
                theirs.append({"path": path, "line_no": n, "line": line, "finding": msg, "step": node_key,
                               **owners[key]})
    if theirs:
        logger.warning("engine_inherited_findings job=%s node=%s %s", job_id, node_key,
                       [(t["path"], t["line_no"], t["job"], t["owner_step"]) for t in theirs])
    return [f for i, f in enumerate(found) if i not in gone], theirs


def _owned_by(t: dict) -> str:
    return f"owned by job {t['job']} step {t['owner_step']}" if t.get("job") else "the engine's own"


def inherited_note(inherited: list[dict]) -> str:
    """§17.1991 — what the step is told of the inherited findings: not its own; keep the line. The finding's own
    words stay out: a refusal's kinds are read from its text (`switch_code_model`), and this is none of its own."""
    if not inherited:
        return ""
    return ("\nNot yours (§17.1991) -- these lines are pre-existing in the engine's own copy of the file this step "
            "edits, with a defect the step is not refused for (the operator is told). Keep each exactly as it is: do "
            "not fix it, copy it into new code, or work around it:\n"
            + "\n".join(f"    `{t['path']}` line {t['line_no']}: `{t['line'][:120]}` ({_owned_by(t)})"
                        for t in inherited))


async def surface_inherited(job_id: str, inherited: list[dict]) -> int:
    """§17.1991 — each inherited finding as an operator alert against the job that owns the line. That job delivered
    the line into the engine's tree, so its fix is a change to that job and a re-delivery -- the operator's call,
    never a step the engine slips into another job (the engine's fix steps, §17.1831, go into the job that is
    running); and here the fix needs a value only the operator has (which operator id the route runs as). One alert
    per line and finding (deduplicated). Returns how many were emitted."""
    import hashlib

    from app.observability import alerts
    n = 0
    for t in inherited:
        key = hashlib.sha1(f"{t['path']}|{t['line']}|{_finding_text(t['finding'])}".encode(),  # §17.3326 — alert dedup key
                           usedforsecurity=False).hexdigest()[:16]
        since = f"; changed since by {', '.join(t['changed_by'])}, not delivered yet" if t.get("changed_by") else ""
        res = await alerts.emit(
            kind="engine_code.inherited_defect", severity="warning",
            message=(f"`{t['path']}` line `{t['line'][:160]}` ({_owned_by(t)}{since}): {t['finding'][:400]} -- step "
                     f"{t['step']} of job {str(job_id)[:8]} only keeps that line and is not refused for it; fix it in "
                     "the owning job and deliver"),
            payload={**t, "job_id": str(job_id)}, dedup_key=f"inherited:{key}")
        n += bool(res.get("emitted"))
    return n


def unresolved_reason(findings: list[str], inherited: list[dict] | None = None) -> str:
    """The refusal the next attempt is drafted from (W.1 retry loop). §17.1991 — and what is not its own."""
    return ("§17.1749 this step writes code for the engine itself, and it reaches for things the engine does not have:\n"
            + "\n".join(f"  - {f}" for f in findings)
            + "\nUse the modules, functions and settings listed in \"The engine's own code\" above, or a module this "
              "job's own steps write. Do not guess a name, and do not hide a guessed import behind try/except."
            + inherited_note(inherited or []))


# ── the block a CodeGen step is shown ────────────────────────────────────────

_STOP = frozenset({
    "implement", "python", "module", "with", "that", "this", "from", "into", "each", "every", "should", "must",
    "returns", "return", "function", "functions", "code", "step", "engine", "engine's", "scaffold", "using", "use",
    "the", "and", "for", "data", "when", "then", "only", "never", "make", "write", "build", "create", "add",
})

#: what every engine change touches, whatever its subject
_CORE = ("app.config", "app.database", "app.modules.runner_secrets", "app.utils.http_clients", "app.model_router")

CONVENTIONS = (
    "- Package `app`. Settings: `from app.config import settings`; field names are lower-case (listed below).\n"
    "- Database: async SQLAlchemy -- `from app.database import async_session` and `from sqlalchemy import text`; "
    "`async with async_session() as db: await db.execute(text(...), {...})`. A new table is an Alembic revision "
    "under `alembic/versions/`, never `CREATE TABLE` at runtime, and never psycopg2.\n"
    "- I/O is async: `httpx.AsyncClient` (not `requests`), `websockets` (not `websocket`); a blocking library runs "
    "in `run_in_executor`.\n"
    "- Logging: `logger = logging.getLogger(\"scaffold\")` (stdlib logging, not print, not structlog).\n"
    "- Secrets: held by the engine, read with `app.modules.runner_secrets.values_for(db, [NAMES])`; never logged, "
    "never put in a prompt, never read from the environment.\n"
    "- A value the code must not change (a fixed URL) is a module constant, not an environment lookup.\n"
    "- A value only the operator has (a contact e-mail an API requires, an account id) is read when the code runs "
    "with `await values_for(db, [\"UPPER_SNAKE_NAME\"])`; the operator stores it on the Machines page → Secrets; the "
    "code refuses to run while it is missing, and never ships a sample (`…@example.com`).\n"
    "- A new module never takes the name of an engine module listed in the layout below; name it for what it is.\n"
    "- The step is RUN before it passes (§17.1765): its tests, or an import of its module, against the engine with "
    "this job's finished modules, in a sandbox with no network and no secrets. `async_session` there is a fresh "
    "scratch database with the engine's schema and this job's migrations (§17.1783): test SQL against it (insert "
    "rows, call the code, read the result) rather than a fake session that ignores the query; mock HTTP clients and "
    "model calls. The tests must pass there.")


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9]{3,}", (text or "").lower()) if w not in _STOP}


#: §17.2097 — a core module's lifecycle and runtime-override hooks: the engine calls these at startup/shutdown
#: (`init_clients`, `close_clients`, `rebuild_client`, `close_client`) or through `app.modules.model_overrides`
#: (`set_runtime_model`, `clear_runtime_provider`, ...), never a step's code -- a step that closes the shared HTTP
#: clients or swaps a role's model in-process breaks the running engine. Left out of the block by name shape, so a
#: new hook of the same shape stays out without anyone listing it.
_HOOK_RE = re.compile(r"^(?:clear|close|init|rebuild|reset)_|^(?:set|clear)_runtime_")


def _for_a_step(sig: str) -> bool:
    """A listed signature (`def x(...)`, `async def x(...)`, `class X`) a step may call: not a lifecycle hook."""
    name = re.sub(r"^(?:async\s+)?(?:def|class)\s+", "", sig).split("(", 1)[0]
    return not _HOOK_RE.match(name)


def _render_module(mod: str, max_defs: int = 14) -> str:
    info = module_index().get(mod)
    if not info:
        return ""
    public = [d for d in info["public"] if _for_a_step(d)]
    defs = public[:max_defs]
    more = len(public) - len(defs)
    vals = info.get("values") or []
    return (f"`{mod}` -- {info['doc'] or '(no docstring)'}\n"
            + (f"    names: {', '.join(vals[:12])}{' …' if len(vals) > 12 else ''}\n" if vals else "")
            + "".join(f"    {d}\n" for d in defs)
            + (f"    … {more} more\n" if more > 0 else ""))


# ── §17.1754 the engine's capabilities, named ────────────────────────────────
#
# Live (job 2772acae T14 "Implement approve-before-run step", brief: "reusing the engine's existing approve-before-run
# pattern"): refused (§17.1749) for guessing `app.modules.runner_approve`, the next draft fell back to
# `input("enter 'y' to approve")` -- a terminal prompt in a server process -- and passed. Nothing told it where approval
# lives, and ranking modules by shared words had shown the VPN `kill_switch` (dropped, §17.1749). So: a curated list.
# A step whose text names a capability is shown what implements it, with signatures read from the source; a name here
# that stops existing fails tests/test_codegen_for_the_engine_reads_the_engine.py, so the list cannot rot silently.

CAPABILITIES: tuple[dict, ...] = (
    {"name": "operator approval (approve-before-run)",
     "when": r"approv|approve-before-run|sign[- ]?off|operator (?:decides|decision|confirms)|human[- ]in[- ]the[- ]loop",
     # §17.1764 — live (T14): the code parked the decision itself and read the answer on the next line, before
     # anyone could give one; code asks through `operator_ask`, which opens a job the executor parks on
     "how": "Code asks the operator through `app.modules.operator_ask` -- never input(), a loop that waits, or "
            "decision_pause directly (that is the executor's). Build one `decision(key, question, detail, "
            "payload={...})` per item (options default to Approve / Reject), then `job_id = await "
            "open_decision_job(db, title=…, decisions=[…], on_answer=\"app.modules.<module>:<fn>\")`; it returns at "
            "once. The operator answers each in the UI. `fn` is `@answer_handler async def fn(job_id, node_key, "
            "answer, payload)`, called as each answer is recorded, with `answer = {\"choice\", \"note\", "
            "\"approved\"}`: THE HANDLER IS WHERE THE APPROVED WORK HAPPENS (an approved order is placed there, "
            "with what it needs carried in `payload`); act only when `answer[\"approved\"]` is True. The function "
            "that opens the decisions returns at once and never reads the answer itself (§17.1784: it does not exist "
            "yet). `await answer_of(db, job_id, key)` is for a later, separate read (None while open).",
     "names": {"app.modules.operator_ask": ["decision", "open_decision_job", "answer_handler", "answer_of"]}},
    {"name": "secrets the engine holds",
     "when": r"secret|api[ _-]?key|credential|broker key|password|token",
     "how": "Keys are held encrypted by the engine; `values_for(db, [NAMES])` is the only plaintext path. Never log a "
            "value, put it in a prompt or an output, or read it from the environment. Names are UPPER_SNAKE.",
     "names": {"app.modules.runner_secrets": ["values_for", "set_secret", "names"]}},
    {"name": "web search and news (SearXNG)",
     "when": r"searxng|\bnews\b|web search|search the web|headlines",
     "how": "`search_searxng(query)` runs one query through the engine's SearXNG with its relevance gate and returns "
            "result dicts; `get_searxng_client()` is the shared async client for anything else.",
     "names": {"app.modules.gt_extractor": ["search_searxng", "quick_research"],
               "app.utils.http_clients": ["get_searxng_client"]}},
    {"name": "model calls",
     "when": r"\bllm\b|language model|model_router|propos(?:e|al)|rationale|summari[sz]",
     "how": "Call by ROLE (`role=\"model_general\"`, `\"model_coder\"`, …), never a model name; `role` and `model` "
            "cannot both be passed. `generate_json` gives grammar-constrained JSON and returns a tuple: "
            "`parsed, resp = await generate_json(prompt, schema, role=…)` (`parsed` is None on failure); a JSON "
            "array needs `as_array=True`.",
     "names": {"app.model_router": ["generate", "generate_json", "tool_call"]}},
    {"name": "alerts to the operator",
     "when": r"alert|notif|kill[- ]?switch|\bhalt|warn the operator",
     "how": "`emit(kind=…, severity=…, message=…)` reaches every alert sink, honours a per-kind cooldown and never "
            "raises; omit `db` (a passed session is committed).",
     "names": {"app.observability.alerts": ["emit"]}},
    {"name": "recurring work (a schedule)",
     "when": r"schedul|\bcron\b|daily|every day|before (?:the )?market open|recurring|periodic",
     "how": "`get_scheduler()` is the engine's APScheduler (None when scheduling is off). Register with "
            "`add_job(fn, trigger=CronTrigger.from_crontab(...), id=\"<lab_…>\", jobstore=\"memory\", "
            "replace_existing=True, misfire_grace_time=settings.scheduler_misfire_grace_time)`; never an id starting "
            "`schedule_` (reconciled away). There is no general cron API; the hook is added where the engine starts.",
     "names": {"app.scheduler": ["get_scheduler"]}},
    {"name": "tables (a migration)",
     "when": r"schema|\btable|migration|alembic|audit (?:trail|log)",
     "how": "A new table is an Alembic revision in `alembic/versions/NNNN_snake_name.py` (revision = the file stem, "
            "down_revision = the newest revision below), using `op.execute(\"… IF NOT EXISTS …\")`; code reads and "
            "writes with `async_session` + `text`, naming only the columns the migration creates. The engine "
            "connects as the tables' owner, so GRANT/REVOKE cannot make a table append-only: a trigger that raises "
            "on UPDATE and DELETE does. An `sa.Column` object belongs to one table (build shared columns in a "
            "function, never a shared list).",
     "names": {"app.database": []}},
    {"name": "an API route or operator page",
     "when": r"dashboard|operator view|\bui\b|\bpage\b|endpoint|api route|\brouter\b",
     "how": "A route is `router = APIRouter()` in `app/routers/<name>.py`, imported and `include_router`-ed in "
            "app/main.py, guarded by `principal = Depends(get_principal)` + `assert_visible`. A page is a vanilla ES "
            "module `app/ui/static/views/<name>.js` exporting `default function name(container, params, opts)`, "
            "routed in app/ui/static/app.js and listed in nav.js. Run `make openapi-snapshot` after a route change.",
     "names": {"app.authz": ["get_principal", "assert_visible"]}},
)


def _latest_migration() -> str:
    versions = ENGINE_PKG.parent / "alembic" / "versions"
    try:
        files = sorted(p.stem for p in versions.glob("[0-9][0-9][0-9][0-9]_*.py"))
    except OSError:
        return ""
    return files[-1] if files else ""


def capabilities_for(node: dict) -> list[dict]:
    """The capabilities this step's own text names."""
    step = " ".join(str(node.get(k) or "") for k in ("title", "description", "prompt_template"))
    return [c for c in CAPABILITIES if re.search(c["when"], step, re.I)]


def _signature_of(mod: str, name: str) -> str:
    info = module_index().get(mod) or {}
    for sig in info.get("public", []):
        if sig.split("(")[0].split()[-1] == name:
            return sig
    return name if name in info.get("names", ()) else ""


def _render_capability(cap: dict) -> str:
    lines = [f"**{cap['name']}** -- {cap['how']}"]
    if cap["name"].startswith("tables"):
        last = _latest_migration()
        if last:
            lines.append(f"    newest revision: `{last}` (the next one's down_revision)")
    for mod, names in cap["names"].items():
        for n in names:
            sig = _signature_of(mod, n)
            if sig:
                lines.append(f"    `{mod}`: {sig}")
    return "\n".join(lines) + "\n"


#: §17.3020 — words that are rare among settings names but common in step titles ("Implement the news signal
#: client"): rarity among settings alone cannot tell, so the SSO settings (`oidc_client_id`, …) made "client" look rare
_COMMON_TITLE_WORDS = frozenset({"client"})


def matching_settings(want: set[str], rare: int = 3) -> list[str]:
    """The settings fields a step's TITLE names: a word of six letters or more that at most `rare` fields have
    ("reddit" → `reddit_max_posts` …). Matched on the whole step text, or on common words ("order", "stats", "check"),
    every step of job 2772acae was offered unrelated knobs (`node_escalation_order` for "Implement order executor");
    a step that reaches for a setting it was not shown is told the real ones by `unresolved_refs`."""
    from app.config import settings
    fields = list(type(settings).model_fields)
    df: dict[str, int] = {}
    for f in fields:
        for w in set(f.split("_")):
            df[w] = df.get(w, 0) + 1
    return [f for f in fields if any(len(w) >= 6 and df[w] <= rare and w in want and w not in _COMMON_TITLE_WORDS
                                     for w in f.split("_"))][:20]


def subject_modules(text: str, users: dict[str, dict]) -> list[str]:
    """§17.1990 — the engine modules a step's text names: by name (`paper_operator_view`), or by two of its words in
    a row ("the audit trail" -> `paper_audit_trail_writer`, "the SPY benchmark" -> `paper_spy_benchmark_tracker`)."""
    low = (text or "").lower()
    seq = re.findall(r"[a-z0-9]+", low)
    pairs = {f"{a} {b}" for a, b in zip(seq, seq[1:], strict=False)}
    out = []
    for m in sorted(users):
        toks = [t for t in m.split("_") if t and t != "paper" and not t.isdigit()]
        if re.search(rf"(?<![a-z0-9_]){re.escape(m)}(?![a-z0-9_])", low) or \
                any(f"{a} {b}" in pairs for a, b in zip(toks, toks[1:], strict=False)):
            out.append(m)
    return out


def _render_engine_tables(node: dict, live: dict, own: str, job_tables: set[str], brief: str = "",
                          budget: int = 3500) -> str:
    """§17.1990 — the engine tables the step's subject reads and writes, with their live columns. Live (job 69fe61c4
    T8, the lab dashboard): the brief named "the full audit trail" and "the SPY benchmark"; the block showed the
    job's own tables (none -- the job adds no migration) and no engine table, and six drafts invented
    `paper_audit_trail`, `paper_spy_bars`, `paper_spy_daily`. The lab's tables live in the engine's database, made
    by the job that built the lab; the modules that write and read them say which they are."""
    users = engine_table_users()
    text = " ".join(str(node.get(k) or "") for k in ("title", "description", "prompt_template")) + " " + (brief or "")
    mods = ([own] if own in users else []) + [m for m in subject_modules(text, users) if m != own]
    lines, used = [], []
    for m in mods:
        u = users[m]
        w = sorted(t for t in u["writes"] if t in live and t not in job_tables)
        r = sorted(t for t in u["reads"] if t in live and t not in job_tables and t not in w)
        if w or r:
            lines.append(f"    `{m}`" + (f" writes {', '.join(w)}" if w else "") + (" and" if w and r else "")
                         + (f" reads {', '.join(r)}" if r else ""))
            used += [t for t in w + r if t not in used]
        elif m != own and (m.split("_")[0] == own.split("_")[0] or re.search(rf"\b{re.escape(m)}\b", text)):
            # a table-less module only of the step's own family, or named outright ("API key" is not `arr_api_key`)
            fns = [f for f in u["funcs"] if not f.startswith("_")][:4]
            lines.append(f"    `{m}` keeps no table -- what it gives is computed when called"
                         + (f" ({', '.join(fns)})" if fns else ""))
    if not used and not lines:
        return ""
    cols = "".join(f"    {t}: {', '.join(sorted(live[t] or ()))}\n" for t in used)
    out = ("### The engine's tables this step's subject uses (live database -- exact names; read these, never a "
           "table of your own naming)\n" + "\n".join(lines) + "\n" + cols)
    return out if len(out) <= budget else out[:budget].rsplit("\n", 1)[0] + "\n    …\n"


def _render_job_tables(tables: dict, fks: dict | None = None, rules: dict | None = None) -> str:
    """§17.1786 — the job's own tables, exactly as its migration makes them. Live (job f00ea97f T13, T20): the plan's
    text said "filter on publication_time" while the migration made `published_ts`; each attempt followed the text and
    §17.1782 refused it."""
    fks = fks or {}
    rules = rules or {}

    def _rules(t: str) -> str:
        r = rules.get(t) or {}
        bits = ([f"required: {', '.join(r['required'])}"] if r.get("required") else []) + \
               ([f"UNIQUE {u}" for u in r.get("unique", [])]) + \
               ([f"JSON: {', '.join(r['json'])}"] if r.get("json") else []) + \
               ([f"CHECK {c}" for c in r.get("checks", [])])
        return ("\n        " + "; ".join(bits)) if bits else ""
    rows = [f"    {t}: " + ", ".join(f"{col}→{fks[t][col]}" if col in fks.get(t, {}) else col for col in sorted(c))
            + _rules(t) for t, c in sorted(tables.items()) if c]
    if not rows:
        return ""
    return ("### This job's tables (from its migration -- exact names; where this step's text names a table or column "  # noqa: S608 — prompt text, not SQL
            "differently, these win)\n" + "\n".join(rows) + "\n"
            + ("    (`col→table.id` is a foreign key: insert the parent row first -- in tests too, the scratch database "
               "enforces it)\n" if any(fks.values()) else "")
            + ("    (a JSON/JSONB column takes `json.dumps(value)` with `CAST(:p AS json)` / `CAST(:p AS jsonb)` -- its own "
               "type -- through `text()`, never a dict; a CHECK lists the only values a row may hold -- tests use those "
               "values; a `required` column has no default, so every INSERT gives it; the tests of one run share one "
               "scratch database, so each test makes its own UNIQUE values -- a text one from `uuid4().hex`; an id "
               "is never made up: it is the `RETURNING id` of the row the test inserted)\n" if rules else ""))


def _render_job_modules(defs: dict[str, dict], own: str, budget: int = 6000, first: set[str] | None = None) -> str:
    """§17.1796 — the public functions of every module this job has written, with exact signatures, one line each.
    Live (job f00ea97f T25, the integration step over ~20 modules): attempt after attempt guessed
    `ingest_congressional_trades`, `fetch_13f_holdings`, `generate_signals(as_of=…)`; the refusal's "it has" list was
    16 names sorted alphabetically -- in a module of constants, only constants."""
    lines: list[str] = []
    # §17.1851 — the modules the step runs through lead, so the cut at `budget` drops the others. Live (5b4880c0 T6):
    # 21 modules, alphabetical, cut after 18 -- the proposer, the risk module and the signal generator never shown.
    lead = sorted(set(first or ()) & set(defs))
    n_lead = 0                                  # §17.1862 -- the lines the lead modules took: never cut
    for mod in lead + [m for m in sorted(defs) if m not in lead]:
        if mod == own:
            continue
        if mod in lead:
            n_lead = len(lines) + 1
        rk, sk = defs[mod].get("returns") or {}, defs[mod].get("secrets") or {}
        osn = defs[mod].get("own_session") or set()
        cim = defs[mod].get("call_imports") or {}

        def _sec(name: str, *, sk=sk, osn=osn, cim=cim) -> str:              # §17.1863 -- `[secrets: SEC_CONTACT_EMAIL]`; §17.1866 -- `[own session]`
            return ((f" [secrets: {', '.join(sk[name])}]" if sk.get(name) else "") + (" [own session]" if name in osn else "")
                    + (f" [imports at call time: {', '.join(cim[name])}]" if cim.get(name) else ""))      # §17.1875
        sigs = [_shape_signature(f, sh) + (f" -> {rk[f]}" if rk.get(f) else "") + _sec(f)   # §17.1834, §17.1837
                for f, sh in sorted(defs[mod]["funcs"].items()) if not f.startswith("_")]
        for cname, c in sorted((defs[mod].get("classes") or {}).items()):     # §17.1798
            if cname.startswith("_") or cname.endswith(("Error", "Exception")):
                continue
            inner = ", ".join(_shape_signature(m, sh) for m, sh in sorted(c["methods"].items()))
            if c.get("props"):
                inner += ("; " if inner else "") + "read-only: " + ", ".join(c["props"])
            if c["init"]:
                sigs.append(f"class {_shape_signature(cname, c['init'])}" + (f" {{{inner}}}" if inner else "") + _sec(cname))
            elif c["methods"] or c.get("props"):
                sigs.append(f"class {cname}() {{{inner}}}" + _sec(cname))
            elif c["fields"]:
                sigs.append(f"class {cname} {{fields: {', '.join(c['fields'])}}}")
        if sigs:
            lines.append(f"    {mod}: " + "; ".join(sigs))
    if not lines:
        return ""
    head = ("### This job's modules (written -- their public functions, exact signatures; `p:a|b` means `p` takes only "
            "`a` or `b` -- the function refuses the rest; `p: dict` is the kind `p` takes -- a call that hands it a "
            "literal of another kind is refused; `p: dict{k, q: Decimal}` are the keys it reads from `p`, each with "
            "the kind it takes; `p{get()->{json(): dict}}` is what it does with `p` -- a fake must do the same; "
            "`[secrets: A, B]` means the function reads those operator secrets "
            "through `values_for` -- a test patches `values_for` on that module to return `{\"A\": …, \"B\": …}`; "
            "`[own session]` means it opens its own `async_session()` and sees only rows the test has committed -- "
            "`await db.commit()` after inserting the parent rows, before calling it; "
            "`[imports at call time: app.modules.x.f]` means it reaches `f` through `app.modules.x` when called -- "
            "patch it THERE (`patch(\"app.modules.x.f\")`), never on this module, which has no such name; "
            "`-> None` means it returns nothing -- assert on what it did, never on its result; `-> list` / `-> int` is the "
            "kind it returns, `-> {a, b}` its dict's keys; `dict{k|q}` after `json():` names the keys it reads from that "
            "dict -- a fake dict with none of them is refused)\n")
    # §17.1862 — the modules the step runs through are never cut: the budget bounds the rest. Live (5b4880c0 T5):
    # the signatures grew their kinds and the cut at 6000 fell after 13 of 21 -- the step's own targets among the lost.
    n_lead = min(n_lead, len(lines))
    keep = "".join(ln + "\n" for ln in lines[:n_lead])
    rest = "".join(ln + "\n" for ln in lines[n_lead:])
    out = head + keep + rest
    # §17.1876 — the legend is fixed text: the budget bounds the module lines, never the sentence that explains them
    if len(keep) + len(rest) <= budget:
        return out
    room = max(budget - len(keep), 0)
    cut = rest[:room].rsplit("\n", 1)[0] if room else ""
    return head + keep + (cut + "\n" if cut.strip() else "") + "    …\n"


_REQUIRED_TESTS_RE = re.compile(r"\b(tests/test_\w+\.py)\b")


def test_syntax_findings(output: str) -> list[str]:
    """§17.1869 — each Python block headed with a test path that does not compile, as a test-file finding (§17.1859:
    a redraw, not the attempt): "`tests/x.py:555` does not compile: invalid syntax (`async def def test_…`)". Live
    (5b4880c0 T5, 2026-10-30 01:31 UTC): attempt 4's 72-test file had `async def def` on one line; the §17.428 gate
    refused the whole attempt -- the last one -- for a typo the redraw mends in a minute."""
    from app.modules.execution_codegen_gate import check_python_syntax
    blocks = extract_code_blocks(output or "")
    out: list[str] = []
    for f in check_python_syntax(output or ""):
        code = blocks[f.block_index - 1][1] if 0 < f.block_index <= len(blocks) else ""
        path = _header_path(code)
        if not path.startswith("tests/"):
            continue
        if "outside async function" in (f.message or "") and (every := _sync_defs_that_await(code)):
            # §17.1927 — the compiler names the first plain `def` that awaits; the file may have many. Live (5b4880c0
            # API_ALPACA_AUDITF1, 2026-11-05 09:17): 27 tests written `def` with `await` inside, one named per redraw,
            # five mended before the asks ran out -- the attempt, the step's last, refused for the 22 never named
            out.extend(f"`{path}:{ln}` does not compile: 'await' outside async function (`def {name}` awaits) -- make "
                       f"it `async def` with `@pytest.mark.asyncio`; the file must compile" for name, ln in every)
            continue
        out.append(f"`{path}:{f.lineno or 0}` does not compile: {f.message}"
                   + (f" (`{f.text.strip()}`)" if f.text else "") + " -- fix that line; the file must compile")
    return out


def _sync_defs_that_await(code: str) -> list[tuple[str, int]]:
    """§17.1927 — every plain `def` of `code` whose own body awaits (a nested `async def`'s awaits are its own)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    found = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        todo: list[ast.AST] = list(fn.body)
        while todo:
            n = todo.pop()
            if isinstance(n, (ast.Await, ast.AsyncFor, ast.AsyncWith)):
                found.append((fn.name, fn.lineno))
                break
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                todo.extend(ast.iter_child_nodes(n))
    return sorted(found, key=lambda x: x[1])


def syntax_only_in_tests(output: str) -> bool:
    """§17.1869 — whether every block that fails to compile is a test file (then the attempt is not spent on it)."""
    from app.modules.execution_codegen_gate import check_python_syntax
    blocks = extract_code_blocks(output or "")
    found = check_python_syntax(output or "")
    return bool(found) and all(
        _header_path(blocks[f.block_index - 1][1] if 0 < f.block_index <= len(blocks) else "").startswith("tests/")
        for f in found)


def missing_test_file(output: str, step_text: str) -> str | None:
    """§17.1801 — the test file this step's text requires and its output left out (no code block starts with its
    path), or None. Live (job f00ea97f, the entry-point steps of §17.1799): half the attempts dropped the required
    `tests/test_<module>.py` -- in a small step too -- and each drop cost a whole attempt and a verifier call."""
    m = _REQUIRED_TESTS_RE.search(step_text or "")
    if not m:
        return None
    path = m.group(1)
    for _lang, code in extract_code_blocks(output or ""):
        h = _header_path(code)
        # §17.1860 — the exact path (or its bare file name), never a near miss. Live (5b4880c0 T5, the kimi round,
        # 2026-10-29): `# tests/test_test_paper_twelve_modules.py` contained the required name and passed as it
        if h and (h == path or h == path.rsplit("/", 1)[-1]):
            return None
    return path


def _header_path(code: str) -> str:
    """The path a code block's first line declares (`# tests/test_x.py`), or ""."""
    first = code.lstrip().splitlines()[0] if code.strip() else ""
    m = re.match(r"^\s*#\s*((?:[\w.-]+/)*\w+\.py)\b", first)
    return m.group(1) if m else ""


def misnamed_test_file(output: str, step_text: str) -> str | None:
    """§17.1860 — a test block the output wrote at a near miss of the path this step requires (the required file
    itself absent): `tests/test_test_paper_twelve_modules.py` for `tests/test_paper_twelve_modules.py`."""
    m = _REQUIRED_TESTS_RE.search(step_text or "")
    if not m or missing_test_file(output, step_text) is None:
        return None
    want = m.group(1)
    stem = want.rsplit("/", 1)[-1][5:-3]                           # tests/test_<stem>.py
    for _lang, code in extract_code_blocks(output or ""):
        h = _header_path(code)
        base = h.rsplit("/", 1)[-1]
        if h and h != want and base.startswith("test") and base.endswith(".py") \
                and (stem in base or (base[5:-3] and base[5:-3] in stem)):
            return h
    return None


def misnamed_required_tests(output: str, step_text: str) -> list[str]:
    """§17.1860 — the refusal when the required test file is still at a near miss (the §17.1801 ask did not mend
    it): a module-kind finding, so the attempt takes the ordinary refusal."""
    mis = misnamed_test_file(output, step_text)
    if not mis:
        return []
    want = _REQUIRED_TESTS_RE.search(step_text or "").group(1)      # type: ignore[union-attr]
    return [f"This step requires its tests at `{want}` -- that exact path -- and the output wrote `{mis}` instead: "
            f"the block's first line is `# {want}`"]


#: §17.2099 — the most text the engine-code block ever is: `block_for` fits itself under it (`_fit`)
BLOCK_BUDGET = 15000


def block_for(node: dict, siblings: set[str] = frozenset(), budget: int = BLOCK_BUDGET, tables: dict | None = None,
              written: set[str] | None = None, fks: dict | None = None, rules: dict | None = None,
              modules: dict[str, dict] | None = None, first: set[str] | None = None, live: dict | None = None,
              brief: str = "") -> str:
    """What a CodeGen step that extends the engine is shown of the engine (attached after the optimizer, §17.1042).
    `first`: the job modules the step runs through (§17.1851) -- they lead the job-modules list."""
    index = module_index()
    layout: dict[str, list[str]] = {}
    for mod in index:
        head, _, leaf = mod.rpartition(".")
        if head and not leaf.startswith("_"):      # §17.2097 — `_rag_entry`, `sim._measure`: private, never imported
            layout.setdefault(head, []).append(leaf)
    hit_fields = matching_settings(_words(str(node.get("title") or "")))
    # §17.1775 — which file is THIS step's. Live (job f00ea97f): T6's second attempt wrote T4's
    # `paper_audit_trail_writer.py`, and T9's third imported its own `_extract_tickers` from T5's module -- the step
    # was shown its siblings' code and never told which module was its own.
    own = step_module(node, set(siblings))                                                  # §17.1983
    others = sorted(set(siblings) - {own})
    # §17.1787 — only a module that is WRITTEN can be imported; when the caller knows which are, say so
    ready = sorted(set(others) & set(written)) if written is not None else others
    # §17.1990 — a module the engine already has is importable whatever the job's steps say: live (69fe61c4 T8) the
    # dashboard route was told `paper_operator_view.py` -- the lab's view, merged -- was "NOT importable here"
    _engine_has = {m.rsplit(".", 1)[1] for m in index if m.count(".") >= 1}
    later = sorted(set(others) - set(written) - _engine_has) if written is not None else []
    mine = ""
    if own:
        mine = (f"\n**This step writes `app/modules/{own}.py`** (its first line `# app/modules/{own}.py`), and its "
                f"tests in `tests/test_{own}.py`. "
                + (f"The other modules -- {', '.join(f'`{m}.py`' for m in ready[:24])} -- belong to other steps: "
                   "import what they define, never write them or define their names here. " if ready else "")
                + (f"Not written yet, so NOT importable here: {', '.join(f'`{m}.py`' for m in later[:24])}. "
                   if later else "") + "\n")
    parts = [
        "\n\n## The engine's own code (read from the running engine, §17.1749)\n" + mine +
        "This step writes code that becomes part of the scaffold engine. Import only the engine modules and names "
        "listed here (they exist), packages the engine has installed, or the modules this job's own steps write"
        + (f" ({', '.join(sorted(siblings)[:20])})" if siblings else "") + ". A name not listed here does not "
        "exist: do not guess one, and do not hide a guess behind try/except.\n",
        "### Conventions\n" + CONVENTIONS + "\n",
    ]
    if modules:
        jm = _render_job_modules(modules, own, first=first)
        if jm:
            parts.insert(1, jm)
    if live:
        et = _render_engine_tables(node, live, own, set(tables or ()), brief)                # §17.1990
        if et:
            parts.insert(1, et)
    if tables:
        jt = _render_job_tables(tables, fks, rules)
        if jt:
            parts.insert(1, jt)              # near the top: the block is cut at `budget`, the schema must survive
    prior = node.get("prior_tests") or {}
    if isinstance(prior, dict) and any(prior.values()):
        # §17.1864 — the tests the step's earlier attempts wrote: a retry keeps every one (live: 23, 11, 6, 5)
        parts.insert(1, "### Tests your earlier attempts wrote (keep every one, by name -- fix the ones the sandbox "
                        "named, never drop them)\n" + "".join(
                            f"    {path}: {', '.join(names)}\n" for path, names in sorted(prior.items()) if names))
    passing = node.get("prior_passing") or {}
    _mt = node.get("module_tests") or {}
    if isinstance(passing, dict) and _mt.get("inherited"):
        # §17.1992 — the edited module's tests are told apart (`module_tests_block`): they did not pass in a run of this
        # step, and the answer keeps them itself -- the engine puts back only one it drops
        passing = {p: {k: v for k, v in d.items() if not (p == _mt["path"] and k in _mt.get("added", []))}
                   for p, d in passing.items()}
    if isinstance(passing, dict) and any(passing.values()):
        # §17.1891 — the ones that passed are kept as they are: the engine puts them back by name after the draw, so
        # the attempt writes the failing and the new ones, and keeps the helpers the passing ones use
        shown, used = [], 0
        for path, defs in sorted(passing.items()):
            for name, src in defs.items():
                if used + len(src) > 4000:
                    break
                shown.append(f"# {path} -- {name}\n{src}")
                used += len(src)
        parts.insert(2, "### Tests that PASSED in the last run -- kept as written (the engine puts these back by name "
                        "after your answer: do not write them again; write the tests the sandbox named and any new "
                        "ones, and keep the helpers, fixtures and fake classes these use, with the same names and "
                        "behaviour)\n" + "".join(f"    {path}: {', '.join(defs)}\n" for path, defs in sorted(passing.items())))
        if shown:                                            # last: the block is cut at `budget`, and these go first
            passing_tail = "### Some of the kept tests, as they passed (for the helpers they use)\n```python\n" \
                           + "\n\n".join(shown) + "\n```\n"
        else:
            passing_tail = ""
    else:
        passing_tail = ""
    # §17.2099 — the block fits its budget by construction: each engine listing is a piece with a cut rank, and the
    # least relevant go first (`_fit`). Live: a fixed test bound on the real block (9000, then 9500) turned main red
    # twice in 4 days -- the block lists the engine's real public names, so any PR adding one grew it.
    caps = capabilities_for(node)
    named = {m for c in caps for m in c["names"]}            # the core modules this step's own text reaches
    sections: list[tuple[str, list[tuple[str, tuple | None, str]]]] = [("", [(p, None, "")]) for p in parts]
    sections.append(("### Modules every change uses\n", [
        (_render_module(m), (5 if m in named else 2, -i), f"`{m}`") for i, m in enumerate(_CORE)]))
    if caps:
        sections.append(("### The engine's own way to do what this step names\n", [
            (_render_capability(c), (7, -i), f"the {c['name']} note") for i, c in enumerate(caps)]))
    if hit_fields:
        sections.append(("### Settings fields this step may read (`settings.<name>`)\n", [(
            "".join(f"    {f}" + (f" = {settings_fields()[f]}" if settings_fields()[f] not in ("", "PydanticUndefined") else "") + "\n"
                    for f in hit_fields), (4, 0), "the settings fields")]))
    sections.append(("### Package layout\n", [
        (f"    {head}: {', '.join(sorted(leaves)[:60])}{' …' if len(leaves) > 60 else ''}\n",
         (3, 0) if head == "app.modules" else (1, -i), f"layout:{head}")
        for i, (head, leaves) in enumerate(sorted(layout.items()))]))
    if passing_tail:
        sections.append(("", [(passing_tail, (0, 0), "the kept tests' source")]))
    return _fit(sections, budget)


def _fit(sections: list[tuple[str, list[tuple[str, tuple | None, str]]]], budget: int) -> str:
    """§17.2099 — `sections` (title, [(text, cut rank or None, label)]) joined by "\\n", never longer than `budget`.
    Over it, pieces are left out lowest rank first (a rank is `(tier, -position)`: within a tier the last listed goes
    first), a section whose pieces are all out loses its title, and one closing line names what was left out. A piece
    ranked None -- the step's own module, the job's modules, tables and tests, the conventions -- is never left out;
    if those alone exceed the budget, the text is cut at the last line that fits."""
    order = sorted((rank, si, pi) for si, (_t, items) in enumerate(sections)
                   for pi, (_x, rank, _l) in enumerate(items) if rank is not None)

    def render(out: set[tuple[int, int]]) -> str:
        texts = []
        for si, (title, items) in enumerate(sections):
            kept = [x for pi, (x, _r, _l) in enumerate(items) if (si, pi) not in out]
            if items and not kept:
                continue
            texts.append(title + "".join(kept))
        return "\n".join(texts)

    def marker(out: list[tuple[int, int]]) -> str:
        labels = [sections[si][1][pi][2] for si, pi in out]
        said = [lb for lb in labels if not lb.startswith("layout:")]
        heads = [lb[len("layout:"):] for lb in labels if lb.startswith("layout:")]
        if heads:
            said.append("the layout of " + ", ".join(f"`{h}`" for h in heads[:4])
                        + (f" and {len(heads) - 4} more packages" if len(heads) > 4 else ""))
        return "    … left out to fit the block's budget: " + "; ".join(said) + "\n"

    cut: list[tuple[int, int]] = []
    text = render(set())
    for _rank, si, pi in order:
        if len(text) <= budget:
            break
        cut.append((si, pi))
        text = render(set(cut)) + marker(cut)
    if len(text) <= budget:
        # a big piece cut late can free room for a smaller, more relevant one cut before it: put back what fits,
        # most relevant first
        for piece in reversed(cut[:-1]):
            trial = [c for c in cut if c != piece]
            t = render(set(trial)) + marker(trial)
            if len(t) <= budget:
                cut, text = trial, t
        return text
    tail = "\n    …\n"
    if budget <= len(tail):
        return text[:budget]
    return text[:budget - len(tail)].rsplit("\n", 1)[0] + tail
