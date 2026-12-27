"""§17.3910 — a step's output does not open with the model narrating its task under the title it gave itself.

Live (job 62bcf026 T15 rerun, 2026-12-27 19:50): "## Cross-Artifact Consistency Check" then "This is a validation
node. The task asks whether the design document, code, and instructions agree; …". §17.3890 tests the FIRST paragraph
and never touches a heading, so the narration under the title was kept. Over the 1,040 stored step outputs the shape
(an opening title line, then a narrating paragraph) matches this report and nothing else.
"""
from __future__ import annotations

import json
import pathlib

from app.modules.self_talk import strip_self_talk

FIX = pathlib.Path(__file__).parent / "fixtures"
LIVE = (FIX / "t15_report_self_talk_under_title_2026_12_27.txt").read_text()
EARLIER = (FIX / "t15_report_opening_with_self_talk_2026_12_27.txt").read_text()
OLDER = {x["k"]: x["o"] for x in json.loads((FIX / "self_talk_openings_older_jobs.json").read_text())}


def test_the_narration_under_the_title_goes_and_the_title_stays():
    assert LIVE.startswith("## Cross-Artifact Consistency Check\n\nThis is a validation node. The task asks")
    out = strip_self_talk(LIVE, node_key="T15")
    assert out.startswith("## Cross-Artifact Consistency Check\n\n## Coverage\n")
    assert "This is a validation node" not in out
    assert out.endswith(LIVE[LIVE.index("## Coverage"):])                    # everything after it, word for word


def test_a_title_over_real_content_is_untouched():
    for text in ("## Coverage\n\n- T7 (engine.py): defines R1–R11.",
                 "# Report\n\nThis is a short note on the result.\n\nMore.",
                 "# Report\n## Verdicts\n\nThis is a validation node.\n\nMore.",          # second heading: structure
                 "# Report\n\nThis is a validation node.",                              # would empty the body
                 "#hashtag first line\nThis is a validation step.\n\nMore."):          # not a heading
        assert strip_self_talk(text) == text, text


def test_the_first_paragraph_cases_hold():
    assert strip_self_talk(EARLIER).startswith("## Coverage")
    for key in ("f00ea97f T27", "5b4880c0 API_CONGRESS_TRADES"):
        assert not strip_self_talk(OLDER[key]).startswith("This is"), key
    assert strip_self_talk(OLDER["f00ea97f API_CONGRESS_TRADES"]) == OLDER["f00ea97f API_CONGRESS_TRADES"]
