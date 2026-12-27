"""§17.3840 — the code reviewer reads the step's whole text (the newest operator reviews are at its end) and the
reasons the step's newest attempts were refused.

Live (job 62bcf026 T9, 2026-12-27): the reviewer was given `step_text[:3000]`; T9's text ran to 7,315 characters and
no review that day saw its two newest reviews. Attempt 1 was refused for "a failed Ollama connection is presented as
a measured 'no preference' run"; attempt 2's reviewer, told neither that review nor that refusal, passed the same code.
"""
from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.modules import execution_verify as ev

STEP = (Path(__file__).parent / "fixtures" / "t9_step_text_with_newest_reviews_2026_12_27.txt").read_text()
NEWEST = "Invalid replies (not that JSON, a value missing or outside 0..1) and failed or timed-out requests keep"
REFUSED = ("The scoring layer never raises on Ollama failure: _score_one_question catches RuntimeError (network "
           "failure/timeout) like an all-zero reply and returns uniform 0.25 scores with no_preference=True")


async def _user_message(**kw) -> str:
    run = AsyncMock(return_value=("pass", "ok", 0.9))
    with patch.object(ev, "_run_verification", new=run):
        await ev._verify_codegen_output("Implement benchmark harness", "```python\nx = 1\n```", **kw)
    return run.call_args.args[0][1]["content"]


async def test_the_live_step_text_reaches_the_reviewer_whole():
    assert len(STEP) > 3000 and NEWEST in STEP[3000:]
    msg = await _user_message(step_text=STEP)
    assert NEWEST in msg and STEP.strip() in msg


def test_a_very_long_step_keeps_its_task_and_its_newest_review():
    long = "TASK HEAD " + "x" * 40_000 + " NEWEST REVIEW"
    kept = ev.step_task(long)
    assert kept.startswith("TASK HEAD") and kept.endswith("NEWEST REVIEW") and len(kept) < 17_000
    assert ev.step_task(STEP) == STEP


async def test_the_newest_refusals_are_put_to_the_reviewer():
    old = [f"old refusal {i}" for i in range(4)]
    msg = await _user_message(step_text=STEP, refused=old + [REFUSED])
    assert REFUSED in msg and "EARLIER ATTEMPTS OF THIS STEP WERE REFUSED FOR" in msg
    assert "old refusal 3" in msg and "old refusal 1" not in msg        # the newest three
    assert "EARLIER ATTEMPTS" not in await _user_message(step_text=STEP)


def test_the_engine_hands_the_reviewer_the_step_s_refusals():
    src = (Path(ev.__file__).parent / "execution_agent.py").read_text()
    calls = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call)
             and getattr(n.func, "id", "") == "_verify_codegen_output"]
    assert len(calls) == 1
    kw = {k.arg: ast.unparse(k.value) for k in calls[0].keywords}
    assert kw.get("refused") == "node_snapshot.get('prior_refusals')"
