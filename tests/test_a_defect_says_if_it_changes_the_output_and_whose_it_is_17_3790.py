"""§17.3790 — each defect the code reviewer lists says whether it changes the output on the job's data and whose it is;
only this step's output-changing defects fail the step.

Live (job 62bcf026 T7, 2026-12-26 21:31–21:35 UTC): four attempts, each passed by the reviewer and failed by §17.2025
on what it listed beside the pass: "acceptable on this task set, slightly narrower than the design's R2 sentence",
`MAX_DECISIONS` declared but unused, and T5's Q8 having no starting mass (no engine code can supply it). The real
defects (R7 firing before R8, R9 without seconds) rode along with them. The defect texts below are the live ones.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.modules import execution_verify as ev

MSGS = [{"role": "user", "content": "TASK: engine\n\nOUTPUT:\nx = 1"}]
R7 = ("Rule order makes R7 fire before R8 on Q2's 3.0×10⁸ m/s candidate, so the recorded eliminator is R7 where T5's "
      "expected attribution says R8")
R2 = "R2's zero branch is effectively gone; acceptable on this task set, slightly narrower than the design's R2 sentence"
CAP = "MAX_DECISIONS = 4 is declared but never enforced anywhere"
Q8 = "T5's Q8 givens list shows only closed_system and nuclear_or_relativistic, so R4 never decides Q8"


def _resp(args: dict) -> SimpleNamespace:
    return SimpleNamespace(success=True, text="", error=None, tool_calls=[SimpleNamespace(arguments=args)])


class _NoCache:
    async def get(self, *a):
        return None

    async def put(self, *a):
        return None


async def _verdict(args: dict):
    with patch.object(ev.model_router, "tool_call", new=AsyncMock(return_value=_resp(args))), \
         patch.object(ev, "get_verifier_cache", return_value=_NoCache()):
        return await ev._run_verification(MSGS, tool=ev.CODEGEN_VERIFY_TOOL)


def _d(what, changes, owner="this step"):
    return {"what": what, "changes_output": changes, "belongs_to": owner}


async def test_harmless_and_upstream_defects_do_not_fail_a_pass_and_are_kept_in_the_reason():
    status, reason, conf = await _verdict({"pass": True, "confidence": 0.8, "reason": "rules decide T5 as designed",
                                          "defects": [_d(R2, False), _d(CAP, False), _d(Q8, True, "T5")]})
    assert status == "pass" and conf == 0.8
    assert "Noted, changes nothing on this job's data: " + R2 + "; " + CAP in reason
    assert "In an earlier step's work, not this step's to fix:\n- T5: " + Q8 in reason      # §17.3800's line form


async def test_this_step_s_output_changing_defect_still_fails_and_the_rest_ride_along_as_notes():
    status, reason, _ = await _verdict({"pass": True, "confidence": 0.8, "reason": "ok",
                                       "defects": [_d(R7, True), _d(CAP, False), _d(Q8, True, "t5")]})
    assert status == "fail"
    assert reason.startswith("The reviewer passed it but named defect(s) in the code: " + R7 + " (its verdict: ok)")
    assert CAP in reason and "T5: " + Q8 in reason


async def test_a_plain_string_defect_still_fails_as_under_17_2025():
    status, _r, _c = await _verdict({"pass": True, "confidence": 0.8, "reason": "ok", "defects": [R7]})
    assert status == "fail"


async def test_a_missing_changes_output_counts_as_changing_it_and_an_unknown_owner_as_this_step():
    assert ev.sorted_defects({"defects": [{"what": R7}, {"what": CAP, "changes_output": False, "belongs_to": "the design"}]}) \
        == ([R7], [CAP], [])


def test_the_tool_and_the_prompt_ask_for_both_fields():
    item = ev.CODEGEN_VERIFY_TOOL.input_schema["properties"]["defects"]["items"]
    assert item["required"] == ["what", "changes_output", "belongs_to"]
    assert "changes_output=false" in ev.CODEGEN_VERIFY_SYSTEM and 'belongs_to=that step\'s key' in ev.CODEGEN_VERIFY_SYSTEM
