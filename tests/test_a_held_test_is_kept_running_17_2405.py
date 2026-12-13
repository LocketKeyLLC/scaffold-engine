"""§17.2405 — a test the step is held to is kept RUNNING, not only by name. A retry under refusal pressure could keep
every held test's name and mark it `@pytest.mark.skip` (or empty its body): every name-based gate passed, pytest
exited 0 with every test skipped, and the sandbox called that "tests passed"."""
from __future__ import annotations

import subprocess
import sys
from unittest.mock import AsyncMock, patch

from app.modules.engine_contracts import hollowed_tests
from app.sandbox import engine_tests as et
from app.sandbox.client import CodeRunResult

PATH = "tests/test_paper_probe.py"
BEFORE = '''# tests/test_paper_probe.py
import pytest
from app.modules.paper_probe import probe


def test_probe_reads():
    assert probe("a") == "a"


def test_probe_refuses():
    with pytest.raises(ValueError):
        probe("")


def test_probe_counts():
    assert probe("b")
'''


def _draft(code: str) -> str:
    return f"```python\n{code}```\n"


def test_a_skipped_an_emptied_and_an_unchecked_held_test_are_each_named():
    after = '''# tests/test_paper_probe.py
import pytest
from app.modules.paper_probe import probe


@pytest.mark.skip(reason="flaky")
def test_probe_reads():
    assert probe("a") == "a"


def test_probe_refuses():
    pytest.skip("later")


def test_probe_counts():
    probe("b")


def test_new_one():
    pass
'''
    got = hollowed_tests(_draft(after), {"test_probe_reads", "test_probe_refuses", "test_probe_counts"},
                         {PATH: BEFORE})
    assert [g.split(" -- ")[0] for g in got] == [
        "`tests/test_paper_probe.py:7` marks `test_probe_reads`, a test this step is held to, "
        "`@pytest.mark.skip(reason='flaky')`",
        "`tests/test_paper_probe.py:12` calls `pytest.skip('later')` in `test_probe_refuses`, a test this step is "
        "held to",
        "`tests/test_paper_probe.py:15` keeps `test_probe_counts`, a test this step is held to, but it no longer "
        "checks anything (no `assert`, no `pytest.raises`, no `assert_*`)"], got


def test_a_whole_file_skip_and_a_body_of_pass_are_named_without_a_copy():
    after = '''# tests/test_paper_probe.py
import pytest

pytestmark = pytest.mark.skip(reason="wip")


def test_probe_reads():
    pass


def test_probe_counts():
    assert True
'''
    got = hollowed_tests(_draft(after), {"test_probe_reads", "test_probe_counts"})
    assert len(got) == 2, got
    assert got[0].startswith("`tests/test_paper_probe.py:4` skips the whole file"), got
    assert got[1].startswith("`tests/test_paper_probe.py:7` keeps `test_probe_reads`"), got


def test_held_tests_kept_as_they_were_and_unheld_ones_pass():
    assert hollowed_tests(_draft(BEFORE), {"test_probe_reads", "test_probe_refuses", "test_probe_counts"},
                          {PATH: BEFORE}) == []
    skipping_new = BEFORE + '\n\n@pytest.mark.skip\ndef test_brand_new():\n    pass\n'
    assert hollowed_tests(_draft(skipping_new), {"test_probe_reads", "test_probe_counts"}, {PATH: BEFORE}) == []
    already = BEFORE.replace("def test_probe_counts", "@pytest.mark.skipif(sys.platform == 'win32', reason='x')\n"
                             "def test_probe_counts")
    assert hollowed_tests(_draft(already), {"test_probe_counts"}, {PATH: already}) == []   # the mark was there


def _pytest_output(tmp_path, body: str) -> str:
    f = tmp_path / "test_s.py"
    f.write_text(body)
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "-c", "/dev/null",
                        "--rootdir", str(tmp_path), "-o", "xfail_strict=true", str(f)],
                       capture_output=True, text=True, cwd=tmp_path, timeout=60)
    return r.stdout


def test_a_run_that_skipped_everything_is_not_a_pass(tmp_path):
    skipped = _pytest_output(tmp_path, "import pytest\n\n@pytest.mark.skip\ndef test_a():\n    assert 0\n\n"
                                       "def test_b():\n    pytest.skip('x')\n\n@pytest.mark.xfail\ndef test_c():\n"
                                       "    assert 0\n")
    assert et.all_skipped(skipped), skipped
    mixed = _pytest_output(tmp_path, "import pytest\n\n@pytest.mark.skip\ndef test_a():\n    assert 0\n\n"
                                     "def test_b():\n    assert 1\n")
    assert not et.all_skipped(mixed), mixed
    assert not et.all_skipped("1 passed")


async def test_the_sandbox_fails_a_run_whose_tests_were_all_skipped(tmp_path):
    out = _pytest_output(tmp_path, "import pytest\n\n@pytest.mark.skip\ndef test_a():\n    assert 0\n")
    step = {"node_key": "T1", "title": "probe", "prompt_template": "", "tool": "CodeGen"}
    output = ("```python\n# app/modules/paper_probe.py\ndef probe(q):\n    return q\n```\n"
              "```python\n# tests/test_paper_probe.py\nimport pytest\n\n@pytest.mark.skip\ndef test_a():\n"
              "    assert 0\n```\n")
    run = AsyncMock(return_value=CodeRunResult(ok=True, exit_code=0, stdout=out))
    with patch.object(et.settings, "engine_test_check_enabled", True), \
         patch.object(et.settings, "engine_test_url", "http://sandbox.test.invalid:8020"), \
         patch.object(et, "_sandbox_engine", new=AsyncMock(return_value="d1")), \
         patch.object(et, "_local_digest", return_value="d1"), \
         patch.object(et, "run_code", new=run):
        res = await et.check(output, step, [])
    assert res.verdict == "fail" and "every test was skipped" in res.reason, res
    assert "xfail_strict=true" in run.await_args.args[1]
