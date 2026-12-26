"""§17.3710 — the code reviewer is told the job's modules by the names the sandbox runs them as, and what the sandbox
saw. Live (job 62bcf026 T9, 2026-12-26 14:12): the harness ran clean beside engine.py and baseline.py, and the reviewer
refused it because "the real modules are 'app.modules.engine' and 'app.modules.baseline' … these would raise at
import time" -- the engine had listed this (non-engine) job's modules under `app.modules.` names.
"""
from __future__ import annotations

import inspect
import pathlib
from unittest.mock import AsyncMock, patch

import pytest

from app.modules import engine_source as es
from app.modules import execution_agent as xa
from app.modules import execution_verify as ev
from app.sandbox import job_files as jf

FIX = pathlib.Path(__file__).parent / "fixtures"
T7 = (FIX / "t7_engine_after_r9_2026_12_26.txt").read_text()
T8 = (FIX / "t8_baseline_2026_12_26.txt").read_text()
T9 = (FIX / "t9_bare_module_draft_2026_12_26.txt").read_text()
ROWS = [{"node_key": "T7", "output_text": T7, "status": "done", "tool": "CodeGen"},
        {"node_key": "T8", "output_text": T8, "status": "done", "tool": "CodeGen"},
        {"node_key": "T5", "output_text": "# Part 4 — the task set", "status": "done", "tool": "LLM"},
        {"node_key": "T10", "output_text": "", "status": "pending", "tool": "CodeGen"}]
BRIEF = {"title": "Binary-collapse inference algorithm", "description": "A new algorithm for science questions."}


def test_a_job_not_writing_the_engine_gets_its_file_names():
    mods = xa._reviewer_job_modules(es, ROWS, BRIEF, "T9", T9)
    joined = "\n".join(mods)
    assert "`engine` -- the file `engine.py`, imported as `import engine` / `from engine import …` (step T7)" in joined
    assert "`baseline` -- the file `baseline.py`" in joined and "(step T8)" in joined
    assert "app.modules" not in joined
    assert "check_consistency" in joined and "infer" in joined


def test_a_job_writing_the_engine_keeps_the_app_modules_names():
    with patch.object(es, "targets_the_engine", return_value=True), \
         patch.object(es, "current_sources", return_value={"paper_fill": ("app/modules/paper_fill.py", "def f(): ...", "T3")}):
        mods = xa._reviewer_job_modules(es, ROWS, {"targets_engine": True}, "T9", T9)
    assert mods == ["`app.modules.paper_fill` (step T3): f()"] or mods[0].startswith("`app.modules.paper_fill` (step T3)")


def test_unfinished_and_non_code_steps_are_not_listed():
    joined = "\n".join(xa._reviewer_job_modules(es, ROWS, BRIEF, "T9", T9))
    assert "T5" not in joined and "T10" not in joined


@pytest.mark.asyncio
async def test_the_reviewer_is_told_the_run_passed_and_nothing_when_it_did_not():
    seen = []

    async def run(messages, **kw):
        seen.append(messages[1]["content"])
        return "pass", "ok", 0.9

    with patch.object(ev, "_run_verification", run):
        await ev._verify_codegen_output("Implement benchmark harness", T9, ran="pass")
        await ev._verify_codegen_output("Implement benchmark harness", T9, ran="skip")
        await ev._verify_codegen_output("Implement benchmark harness", T9)
    assert "RUN IN THE SANDBOX" in seen[0] and "do not refuse it for that" in seen[0]
    assert "RUN IN THE SANDBOX" not in seen[1] and "RUN IN THE SANDBOX" not in seen[2]


def test_the_executor_hands_the_verdict_and_the_names_to_the_reviewer():
    src = inspect.getsource(xa.execute_next_node)
    assert "_exec_ran = _chk.verdict" in src and "ran=_exec_ran" in src
    assert "_reviewer_job_modules(_es_v, _vcode, brief, node_key, output)" in src
