"""§17.3010–3011 — the OpenAI surface (/v1) and the MCP mount (/mcp) act as their caller, on real Postgres.

Both surfaces used to accept the master key only (#1391's report): /v1 because its native_chat loopback
re-authenticated as the master key, /mcp because its guard compared against the master key and the tools ran
unscoped SQL. Driven here through the production pieces: the /v1 sub-app (``openai_compat.openai_app``) whose
loopback reaches the real engine app (``app.main.app``), and the real MCP Streamable-HTTP app behind the real
``ApiKeyASGIGuard`` with its live session manager. Keys are minted with ``api_keys.add_key`` (multi-user mode, a
made-up master key); jobs and research sessions are real rows with owners. Only the LLM command classifier is stubbed
(it picks the chat intent; it is not what this tests).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from starlette.applications import Starlette
from starlette.routing import Mount

import app.auth as auth
from app import mcp_server
from app.config import settings
from app.database import async_session
from app.modules import api_keys, on_behalf_of
from app.native_chat import engine_client as ec
from app.routers.openai_compat import openai_app

pytestmark = pytest.mark.asyncio

MASTER = "master-key-made-up-3010"
OBO = on_behalf_of.HEADER


@pytest_asyncio.fixture
async def env(monkeypatch):
    """Multi-user mode; two user keys (alice, bob), a service key (role admin, acts for its users); one job owned by
    each of alice, bob and the service's user-a, one research session each for alice and bob."""
    tag = uuid.uuid4().hex[:8]
    service = f"owui-3010-{tag}"
    alice, bob = f"alice-3010-{tag}", f"bob-3010-{tag}"
    obo_user = f"{service}/user-a"
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "scaffold_auth_disabled", False)
    monkeypatch.setattr(auth, "_RAW_KEY", MASTER)
    keys = {}
    for name, owner, role, acts in (("alice", alice, "user", False), ("bob", bob, "user", False),
                                    ("svc", service, "admin", True)):
        async with async_session() as db:
            _, keys[name] = await api_keys.add_key(db, label=f"surf-3010-{tag} {name}", owner=owner, role=role,
                                                   acts_for_users=acts)
    marker = f"surfaces-3010-{tag}"
    jobs = {}
    async with async_session() as db:
        for who, owner in (("alice", alice), ("bob", bob), ("obo", obo_user)):
            jobs[who] = str((await db.execute(text(
                "INSERT INTO jobs (title, input_text, status, owner) VALUES (:t, :i, 'completed', :o) RETURNING id"),
                {"t": f"{marker} {who} job", "i": marker, "o": owner})).scalar_one())
        for who, owner in (("alice", alice), ("bob", bob)):
            await db.execute(text(
                "INSERT INTO research_sessions (topic, owner, status) VALUES (:t, :o, 'completed')"),
                {"t": f"{marker} {who} topic", "o": owner})
        await db.commit()
    yield {"keys": keys, "jobs": jobs, "marker": marker, "service": service, "alice": alice}
    await ec.aclose()
    async with async_session() as db:
        await db.execute(text("DELETE FROM jobs WHERE input_text = :m"), {"m": marker})
        await db.execute(text("DELETE FROM research_sessions WHERE topic LIKE :m"), {"m": marker + "%"})
        await db.execute(text("DELETE FROM on_behalf_of_principals WHERE service = :s"), {"s": service})
        await db.execute(text("DELETE FROM api_keys WHERE label LIKE :l"), {"l": f"surf-3010-{tag}%"})
        await db.commit()


# ── /v1 ───────────────────────────────────────────────────────────────────────
def _v1() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=openai_app), base_url="http://v1-under-test")


def _intent(intent: str, **slots) -> AsyncMock:
    base = {"intent": intent, "confidence": "high", "query": "", "topic": "", "target_ref": ""}
    return AsyncMock(return_value={**base, **slots})


async def _chat(headers: dict, intent: AsyncMock, *, stream: bool = False) -> str:
    body = {"model": "scaffold-engine", "messages": [{"role": "user", "content": "show me"}], "stream": stream}
    with patch("app.modules.command_guide.classify_command", intent):
        async with _v1() as c:
            r = await c.post("/chat/completions", json=body, headers=headers)
    assert r.status_code == 200, r.text
    if not stream:
        return r.json()["choices"][0]["message"]["content"]
    out = []
    for line in r.text.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            out.append(json.loads(line[6:])["choices"][0]["delta"].get("content") or "")
    return "".join(out)


async def test_a_user_key_works_on_v1_models_and_chat_and_sees_only_its_own_jobs(env):
    e = env
    async with _v1() as c:
        r = await c.get("/models", headers={"Authorization": f"Bearer {e['keys']['alice']}"})
    assert r.status_code == 200, r.text
    assert any(m["id"] == settings.native_openai_model_id for m in r.json()["data"])

    for stream in (False, True):
        text_ = await _chat({"Authorization": f"Bearer {e['keys']['alice']}"},
                            _intent("jobs_find", query=e["marker"]), stream=stream)
        assert "alice job" in text_, text_
        assert "bob job" not in text_ and "obo job" not in text_, text_

    # the master key keeps working and still sees everyone's
    text_ = await _chat({"X-API-Key": MASTER}, _intent("jobs_find", query=e["marker"]))
    assert "alice job" in text_ and "bob job" in text_ and "obo job" in text_, text_


async def test_a_user_key_is_refused_an_admin_route_through_v1(env):
    e = env
    text_ = await _chat({"Authorization": f"Bearer {e['keys']['alice']}"}, _intent("config"))
    assert "HTTP 403" in text_, text_
    text_ = await _chat({"Authorization": f"Bearer {MASTER}"}, _intent("config"))
    assert "HTTP 403" not in text_ and "Couldn't fetch" not in text_, text_


async def test_on_behalf_of_through_v1_acts_as_the_front_door_user(env):
    e = env
    h = {"Authorization": f"Bearer {e['keys']['svc']}", OBO: "user-a"}
    for stream in (False, True):
        text_ = await _chat(h, _intent("jobs_find", query=e["marker"]), stream=stream)
        assert "obo job" in text_, text_
        # the service key itself is admin: without the user forwarded the loopback would list every job
        assert "alice job" not in text_ and "bob job" not in text_, text_


async def test_a_wrong_key_is_still_refused_on_v1(env):
    async with _v1() as c:
        r = await c.get("/models", headers={"Authorization": "Bearer not-a-key-3010"})
    assert r.status_code == 401 and r.json()["error"]["type"] == "authentication_error"


# ── /mcp ──────────────────────────────────────────────────────────────────────
_PROTO = "2025-06-18"


def _rpc_result(resp: httpx.Response) -> dict:
    assert resp.status_code == 200, (resp.status_code, resp.text)
    if resp.headers.get("content-type", "").startswith("application/json"):
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    raise AssertionError(f"no JSON-RPC message in {resp.text!r}")


class _Mcp:
    """A minimal Streamable-HTTP MCP client over ASGI: initialize once, then tools/call."""

    def __init__(self, client: httpx.AsyncClient, headers: dict):
        self.c, self.h, self.n = client, {**headers, "Accept": "application/json, text/event-stream"}, 1

    async def start(self) -> _Mcp:
        r = await self.c.post("/mcp/", headers=self.h, json={
            "jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": _PROTO, "capabilities": {}, "clientInfo": {"name": "t3010", "version": "0"}}})
        _rpc_result(r)
        sid = r.headers.get("mcp-session-id")
        self.h = {**self.h, "mcp-protocol-version": _PROTO, **({"mcp-session-id": sid} if sid else {})}
        await self.c.post("/mcp/", headers=self.h, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    async def call(self, name: str, **arguments) -> dict:
        self.n += 1
        r = await self.c.post("/mcp/", headers=self.h, json={
            "jsonrpc": "2.0", "id": self.n, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        msg = _rpc_result(r)
        assert "result" in msg, msg
        return msg["result"]


def _structured(result: dict) -> dict:
    sc = result.get("structuredContent") or result.get("structured_content")
    if isinstance(sc, dict):
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    return json.loads(result["content"][0]["text"])


@contextlib.asynccontextmanager
async def _mcp_http():
    """The MCP app behind the guard, its session manager running. A context manager inside the test, not a fixture:
    the manager's task group must be exited by the task that entered it. sse_starlette starts one per-loop
    ``_shutdown_watcher`` task on the first SSE response (a uvicorn-drain poller); it is stopped on the way out."""
    app = Starlette(routes=[Mount("/mcp", app=mcp_server.ApiKeyASGIGuard(mcp_server.streamable_http_app()))])
    try:
        async with mcp_server.session_manager_context():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mcp-under-test") as c:
                async def _open(headers: dict) -> _Mcp:
                    return await _Mcp(c, headers).start()
                yield _open
    finally:
        watchers = [t for t in asyncio.all_tasks() if getattr(t.get_coro(), "__name__", "") == "_shutdown_watcher"]
        for t in watchers:
            t.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)


async def test_a_user_key_on_mcp_sees_only_its_own_jobs_and_sessions(env):
    async with _mcp_http() as mcp_http:
        await _user_sees_own(env, mcp_http)


async def _user_sees_own(e, mcp_http):
    alice = await mcp_http({"Authorization": f"Bearer {e['keys']['alice']}"})
    listed = {j["id"] for j in _structured(await alice.call("list_jobs", limit=100))["jobs"]}
    assert e["jobs"]["alice"] in listed
    assert e["jobs"]["bob"] not in listed and e["jobs"]["obo"] not in listed

    other = _structured(await alice.call("job_status", job_id=e["jobs"]["bob"]))
    assert other.get("error", "").startswith("job not found"), other
    other = _structured(await alice.call("job_results", job_id=e["jobs"]["bob"]))
    assert other.get("error", "").startswith("job not found"), other
    other = _structured(await alice.call("run_job", job_id=e["jobs"]["bob"]))
    assert other.get("error", "").startswith("job not found"), other
    own = _structured(await alice.call("job_results", job_id=e["jobs"]["alice"]))
    assert "error" not in own and own["title"].endswith("alice job"), own

    topics = {s["topic"] for s in _structured(await alice.call("research_sessions", limit=50))["sessions"]}
    assert f"{e['marker']} alice topic" in topics and f"{e['marker']} bob topic" not in topics

    # the master key keeps working and sees another user's job
    admin = await mcp_http({"X-API-Key": MASTER})
    seen = _structured(await admin.call("job_results", job_id=e["jobs"]["bob"]))
    assert "error" not in seen and seen["title"].endswith("bob job"), seen


async def test_an_admin_only_mcp_tool_refuses_a_user_key(env):
    async with _mcp_http() as mcp_http:
        await _admin_tool(env, mcp_http)


async def _admin_tool(e, mcp_http):
    alice = await mcp_http({"X-API-Key": e["keys"]["alice"]})
    res = await alice.call("model_changes", limit=1)
    assert res.get("isError") is True, res
    assert "Admin privileges required" in json.dumps(res["content"])
    admin = await mcp_http({"X-API-Key": MASTER})
    res = await admin.call("model_changes", limit=1)
    assert not res.get("isError"), res
    assert "changes" in _structured(res)


async def test_on_behalf_of_through_mcp_acts_as_the_front_door_user(env):
    e = env
    async with _mcp_http() as mcp_http:
        user = await mcp_http({"X-API-Key": e["keys"]["svc"], OBO: "user-a"})
        listed = {j["id"] for j in _structured(await user.call("list_jobs", limit=100))["jobs"]}
    assert e["jobs"]["obo"] in listed
    assert e["jobs"]["alice"] not in listed and e["jobs"]["bob"] not in listed


async def test_a_wrong_key_on_mcp_is_401(env):
    async with _mcp_http() as mcp_http:
        with pytest.raises(AssertionError, match="401"):
            await mcp_http({"X-API-Key": "not-a-key-3010"})


async def test_stdio_acts_as_the_key_it_is_given(env):
    e = env
    p = await mcp_server.resolve_stdio_principal({"SCAFFOLD_MCP_KEY": e["keys"]["alice"]})
    assert p.identity == e["alice"] and not p.is_admin
    mcp_server.set_local_principal(p)
    try:
        listed = {j["id"] for j in (await mcp_server.list_jobs(limit=100))["jobs"]}
    finally:
        mcp_server.set_local_principal(auth.ADMIN_PRINCIPAL)
    assert e["jobs"]["alice"] in listed and e["jobs"]["bob"] not in listed
