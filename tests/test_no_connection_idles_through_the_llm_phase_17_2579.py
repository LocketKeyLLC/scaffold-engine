"""§17.2579/§17.2580 — execute_next_node holds no pooled connection idle-in-transaction through the LLM phase.

§17.2579: the §17.2005 lab-pages block ran its queries on the Phase-1 `db` AFTER that session closed (the
"Session closed. LLM phase begins." marker), autobeginning a transaction nothing closed for the whole generation.
The gate: after the marker, `db` is used only inside an `async with async_session() as db` that rebinds it.
§17.2580: the single-step pause (minutes of drafting in its own sessions) ran inside the open Phase-1 transaction;
the session's transaction is committed before the pause.
"""
from __future__ import annotations

import ast
import inspect
import textwrap

from app.modules import execution_agent as ea

MARKER = "# ---- Session closed. LLM phase begins. ----"


def _uses_after_marker(fn_src: str) -> list[int]:
    lines = fn_src.split("\n")
    mark = next(i + 1 for i, ln in enumerate(lines) if MARKER in ln)
    tree = ast.parse(fn_src)
    fn = tree.body[0]
    rebinds = []
    for n in ast.walk(fn):
        if isinstance(n, ast.AsyncWith) and n.lineno > mark:
            for it in n.items:
                if isinstance(it.optional_vars, ast.Name) and it.optional_vars.id == "db":
                    rebinds.append((n.lineno, n.end_lineno))
    shadow = []
    for n in ast.walk(fn):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and n is not fn:
            if any(a.arg == "db" for a in n.args.args + n.args.kwonlyargs):
                shadow.append((n.lineno, n.end_lineno))
    bad = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and n.id == "db" and n.lineno > mark:
            if any(a <= n.lineno <= b for a, b in rebinds + shadow):
                continue
            bad.append(n.lineno)
    return bad


def test_the_closed_phase1_session_is_not_used_in_the_llm_phase():
    src = textwrap.dedent(inspect.getsource(ea.execute_next_node))
    assert MARKER in src
    bad = _uses_after_marker(src)
    assert not bad, f"the closed Phase-1 `db` is used after the marker at function lines {bad}"


def test_the_gate_bites_on_the_old_shape():
    old = textwrap.dedent('''
    async def f(job_id):
        async with async_session() as db:
            await db.execute("x")
        # ---- Session closed. LLM phase begins. ----
        _lp = await block(db, job_id)
        async with async_session() as db:
            await db.execute("y")
    ''').strip("\n")
    assert _uses_after_marker(old) == [5]


def test_the_single_step_pause_runs_outside_the_phase1_transaction():
    src = inspect.getsource(ea.execute_next_node)
    i = src.index("if _ask_first:")
    block = src[i:i + 600]
    assert block.index("await db.commit()") < block.index("await _pause_for_decision(job_id)")
