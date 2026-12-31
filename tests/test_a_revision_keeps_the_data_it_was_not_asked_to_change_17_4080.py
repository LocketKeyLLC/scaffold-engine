"""§17.4080 — a code step revising its last version keeps the data it was not asked to change.

Live (job 62bcf026 T9, 2026-12-27): the operator's scoring review asked only how the scores are requested from Ollama
("keep everything else as it is"); the revision, on the same inputs, also rewrote `TASK_SET`, the embedded benchmark
questions. The fixtures are the version it revised, the version it wrote, and the step's text before and after the
review, as they were.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from app.modules.revision_guard import added_text, keep_unasked_data

FIX = Path(__file__).parent / "fixtures"
BEFORE = (FIX / "t9_harness_before_scoring_review_2026_12_27.txt").read_text()
AFTER = (FIX / "t9_harness_after_scoring_review_2026_12_27.txt").read_text()
STEP_BEFORE, STEP_AFTER = (FIX / "t9_scoring_review_ask_2026_12_27.txt").read_text().split("\n=====AFTER=====\n")
ASK = added_text(STEP_BEFORE, STEP_AFTER)


def _defs(output: str) -> dict[str, str]:
    src = re.search(r"```python\n(.*?)```", output, re.S).group(1)
    return {getattr(n, "name", None) or ast.unparse(getattr(n, "targets", [None])[0] or n): ast.get_source_segment(src, n)
            for n in ast.parse(src).body if not isinstance(n, (ast.Import, ast.ImportFrom, ast.Expr))}


def test_the_live_revision_gets_its_task_set_back():
    assert "Operator review 2026-12-27" in ASK and "TASK_SET" not in ASK
    assert _defs(BEFORE)["TASK_SET"] != _defs(AFTER)["TASK_SET"]
    out, restored = keep_unasked_data(BEFORE, AFTER, ASK)
    assert "harness.py:TASK_SET" in restored
    got, before, after = _defs(out), _defs(BEFORE), _defs(AFTER)
    assert got["TASK_SET"] == before["TASK_SET"]
    # the asked change stands: the scoring functions are as the revision wrote them
    for name in ("score_with_ollama", "_request_scores_once", "_score_prompt"):
        assert got[name] == after[name]
    assert set(got) == set(after)


def test_a_named_definition_is_left_as_drawn():
    out, restored = keep_unasked_data(BEFORE, AFTER, ASK + "\nAlso correct `TASK_SET` Q5 to match T5.")
    assert "harness.py:TASK_SET" not in restored
    assert _defs(out)["TASK_SET"] == _defs(AFTER)["TASK_SET"]


def _out(code: str) -> str:
    return "```python\n# m.py\n" + code + "```\n"


def test_data_built_from_a_changed_helper_is_left_as_drawn():
    base = _out("def mk(a):\n    return a\n\nROWS = [mk(1), mk(2)]\n")
    new = _out("def mk(a, b=0):\n    return a + b\n\nROWS = [mk(1, 1), mk(2)]\n")
    assert keep_unasked_data(base, new, "Review: make the rows sum higher.") == (new, [])


def test_functions_and_added_names_are_left_as_drawn():
    base = _out("LIMIT = 3\n\ndef f():\n    return LIMIT\n")
    new = _out("LIMIT = 5\nEXTRA = 1\n\ndef f():\n    return LIMIT + EXTRA\n")
    out, restored = keep_unasked_data(base, new, "make f add EXTRA")
    assert restored == ["m.py:LIMIT"]
    assert out == _out("LIMIT = 3\nEXTRA = 1\n\ndef f():\n    return LIMIT + EXTRA\n")


def test_an_unparseable_draft_is_left_alone():
    base = _out("A = 1\n")
    new = _out("A = 2\ndef broken(:\n")
    assert keep_unasked_data(base, new, "Review: fix f.") == (new, [])


def test_a_rerun_with_no_ask_is_left_as_drawn():
    """Live (T9, 2026-12-26 19:55): a plain rerun replaced twelve invented questions with the approved ones."""
    base = _out("ROWS = ['invented']\n")
    new = _out("ROWS = ['approved']\n")
    assert keep_unasked_data(base, new, "") == (new, [])
    assert keep_unasked_data(BEFORE, AFTER, "  \n") == (AFTER, [])


def test_added_text_is_what_the_edit_added():
    assert added_text("Do X.", "Do X.\n\nReview: fix Y.").strip() == "Review: fix Y."
