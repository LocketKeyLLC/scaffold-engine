"""§17.3950 — a step's reply cut at its token limit is never kept as the step's finished output, prose included.

Live (algorithm benchmark job 62bcf026, T16 "the final package", 2026-12-27 22:51–22:53): all three draws used 8192 of
8192 tokens (llm_traces 20451–20453). §17.1986 redraws and refuses a cut reply only for code and shell steps ("code /
commands, not prose"), so the third draw -- cut inside engine.py at `"forced": len(survivors`, its ```python fence still
open -- was kept; the finished program files and documents the package appends rendered inside that open block. Over
the job's text steps 46 of 155 generation draws were cut (17 of 32 for T16).
"""
from __future__ import annotations

import inspect
import pathlib
from unittest.mock import AsyncMock, patch

import pytest

from app import model_router
from app.modules import execution_agent as ea
from app.providers.base import ModelResponse

CUT = (pathlib.Path(__file__).parent / "fixtures" / "t16_reply_cut_at_its_limit_2026_12_27.txt").read_text()
WHOLE = CUT + ") == 1,\n    }\n```\n\n## Documents\n\nThe run instructions follow.\n"


class _Provider:
    name = "fake"
    supports_native_tools = False

    def __init__(self, replies):
        self.replies = list(replies)
        self.budgets: list[int] = []

    async def chat_completion(self, model, messages, *, max_tokens, **kw):
        self.budgets.append(max_tokens)
        text, reason = self.replies.pop(0)
        used = max_tokens if reason == "length" else max_tokens // 3
        return ModelResponse(model="m", success=True, text=text, tokens_completion=used, raw={"done_reason": reason})


def _routed(p):
    return (patch.object(model_router, "_resolve_role", lambda role, ov: ("m", p)),
            patch.object(model_router, "_record_call", AsyncMock(side_effect=lambda r: r)))


def test_the_live_reply_stops_mid_line():
    assert CUT.rstrip().endswith('"forced": len(survivors')            # the tail of draw 20453, word for word


def test_every_step_draws_its_reply_whole():
    src = inspect.getsource(ea.execute_next_node)
    assert "    _whole = True\n" in src
    assert src.count('**({"whole": True} if _whole else {})') == 3          # the draw, the stream fallback, the retry
    assert '_cut_stream = bool(text_out) and _whole and' in src


@pytest.mark.asyncio
async def test_a_cut_step_reply_is_redrawn_larger_and_the_whole_one_kept():
    p = _Provider([(CUT, "length"), (WHOLE, "stop")])
    a, b = _routed(p)
    with a, b:
        resp = await model_router.chat([{"role": "user", "content": "x"}], role="model_general", max_tokens=8192,
                                       whole=True)
    assert resp.success and resp.text == WHOLE and p.budgets == [8192, 16384]


@pytest.mark.asyncio
async def test_a_step_reply_still_cut_is_refused_not_kept():
    p = _Provider([(CUT, "length"), (CUT, "length")])
    a, b = _routed(p)
    with a, b:
        resp = await model_router.chat([{"role": "user", "content": "x"}], role="model_general", max_tokens=8192,
                                       whole=True)
    assert resp.success is False and "incomplete" in resp.error
