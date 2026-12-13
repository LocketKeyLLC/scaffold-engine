"""§17.2487 — after `nk = node_key or sess["current_node_key"]`, a function
must pass `nk`, never the raw (often None) `node_key`, on to step-scoped
helpers. run_step_fix, run_step_research and decide_turn passed the raw arg:
resolve_placeholders skipped its per-step pins (§17.892) and the memory block
rendered the whole-session file ledger (the §17.2048 defect) on every
cursor-resolved turn."""
from __future__ import annotations

import ast
import pathlib

MODULES = pathlib.Path(__file__).resolve().parents[1] / "app" / "modules"


def _violations(src: str, fname: str) -> list[str]:
    out: list[str] = []
    tree = ast.parse(src)
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        resolved_at = None
        for st in ast.walk(fn):
            if (isinstance(st, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "nk" for t in st.targets)
                    and isinstance(st.value, ast.BoolOp)
                    and isinstance(st.value.values[0], ast.Name)
                    and st.value.values[0].id == "node_key"):
                resolved_at = st.lineno if resolved_at is None else min(resolved_at, st.lineno)
        if resolved_at is None:
            continue
        for call in ast.walk(fn):
            if isinstance(call, ast.Call) and call.lineno > resolved_at:
                for kw in call.keywords:
                    if kw.arg == "node_key" and isinstance(kw.value, ast.Name) and kw.value.id == "node_key":
                        out.append(f"{fname}:{call.lineno} {fn.name}")
    return out


def test_no_raw_node_key_after_it_was_resolved():
    bad: list[str] = []
    for path in sorted(MODULES.glob("assist_*.py")):
        bad += _violations(path.read_text(encoding="utf-8"), path.name)
    assert bad == [], bad


def test_the_check_bites():
    src = ("async def f(node_key=None, sess=None):\n"
           "    nk = node_key or sess['current_node_key']\n"
           "    g(node_key=nk)\n"
           "    h(node_key=node_key)\n")
    assert _violations(src, "x.py") == ["x.py:4 f"]
