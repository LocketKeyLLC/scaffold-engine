"""§17.3560 — "1. … 2. … 8. …" typed on one line answers all eight questions, not one.

Live (job 16dc38cf, 2026-12-25): the operator answered the brief's eight questions on one line, "1. faster, more
aquirate responses … 2. science/engineering primarily … 8. a design document first." Only "(k)" markers were read
inline (§17.1984), and the line-start reader found "1." and took the whole blob as answer 1, so the inline reading was
never tried. Keyword matching recovered three; the other five came back as ASK1–ASK5 "Decide with the operator" steps
for questions the operator had just answered. The brief and the answers are the live ones.
"""
from __future__ import annotations

import json
import pathlib

from app.modules import unanswered as ua

BRIEF = json.loads((pathlib.Path(__file__).parent / "fixtures" / "all_options_brief_2026_12_25.json").read_text())


def test_the_live_one_line_answers_resolve_every_question():
    got = ua.answers(BRIEF)
    assert len(got) == 8 and all(p["answered"] for p in got)
    assert ua.unresolved(BRIEF) == []


def test_each_live_answer_sits_beside_its_own_question():
    got = {BRIEF["ambiguities"].index(p["question"]) + 1: p["answer"] for p in ua.answers(BRIEF)}
    assert got[2].startswith("science/engineering primarily")
    assert got[5] == "my laptop."
    assert got[7].startswith("let the plan choose.")
    assert got[8].startswith("a design document first.")
    assert "science/engineering" not in got[1]


AMB = ["Which database?", "Which port?", "Which region?"]


def _ans(blob: str) -> dict[int, str]:
    return {AMB.index(p["question"]) + 1: p["answer"] for p in ua.parse_numbered(blob, AMB)}


def test_the_paren_close_form_on_one_line_also_reads():
    assert _ans("1) postgres 2) 8080 3) us-east") == {1: "postgres", 2: "8080", 3: "us-east"}


def test_decimals_versions_and_prose_numbers_are_not_markers():
    # no run starting at 1 → the dot form contributes nothing; line-start reading keeps the single answer
    assert _ans("1. postgres 16.4 on port 5432, version 2.0 then 3.5 GB") == {1: "postgres 16.4 on port 5432, version 2.0 then 3.5 GB"}
    assert ua.parse_numbered("it costs about 2. Then 3. more later", AMB) == []


def test_line_per_answer_still_wins_when_it_reads_as_many():
    assert _ans("1. postgres\n2. 8080\n3. us-east") == {1: "postgres", 2: "8080", 3: "us-east"}


def test_skipped_numbers_stay_open():
    got = ua.parse_numbered("1. postgres 3. us-east", AMB)
    assert [AMB.index(p["question"]) + 1 for p in got] == [1, 3]
