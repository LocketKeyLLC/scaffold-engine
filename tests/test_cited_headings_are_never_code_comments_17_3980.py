"""§17.3980 — the headings a rerun keeps for its kept later steps (§17.3930) are read outside fenced code.

Live (job 62bcf026 T9, harness.py, before its send-back 2026-12-28): with T10 and T11 built on it and kept, the engine
would have told the rerun "THIS STEP'S HEADINGS … Use exactly these headings, worded and numbered as here" followed by
"# harness.py", the "# -----" separators and the Python section comments. Over the 776 stored steps with finished
dependents, 139 outlines carried such lines (Python and shell comments inside fences); none of the lines dropped is a
Markdown heading.
"""
from __future__ import annotations

import pathlib

from app.modules import decision_pause as dp

FIX = pathlib.Path(__file__).parent / "fixtures"
T9 = (FIX / "t9_harness_with_comment_lines_2026_12_28.txt").read_text()
T13 = (FIX / "doc_t13_2026_12_27.txt").read_text()


def _heads(text: str) -> list[str]:
    return dp._OUTLINE_RE.findall(dp._FENCE_RE.sub("", text))


def test_the_live_harness_has_no_headings_to_keep():
    assert "# Measurement helpers" in T9 and dp._OUTLINE_RE.findall(T9)       # what the old reading listed
    assert _heads(T9) == []


def test_a_documents_headings_are_kept():
    assert _heads(T13) == ["## Part 3 — Test Record: Smoke Test and Measured Run",
                           "### 3.1 Smoke test, 2026-12-27", "### 3.2 Measured run, 2026-12-27"]


def test_a_heading_after_a_code_block_is_still_a_heading():
    text = "## Setup\n\n```bash\n# install\napt-get install -y curl\n```\n\n## Check\n\n```python\n# helpers\n```\n"
    assert _heads(text) == ["## Setup", "## Check"]
