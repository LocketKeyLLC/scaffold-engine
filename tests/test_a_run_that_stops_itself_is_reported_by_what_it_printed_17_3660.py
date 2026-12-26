"""§17.3660 — a sandbox run that ends itself with a non-zero exit and no traceback is reported by what it printed.

Live (job 62bcf026 T9, 2026-12-26): the harness's consistency check printed why it refused on stdout and exited 1; the
refusal kept stderr alone (empty), so the step was told "exit 1" and nothing more. The stdout below is that run's,
reproduced offline with T7's engine.py, T8's baseline.py and T9's third draft.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.sandbox import codegen_check as cc
from app.sandbox.client import CodeRunResult

LIVE_STDOUT = ("CONSISTENCY CHECK FAILED — refusing to run.\n  Q3: key eliminated\n  Q17: key eliminated\n"
               "key eliminated for Q3\n")
TRACEBACK = ('Traceback (most recent call last):\n  File "/tmp/coderun-x/solution.py", line 3, in <module>\n'
             "    main()\nZeroDivisionError: division by zero\n")


async def _smoke(**run):
    with patch.object(cc, "run_code", AsyncMock(return_value=CodeRunResult(**run))):
        return await cc.codegen_exec_smoke("```python\nprint(1)\n```")


@pytest.mark.asyncio
async def test_the_live_refusal_carries_what_the_program_printed():
    out = await _smoke(ok=False, exit_code=1, stdout=LIVE_STDOUT, stderr="")
    assert out.verdict == "fail"
    assert "no traceback" in out.reason and "exit 1" in out.reason
    for line in ("CONSISTENCY CHECK FAILED", "Q3: key eliminated", "Q17: key eliminated"):
        assert line in out.reason
    assert "error output" not in out.reason


@pytest.mark.asyncio
async def test_a_traceback_is_reported_as_before():
    out = await _smoke(ok=False, exit_code=1, stdout="noise that should not lead\n", stderr=TRACEBACK)
    assert out.verdict == "fail" and "raised a runtime error (exit 1)" in out.reason
    assert out.reason.rstrip().endswith("ZeroDivisionError: division by zero")
    assert "noise" not in out.reason


@pytest.mark.asyncio
async def test_error_output_without_a_traceback_and_silence_are_both_said():
    out = await _smoke(ok=False, exit_code=3, stdout="", stderr="fatal: config missing\n")
    assert "printed nothing on standard output" in out.reason and "fatal: config missing" in out.reason
    long_ = "\n".join(f"line {i}" for i in range(100))
    out = await _smoke(ok=False, exit_code=1, stdout=long_, stderr="")
    assert "line 99" in out.reason and "line 74" not in out.reason      # the last 25 lines
