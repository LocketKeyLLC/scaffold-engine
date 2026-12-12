"""§17.2312 — "Try again with changes": a new job carrying every answer and run-time decision the old one was given.

Measured 2026-12-11 on the live paper-lab attempt 918b6274 (8 answered questions), real refinement on the test DB:
the original idea alone asked 10 questions, 9 of them already answered; the retry idea with the answers carried
asked 8, none of them a repeat (read by hand — a two-shared-keyword count flagged every paper-lab question).
Briefs here are made up in the live shapes.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import try_again as ta

pytestmark = pytest.mark.smoke

BRIEF = {"ambiguities": ["How much pretend money should the account start with?", "How often should it trade?",
                         "Which sources first?"],
         "user_feedback": "Q: How much pretend money should the account start with?\nA: $20\n"
                          "Q: How often should it trade?\nA: once a day before the close\n"
                          "Q: Which sources first?\nA: I don't know"}


def test_only_real_answers_carry():
    assert ta.answered(BRIEF) == [("How much pretend money should the account start with?", "$20"),
                                  ("How often should it trade?", "once a day before the close")]
    assert ta.answered({}) == [] and ta.answered(None) == []


def test_run_time_decisions_carry_in_plan_order():
    nodes = [{"title": "Decide with the operator: Which disk?", "execution_order": 5,
              "output_text": "Decision (operator): local-lvm\nNote: the NAS is for backups"},
             {"title": "Install the service", "execution_order": 2, "output_text": "## Executed on pve-runner"},
             {"title": "Choose the colour scheme", "execution_order": 1, "output_text": "Decision (operator): dark charcoal"}]
    assert ta.decided(nodes) == [("Choose the colour scheme", "dark charcoal"), ("Which disk?", "local-lvm")]


def test_the_retry_idea_is_the_original_the_change_and_what_was_answered():
    idea = ta.retry_idea("Build a paper-trading lab.", "Paper lab", "use SPY as the benchmark",
                         [("How often should it trade?", "once a day")], [("Which disk?", "local-lvm")])
    assert idea.startswith("Build a paper-trading lab.")
    assert 'WHAT TO CHANGE from the last attempt ("Paper lab"):\nuse SPY as the benchmark' in idea
    assert "do not ask these again" in idea and "- Q: How often should it trade?\n  A: once a day" in idea
    assert "- Which disk?: local-lvm" in idea
    assert ta.retry_idea("X", "t", "", [], []) == "X"


class _DB:
    def __init__(self):
        self.updates = []

    async def execute(self, stmt, params=None):
        q = str(stmt); res = MagicMock()
        if q.startswith("SELECT title, input_text"):
            res.mappings.return_value.first.return_value = {"title": "Paper lab", "input_text": "Build a lab.",
                                                            "refined_brief": BRIEF}
        elif q.startswith("SELECT title, execution_order"):
            res.mappings.return_value = [{"title": "Choose the colour", "execution_order": 1,
                                          "output_text": "Decision (operator): dark"}]
        elif q.startswith("UPDATE jobs"):
            self.updates.append(params)
        return res

    async def commit(self):
        pass


def test_start_creates_the_new_job_links_it_and_refines_the_carried_idea():
    db = _DB()
    with patch("app.modules.idea_refinement.create_ideation_job", new=AsyncMock(return_value="new-1")) as create, \
         patch("app.modules.ideation_workflow.spawn_phase1_background") as spawn:
        out = asyncio.run(ta.start(db, "old-1", "fewer stocks", owner="operator"))
    assert out == {"job_id": "new-1", "status": "refining", "previous_attempt": "old-1",
                   "carried_answers": 2, "carried_decisions": 1}
    idea = create.await_args.args[0]
    assert "fewer stocks" in idea and "A: $20" in idea and "Choose the colour: dark" in idea
    assert create.await_args.kwargs["owner"] == "operator"
    assert db.updates == [{"j": "new-1", "p": "old-1"}]
    spawn.assert_called_once_with("new-1", idea)


def test_endpoint_returns_the_new_job_and_404s_an_unknown_one():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.authz import ROLE_ADMIN, Principal, get_principal
    from app.database import get_db
    from app.routers import jobs

    app = FastAPI(); app.include_router(jobs.router)

    async def _db():
        yield MagicMock()
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_principal] = lambda: Principal(identity="operator", role=ROLE_ADMIN)
    jid = "11111111-2222-4333-8444-555555555555"
    with patch("app.routers.jobs.assert_visible", new=AsyncMock()), \
         patch.object(ta, "start", new=AsyncMock(return_value={"job_id": "n", "status": "refining",
                                                               "previous_attempt": jid, "carried_answers": 8,
                                                               "carried_decisions": 0})) as start:
        r = TestClient(app).post(f"/jobs/{jid}/try_again", json={"changes": "x"})
    assert r.status_code == 200 and r.json()["carried_answers"] == 8
    assert start.await_args.kwargs["owner"] == "operator"
    with patch("app.routers.jobs.assert_visible", new=AsyncMock()), \
         patch.object(ta, "start", new=AsyncMock(return_value={"error": "not_found"})):
        assert TestClient(app).post(f"/jobs/{jid}/try_again", json={}).status_code == 404
