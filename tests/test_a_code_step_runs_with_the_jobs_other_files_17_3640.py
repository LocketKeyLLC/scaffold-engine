"""§17.3640 — a code step's sandbox check runs with the job's other code files beside it.

Live (job 62bcf026, 2026-12-26): five CodeGen steps wrote a benchmark program whose modules import each other by name.
The §17.434 exec-smoke ran each alone, so the harness and the CLI were "skip: sibling module not present" and the
program never ran; together, the harness's `main()` fails at once on a `task_set.jsonl` no step writes. The fixture is
those five steps' code as stored.
"""
from __future__ import annotations

import json
import pathlib
from unittest.mock import AsyncMock, patch

import pytest

from app.sandbox import codegen_check as cc
from app.sandbox import job_files as jf

ROWS = json.loads((pathlib.Path(__file__).parent / "fixtures" / "benchmark_job_code_2026_12_26.json").read_text())


def test_the_live_modules_are_named_by_how_the_steps_import_them():
    assert jf.module_names(ROWS) == {"T7": "engine", "T8": "baseline", "T9": "harness", "T10": "reporter"}


def test_the_harness_runs_with_its_siblings_and_its_own_name():
    t9 = next(r for r in ROWS if r["node_key"] == "T9")
    files, own = jf.sibling_files(ROWS, "T9", t9["output_text"])
    assert own == "harness"
    assert sorted(files) == ["baseline.py", "engine.py", "harness.py", "reporter.py"]
    assert "def infer(" in files["engine.py"] and "def baseline_answer(" in files["baseline.py"]


def test_a_step_named_nowhere_gets_its_siblings_but_no_own_file():
    t11 = next(r for r in ROWS if r["node_key"] == "T11")        # the CLI: nothing imports it
    files, own = jf.sibling_files(ROWS, "T11", t11["output_text"])
    assert own is None and "harness.py" in files


def test_names_come_from_a_header_and_from_attribute_use():
    rows = [{"node_key": "A", "output_text": "```python\n# scoring.py\ndef score(x):\n    return x\n```"},
            {"node_key": "B", "output_text": "```python\ndef load():\n    return []\n```"},
            {"node_key": "C", "output_text": "```python\nimport scoring\nimport store as st\nst.load()\nscoring.score(1)\n```"}]
    assert jf.module_names(rows) == {"A": "scoring", "B": "store"}


def test_an_ambiguous_import_names_no_one():
    rows = [{"node_key": "A", "output_text": "```python\ndef run():\n    pass\n```"},
            {"node_key": "B", "output_text": "```python\ndef run():\n    pass\n```"},
            {"node_key": "C", "output_text": "```python\nfrom tool import run\n```"}]
    assert jf.module_names(rows) == {}


def test_stdlib_and_dotted_imports_are_not_job_modules():
    rows = [{"node_key": "A", "output_text": "```python\ndef dumps():\n    pass\n```"},
            {"node_key": "B", "output_text": "```python\nfrom json import dumps\nfrom app.x import dumps as d\n```"}]
    assert jf.module_names(rows) == {}


@pytest.mark.asyncio
async def test_the_siblings_go_into_the_sandbox_beside_the_solution():
    run = AsyncMock(return_value=type("R", (), {"error": None, "timed_out": False, "ok": True, "stderr": "",
                                                "exit_code": 0})())
    with patch.object(cc, "run_code", run):
        out = await cc.codegen_exec_smoke("```python\nimport engine\n```", siblings={"engine.py": "X = 1\n"})
    assert out.verdict == "pass"
    files = run.await_args.args[0]
    assert files == {"engine.py": "X = 1\n", "solution.py": "import engine"}


@pytest.mark.asyncio
async def test_the_executor_check_carries_the_job_files_and_keeps_its_patchable_name():
    t9 = next(r for r in ROWS if r["node_key"] == "T9")
    others = [r for r in ROWS if r["node_key"] != "T9"]

    class _Res:
        def mappings(self):
            return self

        def all(self):
            return others

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *a, **k):
            return _Res()

    smoke = AsyncMock(return_value=cc.ExecCheckResult("fail", "FileNotFoundError: task_set.jsonl"))
    with patch("app.database.async_session", lambda: _Sess()), \
         patch("app.modules.execution_agent.codegen_exec_smoke", smoke):
        out = await jf.job_exec_smoke("62bcf026-0bc2-4ade-817f-f0765c48930a", "T9", t9["output_text"])
    assert out.verdict == "fail"
    assert sorted(smoke.await_args.kwargs["siblings"]) == ["baseline.py", "engine.py", "harness.py", "reporter.py"]
