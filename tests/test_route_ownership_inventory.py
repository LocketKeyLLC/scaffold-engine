"""§17.2129 — every route keyed by an owned id is ownership-gated.

The 2026-12-04 audit found the same defect in sibling after sibling: a route
whose path carries ``{job_id}`` / ``{session_id}`` / ``{run_id}`` / a spec or
sizing id / a chat id, mounted under the global key check, that never asked
WHOSE row it was — so any scoped ``role=user`` key read or rewrote another
owner's (``/prompts``, ``/trace``, the ``/specs`` downstream stages, the
assist chat map, a turn run tailed through someone else's session). Each was
fixed by hand; this static scan makes the next sibling fail in
``make ci-tier-0`` instead of in an audit.

Every owned id in a route's path must be COVERED, by one of:

* the route is admin-only — ``Depends(require_admin)`` on the route, its
  router, or a parameter;
* a router- or route-level dependency that takes ``get_principal``, calls a
  visibility helper, and reads THAT id (``path_params.get("session_id")``, or
  a ``Depends(factory("sizing_id", …))`` naming it) — a guard keyed on
  ``session_id`` does not cover a ``{chat_id}`` or ``{run_id}`` beside it;
* the handler takes ``Depends(get_principal)`` and its body — or a
  same-module function it calls — calls a visibility helper;
* an ``ALLOW`` entry giving the reason that route needs no owner check.

Static, AST-only (the app mounts routers at startup); runs in ci-tier-0.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ROUTERS = sorted((ROOT / "app" / "routers").glob("*.py"))
ROUTE_METHODS = {"get", "post", "put", "patch", "delete"}

#: Path params naming a row that belongs to an owner (directly, or through
#: its parent job). ``node_key`` is not here: it only ever appears beside a
#: ``{job_id}``, whose check scopes it.
OWNED_IDS = {
    "job_id", "session_id", "run_id", "spec_id", "topology_selection_id",
    "sizing_id", "artifact_id", "chat_id",
}

#: Calls that decide visibility for a principal.
VISIBILITY_HELPERS = {
    "assert_visible", "assert_visible_by_query", "owner_filter", "visibility_where",
    "can_access", "_guard", "visible",
}

#: (METHOD, path) → why this owned-id route needs no principal check of its own.
#: Keep it short: every entry is a decision someone can read.
ALLOW: dict[tuple[str, str], str] = {
    ("GET", "/assist/{session_id}/message/{run_id}/tail"):
        "the router guard owner-checks session_id, and the handler 404s unless "
        "run_id belongs to that session (assist_turn_runs.session_id); the tail "
        "itself filters on both (§17.2126)",
}


def _depends_args(node: ast.AST):
    """Every ``Depends(x)`` under ``node`` → (name, constant string args).
    ``Depends(fn)`` gives (fn, ()); ``Depends(factory("id", …))`` gives
    (factory, ("id", …)); ``Depends(fn, scope=…)`` is still fn."""
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "Depends" and n.args:
            a = n.args[0]
            if isinstance(a, ast.Name):
                yield a.id, ()
            elif isinstance(a, ast.Call) and isinstance(a.func, ast.Name):
                yield a.func.id, tuple(x.value for x in a.args
                                       if isinstance(x, ast.Constant) and isinstance(x.value, str))


def _called_names(node: ast.AST) -> set[str]:
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name):
                out.add(f.id)
            elif isinstance(f, ast.Attribute):
                out.add(f.attr)
    return out


def _path_param_reads(fn: ast.AST) -> set[str]:
    """Ids a guard reads off ``request.path_params`` by literal name."""
    out = set()
    for n in ast.walk(fn):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
                and isinstance(n.func.value, ast.Attribute) and n.func.value.attr == "path_params"
                and n.args and isinstance(n.args[0], ast.Constant)):
            out.add(str(n.args[0].value))
        if (isinstance(n, ast.Subscript) and isinstance(n.value, ast.Attribute)
                and n.value.attr == "path_params" and isinstance(n.slice, ast.Constant)):
            out.add(str(n.slice.value))
    return out


def _guards(fn: ast.AST, funcs: dict) -> bool:
    """``fn`` — or a same-module function it calls — calls a visibility helper."""
    called = _called_names(fn)
    if called & VISIBILITY_HELPERS:
        return True
    return any(
        f is not fn and _called_names(f) & VISIBILITY_HELPERS
        for f in (funcs.get(name) for name in called) if f is not None
    )


def _module_info(tree: ast.Module):
    routers: dict[str, dict] = {}
    funcs = {n.name: n for n in tree.body if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef))}
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)):
            continue
        fn = node.value.func
        if (getattr(fn, "id", None) or getattr(fn, "attr", None)) != "APIRouter":
            continue
        prefix, deps = "", []
        for kw in node.value.keywords:
            if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                prefix = str(kw.value.value)
            if kw.arg == "dependencies":
                deps = list(_depends_args(kw.value))
        for t in node.targets:
            if isinstance(t, ast.Name):
                routers[t.id] = {"prefix": prefix, "deps": deps}
    return routers, funcs


def _route_rows():
    """(file, METHOD, full path, owned ids, handler, funcs, outer deps, param deps)."""
    for f in ROUTERS:
        tree = ast.parse(f.read_text(encoding="utf-8"))
        routers, funcs = _module_info(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr in ROUTE_METHODS and dec.args
                        and isinstance(dec.args[0], ast.Constant)
                        and isinstance(dec.func.value, ast.Name)):
                    continue
                router = routers.get(dec.func.value.id, {"prefix": "", "deps": []})
                full = router["prefix"] + str(dec.args[0].value)
                ids = set(re.findall(r"{(\w+)}", full)) & OWNED_IDS
                if not ids:
                    continue
                route_deps = [d for kw in dec.keywords if kw.arg == "dependencies"
                              for d in _depends_args(kw.value)]
                params = list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]
                param_deps = [d for p in params for d in _depends_args(p)]
                yield (f.name, dec.func.attr.upper(), full, ids, node, funcs,
                       router["deps"] + route_deps, param_deps)


def _uncovered(ids, node, funcs, outer_deps, param_deps) -> set[str]:
    """The owned ids in this route that nothing checks."""
    names = {n for n, _ in outer_deps} | {n for n, _ in param_deps}
    if "require_admin" in names:
        return set()
    if "get_principal" in {n for n, _ in param_deps} and _guards(node, funcs):
        return set()
    covered: set[str] = set()
    for name, consts in outer_deps:
        g = funcs.get(name)
        if g is None:
            continue
        if {n for n, _ in _depends_args(g)} & {"get_principal"} and _guards(g, funcs):
            covered |= _path_param_reads(g) | set(consts)
    return set(ids) - covered


ROWS = list(_route_rows())


def test_the_scan_finds_the_routes():
    assert len(ROWS) >= 80, len(ROWS)   # 96 at §17.2129 — a collapse means the scanner broke


@pytest.mark.parametrize("row", ROWS, ids=[f"{r[1]} {r[2]}" for r in ROWS])
def test_an_owned_id_route_checks_the_owner(row):
    fname, method, path, ids, node, funcs, outer_deps, param_deps = row
    if (method, path) in ALLOW:
        return
    left = _uncovered(ids, node, funcs, outer_deps, param_deps)
    assert not left, (
        f"{fname}: {method} {path} — nothing checks who owns {sorted(left)}. Take "
        "Depends(get_principal) and call assert_visible / assert_visible_by_query / "
        "nodes._guard, make it admin-only, or key a router guard on that id; "
        "otherwise add it to ALLOW with the reason it needs none."
    )


def test_allow_entries_are_live_routes():
    live = {(r[1], r[2]) for r in ROWS}
    stale = [k for k in ALLOW if k not in live]
    assert not stale, f"ALLOW names routes that no longer exist: {stale}"


# ── the gate bites ────────────────────────────────────────────────────────
_SIBLINGS = '''
from fastapi import APIRouter, Depends
from app.authz import Principal, get_principal, assert_visible, require_admin

async def _sess_guard(request, db=Depends(get_db), principal=Depends(get_principal)):
    await assert_visible(db, principal, request.path_params.get("session_id"))

def _factory(param, sql):
    async def _dep(request, db=Depends(get_db), principal=Depends(get_principal)):
        await assert_visible_by_query(db, principal, sql, {"rid": request.path_params.get(param)})
    return _dep

router = APIRouter()
sess = APIRouter(prefix="/s", dependencies=[Depends(_sess_guard)])
sized = APIRouter(prefix="/z", dependencies=[Depends(_factory("sizing_id", "SQL"))])

@router.get("/a/{job_id}")
async def open_read(job_id: str, db=Depends(get_db)):
    return 1

@router.get("/b/{job_id}")
async def principal_but_no_check(job_id: str, principal: Principal = Depends(get_principal)):
    return 1

@router.get("/c/{job_id}")
async def checked(job_id: str, db=Depends(get_db), principal: Principal = Depends(get_principal)):
    await assert_visible(db, principal, job_id)

@router.post("/d/{job_id}", dependencies=[Depends(require_admin)])
async def admin_only(job_id: str):
    return 1

@sess.get("/{session_id}/x")
async def via_router(session_id: str):
    return 1

@sess.get("/{session_id}/run/{run_id}")
async def guard_misses_run_id(session_id: str, run_id: str):
    return 1

@sess.get("/_map/{chat_id}")
async def guard_keyed_on_another_id(chat_id: str):
    return 1

@sized.get("/{sizing_id}/report")
async def via_factory(sizing_id: str):
    return 1
'''


def test_the_gate_bites_on_ungated_siblings(tmp_path, monkeypatch):
    f = tmp_path / "fake_router.py"
    f.write_text(_SIBLINGS)
    monkeypatch.setattr(sys.modules[__name__], "ROUTERS", [f])
    verdict = {r[2]: _uncovered(r[3], r[4], r[5], r[6], r[7]) for r in _route_rows()}
    assert verdict == {
        "/a/{job_id}": {"job_id"},              # no principal at all
        "/b/{job_id}": {"job_id"},              # principal taken, never checked
        "/c/{job_id}": set(),
        "/d/{job_id}": set(),                   # admin only
        "/s/{session_id}/x": set(),             # router guard keyed on session_id
        "/s/{session_id}/run/{run_id}": {"run_id"},   # the guard never reads run_id
        "/s/_map/{chat_id}": {"chat_id"},       # guard keyed on another id no-ops here
        "/z/{sizing_id}/report": set(),         # Depends(factory("sizing_id", …))
    }, verdict
