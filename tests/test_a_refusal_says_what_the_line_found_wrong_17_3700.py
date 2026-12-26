"""§17.3700 — a refusal raised in a sibling's file says what the line found wrong, by its exception; and a larger
redraw spent thinking is redrawn with reasoning off.

Live (job 62bcf026 T9, 2026-12-26 13:36): `StopIteration` from `next(c for c in q["candidates"] if c["value"] == key
…)` -- T9's keys were strings ('50.0'), its values numbers (50.0) -- was told "the data this step hands it does not
have that"; T9 had both fields and failed three times on the same line. Its first attempt was cut at 8192 with 7,420
chars, and the 16384 redraw came back with 0 (llm_traces 19756/19757). The fixture is that refusal's traceback.
"""
from __future__ import annotations

import json
import pathlib

import pytest

from app import model_router as mr
from app.providers.base import ModelResponse
from app.sandbox import job_files as jf

FIX = pathlib.Path(__file__).parent / "fixtures"
STOP = (FIX / "t9_stopiteration_refusal_2026_12_26.txt").read_text().rstrip()
LIVE = json.loads((FIX / "sibling_traceback_job_2026_12_26.json").read_text())


def test_the_live_stopiteration_is_told_to_compare_the_values_not_add_fields():
    said = jf._what_failed(STOP)
    assert "finds none" in said and "equal in type as well as value" in said
    assert "has no key" not in said


@pytest.mark.parametrize("last,want", [
    ("KeyError: 'label'", "has no key 'label'"),
    ("TypeError: '<' not supported between instances of 'str' and 'float'", "wrong type ('<' not supported"),
    ("IndexError: list index out of range", "past the end"),
    ("AttributeError: 'dict' object has no attribute 'score'", "not the kind of object"),
    ("ValueError: could not convert string to float: 'x'", "not a value that line accepts"),
    ("ZeroDivisionError: division by zero", "(ZeroDivisionError: division by zero)"),
])
def test_each_exception_is_said_as_what_it_means(last, want):
    tb = 'Traceback (most recent call last):\n  File "/tmp/c/engine.py", line 3, in f\n    x = y\n' + last + "\n"
    assert want in jf._what_failed(tb)


def test_the_named_refusal_carries_it():
    steps, t9 = LIVE["steps"], LIVE["t9"]
    files, own = jf.sibling_files(steps, "T9", t9["draft"])
    names = jf.module_names(steps + [{"node_key": "T9", "output_text": t9["draft"]}])
    owners = {f"{m}.py": (k, "Implement core inference engine") for k, m in names.items() if k != "T9"}
    line = next(i for i, ln in enumerate(files["engine.py"].splitlines(), 1) if "key_cand = next(" in ln)
    tb = ('Traceback (most recent call last):\n  File "/tmp/c/solution.py", line 635, in consistency_check\n'
          '    bad_ids = engine.check_consistency(questions)\n'
          f'  File "/tmp/c/engine.py", line {line}, in check_consistency\n    key_cand = next(...)\nStopIteration\n')
    out = jf.name_the_sibling(tb, files, owners, own, jf._source(t9["draft"]))[len(tb):]
    assert "finds none" in out and "does not have that" not in out


@pytest.fixture(autouse=True)
def _fixed_budget(monkeypatch):
    monkeypatch.setattr(mr._think_policy, "budget_for", lambda model, budget: budget)

    async def _noop():
        return None
    monkeypatch.setattr(mr._think_policy, "hydrate", _noop)


@pytest.mark.asyncio
async def test_the_live_partial_then_empty_redraw_is_drawn_once_more_with_reasoning_off():
    replies = [("x" * 7420, "length"), ("", "length"), ("```python\nprint(1)\n```", "stop")]
    calls = []

    async def draw(budget, think=None):
        calls.append((budget, think))
        text, reason = replies.pop(0)
        return ModelResponse(text=text, model="m", success=True, provider="ollama", raw={"done_reason": reason},
                             tokens_completion=budget if reason == "length" else 6681)

    out = await mr._whole_reply(draw, 8192, where="chat", who="m", policy_model="m")
    assert out.success and out.text.startswith("```python")
    assert calls == [(8192, None), (16384, None), (16384, False)]
