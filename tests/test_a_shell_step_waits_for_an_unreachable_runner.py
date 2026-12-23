"""§17.1685 — a Shell step is never recorded done as runbook prose because the runner did not answer (live, job c2518102:
the Proxmox host went down mid-run, and M1–M3 were written up as runbooks and marked done)."""
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import execution_agent as ea
from app.modules import supervised_runs as sr

NODE = {"id": "00000000-0000-0000-0000-000000000001", "node_key": "M1", "title": "Fetch Sonarr series details"}


def _db():
    db = mock_session()
    calls = []

    async def execute(stmt, params=None):
        calls.append(str(stmt))
        r = MagicMock(); r.scalar = MagicMock(return_value={})
        return r
    db.execute = execute
    db.commit = AsyncMock()
    return db, calls


@pytest.mark.asyncio
async def test_an_unreachable_runner_holds_the_step():
    db, calls = _db()
    resume = MagicMock()
    with patch.object(sr, "channel", AsyncMock(return_value=None)), \
         patch.object(sr, "runner_registered", AsyncMock(return_value=("registered", "pve-runner"))), \
         patch.object(sr, "resume_when_runner_answers", resume):
        out = await ea._hand_back_for_approval(db, "j", NODE, "Shell")
    # §17.2556 — held AND the job blocked on its runner, with the watcher that starts it again
    assert out and out["status"] == ea.RUNNER_UNREACHABLE and out["node_key"] == "M1"
    assert any("SET status = 'pending'" in c for c in calls)              # back to pending, not done
    assert any("runner_wait_since" in c for c in calls)
    resume.assert_called_once_with("j")


@pytest.mark.asyncio
async def test_no_runner_at_all_hands_the_step_to_the_operator():
    """§17.2039 (#110) — no runner used to keep the old path (the runbook recorded done); it is the operator's now."""
    for state in ("none", "off"):
        db, calls = _db()
        with patch.object(sr, "channel", AsyncMock(return_value=None)), \
             patch.object(sr, "runner_registered", AsyncMock(return_value=(state, ""))):
            out = await ea._hand_back_for_approval(db, "j", NODE, "Shell")
        assert out and out["status"] == "needs_approval"
        assert any("operators_without_runner" in c for c in calls)
        assert any("SET status = 'pending'" in c for c in calls)
