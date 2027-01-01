"""§17.4100 — a finished code step that imports a name whose interface changed is reopened.

Live (job 62bcf026): T11's `cli.py` was built on T9's harness as it stood 2026-12-27 01:25 (`t9_then`); T9's scoring
review then changed `score_with_ollama` to return `{"scores", "no_preference"}` (`t9_now`) and T11 stayed done --
`cli.py score` printed "Scored 2 questions". The fixture is the two T9 versions and T11's code, as they were.
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path

from app.modules import execution_agent as ea
from app.modules.stale_importers import changed_names, imported_names

F = json.loads((Path(__file__).parent / "fixtures" / "t9_t11_interfaces_2026_12_31.json").read_text())


def test_t11_imports_what_t9_changed():
    names = imported_names(F["t11"], {"harness"})
    assert names == {"run", "score_with_ollama", "ensure_task_set"}
    assert changed_names(F["t9_then"], F["t9_now"], names) == ["run", "score_with_ollama"]


def test_an_unchanged_interface_is_not_a_change():
    names = imported_names(F["t11"], {"harness"})
    assert changed_names(F["t9_now"], F["t9_now"], names) == []
    assert changed_names(F["t9_then"], F["t9_now"], {"ensure_task_set"}) == []


def test_a_module_import_and_its_attributes_count():
    code = "```python\n# cli.py\nimport harness\n\ndef main():\n    return harness.score_with_ollama([])\n```\n"
    assert imported_names(code, {"harness"}) == {"score_with_ollama"}
    assert imported_names(code, {"engine"}) == set()


def test_the_executor_checks_after_a_step_settles():
    src = inspect.getsource(ea.execute_next_node)
    i = src.index("node_written = await _set_node_status(")
    assert "await reopen_stale_importers(db, job_id, node_key, tool=tool, status=final_status)" in src[i:]
