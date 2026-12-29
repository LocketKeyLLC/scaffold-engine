"""§17.4040 — a `<<step …>>` marker the engine cannot place (a data step, a check, a wrong key) is removed with the
heading written for it, never left raw in the deliverable; and the deliverable is told which steps can be placed.

Live (job 62bcf026 T16, 2026-12-28 23:59): the reply wrote "### Task-Set Data" over `<<step T5>>`; T5 produced the
task set (data, not a document: `is_document` is false), so it was logged `unknown=['T5']` and the marker line stood in
the package as written. The reply is the live one (tests/fixtures/t16_reply_with_a_data_step_marker_2026_12_28.txt).
"""
from __future__ import annotations

from pathlib import Path

from app.modules.package_files import INSTRUCTION, assemble_documents

REPLY = (Path(__file__).parent / "fixtures" / "t16_reply_with_a_data_step_marker_2026_12_28.txt").read_text()
DOCS = {
    "T2": ("Write algorithm design section", "# Inference by Binary Collapse — Design Document, Part 1\n\nScope: the algorithm."),
    "T3": ("Write limits section", "## Limits\n\n### What the method cannot do\n\nIt cannot invent a rule."),
    "T4": ("Define benchmark protocol", "# Inference by Binary Collapse — Design Document, Part 2\n\nScope: the protocol."),
    "T13": ("Record smoke-test in design doc", "## Part 3 — Test Record: Smoke Test and Measured Run\n\nRun by hand."),
    "T14": ("Write run instructions", "## Before you start\n\nPut every delivered file in one directory."),
}


def test_the_live_data_step_marker_and_its_heading_are_removed():
    assert "### Task-Set Data\n\n<<step T5>>" in REPLY
    out, done = assemble_documents(REPLY, DOCS)
    assert done["unknown"] == ["T5"] and done["placed"] == ["T2", "T3", "T4", "T13", "T14"]
    assert "<<step" not in out and "Task-Set Data" not in out
    assert out.index(DOCS["T4"][1]) < out.index(DOCS["T13"][1])                # the sections around it stay in order
    for _t, body in DOCS.values():
        assert body in out


def test_a_bare_unknown_marker_goes_and_what_follows_stays():
    out, done = assemble_documents("Intro.\n\n<<step T99>>\n\nOutro.\n", {"T3": DOCS["T3"]})
    assert done["unknown"] == ["T99"] and "<<step" not in out and out.startswith("Intro.") and "Outro." in out


def test_the_deliverable_is_told_which_steps_can_be_placed():
    assert "Only a step that wrote a document can be placed this way" in INSTRUCTION
    assert "not one that produced data, code, a check or a decision" in INSTRUCTION
