"""§17.3166 — Settings › Network over HTTP (app/routers/network.py) end to end, on real Postgres.

The production auth dependency (``app.auth.require_api_key``, real ``api_keys`` lookup) in front of the production
network router (an ``AuditedRoute``). The request's source address is set on the ASGI transport, as a phone on the
home network would arrive. The state folder is a scratch directory the test owns; access.json is checked with the
gate's own validator (app/modules/lan_access.py). Every row a test makes is deleted by the fixture.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import text

import app.auth as auth
from app.config import settings
from app.database import async_session
from app.modules import api_keys, audit, lan_access
from app.routers import network

pytestmark = pytest.mark.timeout(900)

MASTER = "master-key-made-up-3166"
ADMIN = {"X-API-Key": MASTER}


def _app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(auth.require_api_key)])
    app.router.route_class = audit.AuditedRoute
    app.include_router(network.router)
    return app


async def _q(sql: str, params: dict) -> list[dict]:
    await audit.drain()
    async with async_session() as db:
        return [dict(r) for r in (await db.execute(text(sql), params)).mappings().all()]


@pytest_asyncio.fixture
async def env(monkeypatch, tmp_path):
    tag = uuid.uuid4().hex[:8]
    state = tmp_path / "lan"
    state.mkdir()
    (state / "lan.json").write_text(json.dumps({
        "version": 1, "name": "scaffold.local", "address": "10.44.0.42", "interface": "eth9", "prefix": 24,
        "network": "10.44.0.0/24", "connected": True, "changed_at": None, "previous_address": None,
        "updated_at": datetime.now(timezone.utc).isoformat(), "publisher": {"available": True, "running": True,
                                                                             "error": None}}))
    for k in ("SCAFFOLD_LAN_ADDRESS", "SCAFFOLD_LAN_ALLOW", "SCAFFOLD_LAN_NAME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SCAFFOLD_LAN_STATE_DIR", str(state))
    monkeypatch.setenv("SCAFFOLD_LAN_URL", "http://scaffold.local:8000")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "audit_enabled", True)
    monkeypatch.setattr(auth, "_RAW_KEY", MASTER)
    audit._success_seen.clear()
    async with async_session() as db:
        _, user_key = await api_keys.add_key(db, label=f"network-3166-{tag} user", owner=f"erin-{tag}", role="user")

    def client(source: str = "10.44.0.30") -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(), client=(source, 50123)),
                                 base_url="http://network-under-test")
    yield {"client": client, "state": state, "tag": tag, "user_key": user_key}
    await audit.drain()
    async with async_session() as db:
        await db.execute(text("DELETE FROM api_keys WHERE label LIKE :l"), {"l": f"network-3166-{tag}%"})
        await db.execute(text("SELECT set_config('scaffold.audit_sweep', 'on', true)"))
        await db.execute(text("DELETE FROM audit_events WHERE route LIKE '/network%'"))
        await db.commit()


async def test_a_user_is_refused_and_the_refusal_is_on_record(env):
    async with env["client"]() as c:
        h = {"X-API-Key": env["user_key"]}
        assert (await c.get("/network", headers=h)).status_code == 403
        assert (await c.put("/network/access", json={"enabled": True, "devices": []}, headers=h)).status_code == 403
    assert not (env["state"] / "access.json").exists()
    denied = await _q("SELECT route FROM audit_events WHERE actor = :a AND outcome = 'denied'",
                      {"a": f"erin-{env['tag']}"})
    assert "/network/access" in [r["route"] for r in denied]


async def test_the_page_reads_where_the_engine_is_and_what_is_wrong(env):
    async with env["client"]() as c:
        r = await c.get("/network", headers=ADMIN)
    assert r.status_code == 200, r.text
    st = r.json()
    assert st["name_url"] == "http://scaffold.local:8000" and st["address_url"] == "http://10.44.0.42:8000"
    assert st["this_device"] == {"address": "10.44.0.30", "is_engine_host": False, "allowed": False}
    assert [p["code"] for p in st["problems"]] == ["protection_missing"]


async def test_changing_who_may_connect_writes_a_valid_list_and_an_audit_row(env):
    async with env["client"]() as c:
        r = await c.put("/network/access", headers=ADMIN, json={
            "enabled": True, "any_home_device": False,
            "devices": [{"address": "10.44.0.25", "label": "panel"}, {"address": "10.44.0.31", "label": "phone"}]})
        assert r.status_code == 200, r.text
        doc = lan_access.load(str(env["state"] / "access.json"))       # what the root gate will read
        assert lan_access.allowed_sources(doc) == ["10.44.0.25", "10.44.0.31"]
        assert doc["updated_by"] and all(d["added_at"] for d in doc["devices"])
        # any device at home: the network comes from lan.json, not from the caller
        r = await c.put("/network/access", headers=ADMIN, json={"enabled": True, "any_home_device": True,
                                                                "devices": []})
        assert r.json()["access"]["home_network"] == "10.44.0.0/24"
        # off: nothing is allowed, whatever is listed
        r = await c.put("/network/access", headers=ADMIN, json={"enabled": False, "devices": [
            {"address": "10.44.0.25"}]})
        assert lan_access.allowed_sources(lan_access.load(str(env["state"] / "access.json"))) == []
    rows = await _q("SELECT route, outcome FROM audit_events WHERE route = '/network/access' AND outcome = 'ok'", {})
    assert len(rows) >= 3


@pytest.mark.parametrize("bad", ["8.8.8.8", "0.0.0.0/0", "10.44.0.25; reboot", "not-an-address"])
async def test_an_address_the_gate_would_refuse_is_refused_here_first(env, bad):
    async with env["client"]() as c:
        r = await c.put("/network/access", headers=ADMIN, json={"enabled": True, "devices": [{"address": bad}]})
    assert r.status_code in (400, 422) and not (env["state"] / "access.json").exists()


async def test_add_this_device_uses_the_requests_own_address(env):
    async with env["client"]("10.44.0.77") as c:
        r = await c.post("/network/access/this-device", headers=ADMIN, json={"label": "Dana's phone"})
    assert r.status_code == 200, r.text
    assert r.json()["this_device"]["allowed"] is True
    devs = lan_access.load(str(env["state"] / "access.json"))["devices"]
    assert [(d["address"], d["label"]) for d in devs] == [("10.44.0.77", "Dana's phone")]
    async with env["client"]("127.0.0.1") as c:
        r = await c.post("/network/access/this-device", headers=ADMIN, json={})
    assert r.status_code == 400 and "engine's own computer" in r.json()["detail"]


async def test_without_the_one_time_setup_a_change_says_what_to_run(env):
    env["state"].chmod(0o555)
    try:
        async with env["client"]() as c:
            r = await c.put("/network/access", headers=ADMIN, json={"enabled": True, "devices": []})
    finally:
        env["state"].chmod(0o755)
    assert r.status_code == 409 and "bash scripts/lan_setup.sh on" in r.json()["detail"]


async def test_republish_leaves_a_request_for_the_name_service(env):
    async with env["client"]() as c:
        r = await c.post("/network/republish", headers=ADMIN)
    assert r.status_code == 200 and (env["state"] / "republish.request").exists()
