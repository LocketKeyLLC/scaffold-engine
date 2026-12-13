"""§17.2834 — a unit lane never reaches the outside world (the operator's phone first of all).

The lanes run with the live .env. Its ALERT_WEBHOOK_URL is the LAN ntfy topic, and
test_observability_alerts::TestEmit calls the real ``alerts.emit()`` — 14 of the 21 pushes the ntfy topic
cached over 72 h on 2026-12-12 were test fixtures ('test.kind | hello'). Two layers now:

1. ``pin_quiet_sinks()`` blanks the alert sinks (and, in unit lanes, the cloud web-search key) before ``app``
   is imported, the way ``pin_dead_redis()`` re-points Redis;
2. the httpx (async + sync) and ``requests`` egress hooks are an ALLOW-list (loopback, never-resolving names,
   SCAFFOLD_TEST_EGRESS_ALLOW), so an egress nobody listed is blocked AND recorded — the conftest fails the
   test, because the production paths (``_post_webhook``) swallow the error.
"""
from __future__ import annotations

import httpx
import pytest
import requests

from tests import _live_write_guard as guard
from tests.test_observability_alerts import _mock_db


@pytest.mark.parametrize("url,allowed", [
    ("http://127.0.0.1:9/x", True),
    ("http://127.0.0.5:8123/x", True),
    ("http://localhost:9099/", True),
    ("http://[::1]:9/", True),
    ("https://nowhere.invalid/hook", True),
    ("http://stub.test/", True),
    ("http://scaffold-ntfy/topic-made-up", False),
    ("http://10.77.3.9:8080/topic", False),
    ("https://ollama.com/api/web_search", False),
    ("https://hooks.slack.com/services/T0/B0/x", False),
])
def test_the_egress_allow_list_admits_only_loopback_and_unresolvable_names(url, allowed):
    assert guard.egress_allowed(url, environ={}) is allowed


def test_a_lane_can_name_an_extra_host():
    env = {"SCAFFOLD_TEST_EGRESS_ALLOW": "stub-a, Stub-B"}
    assert guard.egress_allowed("http://stub-b:80/", environ=env)
    assert guard.egress_allowed("http://stub-a/", environ=env)
    assert not guard.egress_allowed("http://stub-c/", environ=env)


def test_the_alert_sinks_and_search_key_are_blanked_in_a_unit_lane():
    env = {"ALERT_WEBHOOK_URL": "http://ntfy-made-up/t", "ALERT_FILE_PATH": "/logs/alerts.jsonl",
           "OLLAMA_WEB_SEARCH_KEY": "k-made-up", "OTEL_ENABLED": "true", "REDIS_URL": "redis://x:1/0"}
    replaced = guard.pin_quiet_sinks(env)
    assert sorted(replaced) == ["ALERT_FILE_PATH", "ALERT_WEBHOOK_URL", "OLLAMA_WEB_SEARCH_KEY", "OTEL_ENABLED"]
    assert env["ALERT_WEBHOOK_URL"] == env["ALERT_FILE_PATH"] == env["OLLAMA_WEB_SEARCH_KEY"] == ""
    assert env["OTEL_ENABLED"] == "false"
    assert env["REDIS_URL"] == "redis://x:1/0"


def test_an_integration_lane_keeps_the_search_key_but_never_the_alert_sinks():
    env = {"ALERT_WEBHOOK_URL": "http://ntfy-made-up/t", "OLLAMA_WEB_SEARCH_KEY": "k-made-up",
           "SCAFFOLD_ALLOW_LIVE_MILVUS": "1"}
    guard.pin_quiet_sinks(env)
    assert env["ALERT_WEBHOOK_URL"] == ""
    assert env["OLLAMA_WEB_SEARCH_KEY"] == "k-made-up"


def test_this_process_started_with_the_sinks_blank():
    from app.config import settings

    assert settings.alert_webhook_url == ""
    assert settings.alert_file_path == ""
    assert settings.ollama_web_search_key.get_secret_value() == ""
    assert settings.otel_enabled is False


async def test_an_alert_to_a_configured_webhook_is_blocked_and_recorded(monkeypatch):
    """The bite: the real emit() → the real shared webhook client → the guarded transport."""
    from app.observability import alerts

    monkeypatch.setattr(alerts.settings, "alert_webhook_url", "http://ntfy-made-up-host/topic-x")
    guard.take_egress_attempts()
    result = await alerts.emit(kind="test.kind", severity="info", message="hello", db=_mock_db())
    attempts = guard.take_egress_attempts()   # taken here so the conftest does not fail this test
    assert result["emitted"] is True          # emit() stays fail-soft...
    assert [a["url"] for a in attempts] == ["http://ntfy-made-up-host/topic-x"]   # ...but the guard saw it
    assert attempts[0]["method"] == "POST"


def test_sync_httpx_and_requests_are_guarded_too():
    guard.take_egress_attempts()
    with pytest.raises(guard.LiveEgressBlocked):
        httpx.get("http://sync-made-up-host/x")
    with pytest.raises(guard.LiveEgressBlocked):
        requests.get("http://requests-made-up-host/x", timeout=1)
    assert [a["url"] for a in guard.take_egress_attempts()] == [
        "http://sync-made-up-host/x", "http://requests-made-up-host/x"]


async def test_an_in_process_transport_and_loopback_pass_the_guard():
    """The correct misses: MockTransport never leaves the process; loopback reaches the socket (dead :9)."""
    def handler(request):
        return httpx.Response(200, text="stub")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert (await c.get("http://scaffold-ntfy/topic")).text == "stub"
    async with httpx.AsyncClient() as c:
        with pytest.raises(httpx.ConnectError):
            await c.get("http://127.0.0.1:9/")
    assert guard.take_egress_attempts() == []
