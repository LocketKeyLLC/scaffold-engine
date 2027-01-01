"""§17.4110 — a `<<step …>>` / `<<file …>>` marker the deliverable wrote in a pair of backticks is placed like a bare one.

Live (job 62bcf026 T16, 2027-01-01 10:43, the rerun after §17.4100): the reply wrote all ten markers as
`` `<<step T2>>` `` and `` `<<file cli.py>>` `` -- the instruction itself shows them in backticks -- and the engine
matched only a bare marker: placed=[] for the files and the documents, the ten markers left raw under their headings and
every finished file and document added a second time at the end. The reply is the live one
(tests/fixtures/t16_reply_with_backticked_markers_2027_01_01.txt); the documents' and files' first lines are the live ones.
"""
from __future__ import annotations

from pathlib import Path

from app.modules.package_files import assemble, assemble_documents

REPLY = (Path(__file__).parent / "fixtures" / "t16_reply_with_backticked_markers_2027_01_01.txt").read_text()
DOCS = {
    "T2": ("Write algorithm design section", "# Inference by Binary Collapse — Design Document, Part 1\n\nScope of this part: the algorithm."),
    "T3": ("Write limits section", "## Limits\n\n### What the method cannot do\n\nIt cannot invent a rule."),
    "T4": ("Define benchmark protocol", "# Inference by Binary Collapse — Design Document, Part 2\n\nScope of this part: the protocol."),
    "T13": ("Record smoke-test in design doc", "## Part 3 — Test Record: Smoke Test and Measured Run\n\n### 3.1 Smoke test, 2026-12-27\n\nRun by hand."),
    "T14": ("Write run instructions", "## Before you start\n\nPut every delivered file in one directory."),
}
FILES = {n: f"# {n}\n\"\"\"The finished {n}.\"\"\"\n\nVALUE = 1\n" for n in
         ("engine.py", "baseline.py", "harness.py", "reporter.py", "cli.py")}


def test_the_live_reply_places_every_file_and_document_and_adds_none():
    out, files_done = assemble(REPLY, FILES)
    out, docs_done = assemble_documents(out, DOCS)
    assert sorted(files_done["placed"]) == sorted(FILES) and files_done["added"] == []
    assert docs_done["placed"] == ["T2", "T3", "T4", "T13", "T14"] and docs_done["added"] == []
    assert "<<" not in out and "as the job's" not in out
    for body in [b for _t, b in DOCS.values()] + list(FILES.values()):
        assert out.count(body.strip()) == 1
    # each file sits where its marker was: under its own list entry, in the order the reply wrote them
    at = [out.index(f"# {n}\n") for n in ("engine.py", "baseline.py", "harness.py", "reporter.py", "cli.py")]
    assert at == sorted(at) and out.index("## 3. Run Instructions") > at[-1]


def test_a_marker_named_in_a_sentence_or_with_one_backtick_is_not_placed():
    prose = "Write `<<file cli.py>>` by itself.\n`<<file cli.py>>\n<<file cli.py>>`\n"
    out, done = assemble(prose, FILES)
    assert done["placed"] == [] and out.startswith(prose.rstrip())
    out, done = assemble_documents("See `<<step T14>>` below.\n`<<step T14>>\n", DOCS)
    assert done["placed"] == []


def test_a_bare_marker_is_still_placed():
    out, done = assemble("## Program\n\n<<file cli.py>>\n", FILES)
    assert done["placed"] == ["cli.py"] and "<<" not in out
    out, done = assemble_documents("## Run\n\n<<step T14>>\n", DOCS)
    assert done["placed"] == ["T14"] and "<<" not in out
