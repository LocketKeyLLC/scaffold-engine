"""§17.4090 — every step over its upstream budget reads each over-share module as its interface, as a code step
did (§17.1758), not as a head and a tail.

Replayed on job 5b4880c0's pending T11 "Validate end-to-end result" (900,621 chars at a 100,000 budget): the middle
cut took 802,562 chars; with interfaces 119,447. The fixture is four finished steps of job 62bcf026 (the benchmark
protocol and three modules), read here at a budget they overrun.
"""
from __future__ import annotations

import ast
import inspect
import json
import re
from pathlib import Path

from app.modules import execution_agent as ea

STEPS = json.loads((Path(__file__).parent / "fixtures" / "benchmark_job_steps_2026_12_31.json").read_text())
UP = {k: (v, 0.9) for k, v in STEPS.items()}


def _cut(block: str) -> int:
    return sum(int(x) for x in re.findall(r"\[\.\.\.truncated (\d+) chars", block))


def test_a_step_over_budget_reads_modules_as_interfaces():
    budget = 40_000
    assert sum(len(v) for v in STEPS.values()) > budget
    before = ea._format_upstream_block(UP, "T15", budget=budget, code_interfaces=False)
    after = ea._format_upstream_block(UP, "T15", budget=budget)          # the default, as the executor calls it
    assert _cut(after) < _cut(before)
    assert "interface only" in after and "interface only" not in before
    names = {n.name for k in ("T7", "T9", "T10") for src in re.findall(r"```python\n(.*?)```", STEPS[k], re.S)
             for n in ast.parse(src).body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    assert len(names) > 20
    lost_before = {n for n in names if not re.search(rf"\b{n}\b", before)}
    assert lost_before                                            # the middle cut loses functions...
    assert all(re.search(rf"\b{n}\b", after) for n in names)    # ...the interfaces keep every one


def test_under_budget_nothing_changes():
    budget = 400_000
    assert (ea._format_upstream_block(UP, "T15", budget=budget, primary=["T9"], code_interfaces=True)
            == ea._format_upstream_block(UP, "T15", budget=budget, primary=["T9"], code_interfaces=False))


def test_the_executor_does_not_turn_it_off():
    src = inspect.getsource(ea.execute_next_node)
    call = src[src.index("_upstream_block = _format_upstream_block("):]
    assert "code_interfaces" not in call[:call.index("if _upstream_block")]


def test_long_prose_is_not_a_module_and_does_not_crash_the_block():
    """Long prose with no fence overflowed the parser ("Parser stack overflowed", a MemoryError) inside
    `python_code_blocks`; with interfaces the default, that reached every over-budget step's prompt assembly."""
    from app.modules.code_interface import python_interface
    from app.modules.execution_codegen_gate import python_code_blocks
    prose = "raw measurement " * 1500
    assert python_code_blocks(prose) == [] and python_interface(prose) is None
    block = ea._format_upstream_block({f"M{i}": (prose, None) for i in range(4)}, "T20", budget=20_000)
    assert "[...truncated" in block and "[interface only" not in block
