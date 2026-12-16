"""§17.772 — unit tests for the MCP producer's HTTP auth guard + helpers.

Not marked `smoke`: importing app.mcp_server constructs the MCPServer and imports
the mcp SDK at module load, which the no-services ci-smoke tier need not carry.
The tool handlers themselves are exercised by in-memory / stdio dogfood.

§17.3011 — the guard authenticates through ``app.auth.authenticate_request`` (the
API's one key check) and leaves the caller's Principal on the request; every tool
reads it through ``_caller`` and its level in ``TOOL_ACCESS``. Owner scoping on
real rows is in tests/integration/test_surfaces_act_as_the_caller_17_3010_db.py.
"""
from __future__ import annotations

import ast
import inspect
import textwrap

import pytest
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError
from starlette.requests import Request

import app.auth as auth
from app import mcp_server
from app.authz import ADMIN_PRINCIPAL, Principal
from app.mcp_server import ApiKeyASGIGuard, _valid_uuid

MASTER = "made-up-master-3011"


class _StubApp:
    def __init__(self):
        self.called = False
        self.principal = None

    async def __call__(self, scope, receive, send):
        self.called = True
        if scope["type"] == "http":
            # what the MCP transport does: build its own Request over the same scope and hand it to the tool
            self.principal = getattr(Request(scope).state, "principal", None)


async def _drive(guard, scope):
    sent: list[dict] = []

    async def send(m):
        sent.append(m)

    async def receive():
        return {}

    await guard(scope, receive, send)
    return sent


def _http_scope(key=None, *, bearer=None):
    headers = []
    if key is not None:
        headers.append((b"x-api-key", key.encode("latin-1", "replace")))
    if bearer is not None:
        headers.append((b"authorization", f"Bearer {bearer}".encode()))
    return {"type": "http", "method": "POST", "path": "/mcp/", "headers": headers,
            "query_string": b"", "scheme": "http", "server": ("mcp-under-test", 80), "root_path": ""}


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch):
    # Deterministic: the guard must actually enforce regardless of the test env's
    # scaffold_auth_disabled default; single-user (no DB lookup) unless a test turns multi-user on.
    monkeypatch.setattr(mcp_server.settings, "scaffold_auth_disabled", False)
    monkeypatch.setattr(mcp_server.settings, "multi_user_enabled", False)
    monkeypatch.setattr(auth, "_RAW_KEY", MASTER)


class TestApiKeyGuard:
    async def test_master_key_passes_as_the_admin_principal(self):
        app = _StubApp()
        sent = await _drive(ApiKeyASGIGuard(app), _http_scope(MASTER))
        assert app.called is True
        assert sent == []  # guard sent nothing; delegated
        assert app.principal is ADMIN_PRINCIPAL

    async def test_bearer_is_accepted_like_x_api_key(self):
        app = _StubApp()
        await _drive(ApiKeyASGIGuard(app), _http_scope(bearer=MASTER))
        assert app.called is True and app.principal is ADMIN_PRINCIPAL

    async def test_a_scoped_key_passes_as_its_own_principal(self, monkeypatch):
        """§17.3011 — the regression: a live scoped key used to get 401 here (master-key compare only)."""
        from unittest.mock import AsyncMock, MagicMock
        monkeypatch.setattr(mcp_server.settings, "multi_user_enabled", True)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=MagicMock())
        cm.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr(auth, "async_session", MagicMock(return_value=cm))
        monkeypatch.setattr(auth, "resolve_key", AsyncMock(return_value={"id": 7, "owner": "alice", "role": "user"}))
        app = _StubApp()
        sent = await _drive(ApiKeyASGIGuard(app), _http_scope("sk-scaffold-alice-made-up"))
        assert sent == [] and app.called is True
        assert app.principal == Principal(identity="alice", role="user", key_id=7)

    async def test_wrong_key_401(self):
        app = _StubApp()
        sent = await _drive(ApiKeyASGIGuard(app), _http_scope("nope"))
        assert app.called is False
        assert sent[0]["status"] == 401

    async def test_missing_key_401(self):
        app = _StubApp()
        sent = await _drive(ApiKeyASGIGuard(app), _http_scope(None))
        assert app.called is False
        assert sent[0]["status"] == 401

    async def test_non_ascii_key_401_not_500(self):
        # §17.854 (audit B3) — secrets.compare_digest raises TypeError on a
        # non-ASCII str; the guard must 401, not let it bubble to a 500.
        app = _StubApp()
        sent = await _drive(ApiKeyASGIGuard(app), _http_scope("këy"))
        assert app.called is False
        assert sent[0]["status"] == 401

    async def test_lifespan_scope_passes(self):
        app = _StubApp()
        await _drive(ApiKeyASGIGuard(app), {"type": "lifespan"})
        assert app.called is True

    async def test_websocket_scope_is_refused(self):
        app = _StubApp()
        sent = await _drive(ApiKeyASGIGuard(app), {"type": "websocket", "headers": []})
        assert app.called is False
        assert sent == [{"type": "websocket.close", "code": 1008}]

    async def test_auth_disabled_bypasses_as_admin(self, monkeypatch):
        monkeypatch.setattr(mcp_server.settings, "scaffold_auth_disabled", True)
        app = _StubApp()
        await _drive(ApiKeyASGIGuard(app), _http_scope(None))
        assert app.called is True and app.principal is ADMIN_PRINCIPAL


class TestValidUuid:
    def test_good_uuid(self):
        assert _valid_uuid("12345678-1234-5678-1234-567812345678") is not None

    def test_bad_uuid(self):
        assert _valid_uuid("not-a-uuid") is None

    def test_none(self):
        assert _valid_uuid(None) is None


def test_all_tools_registered():
    # The producer's advertised surface — guards against an accidental drop.
    for name in (
        "ideate", "run_job", "job_status", "job_results",
        "list_jobs", "rag_query", "research", "research_sessions", "model_changes",
    ):
        assert hasattr(mcp_server, name)


# ── §17.3011 — every tool resolves its caller and its level ──────────────────
async def test_every_registered_tool_has_an_access_level():
    names = {t.name for t in await mcp_server.mcp.list_tools()}
    assert len(names) >= 9
    assert names == set(mcp_server.TOOL_ACCESS), "TOOL_ACCESS and the registered tools differ"
    assert set(mcp_server.TOOL_ACCESS.values()) <= {mcp_server.ACCESS_USER, mcp_server.ACCESS_ADMIN}
    assert mcp_server.TOOL_ACCESS["model_changes"] == mcp_server.ACCESS_ADMIN


async def test_every_tool_calls_caller_with_its_own_name_first():
    """A tool that skips ``_caller`` (or passes another tool's name) would run as nobody-in-particular: unscoped."""
    names = {t.name for t in await mcp_server.mcp.list_tools()}
    for name in names:
        fn = getattr(mcp_server, name)
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        body = tree.body[0].body
        stmts = [s for s in body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
        first = stmts[0]
        call = first.value if isinstance(first, (ast.Assign, ast.Expr)) else None
        assert isinstance(call, ast.Call) and getattr(call.func, "id", None) == "_caller", name
        assert [a.value for a in call.args[1:] if isinstance(a, ast.Constant)] == [name], name


def test_the_context_parameter_is_not_advertised():
    """``ctx`` is injected by the SDK; a client must never see it as an argument."""
    import asyncio
    tools = asyncio.run(mcp_server.mcp.list_tools())
    for t in tools:
        assert "ctx" not in (t.input_schema or {}).get("properties", {}), t.name


def test_unknown_tool_is_admin_only():
    user = Principal(identity="u1", role="user", key_id=1)
    mcp_server.set_local_principal(user)
    try:
        with pytest.raises(ToolError):
            mcp_server._caller(None, "not_in_the_table")
        assert mcp_server._caller(None, "list_jobs") is user
    finally:
        mcp_server.set_local_principal(ADMIN_PRINCIPAL)


def test_an_http_request_without_a_principal_is_refused():
    class _Req:
        class state:  # noqa: N801 — mimics starlette's State attribute access
            pass

    class _RC:
        request = _Req()

    class _Ctx:
        request_context = _RC()

    with pytest.raises(ToolError):
        mcp_server._request_principal(_Ctx())


async def test_a_user_principal_is_refused_the_admin_tool_in_process():
    user = Principal(identity="u1", role="user", key_id=1)
    mcp_server.set_local_principal(user)
    try:
        async with Client(mcp_server.mcp) as c:
            res = await c.call_tool("model_changes", {"limit": 1})
    finally:
        mcp_server.set_local_principal(ADMIN_PRINCIPAL)
    assert getattr(res, "is_error", getattr(res, "isError", False)) is True
    assert "Admin privileges required" in str(res.content)


async def test_stdio_principal_defaults_to_admin_and_refuses_a_bad_key():
    assert await mcp_server.resolve_stdio_principal({}) is ADMIN_PRINCIPAL
    assert await mcp_server.resolve_stdio_principal({"SCAFFOLD_MCP_KEY": MASTER}) is ADMIN_PRINCIPAL
    with pytest.raises(SystemExit):
        await mcp_server.resolve_stdio_principal({"SCAFFOLD_MCP_KEY": "not-a-key"})


def test_security_md_documents_every_mcp_tool():
    """The per-surface access table must name every published tool (docs drift from TOOL_ACCESS otherwise)."""
    import pathlib
    policy = pathlib.Path(__file__).resolve().parents[1] / "SECURITY.md"
    if not policy.exists():
        pytest.skip("host-only: SECURITY.md not mounted")
    text_ = policy.read_text()
    missing = [name for name in mcp_server.TOOL_ACCESS if f"`{name}`" not in text_]
    assert len(mcp_server.TOOL_ACCESS) >= 9 and not missing, missing
