"""§17.2280 — ``alert_webhook_format="ntfy"`` publishes to an ntfy topic the way ntfy reads it.

ntfy takes the request BODY as the notification text and the title / priority / tags from headers. The "json"
body posted to a topic URL shows up on the phone as one long raw-JSON message. These tests send through a real
``httpx.AsyncClient`` (a MockTransport receiver), so the assertions are on the wire request, not on call kwargs.
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.observability import alerts as _alerts

_TOPIC = "http://scaffold-ntfy/scaffold-alerts-test"


def _db():
    db = MagicMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = None
    res.scalar.return_value = "00000000-0000-0000-0000-0000000000aa"
    db.execute = AsyncMock(return_value=res)
    db.commit = AsyncMock()
    return db


async def _send(monkeypatch, fmt: str, **emit_kw) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def _receiver(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "x"})

    monkeypatch.setattr(_alerts.settings, "alert_webhook_url", _TOPIC)
    monkeypatch.setattr(_alerts.settings, "alert_webhook_format", fmt)
    monkeypatch.setattr(_alerts.settings, "alert_file_path", "")
    monkeypatch.setattr(_alerts.settings, "alert_db_enabled", False)
    client = httpx.AsyncClient(transport=httpx.MockTransport(_receiver))
    try:
        with patch("app.utils.http_clients.get_webhook_http_client", return_value=client):
            await _alerts.emit(db=_db(), **emit_kw)
    finally:
        await client.aclose()
    return seen


@pytest.mark.asyncio
async def test_ntfy_gets_the_message_as_the_body_and_the_rest_as_headers(monkeypatch):
    seen = await _send(monkeypatch, "ntfy", kind="evals.nightly_failed", severity="warning",
                       message="The last nightly evals failed: integration-lane. Logs: ~/.cache/x.",
                       payload={"failed": ["integration-lane"]})
    assert len(seen) == 1
    req = seen[0]
    assert str(req.url) == _TOPIC and req.method == "POST"
    assert req.content.decode() == "The last nightly evals failed: integration-lane. Logs: ~/.cache/x."
    assert req.headers["Title"] == "scaffold-engine: evals.nightly_failed"
    assert req.headers["Priority"] == "4"
    assert req.headers["Tags"] == "warning,evals"
    assert "application/json" not in req.headers.get("content-type", "")


@pytest.mark.asyncio
async def test_a_critical_alert_is_urgent_and_unicode_in_the_message_survives(monkeypatch):
    seen = await _send(monkeypatch, "ntfy", kind="disk.free_low", severity="critical",
                       message="Root fs 97 % full — 3 GB left")
    req = seen[0]
    assert req.headers["Priority"] == "5" and req.headers["Tags"] == "rotating_light,disk"
    assert req.content.decode("utf-8") == "Root fs 97 % full — 3 GB left"


@pytest.mark.asyncio
async def test_the_default_json_format_is_unchanged(monkeypatch):
    seen = await _send(monkeypatch, "json", kind="test.hook", severity="info", message="boom",
                       payload={"x": 1})
    body = json.loads(seen[0].content)
    assert body["text"] == "[info] test.hook: boom" and body["payload"] == {"x": 1}
    assert "Title" not in seen[0].headers


def test_health_names_the_format_only_when_a_webhook_is_set(monkeypatch):
    monkeypatch.setattr(_alerts.settings, "alert_webhook_format", "ntfy")
    monkeypatch.setattr(_alerts.settings, "alert_webhook_url", _TOPIC)
    assert _alerts.alert_destinations()["webhook_format"] == "ntfy"
    monkeypatch.setattr(_alerts.settings, "alert_webhook_url", "")
    assert _alerts.alert_destinations()["webhook_format"] is None
