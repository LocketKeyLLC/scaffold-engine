"""§17.2098 — the engine keeps ONE MCP session per server instead of opening one per tool call.

Live (laptop engine, 2026-12-01, job 0fb4ea7f's redeploy/verify runs): one supervised run of 13 commands opened 18
sessions to the runner — an initialize handshake, a GET stream and a DELETE per call — and the transport logged
"Received session ID" 75 times and "GET stream disconnected, reconnecting" 18 times in 85 minutes. The disconnect
was each session's own close (the DELETE ends the GET stream just before the transport is cancelled).

The fakes below stand in for `_open_session` the way the real one behaves: an anyio task group that, when the
transport dies, cancels the body that holds the session. The last two tests run a real streamable-HTTP MCP server
(uvicorn on 127.0.0.1) and count what the client transport actually logs.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from contextlib import asynccontextmanager

import anyio
import pytest

from app.logging_config import quiet_chatty_libraries
from app.modules import mcp_client as mc
from app.modules.mcp_registry import McpServerSpec

# invented: a fixture never carries a live runner's address
SPEC = McpServerSpec(name="lab-runner", transport="streamable_http", endpoint="http://runner.lab.test:8765/mcp/")


@pytest.fixture(autouse=True)
def _every_token_is_a_read(monkeypatch):
    """These tests are about SESSIONS; their `run_readonly` commands are tokens ("a", "slow") that §17.2354's
    read gate in `call_tool` would refuse before a session is opened. The gate has its own tests."""
    from app.modules import assist_state_check
    monkeypatch.setattr(assist_state_check, "read_only_command", lambda cmd, runner_side=False: True)


class _Result:
    def __init__(self, text: str) -> None:
        class _Block:
            pass
        b = _Block()
        b.text = text
        self.content = [b]
        self.is_error = False
        self.structured_content = None


class FakeTransport:
    """Counts handshakes (`initialize`) and closes; each session can be killed or made to hang."""

    def __init__(self) -> None:
        self.initialized = 0
        self.closed = 0
        self.sessions: list[FakeSession] = []

    @asynccontextmanager
    async def open(self, spec):
        session = FakeSession(self, len(self.sessions) + 1)
        self.sessions.append(session)
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(session._watch)
                self.initialized += 1           # the initialize handshake
                yield session
                tg.cancel_scope.cancel()
        finally:
            self.closed += 1


class FakeSession:
    def __init__(self, transport: FakeTransport, n: int) -> None:
        self.transport, self.n = transport, n
        self.killed = anyio.Event()
        self.terminated = False         # the server forgot this session (it restarted)
        self.hang = False
        self.calls = 0

    async def _watch(self) -> None:
        await self.killed.wait()
        raise ConnectionError("the runner reset the connection")

    async def call_tool(self, name, args):
        self.calls += 1
        if self.terminated:
            raise RuntimeError("Session terminated")
        if self.hang:
            await anyio.sleep_forever()
        return _Result(f"s{self.n}:{name}:{args.get('command', '')}")

    async def list_tools(self):
        class R:
            tools = []
        return R()


@pytest.fixture
def transport(monkeypatch):
    t = FakeTransport()
    monkeypatch.setattr(mc, "_open_session", t.open)
    return t


def _run(coro):
    """Each test on its own loop, closed at the end — what a leaked session would survive into is visible."""
    return asyncio.run(coro)


def test_n_calls_to_one_server_open_one_session(transport):
    async def go():
        await mc.list_tools(SPEC, use_cache=False)
        outs = [await mc.call_tool(SPEC, "run_supervised", {"command": f"step {i}"}) for i in range(13)]
        return outs
    outs = _run(go())
    assert transport.initialized == 1, f"{transport.initialized} sessions for 14 calls to one server"
    assert [o.text for o in outs][:2] == ["s1:run_supervised:step 0", "s1:run_supervised:step 1"]


def test_concurrent_first_calls_share_one_handshake(transport):
    async def go():
        await asyncio.gather(*(mc.call_tool(SPEC, "run_readonly", {"command": f"read {i}"}) for i in range(5)))
    _run(go())
    assert transport.initialized == 1


def test_a_changed_spec_gets_its_own_session(transport):
    rotated = McpServerSpec(name=SPEC.name, transport=SPEC.transport, endpoint=SPEC.endpoint,
                            headers={"Authorization": "Bearer rotated-test-token"})

    async def go():
        await mc.call_tool(SPEC, "run_readonly", {"command": "a"})
        await mc.call_tool(rotated, "run_readonly", {"command": "b"})
    _run(go())
    assert transport.initialized == 2


def test_a_dead_session_is_replaced_on_the_next_call(transport):
    async def go():
        await mc.call_tool(SPEC, "run_readonly", {"command": "a"})
        transport.sessions[0].killed.set()
        await asyncio.sleep(0.05)                       # the owner sees its transport die
        out = await mc.call_tool(SPEC, "run_readonly", {"command": "b"})
        return out
    out = _run(go())
    assert transport.initialized == 2
    assert out.text == "s2:run_readonly:b"


def test_a_session_that_dies_mid_call_fails_the_call_at_once_not_at_the_timeout(transport):
    async def go():
        await mc.call_tool(SPEC, "run_readonly", {"command": "a"})
        transport.sessions[0].hang = True
        loop = asyncio.get_running_loop()
        loop.call_later(0.1, transport.sessions[0].killed.set)
        t = time.monotonic()
        with pytest.raises(mc.McpError, match="closed mid-call"):
            await mc.call_tool(SPEC, "run_supervised", {"command": "b"})
        waited = time.monotonic() - t
        out = await mc.call_tool(SPEC, "run_readonly", {"command": "c"})
        return waited, out
    waited, out = _run(go())
    assert waited < 5.0, waited
    assert out.text == "s2:run_readonly:c"


def test_a_session_the_server_forgot_is_replaced_and_the_call_sent_once_more(transport):
    async def go():
        await mc.call_tool(SPEC, "run_readonly", {"command": "a"})
        transport.sessions[0].terminated = True         # the runner restarted: 404 for the old id
        return await mc.call_tool(SPEC, "run_supervised", {"command": "b"})
    out = _run(go())
    assert out.text == "s2:run_supervised:b"
    assert transport.initialized == 2


def test_a_fresh_session_that_is_refused_is_not_retried(transport):
    """Only a REUSED session is retried: a fresh one refused is a real failure, sent once."""
    async def go():
        orig = transport.open

        @asynccontextmanager
        async def refusing(spec):
            async with orig(spec) as s:
                s.terminated = True
                yield s
        mc._open_session = refusing
        with pytest.raises(mc.McpError, match="Session terminated"):
            await mc.call_tool(SPEC, "run_supervised", {"command": "b"})
    _run(go())
    assert transport.initialized == 1
    assert transport.sessions[0].calls == 1


def test_cancellation_does_not_leak_a_session(transport):
    async def go():
        await mc.call_tool(SPEC, "run_readonly", {"command": "a"})
        transport.sessions[0].hang = True
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(mc.call_tool(SPEC, "run_supervised", {"command": "b"}), timeout=0.1)
        await asyncio.sleep(0.05)
        closed_after_cancel = transport.closed
        out = await mc.call_tool(SPEC, "run_readonly", {"command": "c"})
        return closed_after_cancel, out
    closed_after_cancel, out = _run(go())
    assert closed_after_cancel == 1, "the cancelled call's session was not closed"
    assert out.text == "s2:run_readonly:c"
    assert transport.initialized == 2


def test_a_failed_call_does_not_cut_off_a_sibling_in_flight(transport):
    async def go():
        await mc.call_tool(SPEC, "run_readonly", {"command": "warm"})
        s1 = transport.sessions[0]
        gate = asyncio.Event()
        orig = s1.call_tool

        async def call_tool(name, args):
            if args.get("command") == "slow":
                await gate.wait()
                return await orig(name, args)
            raise RuntimeError("the tool blew up")
        s1.call_tool = call_tool
        slow = asyncio.ensure_future(mc.call_tool(SPEC, "run_readonly", {"command": "slow"}))
        await asyncio.sleep(0.01)
        with pytest.raises(mc.McpError, match="blew up"):
            await mc.call_tool(SPEC, "run_readonly", {"command": "bad"})
        assert transport.closed == 0, "the session closed under an in-flight sibling"
        gate.set()
        out = await slow
        await asyncio.sleep(0.05)
        return out
    out = _run(go())
    assert out.text == "s1:run_readonly:slow"
    assert transport.closed == 1            # the retired session closed once its last call ended


def test_an_idle_session_closes(transport, monkeypatch):
    monkeypatch.setattr(mc, "_IDLE_CLOSE_S", 0.1)

    async def go():
        await mc.call_tool(SPEC, "run_readonly", {"command": "a"})
        await asyncio.sleep(0.4)
        return transport.closed
    assert _run(go()) == 1


def test_clear_tool_cache_retires_that_servers_session(transport):
    async def go():
        await mc.call_tool(SPEC, "run_readonly", {"command": "a"})
        mc.clear_tool_cache(SPEC.name)
        await asyncio.sleep(0.05)
        await mc.call_tool(SPEC, "run_readonly", {"command": "b"})
    _run(go())
    assert transport.initialized == 2 and transport.closed >= 1


def test_the_mcp_transport_session_lines_are_quiet_and_its_warnings_are_not():
    lg, root = logging.getLogger("mcp.client.streamable_http"), logging.getLogger()
    saved = lg.level, root.level
    try:
        lg.setLevel(logging.NOTSET)
        root.setLevel(logging.INFO)                                       # the engine's boot level
        assert lg.isEnabledFor(logging.INFO)                              # what the live log showed
        quiet_chatty_libraries()
        assert lg.level == logging.WARNING
        assert not lg.isEnabledFor(logging.INFO)
        assert lg.isEnabledFor(logging.WARNING)
    finally:
        lg.setLevel(saved[0])
        root.setLevel(saved[1])


# ---- a real streamable-HTTP server --------------------------------------------------------------------------
def _serve(port: int | None = None):
    import uvicorn
    from mcp.server import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings

    srv = MCPServer("lab-runner")

    @srv.tool()
    async def run_supervised(command: str) -> str:
        return f"ran {command}"

    @srv.tool()
    async def run_long(seconds: float) -> str:
        await asyncio.sleep(seconds)
        return "long done"

    app =srv.streamable_http_app(streamable_http_path="/", transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False))
    if port is None:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           timeout_graceful_shutdown=1))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert time.monotonic() < deadline, "test MCP server did not start"
        time.sleep(0.02)
    return server, th, port


class _SessionLines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.opened = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage().startswith("Received session ID"):
            self.opened += 1


@pytest.fixture
def session_lines():
    lg = logging.getLogger("mcp.client.streamable_http")
    h, level = _SessionLines(), lg.level
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    yield h
    lg.removeHandler(h)
    lg.setLevel(level)


@pytest.mark.timeout(60)
def test_a_real_supervised_sequence_opens_one_session(session_lines):
    server, th, port = _serve()
    spec = McpServerSpec(name="lab-runner", transport="streamable_http", endpoint=f"http://127.0.0.1:{port}/")
    try:
        async def go():
            await mc.list_tools(spec, use_cache=False)
            return [(await mc.call_tool(spec, "run_supervised", {"command": f"step {i}"})).text for i in range(15)]
        outs = _run(go())
    finally:
        server.should_exit = True
        th.join(10)
    assert "ran step 14" in outs[-1]
    assert session_lines.opened == 1, f"{session_lines.opened} sessions for 16 calls"


@pytest.mark.timeout(60)
def test_a_long_call_does_not_hold_up_a_quick_one_on_the_shared_session(session_lines):
    """One session carries concurrent requests: a page-load probe is not queued behind a running command."""
    server, th, port = _serve()
    spec = McpServerSpec(name="lab-runner", transport="streamable_http", endpoint=f"http://127.0.0.1:{port}/")

    async def go():
        await mc.call_tool(spec, "run_supervised", {"command": "warm"})
        long = asyncio.ensure_future(mc.call_tool(spec, "run_long", {"seconds": 2.0}))
        await asyncio.sleep(0.1)
        t = time.monotonic()
        await mc.call_tool(spec, "run_supervised", {"command": "quick"})
        quick_s = time.monotonic() - t
        await long
        return quick_s
    try:
        quick_s = _run(go())
    finally:
        server.should_exit = True
        th.join(10)
    assert quick_s < 1.0, quick_s
    assert session_lines.opened == 1


@pytest.mark.timeout(60)
def test_a_restarted_real_server_gets_a_fresh_session(session_lines):
    server, th, port = _serve()
    spec = McpServerSpec(name="lab-runner", transport="streamable_http", endpoint=f"http://127.0.0.1:{port}/")

    async def go():
        nonlocal server, th
        first = (await mc.call_tool(spec, "run_supervised", {"command": "before"})).text
        server.should_exit = True
        await asyncio.to_thread(th.join, 10)
        server, th, _ = await asyncio.to_thread(_serve, port)      # same address, no memory of the old session
        second = (await mc.call_tool(spec, "run_supervised", {"command": "after"})).text
        return first, second
    try:
        first, second = _run(go())
    finally:
        server.should_exit = True
        th.join(10)
    assert "ran before" in first and "ran after" in second
    assert session_lines.opened == 2


def test_a_request_the_server_was_running_when_its_session_ended_is_never_sent_twice(transport):
    """"Session terminated before the request completed" means the command RAN: a retry could run it twice."""
    async def go():
        await mc.call_tool(SPEC, "run_readonly", {"command": "a"})
        s1 = transport.sessions[0]

        async def call_tool(name, args):
            s1.calls += 1
            raise RuntimeError("Session terminated before the request completed")
        s1.call_tool = call_tool
        with pytest.raises(mc.McpError, match="before the request completed"):
            await mc.call_tool(SPEC, "run_supervised", {"command": "b"})
        return s1.calls
    assert _run(go()) == 2          # the warm-up call and the one refused call — never a second send
    assert transport.initialized == 1


# ── §17.3046 — closing the pool WAITS for the sessions to close (the lifespan's shutdown, a test's settle) ──────

def test_aclose_sessions_closes_every_session_on_the_loop_and_waits_for_their_tasks(transport):
    other = McpServerSpec(name="lab-runner-2", transport="streamable_http", endpoint="http://runner2.lab.test:8765/mcp/")

    async def go():
        await mc.list_tools(SPEC, use_cache=False)
        await mc.list_tools(other, use_cache=False)
        loop = asyncio.get_running_loop()
        owners = [e.task for e in mc._owners[loop]]
        assert len(owners) == 2 and transport.closed == 0      # idle, not closed: they would live _IDLE_CLOSE_S
        await mc.aclose_sessions(timeout=2.0)
        return owners, list(mc._owners.get(loop, ())), dict(mc._pools.get(loop, {}))
    owners, left, pool = _run(go())
    assert transport.closed == 2 and all(t.done() and not t.cancelled() for t in owners)
    assert left == [] and pool == {}


def test_aclose_sessions_cancels_a_session_stuck_in_a_call_after_its_timeout(transport):
    async def go():
        await mc.list_tools(SPEC, use_cache=False)
        transport.sessions[0].hang = True
        call = asyncio.create_task(mc.call_tool(SPEC, "run_readonly", {"command": "slow"}))
        await asyncio.sleep(0.05)
        t0 = time.monotonic()
        await mc.aclose_sessions(timeout=0.2)
        waited = time.monotonic() - t0
        res = await asyncio.gather(call, return_exceptions=True)
        return waited, res[0]
    waited, res = _run(go())
    assert 0.15 <= waited < 2.0, waited
    assert isinstance(res, BaseException), res                 # the stuck call did not outlive the close
    assert transport.closed == 1


def test_the_lifespan_closes_the_mcp_sessions_after_the_runs_stop_and_before_the_clients_close():
    """The lifespan cannot run in a unit test (it boots every service), so its source is read, as §17.2076 does:
    the close sits after the detached runs and the scheduler stop (nothing can call a runner after it) and before
    the shared HTTP clients close."""
    import inspect

    from app import main
    src = inspect.getsource(main.lifespan)
    at = src.index("await aclose_sessions(")
    assert src.index("await shutdown_all()") < at and src.index("await shutdown_scheduler()") < at
    assert at < src.index("await close_clients()")
