"""§17.3770 — a step that reads a file another step writes is run on that file; an interface says what list items hold.

Live (job 62bcf026, 2026-12-26 19:55 UTC): T10's reporter.py reads `benchmark_comparison.json`, which T9's harness.py
writes. Its interface note said the harness writes `engine_by_tau[…]{…, mismatches, results}` and nothing of what a
mismatch is; the reporter joined them as strings, `', '.join(engine_q['mismatches'])`, and each one is a dict
`{letter, rule, expected}`. Its sandbox run only defined its functions (it has no `__main__`), so it passed -- and the
crash surfaced in T11's run, inside reporter.py, and was blamed on T11. The step outputs below are the live ones.
"""
from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest

from app.modules.code_interface import python_interface
from app.sandbox import codegen_check as cc
from app.sandbox import job_files as jf
from app.sandbox.client import CodeRunResult

FIX = pathlib.Path(__file__).parent / "fixtures"
T7 = (FIX / "t7_engine_fourth_review_2026_12_26.txt").read_text()
T8 = (FIX / "t8_baseline_2026_12_26.txt").read_text()
T9 = (FIX / "t9_harness_matching_t5_2026_12_26.txt").read_text()
T10 = (FIX / "t10_reporter_joins_dict_mismatches_2026_12_26.txt").read_text()
FILES = {"engine.py": jf._source(T7), "baseline.py": jf._source(T8), "harness.py": jf._source(T9)}
BAD_JOIN = "parts.append(f\"mismatches: {', '.join(engine_q['mismatches'])}\")"
GOOD_JOIN = "parts.append(f\"mismatches: {', '.join(m['letter'] + ' ' + m['rule'] for m in engine_q['mismatches'])}\")"


def _line(iface: str, name: str) -> str:
    return next(ln for ln in iface.splitlines() if ln.startswith(f"def {name}("))


def test_the_interface_says_what_each_mismatch_holds():
    iface = python_interface(T9) or ""
    run = _line(iface, "run_engine_at_tau")
    assert "mismatches[…]{letter, rule, expected}" in run
    wrote = _line(iface, "emit_report")
    # the engine's per-question results, not the baseline's: both loops bind `r`
    assert "results[…]{id, tau, answer_letter" in wrote and "mismatches[…]{letter, rule, expected}" in wrote
    assert "baseline{accuracy, correct, total, wall_clock_s, peak_memory_kb, results[…]{id, answer_letter," in wrote


def test_a_return_of_flat_keys_reads_as_before():
    iface = python_interface(T9) or ""
    assert "returns keys: answer_letter, correct, id, key_letter, reasoning_s" in _line(iface, "run_baseline")


def test_the_reporter_is_planned_against_the_harness_and_the_engine_is_not():
    plan = jf.reader_run(FILES, jf._source(T10))
    assert plan == ("harness.py", "benchmark_comparison.json", ["load_report", "produce_report"])
    assert jf.reader_run({"baseline.py": FILES["baseline.py"]}, jf._source(T7)) is None


async def _run_here(files, command, **_kw):
    """The coderunner's contract, run locally: the files in an empty directory, the command in it, no network."""
    with tempfile.TemporaryDirectory() as d:
        for name, src in files.items():
            (pathlib.Path(d) / name).write_text(src)
        p = subprocess.run([sys.executable, *command[1:]], cwd=d, capture_output=True, text=True, timeout=120)
    return CodeRunResult(ok=p.returncode == 0, exit_code=p.returncode, stdout=p.stdout, stderr=p.stderr)


@pytest.mark.asyncio
async def test_the_live_reporter_fails_on_the_harness_s_real_output():
    assert BAD_JOIN in T10
    with patch.object(cc, "run_code", _run_here):
        plain = await cc.codegen_exec_smoke(T10, siblings=FILES)
        res = await cc.reader_smoke(T10, FILES, "harness.py", "benchmark_comparison.json",
                                    ["load_report", "produce_report"])
    assert plain.verdict == "pass"                                   # what let it through
    assert res.verdict == "fail"
    assert "TypeError: sequence item 0: expected str instance, dict found" in res.reason
    assert "`produce_report()`" in res.reason and "`harness.py`" in res.reason


@pytest.mark.asyncio
async def test_a_reporter_that_reads_it_right_passes():
    fixed = T10.replace(BAD_JOIN, GOOD_JOIN)
    with patch.object(cc, "run_code", _run_here):
        res = await cc.reader_smoke(fixed, FILES, "harness.py", "benchmark_comparison.json",
                                    ["load_report", "produce_report"])
    assert res.verdict == "pass", res.reason


@pytest.mark.asyncio
async def test_a_writer_that_cannot_write_is_a_skip_not_the_reader_s_fault():
    broken = {**FILES, "harness.py": "import sys\nif __name__ == '__main__':\n    sys.exit(3)\n"}
    with patch.object(cc, "run_code", _run_here):
        res = await cc.reader_smoke(T10, broken, "harness.py", "benchmark_comparison.json", ["produce_report"])
    assert res.verdict == "skip"


@pytest.mark.asyncio
async def test_the_job_smoke_runs_the_reader_check_after_a_clean_import():
    rows = [{"node_key": "T7", "title": "engine", "output_text": T7}, {"node_key": "T8", "title": "baseline", "output_text": T8},
            {"node_key": "T9", "title": "harness", "output_text": T9}]
    class _Res:
        def mappings(self):
            return self

        def all(self):
            return rows

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *a, **k):
            return _Res()

    with patch("app.database.async_session", lambda: _Sess()), patch.object(cc, "run_code", _run_here):
        res = await jf.job_exec_smoke("62bcf026", "T10", T10)
    assert res.verdict == "fail" and "§17.3770" in res.reason


@pytest.mark.asyncio
async def test_a_module_being_redone_is_lent_to_the_writer_and_the_reader_still_fails():
    """Live (21:31 UTC): T7 was rerun beside T10; with engine.py missing the harness could not run and the check
    skipped. T7's latest draft is lent to the writer for this check alone."""
    rows = [{"node_key": "T7", "title": "engine", "output_text": T7, "status": "running"},
            {"node_key": "T8", "title": "baseline", "output_text": T8, "status": "done"},
            {"node_key": "T9", "title": "harness", "output_text": T9, "status": "done"}]

    class _Res:
        def __init__(self, r):
            self.r = r

        def mappings(self):
            return self

        def all(self):
            return self.r

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *a, **k):
            return _Res(rows)

    seen = []

    async def _spy(files, command, **kw):
        seen.append((sorted(files), command))
        return await _run_here(files, command, **kw)

    with patch("app.database.async_session", lambda: _Sess()), patch.object(cc, "run_code", _spy):
        res = await jf.job_exec_smoke("62bcf026", "T10", T10)
    assert res.verdict == "fail" and "§17.3770" in res.reason
    first, second = seen
    assert "engine.py" not in first[0]                       # the step's own run: finished steps only
    assert "engine.py" in second[0] and second[1] == ["python", "_reader_check.py"]
