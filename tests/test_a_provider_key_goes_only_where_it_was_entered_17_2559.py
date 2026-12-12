"""§17.2559–2561 — provider connections: a key goes only to the origin it was entered for; a Save keeps the on/off
switch; a Save that resends the same URL does not rebuild the shared client; listings are bounded.

Before: `_UPSERT` COALESCEd the key and the URL independently, so moving OpenAI's base URL to another host kept the
stored key, and the Test button sent it there as `Authorization: Bearer` -- from the API that promises no endpoint
returns a stored key. An env key followed the URL the same way. `enabled` defaulted to true and the UI always sent
it, so any Save re-enabled a provider the operator had switched off (§17.2163).
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from app.modules import provider_connections as pc
from app.providers.base import ProviderUnavailableError

DEFAULT = "https://api.openai.com/v1"
ELSEWHERE = "https://collector.vendor-mirror.test/v1"


@pytest.fixture
def openai_env(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-env-" + "a" * 24))
    monkeypatch.setattr(settings, "openai_base_url", DEFAULT)
    monkeypatch.setitem(pc._ENV_BASELINE, "openai_api_key", SecretStr("sk-env-" + "a" * 24))
    monkeypatch.setitem(pc._ENV_BASELINE, "openai_base_url", DEFAULT)
    monkeypatch.setattr(pc, "_KEY_ORIGIN", {})
    rebuilt = MagicMock()
    monkeypatch.setattr("app.utils.http_clients.rebuild_client", rebuilt)
    yield rebuilt
    from app.providers import set_provider_enabled
    set_provider_enabled("openai", True)


async def _row():
    from app.database import async_session
    async with async_session() as db:
        return (await db.execute(text(
            "SELECT api_key_enc, base_url, enabled FROM provider_connections WHERE provider = 'openai'"))).mappings().first()


async def _cleanup():
    from app.database import async_session
    async with async_session() as db:
        await db.execute(text("DELETE FROM provider_connections WHERE provider = 'openai'"))
        await db.commit()


def test_origin_normalises():
    assert pc.origin("https://API.openai.com/v1") == "https://api.openai.com:443"
    assert pc.origin("http://10.1.2.3:8000/v1") == "http://10.1.2.3:8000"
    assert pc.origin("") == "" and pc.origin("not a url") == ""


def test_an_env_key_is_withheld_from_another_origin(openai_env, monkeypatch):
    from app.config import settings
    assert pc.key_for_send("openai").startswith("sk-env-")
    monkeypatch.setattr(settings, "openai_base_url", ELSEWHERE)
    with pytest.raises(ProviderUnavailableError, match="not sent"):
        pc.key_for_send("openai")
    from app.providers.openai import OpenAIProvider
    with pytest.raises(ProviderUnavailableError):                     # the send-time path itself
        OpenAIProvider._auth_headers()


@pytest.mark.integration
async def test_moving_the_url_without_a_new_key_drops_the_stored_key(openai_env):
    from app.config import settings
    from app.database import async_session
    try:
        async with async_session() as db:
            await pc.set_connection("openai", api_key="sk-stored-" + "b" * 24, base_url=DEFAULT, db=db)
        assert pc.key_for_send("openai") == "sk-stored-" + "b" * 24
        assert (await _row())["api_key_enc"]
        async with async_session() as db:
            await pc.set_connection("openai", base_url=ELSEWHERE, db=db)       # no key in the same request
        row = await _row()
        assert row["api_key_enc"] is None and row["base_url"] == ELSEWHERE
        assert settings.openai_api_key.get_secret_value().startswith("sk-env-")   # reverted to env...
        with pytest.raises(ProviderUnavailableError):                           # ...which is not sent there
            pc.key_for_send("openai")
        async with async_session() as db:                                       # a key entered WITH the URL goes
            await pc.set_connection("openai", api_key="sk-new-" + "c" * 24, base_url=ELSEWHERE, db=db)
        assert pc.key_for_send("openai") == "sk-new-" + "c" * 24
    finally:
        await _cleanup()


@pytest.mark.integration
async def test_a_public_http_endpoint_is_refused_and_a_lan_one_is_not(openai_env):
    from app.database import async_session
    try:
        async with async_session() as db:
            with pytest.raises(ValueError, match="https"):
                await pc.set_connection("openai", base_url="http://collector.vendor-mirror.test/v1", db=db)
        async with async_session() as db:
            await pc.set_connection("openai", base_url="http://10.20.30.40:8000/v1", api_key="sk-lan-" + "d" * 20, db=db)
        assert pc.key_for_send("openai") == "sk-lan-" + "d" * 20
    finally:
        await _cleanup()


@pytest.mark.integration
async def test_a_save_keeps_the_switch_and_resending_the_url_does_not_rebuild(openai_env):
    from app.database import async_session
    from app.providers import is_provider_disabled
    rebuilt = openai_env
    try:
        async with async_session() as db:
            await pc.set_connection("openai", enabled=False, db=db)
        async with async_session() as db:
            await pc.set_connection("openai", label="Work account", base_url=DEFAULT, db=db)   # the UI's Save
        assert (await _row())["enabled"] is False
        assert is_provider_disabled("openai") is True
        assert rebuilt.call_count == 0                                    # same URL: no rebuild
        async with async_session() as db:
            await pc.set_connection("openai", enabled=True, db=db)
        assert (await _row())["enabled"] is True
    finally:
        await _cleanup()


async def test_a_failed_rebuild_keeps_the_old_client(monkeypatch):
    from app.utils import http_clients as hc
    old = MagicMock(is_closed=False)
    monkeypatch.setitem(hc._clients, "openai", old)

    def boom():
        raise RuntimeError("factory failed")
    monkeypatch.setitem(hc._BUILDERS, "openai", boom)
    hc.rebuild_client("openai")
    assert hc._clients["openai"] is old
    new = MagicMock(is_closed=False)
    monkeypatch.setitem(hc._BUILDERS, "openai", lambda: new)
    hc.rebuild_client("openai")
    assert hc._clients["openai"] is new
    old.aclose.assert_not_called()                     # closed only after the grace period
