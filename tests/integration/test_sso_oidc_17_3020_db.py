"""§17.3020 — OpenID Connect single sign-on end to end, on real Postgres, against a local fake provider.

The app here is the production auth dependency (``app.auth.require_api_key`` → ``authenticate_request``) in front of
the production SSO, whoami and workflow routers, with the alembic head's ``sso_*`` tables. The provider
(tests/_sso_fake_idp.py) is served through httpx.MockTransport: it checks the client secret, the redirect URI and the
PKCE verifier, and signs real RS256 id_tokens. Only Phase 1's background LLM work and the model check are stubbed.
Every row a test makes is deleted by the fixture.
"""
from __future__ import annotations

import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import text

import app.auth as auth
from app.config import settings
from app.database import async_session
from app.modules import sso
from app.routers import auth_info, sso as sso_router, workflow
from tests import _sso_fake_idp as fake

pytestmark = pytest.mark.timeout(900)

MASTER = "master-key-made-up-3020"
BASE = "http://engine.t3-sso-fake.test"


def _app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(auth.require_api_key)])
    app.include_router(sso_router.router)
    app.include_router(auth_info.router)
    app.include_router(workflow.router)
    return app


async def _models_ok(overrides=None):
    return None


class Browser:
    """A browser: keeps its own cookies (by name + path) and sends them explicitly, like a user agent would."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.c = client
        self.jar: dict[tuple[str, str], str] = {}

    def _absorb(self, resp: httpx.Response) -> None:
        for raw in resp.headers.get_list("set-cookie"):
            first, *attrs = [a.strip() for a in raw.split(";")]
            name, _, value = first.partition("=")
            path = next((a.split("=", 1)[1] for a in attrs if a.lower().startswith("path=")), "/")
            gone = any(a.lower().startswith("max-age=0") for a in attrs) or value in ("", '""')
            if gone:
                self.jar.pop((name, path), None)
            else:
                self.jar[(name, path)] = value

    def cookie(self, name: str) -> str | None:
        return next((v for (n, _), v in self.jar.items() if n == name), None)

    async def req(self, method: str, path: str, **kw) -> httpx.Response:
        sent = "; ".join(f"{n}={v}" for (n, p), v in self.jar.items() if path.startswith(p))
        headers = dict(kw.pop("headers", {}) or {})
        if sent:
            headers["Cookie"] = sent
        self.c.cookies.clear()
        resp = await self.c.request(method, path, headers=headers, **kw)
        self._absorb(resp)
        return resp


@pytest_asyncio.fixture
async def env(monkeypatch):
    idp = fake.FakeIdP()
    fake.configure(monkeypatch, settings, sso, idp)
    monkeypatch.setattr(auth, "_RAW_KEY", MASTER)
    monkeypatch.setattr(workflow, "spawn_phase1_background", lambda *a, **kw: None)
    monkeypatch.setattr(workflow, "_require_valid_models", _models_ok)
    tag = uuid.uuid4().hex[:8]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url=BASE) as c:
        yield {"idp": idp, "c": c, "tag": tag, "marker": f"sso test idea {tag}"}
    async with async_session() as db:
        await db.execute(text("DELETE FROM jobs WHERE input_text LIKE :m"), {"m": f"sso test idea {tag}%"})
        await db.execute(text("DELETE FROM sso_sessions WHERE issuer = :i AND subject LIKE :s"),
                         {"i": fake.ISSUER, "s": f"%-{tag}"})
        await db.execute(text("DELETE FROM sso_principals WHERE issuer = :i AND subject LIKE :s"),
                         {"i": fake.ISSUER, "s": f"%-{tag}"})
        await db.commit()
    sso.reset_caches()


async def _login(e, *, sub: str, return_to: str = "/ui/#/jobs", token_for=None, **claims) -> tuple[Browser, httpx.Response]:
    """Drive one sign-in: engine → provider → callback. Returns the browser and the callback's answer."""
    b = Browser(e["c"])
    start = await b.req("GET", "/auth/oidc/login", params={"return_to": return_to})
    assert start.status_code == 302, start.text
    location = start.headers["location"]
    token = token_for(e["idp"], parse_qs(urlsplit(location).query)["nonce"][0]) if token_for else None
    code, state = e["idp"].authorize(location, sub=sub, token=token, **claims)
    cb = await b.req("GET", "/auth/oidc/callback", params={"code": code, "state": state})
    return b, cb


def _sso_error(resp: httpx.Response) -> str | None:
    q = parse_qs(urlsplit(resp.headers.get("location", "")).query)
    return (q.get("sso_error") or [None])[0]


async def test_first_login_is_a_least_privileged_user_with_its_own_rows(env):
    sub = f"alice-{env['tag']}"
    b, cb = await _login(env, sub=sub)
    assert cb.status_code == 302 and cb.headers["location"] == "/ui/#/jobs", cb.headers
    assert _sso_error(cb) is None
    set_cookies = " | ".join(cb.headers.get_list("set-cookie"))
    assert "scaffold_session=" in set_cookies and "HttpOnly" in set_cookies.split("scaffold_csrf")[0]
    assert "samesite=lax" in set_cookies.lower()
    # the PKCE verifier and the client's credentials reached the token endpoint
    assert env["idp"].token_requests[-1]["grant_type"] == "authorization_code"

    who = await b.req("GET", "/auth/whoami")
    assert who.status_code == 200, who.text
    body = who.json()
    assert body["role"] == "user" and body["is_admin"] is False
    assert body["identity"] == sso.derived_identity(fake.ISSUER, sub)

    # the subject (never the e-mail) is the row's key
    async with async_session() as db:
        row = (await db.execute(text("SELECT role, mapped_at, display_name FROM sso_principals "
                                     "WHERE issuer = :i AND subject = :s"),
                                {"i": fake.ISSUER, "s": sub})).mappings().first()
    assert row["role"] == "user" and row["mapped_at"] is None and row["display_name"] == "Test Person"

    # a write with the session cookie AND its CSRF token works, and the job is the SSO user's
    csrf = b.cookie(sso.CSRF_COOKIE)
    started = await b.req("POST", "/ideate/start", json={"idea": env["marker"]}, headers={sso.CSRF_HEADER: csrf})
    assert started.status_code == 200, started.text
    async with async_session() as db:
        owner = (await db.execute(text("SELECT owner FROM jobs WHERE id = CAST(:id AS uuid)"),
                                  {"id": started.json()["job_id"]})).scalar()
    assert owner == body["identity"]


async def test_a_cookie_write_without_its_csrf_token_is_refused(env):
    b, _ = await _login(env, sub=f"bob-{env['tag']}")
    no_token = await b.req("POST", "/ideate/start", json={"idea": env["marker"] + " a"})
    assert no_token.status_code == 403 and "CSRF" in no_token.text
    wrong = await b.req("POST", "/ideate/start", json={"idea": env["marker"] + " b"},
                        headers={sso.CSRF_HEADER: "not-the-token"})
    assert wrong.status_code == 403
    async with async_session() as db:
        n = (await db.execute(text("SELECT count(*) FROM jobs WHERE input_text LIKE :m"),
                              {"m": env["marker"] + "%"})).scalar()
    assert n == 0     # neither refused write created anything
    assert (await b.req("GET", "/auth/whoami")).status_code == 200    # a read needs no token


async def test_mapped_admin_and_the_mapping_applies_to_a_live_session(env):
    sub = f"carol-{env['tag']}"
    b, _ = await _login(env, sub=sub)
    assert (await b.req("GET", "/auth/whoami")).json()["role"] == "user"
    await sso.map_principal(subject=sub, role="admin", identity=f"carol-admin-{env['tag']}")
    who = (await b.req("GET", "/auth/whoami")).json()
    assert who["role"] == "admin" and who["identity"] == f"carol-admin-{env['tag']}"
    await sso.map_principal(subject=sub, role="user")
    assert (await b.req("GET", "/auth/whoami")).json()["role"] == "user"


async def test_admin_allow_list_reads_the_signed_token(env, monkeypatch):
    monkeypatch.setattr(settings, "oidc_admin_claim", "groups")
    monkeypatch.setattr(settings, "oidc_admin_values", "engine-admins")
    admin_b, _ = await _login(env, sub=f"dave-{env['tag']}", groups=["staff", "engine-admins"])
    user_b, _ = await _login(env, sub=f"erin-{env['tag']}", groups=["staff"])
    assert (await admin_b.req("GET", "/auth/whoami")).json()["role"] == "admin"
    assert (await user_b.req("GET", "/auth/whoami")).json()["role"] == "user"


async def test_replayed_state_and_a_foreign_browser_are_refused(env):
    b = Browser(env["c"])
    start = await b.req("GET", "/auth/oidc/login")
    code, state = env["idp"].authorize(start.headers["location"], sub=f"frank-{env['tag']}")
    # another browser (no state cookie) presenting this state: login CSRF
    other = Browser(env["c"])
    foreign = await other.req("GET", "/auth/oidc/callback", params={"code": code, "state": state})
    assert _sso_error(foreign) == "bad_state" and other.cookie(sso.SESSION_COOKIE) is None
    ok = await b.req("GET", "/auth/oidc/callback", params={"code": code, "state": state})
    assert _sso_error(ok) is None and b.cookie(sso.SESSION_COOKIE)
    # the same state again (its row is consumed), even with the cookie re-planted
    b.jar[(sso.STATE_COOKIE, sso.STATE_COOKIE_PATH)] = state
    again = await b.req("GET", "/auth/oidc/callback", params={"code": code, "state": state})
    assert _sso_error(again) == "bad_state"


@pytest.mark.parametrize("token_for, code", [
    (lambda idp, nonce: idp.sign(idp.claims(nonce), key=fake.new_rsa_key()), "bad_signature"),
    (lambda idp, nonce: idp.sign(idp.claims(nonce, aud="someone-else")), "wrong_audience"),
    (lambda idp, nonce: idp.sign(idp.claims(nonce, iss=fake.ISSUER + "/evil")), "wrong_issuer"),
    (lambda idp, nonce: idp.sign(idp.claims(nonce, exp=1_700_000_000, iat=1_699_990_000)), "expired"),
    (lambda idp, nonce: idp.sign(idp.claims("a-replayed-nonce")), "bad_nonce"),
])
async def test_a_bad_id_token_opens_no_session(env, token_for, code):
    b, cb = await _login(env, sub=f"gina-{env['tag']}", token_for=token_for)
    assert cb.status_code == 302 and _sso_error(cb) == code
    assert b.cookie(sso.SESSION_COOKIE) is None
    assert (await b.req("GET", "/auth/whoami")).status_code == 401


async def test_logout_revokes_the_session_and_needs_its_csrf_token(env):
    b, _ = await _login(env, sub=f"hank-{env['tag']}")
    token = b.cookie(sso.SESSION_COOKIE)
    refused = await b.req("POST", "/auth/logout")
    assert refused.status_code == 403 and b.cookie(sso.SESSION_COOKIE) == token
    out = await b.req("POST", "/auth/logout", headers={sso.CSRF_HEADER: b.cookie(sso.CSRF_COOKIE)})
    assert out.status_code == 200 and out.json() == {"revoked": True}
    assert b.cookie(sso.SESSION_COOKIE) is None
    # the server-side revocation holds even for a browser that kept the old cookie
    b.jar[(sso.SESSION_COOKIE, "/")] = token
    assert (await b.req("GET", "/auth/whoami")).status_code == 401


async def test_idle_session_expires(env):
    b, _ = await _login(env, sub=f"ivy-{env['tag']}")
    assert (await b.req("GET", "/auth/whoami")).status_code == 200
    async with async_session() as db:
        await db.execute(text("UPDATE sso_sessions SET last_seen_at = now() - interval '2 hours' "
                              "WHERE issuer = :i AND subject = :s"), {"i": fake.ISSUER, "s": f"ivy-{env['tag']}"})
        await db.commit()
    assert (await b.req("GET", "/auth/whoami")).status_code == 401


async def test_an_api_key_decides_on_its_own(env):
    b, _ = await _login(env, sub=f"jack-{env['tag']}")
    # a key wins over the cookie: the master key is admin, a wrong key is 401 even with a live session
    assert (await b.req("GET", "/auth/whoami", headers={"X-API-Key": MASTER})).json()["role"] == "admin"
    assert (await b.req("GET", "/auth/whoami", headers={"X-API-Key": "wrong"})).status_code == 401


async def test_sso_off_is_todays_behaviour(env, monkeypatch):
    b, _ = await _login(env, sub=f"kate-{env['tag']}")
    assert (await b.req("GET", "/auth/whoami")).status_code == 200
    monkeypatch.setattr(settings, "oidc_enabled", False)
    assert (await b.req("GET", "/auth/oidc/login")).status_code == 404
    assert (await b.req("GET", "/auth/oidc/callback", params={"code": "c", "state": "s"})).status_code == 404
    assert (await b.req("GET", "/auth/whoami")).status_code == 401              # the cookie is not a credential
    keyed = await b.req("GET", "/auth/whoami", headers={"X-API-Key": MASTER})
    assert keyed.status_code == 200 and keyed.json()["role"] == "admin"       # keys unchanged


# ── every surface: /v1 (its loopback forwards the session) and the /mcp guard ──
async def _own_and_other_job(e, identity: str) -> dict[str, str]:
    ids = {}
    async with async_session() as db:
        for who, owner in (("mine", identity), ("other", f"someone-else-{e['tag']}")):
            ids[who] = str((await db.execute(text(
                "INSERT INTO jobs (title, input_text, status, owner) VALUES (:t, :i, 'completed', :o) RETURNING id"),
                {"t": f"{e['marker']} {who} job", "i": e["marker"], "o": owner})).scalar_one())
        await db.commit()
    return ids


def _session_headers(b: Browser, *, csrf: bool = True) -> dict[str, str]:
    h = {"Cookie": f"{sso.SESSION_COOKIE}={b.cookie(sso.SESSION_COOKIE)}"}
    if csrf:
        h[sso.CSRF_HEADER] = b.cookie(sso.CSRF_COOKIE)
    return h


async def test_the_session_works_on_v1_as_the_caller(env, monkeypatch):
    from unittest.mock import AsyncMock, patch

    from app.native_chat import engine_client as ec
    from app.routers.openai_compat import openai_app

    monkeypatch.setattr(settings, "scaffold_auth_disabled", False)
    sub = f"liam-{env['tag']}"
    b, _ = await _login(env, sub=sub)
    await _own_and_other_job(env, sso.derived_identity(fake.ISSUER, sub))
    intent = AsyncMock(return_value={"intent": "jobs_find", "confidence": "high", "query": env["marker"],
                                     "topic": "", "target_ref": ""})
    body = {"model": "scaffold-engine", "messages": [{"role": "user", "content": "show me"}]}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=openai_app), base_url=BASE) as c:
            refused = await c.post("/chat/completions", json=body, headers=_session_headers(b, csrf=False))
            assert refused.status_code == 403, refused.text
            with patch("app.modules.command_guide.classify_command", intent):
                r = await c.post("/chat/completions", json=body, headers=_session_headers(b))
    finally:
        await ec.aclose()
    assert r.status_code == 200, r.text
    answer = r.json()["choices"][0]["message"]["content"]
    # the loopback reached /jobs AS the SSO user: its own job, not the other one (nothing forwarded → a 401 text)
    assert "mine job" in answer and "other job" not in answer, answer


async def test_the_session_works_on_mcp_and_writes_need_csrf(env, monkeypatch):
    import asyncio
    import json

    from starlette.applications import Starlette
    from starlette.routing import Mount

    from app import mcp_server

    monkeypatch.setattr(settings, "scaffold_auth_disabled", False)
    sub = f"mia-{env['tag']}"
    b, _ = await _login(env, sub=sub)
    ids = await _own_and_other_job(env, sso.derived_identity(fake.ISSUER, sub))
    app = Starlette(routes=[Mount("/mcp", app=mcp_server.ApiKeyASGIGuard(mcp_server.streamable_http_app()))])
    accept = {"Accept": "application/json, text/event-stream"}
    init = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t3020", "version": "0"}}}

    def _msg(resp):
        if resp.headers.get("content-type", "").startswith("application/json"):
            return resp.json()
        return next(json.loads(ln[5:].strip()) for ln in resp.text.splitlines() if ln.startswith("data:"))

    try:
        async with mcp_server.session_manager_context():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
                no_csrf = await c.post("/mcp/", json=init, headers={**accept, **_session_headers(b, csrf=False)})
                assert no_csrf.status_code == 403, no_csrf.text
                h = {**accept, **_session_headers(b)}
                r = await c.post("/mcp/", json=init, headers=h)
                assert r.status_code == 200, r.text
                sid = r.headers.get("mcp-session-id")
                h = {**h, "mcp-protocol-version": "2025-06-18", **({"mcp-session-id": sid} if sid else {})}
                await c.post("/mcp/", headers=h, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
                r = await c.post("/mcp/", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                           "params": {"name": "list_jobs", "arguments": {"limit": 100}}})
                result = _msg(r)["result"]
    finally:
        watchers = [t for t in asyncio.all_tasks() if getattr(t.get_coro(), "__name__", "") == "_shutdown_watcher"]
        for t in watchers:
            t.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
    sc = result.get("structuredContent") or {}
    sc = sc.get("result", sc) if set(sc) == {"result"} else sc
    listed = {j["id"] for j in (sc or json.loads(result["content"][0]["text"]))["jobs"]}
    assert ids["mine"] in listed and ids["other"] not in listed


async def test_login_write_and_logout_are_on_the_audit_log_with_the_session_ref(env):
    """§17.3031 — the login (a GET callback no mutating route records), a write made with the session, and the logout
    each land in audit_events; the write carries the session's reference (a hash prefix, never the token)."""
    from app.modules import audit
    sub = f"kate-{env['tag']}"
    identity = sso.derived_identity(fake.ISSUER, sub)
    b, _ = await _login(env, sub=sub)
    token = b.cookie(sso.SESSION_COOKIE)
    csrf = b.cookie(sso.CSRF_COOKIE)
    try:
        started = await b.req("POST", "/ideate/start", json={"idea": env["marker"] + " audit"},
                              headers={sso.CSRF_HEADER: csrf})
        assert started.status_code == 200, started.text
        assert (await b.req("POST", "/auth/logout", headers={sso.CSRF_HEADER: csrf})).status_code == 200
        await audit.drain()
        async with async_session() as db:
            rows = [dict(r) for r in (await db.execute(text(
                "SELECT action, actor, session_ref, target_id, outcome FROM audit_events "
                "WHERE (actor = :i OR target_id = :s) AND action <> 'auth.success' ORDER BY id"),
                {"i": identity, "s": sub})).mappings().all()]
        ref = sso._h(token)[:16]
        assert [(r["action"], r["outcome"]) for r in rows] == [
            ("sso.login", "ok"), ("http:POST /ideate/start", "ok"), ("sso.logout", "ok"),
            ("http:POST /auth/logout", "ok")]
        assert rows[0]["session_ref"] == ref and rows[0]["actor"] == identity and rows[0]["target_id"] == sub
        assert rows[1]["session_ref"] == ref and rows[1]["actor"] == identity
        assert all(token not in str(r) and csrf not in str(r) for r in rows)
    finally:
        async with async_session() as db:
            await db.execute(text("SELECT set_config('scaffold.audit_sweep', 'on', true)"))
            await db.execute(text("DELETE FROM audit_events WHERE actor = :i OR target_id = :s"),
                             {"i": identity, "s": sub})
            await db.commit()
