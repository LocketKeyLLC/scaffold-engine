"""§17.3690 — a module's interface says which keys each function reads from what it is handed, and a code step's
bare module (no fence) is code the sandbox runs.

Live (job 62bcf026 T9, 2026-12-26): T9 was given T7's engine as its interface (names and signatures) and learnt
`key`, `value` and `label` one sandbox crash at a time across three rounds; its last draft came as a bare module with
no fence, was "no python block to execute", and reached the reviewer still crashing. The fixtures are T7's engine
after its R9 review, T8's baseline and that bare draft.
"""
from __future__ import annotations

import pathlib
from unittest.mock import AsyncMock, patch

import pytest

from app.modules.code_interface import python_interface
from app.modules.execution_codegen_gate import python_code_blocks
from app.sandbox import codegen_check as cc
from app.sandbox import job_files as jf
from app.sandbox.client import CodeRunResult

FIX = pathlib.Path(__file__).parent / "fixtures"
T7 = (FIX / "t7_engine_after_r9_2026_12_26.txt").read_text()
T8 = (FIX / "t8_baseline_2026_12_26.txt").read_text()
BARE = (FIX / "t9_bare_module_draft_2026_12_26.txt").read_text()


def _line(iface: str, name: str) -> str:
    return next(ln for ln in iface.splitlines() if ln.startswith(f"def {name}("))


def test_the_live_engine_interface_names_every_key_the_harness_crashed_on():
    iface = python_interface(T7)
    check = _line(iface, "check_consistency")
    assert "questions[]: givens, key, candidates, id" in check
    assert "questions[].candidates[]: value, stated_outcome?" in check
    infer = _line(iface, "infer")                      # followed into collapse_candidates and through RULES
    for key in ("candidates[]: label", "value?", "unit?", "score?", "givens: ", "quantity_asked?", "closed_system?"):
        assert key in infer, key
    assert len(iface) < 6000                           # still an interface, not the module


def test_a_sequence_read_by_position_is_said():
    assert "reads: scores: [position]" in _line(python_interface(T8), "infer")


def test_a_function_that_reads_nothing_gets_no_reads_note():
    iface = python_interface("```python\ndef add(a: int, b: int) -> int:\n    return a + b\n```")
    assert "reads" not in iface


def test_a_call_cycle_ends():
    code = ("```python\ndef a(x):\n    return b(x) + x['n']\n\ndef b(x):\n    return a(x) + x['m']\n```")
    line = _line(python_interface(code), "a")
    assert "x: n, m" in line or "x: m, n" in line


def test_a_bare_module_is_its_own_code_and_prose_is_not():
    assert python_code_blocks(BARE) == [BARE]
    assert python_code_blocks("Done. The harness is written.") == []
    assert python_code_blocks("x = 1") == []                         # parses, but is not a module
    fenced = "Here:\n```python\nimport os\n```\nand\n```bash\nls\n```"
    assert python_code_blocks(fenced) == ["import os\n"]
    assert python_code_blocks("```text\nimport os\n```") == []       # a fence of another language is not bare


@pytest.mark.asyncio
async def test_the_sandbox_runs_a_bare_module():
    run = AsyncMock(return_value=CodeRunResult(ok=True, exit_code=0))
    with patch.object(cc, "run_code", run):
        out = await cc.codegen_exec_smoke(BARE)
    assert out.verdict == "pass" and run.await_args.args[0]["solution.py"].startswith("# harness.py")


def test_a_bare_module_is_named_and_carried_beside_its_siblings():
    steps = [{"node_key": "T7", "output_text": T7}, {"node_key": "T8", "output_text": T8}]
    files, own = jf.sibling_files(steps, "T9", BARE)
    assert own == "harness" and {"engine.py", "harness.py"} <= set(files)
