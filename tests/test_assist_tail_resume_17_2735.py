"""§17.2735 (review-1212 clients-4) — an assist turn's persisted frames carry SSE ids, and a re-attach
that sends the Last-Event-ID of a frame of the same run resumes after it instead of replaying (and the
SPA re-appending) every frame."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import assist_turn

RUN = "5d1c2b3a-0000-4000-8000-00000000abcd"
FRAMES = [
    {"e": "assist_turn_status", "d": {"text": "reading the step"}},
    {"e": "assist_guide_delta", "d": {"text": "## 👉 Do this next\n"}},
    {"e": "assist_guide_delta", "d": {"text": "run apt update\n"}},
    {"e": "assist_guide_done", "d": {"node_key": "T3"}},
    {"e": "assist_turn_done", "d": {"handled": "guide"}},
]


def _session(rows):
    """async_session() factory whose execute() answers the tail's slice query from `rows` (the real
    query asks the DATABASE for frames with ordinality > :sent — emulated here)."""
    def _mk():
        db = mock_session()

        async def _exec(sql, params=None):
            r = rows.pop(0)
            fr = r["frames"]
            m = MagicMock()
            m.mappings.return_value.first.return_value = {
                "status": r["status"], "n": len(fr), "fresh": fr[int(params["sent"]):], "age_ms": 1000}
            return m
        db.execute = AsyncMock(side_effect=_exec)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=db)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm
    return _mk


async def _tail(after=0, rows=None):
    rows = rows if rows is not None else [{"status": "done", "frames": FRAMES}]
    with patch("app.database.async_session", new=_session(rows)), patch("asyncio.sleep", new=AsyncMock()):
        return [ev async for ev in assist_turn.tail_turn_run_ids(RUN, session_id="s-1", after=after)]


async def test_every_persisted_frame_has_its_run_scoped_id():
    out = await _tail()
    assert out[0] == (None, "assist_turn_started", {"run_id": RUN})
    assert [fid for fid, _, _ in out[1:]] == [f"{RUN}:{n}" for n in range(1, 6)]
    assert [name for _, name, _ in out[1:]] == [f["e"] for f in FRAMES]


async def test_ids_keep_counting_across_polls():
    rows = [{"status": "running", "frames": FRAMES[:2]}, {"status": "done", "frames": FRAMES}]
    out = await _tail(rows=rows)
    assert [fid for fid, _, _ in out[1:]] == [f"{RUN}:{n}" for n in range(1, 6)]


async def test_a_resume_after_frame_3_gets_only_4_and_5():
    out = await _tail(after=assist_turn.cursor_after(RUN, f"{RUN}:3"))
    assert [(fid, name) for fid, name, _ in out[1:]] == [
        (f"{RUN}:4", "assist_guide_done"), (f"{RUN}:5", "assist_turn_done")]


def test_cursor_after_only_trusts_an_id_of_this_run():
    assert assist_turn.cursor_after(RUN, f"{RUN}:3") == 3
    assert assist_turn.cursor_after(RUN, f" {RUN}:12 ") == 12
    assert assist_turn.cursor_after(RUN, "another-run:40") == 0, "never skip this run's frames"
    assert assist_turn.cursor_after(RUN, f"{RUN}:x") == 0
    assert assist_turn.cursor_after(RUN, "1700000000-5") == 0, "a run_broker id is not ours"
    assert assist_turn.cursor_after(RUN, None) == 0
    assert assist_turn.cursor_after(RUN, "") == 0


async def test_the_id_less_wrapper_is_unchanged_for_existing_callers():
    with patch("app.database.async_session", new=_session([{"status": "done", "frames": FRAMES}])), \
            patch("asyncio.sleep", new=AsyncMock()):
        out = [ev async for ev in assist_turn.tail_turn_run(RUN, session_id="s-1")]
    assert out[0] == ("assist_turn_started", {"run_id": RUN})
    assert [n for n, _ in out[1:]] == [f["e"] for f in FRAMES]


def test_the_route_frames_carry_id_lines():
    from app.routers.assist import _sse_with_id
    framed = _sse_with_id(f"{RUN}:2", "assist_guide_delta", {"text": "x"})
    assert framed.startswith(f"id: {RUN}:2\nevent: assist_guide_delta\n")
    assert _sse_with_id(None, "assist_turn_pulse", {}).startswith("event: assist_turn_pulse\n")
