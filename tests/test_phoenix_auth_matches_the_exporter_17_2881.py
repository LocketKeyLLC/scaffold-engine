"""§17.2881 — Phoenix's auth setting is explicit and matches what the orchestrator's span exporter can send.

Phoenix 23 turned authentication on by default. The compose file left it unset, so a digest roll (#1384) made
Phoenix answer every OTLP export with 401 and the traces stopped, with no error anywhere but the exporter's log.
The orchestrator's exporter (app/observability) sends no Phoenix key, so the compose file must say auth is off;
if that ever changes, the exporter has to learn to send a key in the same change.
"""
from __future__ import annotations

import pathlib

import yaml

COMPOSE = yaml.safe_load(pathlib.Path("docker-compose.yml").read_text())
OBSERVABILITY = pathlib.Path("app/observability")


def _env(service: str) -> dict[str, str]:
    raw = COMPOSE["services"][service].get("environment") or []
    if isinstance(raw, dict):
        return {k: str(v) for k, v in raw.items()}
    return dict(item.split("=", 1) for item in raw)


def _exporter_sends_headers() -> bool:
    return any("headers=" in p.read_text() and "OTLPSpanExporter" in p.read_text()
               for p in OBSERVABILITY.rglob("*.py"))


def test_phoenix_auth_is_set_explicitly():
    env = _env("scaffold-phoenix")
    assert "PHOENIX_ENABLE_AUTH" in env, "an upstream default must not decide whether spans are accepted"


def test_auth_on_needs_an_exporter_that_sends_a_key():
    if _env("scaffold-phoenix")["PHOENIX_ENABLE_AUTH"].strip().lower() in ("true", "1", "yes"):
        assert _exporter_sends_headers(), "Phoenix auth is on but the orchestrator's OTLP exporter sends no key"
