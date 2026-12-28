"""§17.4030 — a document placed at `<<step …>>` keeps its own heading; the deliverable's heading right above the
marker is dropped when it names the same section (§17.4031: or the document is titled, a level-1 `#`), and kept when
it names something else.

Live (job 62bcf026 T16, 2026-12-28 23:00, the first package placed entirely by marker): "### Limits" stood over T3's
"## Limits" and "### Part 3 — Test Record: Smoke Test and Measured Run" over T13's own copy of it. The reply is the
live one (tests/fixtures/t16_reply_with_step_markers_2026_12_28.txt); the documents' first lines are the live ones.
§17.4031 — the next draw (23:30, after §17.4030 deployed) wrote longer headings the word match missed: "### Part 2 —
Limits: what the method cannot do, …", "### Part 4 — Test record: smoke test and measured run" over T13's "Part 3",
"### Part 3 — Benchmark protocol …" over T4's "# … Design Document, Part 2"
(tests/fixtures/t16_reply_with_descriptive_headings_2026_12_28.txt).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.modules.package_files import assemble_documents, same_heading

FIX = Path(__file__).parent / "fixtures"
REPLY = (FIX / "t16_reply_with_step_markers_2026_12_28.txt").read_text()
REPLY2 = (FIX / "t16_reply_with_descriptive_headings_2026_12_28.txt").read_text()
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


@pytest.mark.parametrize("reply", [REPLY, REPLY2], ids=["23:00", "23:30"])
def test_the_live_packages_have_no_heading_twice_and_keep_the_others(reply):
    out, done = assemble_documents(reply, DOCS)
    assert done["placed"] == ["T2", "T3", "T4", "T13", "T14"] and done["heading_dropped"] == ["T2", "T3", "T4", "T13"]
    openers = {body.split("\n", 1)[0] for _t, body in DOCS.values()}
    over_own = [(a, b) for a, b in _stacked(out) if b in openers]
    # no heading left over a placed document names its section again; T14's different one stays
    assert not [(a, b) for a, b in over_own if same_heading(a.lstrip("# "), b.lstrip("# "))]
    assert "## Before you start" in [b for _a, b in over_own]
    assert "Part 4 — Test record" not in out and "Part 3 — Benchmark protocol" not in out
    for _t, body in DOCS.values():
        assert body in out                                                     # each document word for word


def test_same_heading_reads_words_not_marks_case_or_numbers():
    assert same_heading("Limits", "LIMITS")
    assert same_heading("Part 3 — Test Record: Smoke Test and Measured Run", "Part 3 - test record, smoke test and measured run")
    assert same_heading("Part 4 — Test record: smoke test and measured run", "Part 3 — Test Record: Smoke Test and Measured Run")
    assert same_heading("Part 2 — Limits: what the method cannot do, hypotheses, and known failure modes", "Limits")
    assert same_heading("Test record", "Part 3 — Test Record")                  # its two words all in the document's
    assert not same_heading("Design", "Inference by Binary Collapse — Design Document, Part 1")   # one generic word
    assert not same_heading("Plain-language run instructions", "Before you start")
    assert not same_heading("3. Run instructions", "Before you start")
    assert not same_heading("", "Limits") and not same_heading("Part 2", "Part 3")


def test_a_marker_with_no_heading_above_or_a_document_with_none_is_placed_as_before():
    out, done = assemble_documents("Intro.\n\n<<step T3>>\n\n## Notes\n\n<<step T9>>\n", {"T3": DOCS["T3"]})
    assert out.startswith("Intro.\n\n## Limits") and done["unknown"] == ["T9"] and "heading_dropped" not in done
    plain = {"T5": ("Data", "Plain text with no heading.")}
    out, done = assemble_documents("## Data\n\n<<step T5>>\n", plain)
    assert out == "## Data\n\nPlain text with no heading.\n" and "heading_dropped" not in done
