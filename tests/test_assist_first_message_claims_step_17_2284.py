"""§17.2284 — a session's first message is decided against a step.

The session row starts with no pointer, and the decision returned its
`no_current_step` fallback before any routing rule ran: a pasted error went to
the tracker and the plain walkthrough and nothing read it (live 2026-12-08,
session fde3ad18). The turn now claims the next step first.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import assist_turn

_SID = "11111111-2222-3333-4444-555555555555"
_PASTE = ('$ docker volume inspect app_backups --format "{{.Mountpoint}}"\n\n'
          "Error response from daemon: get app_backups: no such volume\n"
          "$ docker system df -v | grep -i backups\nexit 1")


async def _turn(*, pointer, next_step, node_key=None):
    decide = AsyncMock(return_value={"action": "fix", "confidence": "high",
                                     "node_key": "ASK1", "error_text": "no such volume"})
    nxt = AsyncMock(side_effect=next_step) if isinstance(next_step, Exception) \
        else AsyncMock(return_value=next_step)
    fixer = AsyncMock(return_value={"fix": "read the paste"})
    with patch.object(assist_turn, "_current_node_key", new=AsyncMock(return_value=pointer)), \
         patch("app.modules.assist_agent.get_next_step", new=nxt), \
         patch("app.modules.assist_agent.ingest_turn", new=AsyncMock()), \
         patch("app.modules.assist_agent.capture_assistant_reply", new=AsyncMock()), \
         patch("app.modules.assist_decide.decide_turn", new=decide), \
         patch("app.modules.assist_agent.run_step_fix", new=fixer):
        ev = [e async for e in assist_turn.run_turn(
            session_id=_SID, message=_PASTE, command="message",
            node_key=node_key, history=[], db=mock_session())]
    return ev, decide, nxt


async def test_a_first_paste_is_decided_against_the_claimed_step():
    ev, decide, nxt = await _turn(pointer=None, next_step={"node_key": "ASK1"})
    nxt.assert_awaited_once()
    assert decide.await_args.kwargs["node_key"] == "ASK1"
    assert ev[-1][1]["handled"] == "fix"


async def test_a_session_on_a_step_claims_nothing_more():
    ev, decide, nxt = await _turn(pointer="T3", next_step={"node_key": "T9"})
    nxt.assert_not_awaited()
    assert decide.await_args.kwargs["node_key"] is None


async def test_an_explicit_step_claims_nothing():
    ev, decide, nxt = await _turn(pointer=None, next_step={"node_key": "T9"}, node_key="T2")
    nxt.assert_not_awaited()
    assert decide.await_args.kwargs["node_key"] == "T2"


@pytest.mark.parametrize("next_step", [None, {"status": "completed"}, RuntimeError("db gone")])
async def test_nothing_claimable_keeps_the_old_routing(next_step):
    ev, decide, _ = await _turn(pointer=None, next_step=next_step)
    assert decide.await_args.kwargs["node_key"] is None
    assert ev[-1][0] == "assist_turn_done"
