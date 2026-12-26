"""§17.3730 — a step that reads approved work directly reads it whole; a module's interface says what it writes.

Live (job 62bcf026, 2026-12-26), both found reviewing T7–T11 after T11 passed:
- T9 "Implement benchmark harness" depended on T5 (the task set, approved at T6) as well as T7 and T8. With no decision
  to open it got the default 24,000-char upstream budget; the three came to ~30,400, T5 was cut in its middle
  ("[...truncated 6037 chars...]", Q5–Q17 gone) and the harness embedded twelve questions the design never wrote.
- T10 "Implement verdict reporter" was given the harness as its interface. `emit_report(...) -> None` said nothing of
  the JSON it writes, so the reporter read `comparison["methods"]` and crashed on the real output (KeyError).
The step outputs are the live ones.
"""
from __future__ import annotations

import json
import pathlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.modules import decision_pause as dp
from app.modules import execution_agent as ea
from app.modules.code_interface import python_interface, shrink_code

FIX = pathlib.Path(__file__).parent / "fixtures"
PLAN = json.loads((FIX / "approval_gate_plan_2026_12_25.json").read_text())
JOB = "62bcf026-0bc2-4ade-817f-f0765c48930a"
T5 = (FIX / "t5_task_set_2026_12_26.txt").read_text()
T7 = (FIX / "t7_engine_third_review_2026_12_26.txt").read_text()
T8 = (FIX / "t8_baseline_2026_12_26.txt").read_text()
T9 = (FIX / "t9_harness_invented_questions_2026_12_26.txt").read_text()


def _db(t6_status):
    plan = [{**r, "status": t6_status if r["node_key"] == "T6" else "done"} for r in PLAN]
    res = MagicMock()
    res.mappings.return_value.all.return_value = plan
    db = MagicMock()
    db.execute = AsyncMock(return_value=res)
    return db


@pytest.mark.asyncio
async def test_a_step_reading_approved_work_directly_gets_the_report_budget():
    keys, budget = await dp.context_through_decisions(_db("done"), JOB, ["T7", "T8", "T5"])     # T9's depends_on
    assert keys == ["T7", "T8", "T5"]
    assert budget == settings.max_report_upstream_chars


@pytest.mark.asyncio
async def test_work_not_yet_approved_keeps_the_default_budget():
    keys, budget = await dp.context_through_decisions(_db("pending"), JOB, ["T7", "T8", "T5"])
    assert budget is None                                                  # T6 has not approved T5 yet
    keys, budget = await dp.context_through_decisions(_db("done"), JOB, ["T9"])               # T10 reads code only
    assert budget is None


@pytest.mark.asyncio
async def test_the_harness_sees_every_question_of_the_task_set():
    _keys, budget = await dp.context_through_decisions(_db("done"), JOB, ["T7", "T8", "T5"])
    ups = {"T7": (T7, 0.95), "T8": (T8, 0.9), "T5": (T5, 0.95)}
    block = ea._format_upstream_block(ups, "T9", budget=budget, code_interfaces=True)
    assert "[...truncated" not in block
    for q in ("**Q5 — Perpetual-motion trap", "**Q11 — Kinematics", "**Q13 — Ohm's law", "**Q17 — Ideal-gas law"):
        assert q in block
    # the bite: at the default budget the same three cut T5 where they cut it live
    cut = ea._format_upstream_block(ups, "T9", budget=None, code_interfaces=True)
    assert "[...truncated" in cut and "**Q11 — Kinematics" not in cut


def _line(iface: str, name: str) -> str:
    return next(ln for ln in iface.splitlines() if ln.startswith(f"def {name}("))


def test_the_interface_says_what_emit_report_writes():
    iface = python_interface(T9)
    line = _line(iface, "emit_report")
    assert "writes output_path (JSON): {smoke_run, seed," in line
    assert "baseline{accuracy, correct, total, wall_clock_s, peak_memory_kb, results[…]{" in line   # §17.3770 items too
    assert "engine_by_tau[…]{accuracy, correct, total, refusal_rate, refusals," in line   # followed into main()
    assert "methods" not in line
    assert "writes Path(SCORES_PATH) (JSON)" in _line(iface, "load_or_score")
    assert "writes" not in _line(iface, "_normalise")                    # a function that writes nothing says nothing


def test_the_reporter_is_handed_the_written_shape():
    small, used = shrink_code(T9, 8000, ea._truncate_output)            # how T10 was given the harness
    assert used and "engine_by_tau[…]{accuracy" in small
