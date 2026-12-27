"""§17.3870 — a section the deliverable wrote in its own words for a finished document gets that document's text
under its own heading; the document is not added a second time at the end.

Live (job 62bcf026 T16, 2026-12-27 16:00 UTC): the deliverable used no `<<step>>` markers and restated the design
parts and the run instructions in its own Parts 1-4 and 6; §17.3860 then added the five finished documents in full at
the end, so each was in the package twice. The draft and documents below are the live ones.
"""
from __future__ import annotations

import pathlib
import re

from app.modules import package_files as pf

FIX = pathlib.Path(__file__).parent / "fixtures"
DOCS = {k: (k, (FIX / f"doc_{k.lower()}_2026_12_27.txt").read_text()) for k in ("T2", "T3", "T4", "T13", "T14")}
RESTATING = (FIX / "doc_t16_restating_documents_2026_12_27.txt").read_text()
POINTING = (FIX / "doc_t16_pointing_upstream_2026_12_27.txt").read_text()
PART = {"T2": "## Part 1", "T3": "## Part 2", "T4": "## Part 3", "T13": "## Part 4", "T14": "## Part 6"}


def _section(out: str, head: str) -> str:
    """From ``head`` to the next of the deliverable's own parts (a document's text has `## ` headings of its own)."""
    at = out.index(head)
    nxt = re.search(r"(?m)^## (?:Part \d|Program files)", out[at + 3:])
    return out[at: at + 3 + nxt.start()] if nxt else out[at:]


def test_the_live_restated_parts_become_the_documents_and_nothing_is_added():
    out, done = pf.assemble_documents(RESTATING, DOCS)
    assert done["replaced"] == ["T2", "T3", "T4", "T13", "T14"] and done["added"] == []
    for key, head in PART.items():
        body = DOCS[key][1].strip()
        at = out.index(head)
        line_end = out.index("\n", at)
        assert out.count(body) == 1 and out[line_end:].lstrip().startswith(body), key   # once, right under its heading
    assert "## Documents (as the job's steps wrote them)" not in out


def test_the_program_and_coherence_parts_and_the_code_stay():
    out, _ = pf.assemble_documents(RESTATING, DOCS)
    for head in ("## Part 5 — The Program", "## Part 7 — Coherence Note"):
        assert _section(out, head) == _section(RESTATING, head)
    tail = RESTATING[RESTATING.index("## Program files"):]
    assert tail.strip() in out


def test_a_draft_that_only_points_upstream_still_gets_them_added():
    out, done = pf.assemble_documents(POINTING, DOCS)
    assert done.get("replaced", []) == [] and done["added"] == ["T2", "T3", "T4", "T13", "T14"]
    assert all(out.count(body.strip()) == 1 for _t, body in DOCS.values())


def test_the_result_is_stable_and_a_short_or_mixed_section_is_left_alone():
    out, _ = pf.assemble_documents(RESTATING, DOCS)
    again, done = pf.assemble_documents(out, DOCS)
    assert again == out and done["added"] == []
    short = "## Limits\n\nThe method cannot do quantum work.\n"
    assert pf.assemble_documents(short, {"T3": DOCS["T3"]})[1].get("replaced", []) == []


SUBSECTIONS = (FIX / "doc_t16_restating_in_subsections_2026_12_27.txt").read_text()


def test_restated_subsections_are_replaced_too_17_3871():
    """§17.3871 — live (16:40): the deliverable put its own Parts 1-3 as `###` under "## Design Document" (T2, T4,
    T13 at 99/88/99% of their words); §17.3870 looked only at `##` sections and appended the three again."""
    out, done = pf.assemble_documents(SUBSECTIONS, DOCS)
    assert done["replaced"] == ["T2", "T4", "T13"] and done["added"] == ["T3"]
    for key, head in (("T2", "### Part 1"), ("T4", "### Part 2"), ("T13", "### Part 3")):
        line_end = out.index("\n", out.index(head))
        assert out[line_end:].lstrip().startswith(DOCS[key][1].strip()), key
    assert all(out.count(body.strip()) == 1 for _t, body in DOCS.values())
    assert pf.assemble_documents(out, DOCS)[0] == out                                      # stable
