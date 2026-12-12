"""§17.2394 — `stdlib_attrs` answers "does standard-library module m have name n" without importing what a draft
names. It imported every `from m import n` the draft wrote, then `m.n` as a submodule: `from venv import __main__` ran
venv's argument parser on the orchestrator's own argv and raised `SystemExit` past every `except Exception` (the
orchestrator's loop stopped); `antigravity` opens a browser, `this` prints to stdout."""
from __future__ import annotations

import sys

import pytest

from app.modules import engine_contracts as ec

PATH = "tests/test_x.py"


def test_a_program_module_a_draft_names_is_never_run(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["run_server", "--help"])      # what venv's parser would read
    for m in ("antigravity", "this", "venv.__main__"):
        monkeypatch.delitem(sys.modules, m, raising=False)
    code = ("# tests/test_x.py\nfrom venv import __main__\nfrom antigravity import fly\nimport this\n"
            "from json import loads, parse\nthis.d\n")
    try:
        got = ec.stdlib_attrs({PATH: code})
    except BaseException as exc:                                    # noqa: BLE001 — the defect under test
        pytest.fail(f"stdlib_attrs raised {type(exc).__name__}: {exc}")
    assert "antigravity" not in sys.modules and "this" not in sys.modules and "venv.__main__" not in sys.modules
    assert capsys.readouterr().out == ""
    # the listed module is still judged; the unlisted ones are unknown, never a finding
    assert got == ["`tests/test_x.py` imports `parse` from `json`, which has no such name -- `ImportError` before "
                   "any test runs"], got


def test_a_submodule_is_found_without_importing_it():
    code = ("# tests/test_x.py\nimport logging\nimport xml\nfrom logging import handlers\nfrom email import nothing_here\n"
            "def test_a():\n    logging.handlers\n    xml.etree\n    logging.nope\n")
    got = ec.stdlib_attrs({PATH: code})
    assert got == [
        "`tests/test_x.py` imports `nothing_here` from `email`, which has no such name -- `ImportError` before any "
        "test runs",
        "`tests/test_x.py:9` reads `logging.nope`, but the `logging` module (`import logging`, line 2) has no `nope` "
        "-- `AttributeError` the instant it runs"], got


def test_only_listed_modules_are_ever_imported():
    assert "antigravity" not in ec.STDLIB_INSPECTABLE and "this" not in ec.STDLIB_INSPECTABLE
    assert not any(m.endswith("__main__") or m.split(".")[0] in {"venv", "turtle", "tkinter", "idlelib", "webbrowser"}
                   for m in ec.STDLIB_INSPECTABLE)
    assert all(m.split(".")[0] in sys.stdlib_module_names for m in ec.STDLIB_INSPECTABLE)
    assert ec._stdlib_names("antigravity") is None and ec._stdlib_has("venv", "__main__") is True
