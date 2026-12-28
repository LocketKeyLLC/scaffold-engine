"""§17.4030 — a document placed at `<<step …>>` keeps its own heading; the deliverable's heading right above the
marker is dropped when it names the same section, and kept when it names something else.

Live (job 62bcf026 T16, 2026-12-28 23:00, the first package placed entirely by marker): "### Limits" stood over T3's
"## Limits" and "### Part 3 — Test Record: Smoke Test and Measured Run" over T13's own copy of it. The reply is the
live one (tests/fixtures/t16_reply_with_step_markers_2026_12_28.txt); the documents' first lines are the live ones.
"""
from __future__ import annotations

from pathlib import Path

from app.modules.package_files import assemble_documents, same_heading

REPLY = (Path(__file__).parent / "fixtures" / "t16_reply_with_step_markers_2026_12_28.txt").read_text()
DOCS = {
    "T2": ("Write algorithm design section", "# Inference by Binary Collapse — Design Document, Part 1\n\nScope of this part: the algorithm."),
    "T3": ("Write limits section", "## Limits\n\n### What the method cannot do\n\nIt cannot invent a rule."),
    "T4": ("Define benchmark protocol", "# Inference by Binary Collapse — Design Document, Part 2\n\nScope of this part: the protocol."),
    "T13": ("Record smoke-test in design doc", "## Part 3 — Test Record: Smoke Test and Measured Run\n\n### 3.1 Smoke test, 2026-12-27\n\nRun by hand."),
    "T14": ("Write run instructions", "## Before you start\n\nPut every delivered file in one directory."),
}


def _stacked(out: str) -> list[tuple[str, str]]:
    lines = [ln for ln in out.split("\n") if ln.strip()]
    return [(a, b) for a, b in zip(lines, lines[1:], strict=False) if a.startswith("#") and b.startswith("#")]


def test_the_live_package_has_no_heading_twice_and_keeps_the_others():
    out, done = assemble_documents(REPLY, DOCS)
    assert done["placed"] == ["T2", "T3", "T4", "T13", "T14"] and done["heading_dropped"] == ["T3", "T13"]
    assert out.count("Limits\n") == 1 and out.count("Part 3 — Test Record: Smoke Test and Measured Run") == 1
    assert ("### Limits", "## Limits") not in _stacked(out)
    # different headings stay: the deliverable's says what the document's does not
    assert ("### Part 1 — Algorithm", "# Inference by Binary Collapse — Design Document, Part 1") in _stacked(out)
    assert ("## Plain-language run instructions", "## Before you start") in _stacked(out)
    for _t, body in DOCS.values():
        assert body in out                                                     # each document word for word


def test_same_heading_reads_words_not_marks_or_case():
    assert same_heading("Limits", "LIMITS")
    assert same_heading("Part 3 — Test Record: Smoke Test and Measured Run", "Part 3 - test record, smoke test and measured run")
    assert same_heading("Test record", "Part 3 — Test Record")                  # one's words all in the other's
    assert not same_heading("Part 1 — Algorithm", "Inference by Binary Collapse — Design Document, Part 1")
    assert not same_heading("Plain-language run instructions", "Before you start")
    assert not same_heading("", "Limits")
    assert not same_heading("Design", "Inference by Binary Collapse — Design Document, Part 1")   # one generic word


def test_a_marker_with_no_heading_above_or_a_document_with_none_is_placed_as_before():
    out, done = assemble_documents("Intro.\n\n<<step T3>>\n\n## Notes\n\n<<step T9>>\n", {"T3": DOCS["T3"]})
    assert out.startswith("Intro.\n\n## Limits") and done["unknown"] == ["T9"] and "heading_dropped" not in done
    plain = {"T5": ("Data", "Plain text with no heading.")}
    out, done = assemble_documents("## Data\n\n<<step T5>>\n", plain)
    assert out == "## Data\n\nPlain text with no heading.\n" and "heading_dropped" not in done
