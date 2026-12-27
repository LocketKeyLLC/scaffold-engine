"""§17.3890 — a step's output does not open with the model narrating its own task.

Live (job 62bcf026 T15, 2026-12-27 17:25): after a §17.377 refusal ("cite T11") the retry's report opened with "This
is a validation node. I must produce a coverage-plus-verdicts report citing T11 inside MET/NOT MET/UNKNOWN claim
lines, …". Over all 1,040 stored step outputs the opener matches three -- the two older jobs' below and this one.
"""
from __future__ import annotations

import inspect
import json
import pathlib

from app.modules import execution_agent as ea
from app.modules.self_talk import strip_self_talk

FIX = pathlib.Path(__file__).parent / "fixtures"
T15 = (FIX / "t15_report_opening_with_self_talk_2026_12_27.txt").read_text()
OLDER = {x["k"]: x["o"] for x in json.loads((FIX / "self_talk_openings_older_jobs.json").read_text())}


def test_the_live_report_starts_at_its_coverage():
    assert T15.startswith("This is a validation node. I must produce")
    out = strip_self_talk(T15)
    assert out.startswith("## Coverage") and out == T15.split("\n\n", 1)[1].lstrip()


def test_the_older_jobs_openers_go_and_a_report_that_opens_with_its_heading_stays():
    for key in ("f00ea97f T27", "5b4880c0 API_CONGRESS_TRADES"):
        assert strip_self_talk(OLDER[key]) != OLDER[key] and not strip_self_talk(OLDER[key]).startswith("This is"), key
    assert strip_self_talk(OLDER["f00ea97f API_CONGRESS_TRADES"]) == OLDER["f00ea97f API_CONGRESS_TRADES"]


def test_content_that_merely_starts_alike_is_kept_and_nothing_is_emptied():
    for text in ("This is a short note on the result.\n\nMore.", "I must stress that the run was on CPU.\n\nMore.",
                 "- I must produce the list\n\nMore.", "This is a validation node."):
        assert strip_self_talk(text) == text


def test_only_text_steps_are_stripped_after_generation():
    src = inspect.getsource(ea._redraw_if_unchanged)
    assert 'if str(tool or "").lower() != "codegen":' in src and "strip_self_talk(out, node_key=node_key)" in src
