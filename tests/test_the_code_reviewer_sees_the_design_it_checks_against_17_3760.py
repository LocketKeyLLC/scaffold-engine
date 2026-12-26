"""§17.3760 — the code reviewer is shown the non-code work the step builds on (the design, the data), not only code.

Live (job 62bcf026 T9 "Implement benchmark harness", 2026-12-26 18:52 UTC): the harness embedded twelve questions the
approved task set (T5) never wrote, Q13's key letter pointing at "15 Ω", and the reviewer passed it. It was shown
only `collect_upstream_code` -- T7's and T8's code -- so T5, the 20 questions the harness was meant to copy, never
reached it. The outputs below are the live ones.
"""
from __future__ import annotations

import inspect
import pathlib
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.modules import execution_agent as ea
from app.modules import execution_verify as ev

FIX = pathlib.Path(__file__).parent / "fixtures"
T5 = (FIX / "t5_task_set_2026_12_26.txt").read_text()
T7 = (FIX / "t7_engine_third_review_2026_12_26.txt").read_text()
T8 = (FIX / "t8_baseline_2026_12_26.txt").read_text()
T9 = (FIX / "t9_harness_invented_questions_2026_12_26.txt").read_text()
UPS = {"T7": (T7, 0.95), "T8": (T8, 0.9), "T5": (T5, 0.95)}


def test_the_task_set_is_upstream_work_and_the_code_is_not():
    work = dict(ev.collect_upstream_work(UPS, settings.max_report_upstream_chars))
    assert list(work) == ["T5"]
    assert work["T5"] == T5                                                # whole at the step's approved-work budget
    for q in ("**Q11 — Kinematics", "**Q13 — Ohm's law", "Key: 4 Ω. Letter A."):
        assert q in work["T5"]


def test_over_budget_it_is_cut_fairly_and_marked():
    work = dict(ev.collect_upstream_work({"T5": T5, "T4": "Pass condition: strictly more accurate."}, 4000))
    assert work["T4"] == "Pass condition: strictly more accurate."        # a short one stays whole
    assert "[...truncated" in work["T5"] and len(work["T5"]) <= 4000


@pytest.mark.asyncio
async def test_the_reviewer_prompt_carries_it_and_the_rule():
    run = AsyncMock(return_value=("pass", "ok", 0.9))
    with patch.object(ev, "_run_verification", run):
        await ev._verify_codegen_output("Implement benchmark harness", T9,
                                        upstream_work=ev.collect_upstream_work(UPS, settings.max_report_upstream_chars),
                                        upstream_code=ev.collect_upstream_code(UPS))
    messages = run.await_args.args[0]
    user = messages[1]["content"]
    assert "UPSTREAM WORK THIS STEP BUILDS ON" in user and "**Q13 — Ohm's law" in user
    assert user.index("UPSTREAM WORK") < user.index("OUTPUT TO REVIEW")
    assert "adds or invents items the upstream does not have" in messages[0]["content"]


def test_the_executor_hands_the_reviewer_the_work_at_the_steps_budget():
    src = inspect.getsource(ea.execute_next_node)
    assert "upstream_work=collect_upstream_work(upstream_outputs, _up_budget)," in src
