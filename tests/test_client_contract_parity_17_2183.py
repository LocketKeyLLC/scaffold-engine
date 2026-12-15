"""§17.2183 — static scan: the CLIENT surfaces speak the engine's real contract.

The drift class this closes (2026-12-04 audit): nothing compared what the
clients SEND and READ against ``docs/openapi.json``.

* ``scaffold status --filter X`` sent ``?status_filter=`` — the route's query
  param is ``status`` (status.py aliases the Python name), so the server
  ignored it and nothing was filtered; a CLI unit test locked the bug in.
* ``scaffold optimize`` read ``intent_verified`` — /optimize returns
  ``intent_preserved``, so the line never printed.

Both were invisible to every existing gate: test_openapi_route_inventory
checks the SERVER's route set, test_spa_route_inventory the SPA's hash
routes, and the CLI/SDK tests mock the transport with whatever shape the
author believed.

This scan reads the CLI (``cli/scaffold_cli``), the SDK
(``sdk/scaffold_client``), the OWUI pipelines (``pipelines/*.py``) and the
SPA (``app/ui/static``) and checks, against the committed snapshot:

1. every literal engine path a client calls exists with that METHOD;
2. every ``params=`` / ``query:`` key is a declared query parameter;
3. every ``json=`` key is a declared request-body property (closed schemas);
4. every field read off a response (``data.get("x")`` / ``data["x"]`` on the
   variable the call was assigned to) is a property of the 200 schema
   (when the route declares one).

No imports, no services, no container — it belongs in ci-tier-0.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SPEC = json.loads((_ROOT / "docs" / "openapi.json").read_text())
_COMPS = _SPEC.get("components", {}).get("schemas", {})
_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")

# Paths a client calls that are NOT the engine's FastAPI app: Ollama's API
# (the pipelines talk to it directly), the /v1 OpenAI-compatible sub-app (a
# separate mount, not in the snapshot) and the engine's /mcp mount.
_FOREIGN_PREFIXES = ("/api/", "/v1/", "/mcp")

# Python attribute names that issue an HTTP call: name → method (None = the
# method is the first positional argument, e.g. request("GET", "/x")).
_PY_CALLS = {
    "get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE",
    "get_or_none": "GET",
    "request": None, "_request": None, "stream": None, "_stream": None,
    # §17.2912 — the pipeline's keyed POST (a plain function, or looked up by name from the router's namespace)
    "_post_idempotent": "POST",
}

_PY_FILES = sorted(
    list((_ROOT / "cli" / "scaffold_cli").glob("*.py"))
    + list((_ROOT / "sdk" / "scaffold_client").glob("*.py"))
    + list((_ROOT / "pipelines").glob("*.py"))
)
_JS_FILES = sorted((_ROOT / "app" / "ui" / "static").rglob("*.js"))


def _resolve(schema, depth=0):
    if not schema or depth > 6:
        return None
    if "$ref" in schema:
        return _resolve(_COMPS[schema["$ref"].split("/")[-1]], depth + 1)
    for key in ("anyOf", "oneOf", "allOf"):
        for sub in schema.get(key, []):
            r = _resolve(sub, depth + 1)
            if r and r.get("properties"):
                return r
    return schema


class _Op:
    def __init__(self, path, method, op):
        self.path, self.method = path, method
        self.rx = re.compile("^" + re.sub(r"\\\{[^}]+\\\}", r"[^/]+", re.escape(path)) + "$")
        self.query = {p["name"] for p in op.get("parameters", []) if p.get("in") == "query"}
        body = _resolve(op.get("requestBody", {}).get("content", {})
                        .get("application/json", {}).get("schema"))
        self.body = set((body or {}).get("properties", {}) or {}) if body else None
        self.body_closed = bool(body) and body.get("additionalProperties") in (None, False) \
            and bool(body.get("properties"))
        resp = _resolve(op.get("responses", {}).get("200", {}).get("content", {})
                        .get("application/json", {}).get("schema"))
        props = (resp or {}).get("properties") or {}
        # Only a declared, CLOSED-looking object schema is a contract for reads.
        self.resp = set(props) if props and (resp or {}).get("additionalProperties") in (None, False) else None


_OPS = [_Op(p, m.upper(), op) for p, v in _SPEC["paths"].items() for m, op in v.items()
        if m.upper() in _METHODS]


def _ops_for(path: str):
    return [o for o in _OPS if o.rx.match(path)]


def _rel(f: Path) -> str:
    try:
        return str(f.relative_to(_ROOT))
    except ValueError:   # a probe file outside the repo (the bite tests)
        return f.name


def _norm(path: str) -> str:
    path = path.split("?")[0]
    if len(path) > 1:
        path = path.rstrip("/")
    return path


# ── Python scan ────────────────────────────────────────────────────────────

def _pathstr(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "\x00" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return (_pathstr(node.left) or "\x00") + (_pathstr(node.right) or "\x00")
    return None


def _engine_path(raw: str | None) -> str | None:
    """Literal engine path from a call's first argument, or None. A leading
    interpolation (the base URL: f"{self.valves.orchestrator_url}/x") is
    dropped; an interpolated SEGMENT becomes a placeholder that matches any
    `{param}`."""
    if not raw:
        return None
    raw = re.sub(r"^\x00+(?=/)", "", raw)
    if not raw.startswith("/") or raw.startswith("//"):
        return None
    path = _norm(raw.replace("\x00", "X"))
    if path.startswith(_FOREIGN_PREFIXES) or path in ("/api", "/v1"):
        return None
    return path


def _dict_keys(node, fn):
    """Literal keys of a dict built at `node` inside `fn` (None = unknown)."""
    if isinstance(node, ast.Dict):
        if any(k is None for k in node.keys):   # **spread — not a closed literal
            return None
        return {k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
    if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "dict" and not node.args:
        return {k.arg for k in node.keywords if k.arg}
    if isinstance(node, ast.Name):
        keys: set[str] = set()
        seen = False
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Assign):
                for t in sub.targets:
                    if isinstance(t, ast.Name) and t.id == node.id:
                        r = _dict_keys(sub.value, fn)
                        if r is None:
                            return None
                        keys |= r
                        seen = True
                    if (isinstance(t, ast.Subscript) and getattr(t.value, "id", None) == node.id
                            and isinstance(t.slice, ast.Constant) and isinstance(t.slice.value, str)):
                        keys.add(t.slice.value)
            elif isinstance(sub, ast.AnnAssign) and getattr(sub.target, "id", None) == node.id \
                    and sub.value is not None:
                r = _dict_keys(sub.value, fn)
                if r is None:
                    return None
                keys |= r
                seen = True
            elif (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                  and sub.func.attr in ("update", "setdefault")
                  and getattr(sub.func.value, "id", None) == node.id):
                return None
        return keys if seen else None
    return None


def _py_calls(path: Path):
    """Yield (lineno, method, engine_path, call, enclosing_fn, assigned_var)."""
    tree = ast.parse(path.read_text())
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        assigned = {}
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Assign) and isinstance(sub.value, ast.Call) \
                    and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Name):
                assigned[id(sub.value)] = sub.targets[0].id
        for call in ast.walk(fn):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Attribute):
                name = call.func.attr
            elif isinstance(call.func, ast.Name):
                name = call.func.id
            elif isinstance(call.func, ast.Subscript) and isinstance(call.func.slice, ast.Constant):
                name = call.func.slice.value
            else:
                continue
            if name not in _PY_CALLS:
                continue
            args = list(call.args)
            method = _PY_CALLS[name]
            if method is None:
                if not (args and isinstance(args[0], ast.Constant) and args[0].value in _METHODS):
                    continue
                method = args[0].value
                args = args[1:]
            if not args:
                continue
            ep = _engine_path(_pathstr(args[0]))
            if ep is None:
                continue
            yield call.lineno, method, ep, call, fn, assigned.get(id(call))


def _py_findings(files):
    out = []
    for f in files:
        rel = _rel(f)
        for line, method, ep, call, fn, var in _py_calls(f):
            ops = _ops_for(ep)
            if not ops:
                out.append(f"{rel}:{line} {method} {ep}: no such engine path")
                continue
            match = [o for o in ops if o.method == method]
            if not match:
                out.append(f"{rel}:{line} {method} {ep}: path has only {sorted({o.method for o in ops})}")
                continue
            op = match[0]
            for kw in call.keywords:
                if kw.arg == "params":
                    keys = _dict_keys(kw.value, fn)
                    bad = sorted((keys or set()) - op.query)
                    if bad:
                        out.append(f"{rel}:{line} {method} {op.path}: query {bad} not in {sorted(op.query)}")
                if kw.arg == "json" and op.body_closed:
                    keys = _dict_keys(kw.value, fn)
                    bad = sorted((keys or set()) - op.body)
                    if bad:
                        out.append(f"{rel}:{line} {method} {op.path}: body {bad} not in {sorted(op.body)}")
            if var and op.resp is not None:
                used = set()
                for sub in ast.walk(fn):
                    if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                            and sub.func.attr == "get" and getattr(sub.func.value, "id", None) == var
                            and sub.args and isinstance(sub.args[0], ast.Constant)
                            and isinstance(sub.args[0].value, str)):
                        used.add(sub.args[0].value)
                    if (isinstance(sub, ast.Subscript) and getattr(sub.value, "id", None) == var
                            and isinstance(sub.slice, ast.Constant) and isinstance(sub.slice.value, str)):
                        used.add(sub.slice.value)
                bad = sorted(used - op.resp)
                if bad:
                    out.append(f"{rel}:{line} {method} {op.path}: reads {bad} not in the 200 schema {sorted(op.resp)}")
    return out


# ── SPA scan ───────────────────────────────────────────────────────────────

_JS_CALL = re.compile(
    r"\b(?:api\.)?(get|post|patch|put|del|req|stream|upload)\s*\(\s*([`\"'])(/[^`\"']*)\2")
_JS_METHOD = {"get": "GET", "post": "POST", "patch": "PATCH", "put": "PUT", "del": "DELETE",
              "upload": "POST"}


def _js_findings(files):
    out = []
    for f in files:
        src = f.read_text()
        rel = _rel(f)
        for m in _JS_CALL.finditer(src):
            fn, raw = m.group(1), m.group(3)
            ep = _norm(re.sub(r"\$\{[^}]*\}", "X", raw))
            if ep.startswith(_FOREIGN_PREFIXES) or not ep.startswith("/") or ep.startswith("//"):
                continue
            # The options object must follow the path directly — never read a
            # `query:`/`method:` that belongs to the NEXT call.
            tail = src[m.end():m.end() + 400]
            method = _JS_METHOD.get(fn)
            if fn in ("req", "stream"):
                mm = re.match(r"\s*,\s*\{[^(){};]*?\bmethod:\s*[\"'](\w+)", tail)
                method = mm.group(1).upper() if mm else ("POST" if fn == "stream" else "GET")
            line = src[:m.start()].count("\n") + 1
            ops = _ops_for(ep)
            if not ops:
                out.append(f"{rel}:{line} {method} {raw}: no such engine path")
                continue
            match = [o for o in ops if o.method == method]
            if not match:
                out.append(f"{rel}:{line} {method} {raw}: path has only {sorted({o.method for o in ops})}")
                continue
            qm = re.match(r"\s*,\s*\{[^(){};]*?\bquery:\s*\{([^}]*)\}", tail)
            if qm:
                keys = set(re.findall(r"(?:^|,)\s*([A-Za-z_]\w*)\s*(?=[:,]|$)", qm.group(1)))
                bad = sorted(keys - match[0].query)
                if bad:
                    out.append(f"{rel}:{line} {method} {match[0].path}: query {bad} not in {sorted(match[0].query)}")
    return out


# ── the gates ──────────────────────────────────────────────────────────────

def test_the_scan_sees_the_client_surfaces():
    """A scan that silently matches nothing proves nothing: each surface must
    contribute calls (the §17.942 'gate goes blind when code moves' lesson)."""
    seen = {"cli": 0, "sdk": 0, "pipelines": 0}
    for f in _PY_FILES:
        n = sum(1 for _ in _py_calls(f))
        top = f.relative_to(_ROOT).parts[0]
        seen[top] = seen.get(top, 0) + n
    assert seen["cli"] >= 40 and seen["sdk"] >= 40 and seen["pipelines"] >= 40, seen
    js = sum(1 for f in _JS_FILES for _ in _JS_CALL.finditer(f.read_text()))
    assert js >= 100, js


def test_python_clients_match_the_openapi_contract():
    findings = _py_findings(_PY_FILES)
    assert not findings, "client ↔ docs/openapi.json drift:\n  " + "\n  ".join(findings)


def test_spa_calls_match_the_openapi_contract():
    findings = _js_findings(_JS_FILES)
    assert not findings, "SPA ↔ docs/openapi.json drift:\n  " + "\n  ".join(findings)


# ── the scan bites (multi-element inputs: the two pre-fix shapes + clean siblings) ──

_PRE_FIX = '''
def status(c, status_filter, limit):
    params = {"limit": limit}
    if status_filter:
        params["status_filter"] = status_filter
    data = c.get("/status", params=params)
    return data.get("status_counts")

def optimize(c, p):
    data = c.post("/optimize", json={"prompt": p, "skip_verify": False})
    return data.get("optimized_prompt"), data.get("intent_verified")

def fine(c, jid):
    data = c.get(f"/jobs/{jid}")
    return data
'''


def test_the_scan_bites_on_the_audit_findings(tmp_path):
    f = tmp_path / "probe_client.py"
    f.write_text(_PRE_FIX)
    findings = _py_findings([f])
    text = "\n".join(findings)
    assert "query ['status_filter']" in text, text
    assert "reads ['intent_verified']" in text, text
    assert "optimized_prompt" not in text.split("reads")[-1].split("not in")[0], text
    assert len(findings) == 2, text


def test_the_spa_scan_bites(tmp_path):
    f = tmp_path / "probe.js"
    f.write_text('api.get("/status", { query: { limit: 5, status_filter: "x" } });\n'
                 'api.post(`/jobs/${id}/nope`, {});\n'
                 'api.get("/status", { query: { status: "blocked" } });\n')
    findings = _js_findings([f])
    text = "\n".join(findings)
    assert "query ['status_filter']" in text, text
    assert "/jobs/${id}/nope: no such engine path" in text, text
    assert len(findings) == 2, text


# ── §17.2804 — a read off a route with NO 200 schema is unchecked: ratchet it ──
#
# The scan above checks response reads only where the route declares a 200
# schema. The /prompts routes had none, so the CLI read `prompt` / `revision` /
# `created_at` (keys the engine never sends) for months and printed blanks —
# and its unit fixtures encoded the same wrong shapes. Every (method, path) a
# client reads fields from without a declared 200 schema is listed here; a NEW
# one fails (declare a response_model on the route instead), and an entry that
# gains a schema or loses its reads must be deleted (the list only shrinks).

def _schemaless_reads(files) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for f in files:
        for _line, method, ep, _call, fn, var in _py_calls(f):
            if not var:
                continue
            match = [o for o in _ops_for(ep) if o.method == method]
            if not match or match[0].resp is not None:
                continue
            reads = any(
                (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "get"
                 and getattr(sub.func.value, "id", None) == var and sub.args
                 and isinstance(sub.args[0], ast.Constant) and isinstance(sub.args[0].value, str))
                or (isinstance(sub, ast.Subscript) and getattr(sub.value, "id", None) == var
                    and isinstance(sub.slice, ast.Constant) and isinstance(sub.slice.value, str))
                for sub in ast.walk(fn))
            if reads:
                out.add((method, match[0].path))
    return out


_SCHEMALESS_READ_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ('GET', '/assist/{session_id}'),
    ('GET', '/assist/{session_id}/next'),
    ('GET', '/config'),
    ('GET', '/dag/{job_id}'),
    ('GET', '/exec/status/{job_id}'),
    ('GET', '/gt/detail/{entry_id}'),
    ('GET', '/gt/stats'),
    ('GET', '/health'),
    ('GET', '/jobs/{job_id}/reconciliation'),
    ('GET', '/observability/alerts'),
    ('GET', '/observability/errors'),
    ('GET', '/schedule'),
    ('POST', '/assist/start'),
    ('POST', '/dag'),
    ('POST', '/exec/retry'),
    ('POST', '/gt'),
    ('POST', '/ideate/confirm'),
    ('POST', '/ideate/start'),
    ('POST', '/jobs/{job_id}/reconciliation/{index}/revert'),
    ('POST', '/rag'),
    ('POST', '/research/runs/{run_id}/cancel'),
})


def test_no_new_reads_off_schemaless_routes():
    found = _schemaless_reads(_PY_FILES)
    new = sorted(found - _SCHEMALESS_READ_ROUTES)
    stale = sorted(_SCHEMALESS_READ_ROUTES - found)
    assert not new, ("a client reads fields from a route with no 200 schema in docs/openapi.json — give the "
                     "route a response_model so the scan can check the reads: " + repr(new))
    assert not stale, f"these routes gained a schema or lost their reads — delete them from the ratchet: {stale}"


def test_the_schemaless_ratchet_bites(tmp_path):
    f = tmp_path / "probe_client.py"
    f.write_text('def a(c, j):\n    data = c.get(f"/prompts/{j}/T1")\n    return data.get("prompt_template")\n'
                 'def b(c):\n    data = c.post("/rag", json={"query": "q"})\n    return data.get("results")\n')
    found = _schemaless_reads([f])
    assert ("POST", "/rag") in found                      # no 200 schema → listed
    assert not any(p.startswith("/prompts") for _m, p in found)   # §17.2804 declared one
