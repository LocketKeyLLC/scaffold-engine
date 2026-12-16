"""§17.2881 — Phoenix's auth setting is explicit and matches what the orchestrator's span exporter can send.

Phoenix 23 turned authentication on by default. The compose file left it unset, so a digest roll (#1384) made
Phoenix answer every OTLP export with 401 and the traces stopped, with no error anywhere but the exporter's log.

§17.3070 — auth may now be on: scaffold-phoenix's entrypoint (scripts/phoenix_launch.py) always hands Phoenix an
explicit PHOENIX_ENABLE_AUTH, and whenever compose can turn it on, the orchestrator must receive PHOENIX_API_KEY and
its exporter must put that key on the wire. These tests read the real compose file and run the real launcher and the
real exporter-header builder, so removing any link (the launcher, the env pass-through, the header) fails them.
"""
from __future__ import annotations

import pathlib
import re
import sys

import yaml
from pydantic import SecretStr

from app.config import settings
from app.observability import otel

REPO = pathlib.Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((REPO / "docker-compose.yml").read_text())
sys.path.insert(0, str(REPO / "scripts"))
import phoenix_launch  # noqa: E402


def _env(service: str) -> dict[str, str]:
    raw = COMPOSE["services"][service].get("environment") or []
    if isinstance(raw, dict):
        return {k: str(v) for k, v in raw.items()}
    return dict(item.split("=", 1) for item in raw)


def _interpolate(value: str, dotenv: dict[str, str]) -> str:
    """compose's ${VAR:-default} for one value, from a made-up .env."""
    return re.sub(r"\$\{([A-Z0-9_]+):-([^}]*)\}", lambda m: dotenv.get(m.group(1)) or m.group(2), value)


#: .env shapes an operator can have: nothing, the secret alone, an explicit override each way
DOTENVS = [
    {},
    {"PHOENIX_SECRET": "made-up-phoenix-secret-0123456789abcdef"},
    {"PHOENIX_SECRET": "made-up-phoenix-secret-0123456789abcdef", "PHOENIX_ENABLE_AUTH": "false"},
    {"PHOENIX_ENABLE_AUTH": "true"},
]


def _phoenix_env(dotenv: dict[str, str]) -> dict[str, str]:
    env = {k: _interpolate(v, dotenv) for k, v in _env("scaffold-phoenix").items()}
    entry = COMPOSE["services"]["scaffold-phoenix"].get("entrypoint") or []
    if any("phoenix_launch.py" in str(x) for x in entry):
        phoenix_launch.resolve(env)
    return env


def test_phoenix_auth_is_set_explicitly():
    """Whatever .env says, Phoenix receives PHOENIX_ENABLE_AUTH as true or false — never its host-based default and
    never a blank (which Phoenix 23 refuses)."""
    assert "PHOENIX_ENABLE_AUTH" in _env("scaffold-phoenix"), "an upstream default must not decide"
    seen = {_phoenix_env(d).get("PHOENIX_ENABLE_AUTH") for d in DOTENVS}
    assert seen == {"true", "false"}, seen


def test_auth_on_needs_an_exporter_that_sends_a_key(monkeypatch):
    for dotenv in DOTENVS:
        if _phoenix_env(dotenv)["PHOENIX_ENABLE_AUTH"] != "true":
            continue
        orch = _env("scaffold-orchestrator")
        assert "PHOENIX_API_KEY" in orch, "Phoenix auth can be on but the orchestrator never receives a Phoenix key"
        key = "made-up-system-key"
        passed = _interpolate(orch["PHOENIX_API_KEY"], {**dotenv, "PHOENIX_API_KEY": key})
        monkeypatch.setattr(settings, "phoenix_api_key", SecretStr(passed))
        headers = otel.exporter_headers({}) or {}
        assert headers.get("authorization") == f"Bearer {key}", (
            "Phoenix auth is on but the orchestrator's OTLP exporter sends no key")
