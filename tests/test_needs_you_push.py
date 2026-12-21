"""§17.2308 — "a job needs you" reaches the operator's phone, once per waiting episode, then as a reminder.

Live 2026-12-11: job 5b4880c0 had waited 40 days on one question; every one of the 13 alert kinds was
about the engine itself. The sweep reads the SPA's Needs-you bucket and alerts after a grace period.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.observability import needs_you

pytestmark = pytest.mark.smoke
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def _row(status, ago, asked=None, **kw):
    return {"id": "5b4880c0-7a66-4d7d-b06e-b4048eae738d", "title": "Finish paper-trading lab", "status": status,
            "updated_at": NOW - ago, "error_summary": kw.get("error"), "asked": asked}


def test_the_bucket_matches_the_spa_needs_you_set():
    import pathlib
    import re
    js = pathlib.Path(__file__).resolve().parents[1].joinpath("app/ui/static/vocab.js").read_text()
    spa = set(re.search(r"NEEDS_YOU = new Set\(\[([^\]]+)\]", js).group(1).replace('"', "").replace(" ", "").split(","))
    assert set(needs_you.NEEDS_YOU) == spa


@pytest.mark.parametrize("status,asked,error,expect", [
    ("awaiting_decision", {"kind": "run", "node_key": "ADD5", "title": "Install Ubuntu on VM 106"}, "",
     "Approve step ADD5: Install Ubuntu on VM 106"),
    ("awaiting_decision", {"node_key": "T2", "question": "How should the P40 reach your AI workloads?"}, "",
     "Answer: How should the P40 reach your AI workloads?"),
    ("awaiting_confirmation", None, "", "Approve the plan so the engine can start"),
    ("failed", None, "apt lock held", "The run failed: apt lock held"),
])
def test_the_message_says_what_is_needed(status, asked, error, expect):
    assert needs_you.what_it_needs(status, asked, error) == expect


def test_nothing_inside_the_grace_period():
    assert needs_you.plan([_row("awaiting_decision", timedelta(seconds=30))], NOW, grace_s=90, remind_h=24) == []


def test_one_alert_per_episode_keyed_on_job_status_and_step():
    asked = {"kind": "run", "node_key": "ADD5", "title": "Install"}
    [a] = needs_you.plan([_row("awaiting_decision", timedelta(minutes=5), asked)], NOW, grace_s=90, remind_h=24)
    assert a["kind"] == needs_you.KIND and a["dedup_key"].endswith(":awaiting_decision:ADD5")
    assert a["cooldown"] >= 30 * 24 * 3600
    assert a["payload"]["title"] == "Needs you: Finish paper-trading lab"
    assert a["payload"]["href"] == "/ui/#/job/5b4880c0-7a66-4d7d-b06e-b4048eae738d"


def test_a_long_wait_also_reminds_daily_with_how_long():
    alerts = needs_you.plan([_row("awaiting_decision", timedelta(days=40), {"node_key": "T9", "question": "Q?"})],
                            NOW, grace_s=90, remind_h=24)
    kinds = [a["kind"] for a in alerts]
    assert kinds == [needs_you.KIND, needs_you.REMIND_KIND]
    r = alerts[1]
    assert r["message"].startswith("Still waiting 40 days — Answer: Q?")
    assert 23 * 3600 <= r["cooldown"] < 24 * 3600


def test_a_failed_job_gets_its_one_alert_and_no_daily_reminder():
    alerts = needs_you.plan([_row("failed", timedelta(days=59), error="boom")], NOW, grace_s=90, remind_h=24)
    assert [a["kind"] for a in alerts] == [needs_you.KIND]


def test_reminders_off_at_zero():
    alerts = needs_you.plan([_row("awaiting_decision", timedelta(days=3))], NOW, grace_s=90, remind_h=0)
    assert [a["kind"] for a in alerts] == [needs_you.KIND]


def test_tick_reads_the_bucket_and_emits_through_the_sinks():
    db = MagicMock()
    res = MagicMock(); res.mappings.return_value = [_row("awaiting_confirmation", timedelta(hours=2))]
    db.execute = AsyncMock(return_value=res)
    cm = MagicMock(); cm.__aenter__ = AsyncMock(return_value=db); cm.__aexit__ = AsyncMock(return_value=False)
    with patch.object(needs_you, "async_session", return_value=cm), \
         patch("app.observability.alerts.emit", new=AsyncMock(return_value={"emitted": True})) as emit:
        out = asyncio.run(needs_you.tick(now=NOW))
    assert len(out["sent"]) == 1
    kw = emit.await_args.kwargs
    assert kw["kind"] == needs_you.KIND and kw["message"] == "Approve the plan so the engine can start"
    assert db.execute.await_args.args[1]["st"] == list(needs_you.NEEDS_YOU)


def test_tick_never_raises():
    with patch.object(needs_you, "async_session", side_effect=RuntimeError("db down")):
        assert "error" in asyncio.run(needs_you.tick(now=NOW))


def test_ntfy_uses_the_jobs_own_title_and_opens_the_page_when_a_base_is_set():
    from app.observability import alerts
    rec = {"kind": needs_you.KIND, "severity": "warning", "message": "Approve the plan",
           "payload": {"title": "Needs you: Lab", "href": "/ui/#/job/abc"}}
    with patch.object(alerts.settings, "alert_webhook_format", "ntfy"), \
         patch.object(alerts.settings, "alert_click_base_url", "http://192.168.50.10:8000/"):
        req = alerts._webhook_request(rec, None)
    assert req["headers"]["Title"] == "Needs you: Lab"
    assert req["headers"]["Click"] == "http://192.168.50.10:8000/ui/#/job/abc"
    with patch.object(alerts.settings, "alert_webhook_format", "ntfy"), \
         patch.object(alerts.settings, "alert_click_base_url", ""):
        req = alerts._webhook_request({**rec, "payload": {}}, None)
    assert req["headers"]["Title"] == f"scaffold-engine: {needs_you.KIND}" and "Click" not in req["headers"]
