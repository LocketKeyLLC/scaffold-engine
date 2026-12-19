"""§17.3180–3192 — the pieces of the standard-user access work that need no database.

* §17.3186 quota defaults for non-admins and the plain words of a refusal (checked against the pipelines' own
  rate-limit detector, read from pipelines/scaffold_router.py, so a refusal is never shown as "the AI provider is
  busy"), and the 429 body the app returns.
* §17.3182 the front door's display name header (display only).
* §17.3180 the pipelines' token check and the switch's plain summary; §17.3191 the tracing summary.
"""
from __future__ import annotations

import ast
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.config import Settings, settings
from app.modules import api_keys, frontdoor, quotas
from app.modules import on_behalf_of as obo
from app.routers import tracing

ROOT = Path(__file__).resolve().parents[1]


def _pipeline_rate_limit_re() -> re.Pattern:
    """THE detector the router uses to turn a failure into "the AI provider is rate-limited" (production source)."""
    tree = ast.parse((ROOT / "pipelines" / "scaffold_router.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_RATE_LIMIT_RE" for t in node.targets):
            call = node.value
            return re.compile(ast.literal_eval(call.args[0]), re.IGNORECASE)
    raise AssertionError("_RATE_LIMIT_RE not found in pipelines/scaffold_router.py")


# ── §17.3186 quota defaults ─────────────────────────────────────────────────────────────────────────────────────

def test_the_built_in_defaults_limit_non_admins_and_leave_admins_unlimited():
    fields = Settings.model_fields
    got = {name: fields[field].default for name, (field, _, _) in quotas.LIMITS.items()}
    assert got == {"concurrent_jobs": 1, "jobs_per_day": 10, "llm_usd_per_day": 1.0, "llm_usd_per_month": 10.0,
                   "research_per_day": 5}
    assert fields["quota_admin_exempt"].default is True
    example = (ROOT / ".env.example").read_text()
    for name, (field, _, _) in quotas.LIMITS.items():
        shown = re.search(rf"^# {field.upper()}=(\S+)", example, re.M)
        assert shown and float(shown.group(1)) == got[name], f".env.example shows another default for {field}"


def test_the_everyone_row_changes_the_defaults_and_an_own_row_wins(monkeypatch):
    from app.authz import Principal
    for field, _, _ in quotas.LIMITS.values():
        monkeypatch.setattr(settings, field, Settings.model_fields[field].default)
    monkeypatch.setattr(settings, "quota_admin_exempt", True)
    monkeypatch.setattr(quotas, "_overrides", {"*": {"jobs_per_day": 3.0, "llm_usd_per_day": 0.0},
                                               "owui/alice": {"jobs_per_day": 20.0}})
    bob, alice, admin = Principal("owui/bob"), Principal("owui/alice"), Principal("admin", role="admin")
    assert quotas.limits_for(bob) == {"concurrent_jobs": 1, "jobs_per_day": 3, "llm_usd_per_day": 0,
                                      "llm_usd_per_month": 10.0, "research_per_day": 5}
    assert quotas.limits_for(alice)["jobs_per_day"] == 20 and quotas.limits_for(alice)["concurrent_jobs"] == 1
    assert set(quotas.limits_for(admin).values()) == {0.0}
    assert quotas.defaults()["jobs_per_day"] == 3 and quotas.configured_defaults()["jobs_per_day"] == 10


def test_star_is_never_a_key_owner():
    with pytest.raises(ValueError, match="reserved"):
        api_keys.validate_mint(label="x", owner="*", role="user")
    assert api_keys.validate_mint(label="x", owner="alice", role="user") == ("x", "alice")


NOW = datetime(2026, 12, 18, 21, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize("limit,value,used,resets,want", [
    ("concurrent_jobs", 1, 1, None, "You already have 1 job running, and your limit is 1 at a time"),
    ("jobs_per_day", 10, 10, NOW.replace(hour=0, minute=0) + timedelta(days=1),
     "You have used 10 of your 10 new jobs for today. It resets at 00:00 UTC on 19 Dec (in about 3 hours)"),
    ("research_per_day", 5, 5, NOW.replace(hour=0, minute=0) + timedelta(days=1), "5 of your 5 research runs for today"),
    ("llm_usd_per_day", 1.0, 1.25, NOW.replace(hour=0, minute=0) + timedelta(days=1),
     "You have used $1.25 of your $1.00 AI model budget for today"),
    ("llm_usd_per_month", 10.0, 10.5, datetime(2027, 1, 1, tzinfo=timezone.utc),
     "$10.50 of your $10.00 AI model budget for this month. It resets at 00:00 UTC on 01 Jan (in about 13 days)"),
])
def test_a_refusal_says_what_was_used_when_it_resets_and_who_can_raise_it(limit, value, used, resets, want):
    msg = quotas.plain_message(limit, value, used, resets, now=NOW)
    assert want in msg, msg
    assert msg.endswith("ask the person who runs this engine to raise your limit.")
    assert limit not in msg and "QUOTA" not in msg.upper().replace("QUOTAS", "")
    assert not _pipeline_rate_limit_re().search(msg), "the pipelines would call this a provider rate limit"


def test_the_detector_bites_on_the_old_wording():
    assert _pipeline_rate_limit_re().search("Quota exceeded: jobs_per_day — 2 of 2 jobs used this day.")


async def test_the_429_body_carries_the_plain_message_at_the_top_level():
    from app import main as app_main
    exc = quotas.QuotaExceeded("jobs_per_day", 10.0, 10.0, datetime.now(timezone.utc) + timedelta(hours=2))
    resp = await app_main._quota_exceeded_handler(None, exc)
    body = json.loads(resp.body)
    assert resp.status_code == 429 and int(resp.headers["retry-after"]) > 0
    assert body["message"] == body["detail"]["message"] and body["detail"]["limit"] == "jobs_per_day"
    assert body["message"].startswith("You have used 10 of your 10 new jobs for today")


# ── §17.3182 the front door's display name ─────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,want", [
    ("Zo%C3%AB%20Example%20%3Czoe%40lab.test%3E", "Zoë Example <zoe@lab.test>"),
    ("Bo", "Bo"),
    ("evil%0Aline%09two%07", "evillinetwo"),
    ("   ", None),
    ("x" * 500, "x" * 200),
])
def test_the_display_name_header_is_decoded_cleaned_and_bounded(raw, want):
    assert obo.presented_name({obo.NAME_HEADER: raw}) == want
    assert obo.presented_name({}) is None and obo.presented_name(None) is None


# ── §17.3180 the pipelines' token and the switch's words ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("configured,presented,ok", [
    ("pipelines-token-made-up-3180-abcdef", "pipelines-token-made-up-3180-abcdef", True),
    ("pipelines-token-made-up-3180-abcdef", " pipelines-token-made-up-3180-abcdef ", True),
    ("pipelines-token-made-up-3180-abcdef", "pipelines-token-made-up-3180-abcdeX", False),
    ("pipelines-token-made-up-3180-abcdef", None, False),
    ("pipelines-token-made-up-3180-abcdef", "pipelines-token-made-up-3180-abcdeé", False),
    ("short-made-up", "short-made-up", False),             # too short to be the generated key: closed
    ("", "", False),
])
def test_the_credential_route_takes_only_the_pipelines_token(monkeypatch, configured, presented, ok):
    monkeypatch.setattr(settings, "openwebui_pipelines_key", SecretStr(configured))
    assert frontdoor.token_matches(presented) is ok


@pytest.mark.parametrize("state,words", [
    (dict(on=False, readable=False, collected=False, token=True, people=0, admins=0), "Shared"),
    (dict(on=True, readable=True, collected=False, token=False, people=0, admins=0), "OPENWEBUI_PIPELINES_KEY"),
    (dict(on=True, readable=False, collected=True, token=True, people=1, admins=1), "Replace the key"),
    (dict(on=True, readable=True, collected=False, token=True, people=0, admins=0), "Waiting for Open WebUI"),
    (dict(on=True, readable=True, collected=True, token=True, people=2, admins=0), "This is me"),
    (dict(on=True, readable=True, collected=True, token=True, people=2, admins=1), "only their own work"),
])
def test_the_switch_states_read_as_plain_sentences(state, words):
    text = frontdoor._summary(**state)
    assert words in text
    assert ("This is me" in text) == (state["on"] and state["readable"] and state["token"] and state["people"] > 0
                                      and not state["admins"])


@pytest.mark.parametrize("state,words", [
    (dict(exporting=False, phoenix=False, reachable=None, protected=None, key_set=False, key_accepted=None), "off"),
    (dict(exporting=True, phoenix=True, reachable=False, protected=None, key_set=True, key_accepted=None), "cannot reach"),
    (dict(exporting=True, phoenix=True, reachable=True, protected=False, key_set=False, key_accepted=None), "OPEN"),
    (dict(exporting=True, phoenix=True, reachable=True, protected=True, key_set=False, key_accepted=None), "no key"),
    (dict(exporting=True, phoenix=True, reachable=True, protected=True, key_set=True, key_accepted=False), "refuses"),
    (dict(exporting=True, phoenix=True, reachable=True, protected=True, key_set=True, key_accepted=True), "protected"),
])
def test_the_tracing_states_read_as_plain_sentences(state, words):
    assert words in tracing.summary(**state)
