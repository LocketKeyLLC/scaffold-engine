"""§17.3680 — a whole reply cut having written nothing is redrawn with reasoning off; a refusal names the function a
generator expression sits in, and carries every failing test.

Live (job 62bcf026, 2026-12-26): T9's first draw used 8192 of 8192 tokens and returned 0 characters (llm_traces
19739); §17.1986 redrew it at 16384 (19740: 16384 used, 0 characters) and refused it as "stopped mid-way, write it more
compactly". 4 of the 7 first attempts the job lost to the limit had written nothing. T7's tests failed 5 at once and
the refusal (the last 15 lines) showed one. The fixture is T7's failing run, reproduced offline.
"""
from __future__ import annotations

import json
import pathlib

import pytest

from app import model_router as mr
from app.providers.base import ModelResponse
from app.sandbox import codegen_check as cc
from app.sandbox import job_files as jf

FIX = pathlib.Path(__file__).parent / "fixtures"


def _resp(text, budget, reason):
    return ModelResponse(text=text, model="deepseek-v4-pro:cloud", success=True, provider="ollama",
                         raw={"done_reason": reason}, tokens_completion=budget if reason == "length" else 6573)


class _Draws:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    async def __call__(self, budget, think=None):
        self.calls.append((budget, think))
        return self.replies.pop(0)(budget)


@pytest.fixture(autouse=True)
def _fixed_budget(monkeypatch):
    monkeypatch.setattr(mr._think_policy, "budget_for", lambda model, budget: budget)

    async def _noop():
        return None
    monkeypatch.setattr(mr._think_policy, "hydrate", _noop)


@pytest.mark.asyncio
async def test_the_live_empty_draw_is_redrawn_with_reasoning_off_at_the_same_budget():
    code = "```python\n# harness.py\nprint('ok')\n```"
    draws = _Draws(lambda b: _resp("", b, "length"), lambda b: _resp(code, b, "stop"))
    out = await mr._whole_reply(draws, 8192, where="chat", who="model_code", policy_model="m")
    assert out.success and out.text == code
    assert draws.calls == [(8192, None), (8192, False)]


@pytest.mark.asyncio
async def test_a_partial_cut_answer_is_still_redrawn_larger_with_reasoning_as_it_was():
    draws = _Draws(lambda b: _resp("def f(", b, "length"), lambda b: _resp("def f(): pass", b, "stop"))
    out = await mr._whole_reply(draws, 8192, where="chat", who="m", policy_model="m")
    assert out.success and draws.calls == [(8192, None), (16384, None)]


@pytest.mark.asyncio
async def test_a_reasoning_off_draw_still_cut_is_redrawn_larger_off_then_refused():
    draws = _Draws(lambda b: _resp("", b, "length"), lambda b: _resp("x" * 10, b, "length"),
                   lambda b: _resp("x" * 20, b, "length"))
    out = await mr._whole_reply(draws, 8192, where="chat", who="m", policy_model="m")
    assert draws.calls == [(8192, None), (8192, False), (16384, False)]
    assert not out.success and out.raw["cut_at"] == 16384


@pytest.mark.asyncio
async def test_a_reply_that_stopped_is_drawn_once():
    draws = _Draws(lambda b: _resp("", b, "stop"))
    out = await mr._whole_reply(draws, 8192, where="chat", who="m", policy_model="m")
    assert out.text == "" and draws.calls == [(8192, None)]       # empty but finished: chat_until_nonempty's to redraw


def test_the_router_passes_reasoning_off_through_to_the_draw():
    import inspect
    src = inspect.getsource(mr)
    assert src.count("lambda budget, think_=think:") == 2 and src.count("think=think_") == 2


def test_every_failing_test_is_in_the_refusal():
    stderr = (FIX / "t7_five_failing_tests_2026_12_26.txt").read_text()
    reason = cc._format_fail(stderr, 1)
    assert reason.count("FAIL: ") == 5
    assert "FAILED (failures=5)" in reason and "Ran 10 tests" in reason
    old = "\n".join(stderr.strip().splitlines()[-15:])
    assert old.count("FAIL: ") < 5                                  # what the refusal used to carry


def test_a_plain_traceback_is_reported_as_before():
    tb = 'Traceback (most recent call last):\n  File "/tmp/x/solution.py", line 3, in <module>\nKeyError: \'k\'\n'
    assert cc._format_fail(tb, 1).endswith("KeyError: 'k'")


def test_a_generator_expression_frame_is_named_by_its_function():
    live = json.loads((FIX / "sibling_traceback_job_2026_12_26.json").read_text())
    t9 = live["t9"]
    files, own = jf.sibling_files(live["steps"], "T9", t9["draft"])
    names = jf.module_names(live["steps"] + [{"node_key": "T9", "output_text": t9["draft"]}])
    owners = {f"{m}.py": (k, "Implement core inference engine") for k, m in names.items() if k != "T9"}
    line = files["engine.py"].splitlines().index(next(
        ln for ln in files["engine.py"].splitlines() if "key_cand = next(" in ln)) + 1
    reason = ('Traceback (most recent call last):\n'
              '  File "/tmp/coderun-x/solution.py", line 635, in consistency_check\n'
              '    bad_ids = engine.check_consistency(questions)\n'
              f'  File "/tmp/coderun-x/engine.py", line {line}, in check_consistency\n    key_cand = next(...)\n'
              f'  File "/tmp/coderun-x/engine.py", line {line}, in <genexpr>\n    key_cand = next(...)\n'
              "KeyError: 'value'\n")
    out = jf.name_the_sibling(reason, files, owners, own, jf._source(t9["draft"]))
    added = out[len(reason):]
    assert "`check_consistency` at its line" in added and "<genexpr>" not in added
