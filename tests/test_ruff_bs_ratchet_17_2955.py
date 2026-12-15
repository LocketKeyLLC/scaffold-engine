"""§17.2955 — ruff's B and S families are a ratchet over the repo (scripts/ruff_ratchet.py): a new violation fails,
the existing ones are counted per (file, rule) in tests/fixtures/ruff_bs_baseline.json, and no source line is
rewritten (no --add-noqa, no RUF100 autofix: §17.1059)."""
from __future__ import annotations

import importlib.util
import shutil
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ruff_ratchet", ROOT / "scripts" / "ruff_ratchet.py")
rr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rr)

needs_ruff = pytest.mark.skipif(shutil.which("ruff") is None, reason="ruff is not in this image")


def test_a_rise_and_a_new_pair_are_new_a_drop_is_fixed_an_equal_count_is_neither():
    baseline = {"app/a.py::S603": 2, "app/a.py::B904": 1, "app/b.py::S110": 3, "app/c.py::S608": 1}
    now = {"app/a.py::S603": 3, "app/a.py::B904": 1, "app/b.py::S110": 1, "app/d.py::S105": 1}
    new, fixed = rr.compare(baseline, now)
    assert new == ["app/a.py::S603: 2 -> 3", "app/d.py::S105: 0 -> 1"]
    assert fixed == ["app/b.py::S110: 3 -> 1", "app/c.py::S608: 1 -> 0"]
    assert rr.compare(baseline, dict(baseline)) == ([], [])


@needs_ruff
def test_measure_counts_per_file_and_rule_skips_test_asserts_and_the_fixtures(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "m.py").write_text(
        "import subprocess\n\n\ndef f(a, b):\n    subprocess.run(a)\n    subprocess.run(b)\n"
        "    try:\n        return 1\n    except KeyError:\n        raise ValueError('x')\n")
    (tmp_path / "tests" / "fixtures").mkdir(parents=True)
    (tmp_path / "tests" / "test_m.py").write_text("def test_m():\n    assert 1\n")
    (tmp_path / "tests" / "fixtures" / "bad.py").write_text("import subprocess\nsubprocess.run(x)\n")
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
    got = rr.measure(tmp_path, scope=("app", "tests"))
    assert got == {"app/m.py::B904": 1, "app/m.py::S603": 2}


def test_the_rules_stay_out_of_the_commit_hook_and_the_engine_lint():
    """B/S live in the ratchet only: pyproject's select is the commit hook's and the engine's lab linter's."""
    lint = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["ruff"]["lint"]
    assert not {"B", "S"} & set(lint["select"])
    assert "RUF100" not in lint["select"]
    assert "fastapi.Depends" in lint["flake8-bugbear"]["extend-immutable-calls"]


@needs_ruff
def test_the_repo_adds_no_b_or_s_violation_and_the_baseline_is_tight():
    new, fixed = rr.compare(rr.load_baseline(), rr.measure())
    assert not new, ("§17.2955: new ruff B/S violations (fix them; the baseline is not for admitting new ones):\n"
                     + "\n".join(new))
    assert not fixed, ("§17.2955: violations fixed, the baseline still allows them: run "
                       "`python3 scripts/ruff_ratchet.py --write` and commit tests/fixtures/ruff_bs_baseline.json:\n"
                       + "\n".join(fixed))
