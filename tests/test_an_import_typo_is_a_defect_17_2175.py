"""§17.2175 — an import TYPO is a defect; only a module the sandbox does not have is "cannot run standalone".

Any `ImportError` in stderr used to be a skip, so `from collections import OrderedDictt` passed the exec gate.
"""
from unittest.mock import AsyncMock

import pytest

from app.sandbox import codegen_check
from app.sandbox.client import CodeRunResult


def _patch_run(monkeypatch, stderr: str):
    monkeypatch.setattr(codegen_check, "run_code",
                        AsyncMock(return_value=CodeRunResult(ok=False, exit_code=1, stderr=stderr)))


@pytest.mark.asyncio
@pytest.mark.parametrize("stderr,verdict", [
    ("Traceback (most recent call last):\n  File \"solution.py\", line 1, in <module>\n"
     "ImportError: cannot import name 'OrderedDictt' from 'collections' (/usr/lib/python3.12/collections/__init__.py)",
     "fail"),
    ("Traceback...\nModuleNotFoundError: No module named 'collections.abcd'", "fail"),      # stdlib, mistyped
    ("Traceback...\nModuleNotFoundError: No module named 'table'", "skip"),                 # sibling module
    ("Traceback...\nModuleNotFoundError: No module named 'pandas'", "skip"),                # not installed
    ("Traceback...\nImportError: libGL.so.1: cannot open shared object file: No such file or directory", "skip"),
    ("Traceback...\nImportError: attempted relative import with no known parent package", "skip"),
])
async def test_import_failures_are_classified(monkeypatch, stderr, verdict):
    _patch_run(monkeypatch, stderr)
    r = await codegen_check.codegen_exec_smoke("```python\nfrom collections import OrderedDictt\n```")
    assert r.verdict == verdict, (stderr, r.reason)


def test_a_typo_in_a_traceback_that_also_names_a_missing_module_follows_the_last_error():
    # the raised error is the LAST one; an earlier handled ModuleNotFoundError in the chain does not decide
    chained = ("ModuleNotFoundError: No module named 'ujson'\n\nDuring handling of the above exception, another "
               "exception occurred:\n\nModuleNotFoundError: No module named 'jsonn'")
    assert codegen_check._import_miss(chained) is True                 # neither is stdlib: cannot tell, skip
    assert codegen_check._import_miss("ModuleNotFoundError: No module named 'jsonn'\n\nDuring handling...\n"
                                      "ModuleNotFoundError: No module named 'json.toolz'") is False
