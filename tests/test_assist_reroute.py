"""§17.693 — semantic pivot detection (detect_reroute).

The reported failure: on a fresh-reinstall plan the operator wrote "i already
have proxmox VE installed… we only need to remove old containers and start new."
Lexically unremarkable → the classifier mis-routed it to `skip`, and the plan
marched on with now-irrelevant reinstall steps. detect_reroute runs the §17.677
impact analyzer over the pending plan; when it invalidates steps it records a
decision note + stages a pending_replan, else it's a pure dry run (None).

The model / analyzer is always mocked.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.config import settings as _settings
from app.modules import assist_agent
from app.modules import assist_notes


def _result(mappings_first=None):
    r = MagicMock()
    m = MagicMock()
    m.first.return_value = mappings_first
    r.mappings.return_value = m
    return r


@pytest.fixture(autouse=True)
def _enable(monkeypatch):
    monkeypatch.setattr(_settings, "assist_pivot_detect_enabled", True)
    monkeypatch.setattr(_settings, "assist_note_replan_enabled", True)


@pytest.mark.asyncio
async def test_reroute_stages_replan_when_steps_affected():
    db = mock_session()
    db.execute.return_value = _result(mappings_first={"job_id": "j1", "status": "active"})
    affected = [
        {"node_key": "T3", "action": "drop", "current_assumption": "download ISO",
         "proposed_change": "already installed"},
        {"node_key": "T4", "action": "drop", "current_assumption": "make USB",
         "proposed_change": "no reinstall needed"},
    ]
    with patch("app.modules.assist_replan.analyze_note_impact",
               new=AsyncMock(return_value={"affected": affected})), \
         patch.object(assist_notes, "record_note",
                      new=AsyncMock(return_value={"kind": "decision"})) as note, \
         patch.object(assist_notes, "_stage_replan_proposal",
                      new=AsyncMock(return_value={"proposals": affected})) as stage:
        out = await assist_agent.detect_reroute(
            session_id="s1",
            message="i already have proxmox installed, we only need to remove old containers",
            db=db,
        )
    assert out == {"proposals": affected}
    note.assert_awaited_once()                       # recorded as feed-forward
    assert note.call_args.kwargs["kind"] == "decision"
    assert note.call_args.kwargs.get("dedupe") is True  # §17.854 C4
    stage.assert_awaited_once()


@pytest.mark.asyncio
async def test_reroute_reset_message_fires_facts_sweep():
    """§17.854 (audit C2) — a reset/rebuild reached via a PIVOT message (not the
    /note endpoint) also sweeps the abandoned-system facts."""
    db = mock_session()
    db.execute.return_value = _result(mappings_first={"job_id": "j1", "status": "active"})
    affected = [{"node_key": "T3", "action": "drop", "current_assumption": "x",
                 "proposed_change": "y"}]
    with patch("app.modules.assist_replan.analyze_note_impact",
               new=AsyncMock(return_value={"affected": affected})), \
         patch.object(assist_agent, "record_note", new=AsyncMock(return_value={"kind": "decision"})), \
         patch.object(assist_agent, "_stage_replan_proposal",
                      new=AsyncMock(return_value={"proposals": affected})), \
         patch.object(assist_agent, "sweep_superseded_facts",
                      new=AsyncMock(return_value={"retracted": ["old fact"]})) as sweep:
        await assist_agent.detect_reroute(
            session_id="s1",
            message="let's scrap this and rebuild the whole thing from scratch",
            db=db,
        )
    sweep.assert_awaited_once()  # the reset message triggered the sweep


@pytest.mark.asyncio
async def test_reroute_analyzes_strictly(monkeypatch):
    """§17.763 — the fuzzy reroute path runs the impact analyzer CONSERVATIVELY
    (strict=True) so a plain request for help isn't read as a plan-changing
    decision and surfaced as a spurious re-plan."""
    monkeypatch.setattr(_settings, "assist_reroute_strict", True)
    db = mock_session()
    db.execute.return_value = _result(mappings_first={"job_id": "j1", "status": "active"})
    az = AsyncMock(return_value={"affected": []})
    with patch("app.modules.assist_replan.analyze_note_impact", new=az):
        await assist_agent.detect_reroute(
            session_id="s1",
            message="can you help me get the network bridge working here",
            db=db,
        )
    assert az.await_args.kwargs["strict"] is True


@pytest.mark.asyncio
async def test_reroute_dry_run_when_nothing_affected():
    db = mock_session()
    db.execute.return_value = _result(mappings_first={"job_id": "j1", "status": "active"})
    with patch("app.modules.assist_replan.analyze_note_impact",
               new=AsyncMock(return_value={"affected": []})), \
         patch.object(assist_agent, "record_note", new=AsyncMock()) as note, \
         patch.object(assist_agent, "_stage_replan_proposal", new=AsyncMock()) as stage:
        out = await assist_agent.detect_reroute(
            session_id="s1", message="skip this, i did it by hand earlier", db=db,
        )
    assert out is None            # pure dry run
    note.assert_not_awaited()     # NO side effects
    stage.assert_not_awaited()


@pytest.mark.asyncio
async def test_reroute_disabled_returns_none(monkeypatch):
    monkeypatch.setattr(_settings, "assist_pivot_detect_enabled", False)
    db = mock_session()
    with patch("app.modules.assist_replan.analyze_note_impact", new=AsyncMock()) as az:
        out = await assist_agent.detect_reroute(session_id="s1", message="anything at all here", db=db)
    assert out is None
    az.assert_not_awaited()       # gated before any analysis


@pytest.mark.asyncio
async def test_reroute_inactive_session_returns_none():
    db = mock_session()
    db.execute.return_value = _result(mappings_first={"job_id": "j1", "status": "completed"})
    with patch("app.modules.assist_replan.analyze_note_impact", new=AsyncMock()) as az:
        out = await assist_agent.detect_reroute(session_id="s1", message="a longer message here now", db=db)
    assert out is None
    az.assert_not_awaited()


@pytest.mark.asyncio
async def test_reroute_failsoft_on_analyzer_error():
    db = mock_session()
    db.execute.return_value = _result(mappings_first={"job_id": "j1", "status": "active"})
    with patch("app.modules.assist_replan.analyze_note_impact",
               new=AsyncMock(side_effect=RuntimeError("model down"))):
        out = await assist_agent.detect_reroute(
            session_id="s1", message="i already have this working a different way now", db=db,
        )
    assert out is None            # error → never trap the turn
