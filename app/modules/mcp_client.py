"""MCP client — talk to an external MCP server described by an ``McpServerSpec``
(§17.772). Backs the ``tool='MCP'`` DAG node type and the router's tool-list
introspection endpoint.

Design notes
------------
* **One pooled session per server (§17.2098; was connect-per-call).** MCP
  sessions are built on anyio task groups whose cancel scopes are bound to the
  task that entered them, so a session is never entered in one caller's task
  and reused from another's: each pooled session is entered, held and exited by
  its OWN task, and callers only send requests over it. A dead session is
  replaced, an idle one closes after ``_IDLE_CLOSE_S``. See the pool block.
* **Tool-list cache.** The *result* of ``list_tools`` (plain data) is cached per
  server for ``settings.mcp_session_ttl`` seconds — this is what makes repeated
  introspection (and DAG-generator tool discovery) cheap without holding a live
  connection.
* **Async-first.** The SDK is fully async (anyio + httpx2); no blocking calls,
  so no ``run_in_executor`` wrapping is needed (unlike PyMilvus/CrossEncoder).
* **Both transports.** ``streamable_http`` (URL, optional auth headers via a
  custom httpx2 client) and ``stdio`` (subprocess).
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import time
import weakref
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from app.config import settings
from app.modules.mcp_registry import McpServerSpec

logger = logging.getLogger("scaffold.mcp")


def _describe_exc(exc: BaseException) -> str:
    """Flatten an exception into a readable cause. anyio task groups (used by
    the stdio/http transports) raise ``ExceptionGroup``, whose default str is
    the useless 'unhandled errors in a TaskGroup (N sub-exception)'. Unwrap to
    the leaf causes so a misconfigured server yields an actionable message."""
    subs = getattr(exc, "exceptions", None)
    if subs:
        return "; ".join(_describe_exc(e) for e in subs)
    return f"{type(exc).__name__}: {exc}"


class McpError(RuntimeError):
    """Transport/protocol failure reaching or handshaking with a server."""


class McpToolError(McpError):
    """The tool ran but the server reported an error result (isError=True)."""


class McpRefused(McpError):
    """§17.2313 — the server answered the HTTP request with a refusal (4xx/5xx,
    not the session 404) and ``status`` / ``reason`` are what it said.

    The SDK turns every such answer into one JSON-RPC stand-in, "Server returned
    an error response", and drops the status and the body. Live 2026-12-12: the
    host runner had answered ``401 {"error":"bad token"}`` to every request for
    a week -- its token was overwritten on 12-05 -- and the clock check, the
    Systems page and the redeploy all said only "could not be read"."""

    def __init__(self, message: str, *, status: int, reason: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason

    @property
    def token_rejected(self) -> bool:
        return self.status in (401, 403)


#: name -> (status, reason, monotonic) of the last HTTP refusal that server gave;
#: a 2xx answer clears it. Read only to explain a failure that just happened.
_refusals: dict[str, tuple[int, str, float]] = {}
_REFUSAL_FRESH_S = 120.0


def refusal_words(status: int, reason: str = "") -> str:
    """Pure: what a refusal means, in the operator's words."""
    said = f"HTTP {status}" + (f": {reason}" if reason else "")
    if status in (401, 403):
        return (f"the runner refused the engine's token ({said}) -- the token the engine holds is not the one "
                f"the runner was started with")
    return f"the server refused the request ({said})"


def _reason_of(body: bytes) -> str:
    """The server's own words: a JSON ``error``/``detail``/``message`` field, else the body's first line."""
    txt = (body or b"").decode("utf-8", "replace").strip()
    try:
        d = json.loads(txt)
        if isinstance(d, dict):
            v = d.get("error") or d.get("detail") or d.get("message")
            if isinstance(v, dict):
                v = v.get("message")
            if isinstance(v, str) and v.strip():
                return v.strip()[:160]
    except ValueError:
        pass
    return (txt.splitlines() or [""])[0][:160]


def _refusal_hook(name: str):
    async def _note(response: Any) -> None:
        try:
            code = response.status_code
            if code < 400:
                _refusals.pop(name, None)
            elif code != 404:             # a 404 is the SDK's own session/method signal, reported by it
                await response.aread()
                _refusals[name] = (code, _reason_of(response.content), time.monotonic())
        except Exception as exc:          # noqa: BLE001 — never break the transport to explain it
            from app.utils.best_effort import note_swallowed
            note_swallowed("mcp_refusal_note_failed", exc, log=logger, server=name)
    return _note


def explain(spec: Any, exc: BaseException, where: str) -> McpError:
    """The error to raise for ``exc``: an ``McpRefused`` in the server's own
    words when it just refused the engine over HTTP, else the plain wrap."""
    if isinstance(exc, McpRefused):
        return exc
    name = getattr(spec, "name", None)
    hit = _refusals.get(name) if name else None
    if hit and time.monotonic() - hit[2] <= _REFUSAL_FRESH_S:
        return McpRefused(f"mcp server {name!r}{where}: {refusal_words(hit[0], hit[1])}",
                          status=hit[0], reason=hit[1])
    if isinstance(exc, McpError):
        return exc
    return McpError(f"mcp server {name!r}{where}: {_describe_exc(exc)}")


@dataclass
class McpToolResult:
    text: str
    is_error: bool = False
    structured: Any | None = None
    raw_content: list[Any] = field(default_factory=list)


# ---- tool-list cache (plain data, TTL'd) -----------------------------------
# name -> (expires_at_monotonic, list[dict])
_tool_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def clear_tool_cache(name: str | None = None) -> None:
    if name is None:
        _tool_cache.clear()
    else:
        _tool_cache.pop(name, None)
    close_sessions(name)        # §17.2098 — a re-registered/removed server's session is not reused


# ---- session plumbing ------------------------------------------------------
@asynccontextmanager
async def _open_session(spec: McpServerSpec) -> AsyncIterator[Any]:
    """Yield an initialized ``ClientSession`` for ``spec``. Imports of the MCP
    SDK are function-local so a repo without the dep (or a disabled feature)
    never pays the import at module load."""
    from mcp import ClientSession

    spec.validate()
    timeout = settings.mcp_call_timeout

    if spec.transport == "stdio":
        from mcp.client.stdio import (
            StdioServerParameters,
            get_default_environment,
            stdio_client,
        )

        env = None
        if spec.env:
            # Merge over the inherited default env rather than replacing it,
            # so the child still sees PATH/HOME/etc.
            env = {**get_default_environment(), **spec.env}
        params = StdioServerParameters(
            command=spec.command, args=list(spec.args or []), env=env
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timeout) as session:
                await session.initialize()
                yield session
        return

    # streamable_http
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    # §17.1244 — the transport's read timeout, which nothing was setting.
    #
    # `streamable_http_client` in this SDK takes no timeout of its own: it uses
    # the httpx client it is given, or builds one with httpx's defaults. httpx2's
    # default is **5 seconds**. So every call over this transport had a 5-second
    # read timeout while `ClientSession` was told 60 — and a tool call whose
    # answer took longer than five seconds lost its response with
    #
    #     MCPError: SSE stream ended without a response
    #
    # Three supervised runs died that way in one evening, each on a command that
    # is simply not instant: `pct start 111` (ADD50), `pct start 120` (ADD110),
    # `pveam update && pveam available …` (ADD111). Everything that succeeded was
    # fast — `pct list`, `pct status`, `curl` against a local API. The engine
    # then reported "the connection to pve-runner dropped", which read as a flaky
    # helper and was actually our own five-second clock.
    #
    # One client for both branches, with the read timeout tied to the call
    # timeout: the answer arrives on the SSE stream, so that stream has to be
    # allowed to stay quiet for as long as the command may run.
    _timeout = httpx2.Timeout(connect=10.0, read=timeout + 30.0, write=30.0, pool=10.0)
    # §17.2900 — an https:// runner is reached only after its certificate matched the pinned SHA-256 (a bare
    # handshake, nothing sent), and then over a context that trusts that one certificate. Raises -- fails closed --
    # before the client exists, so no header (the runner token) can leave on a mismatch.
    from app.modules import runner_tls
    _verify = await runner_tls.client_verify(spec)
    async with httpx2.AsyncClient(headers=spec.headers or None, timeout=_timeout, verify=_verify,
                                  event_hooks={"response": [_refusal_hook(spec.name)]}) as http_client:
        async with streamable_http_client(spec.endpoint, http_client=http_client) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write, read_timeout_seconds=timeout) as session:
                await session.initialize()
                yield session


# ---- §17.2098 session pool -------------------------------------------------
#
# Live (laptop engine, 2026-12-01, the redeploy/verify runs of job 0fb4ea7f): one
# supervised run sent 13 commands plus a write_file, a policy read and a tool
# listing to pve-runner and opened 18 MCP sessions to do it -- an initialize
# handshake, an `initialized` notification, a GET stream and a DELETE per call,
# 75 "Received session ID" lines in 85 minutes. Connect-per-call was chosen
# (§17.772) because a session's anyio cancel scopes belong to the task that
# entered them: a session entered in one request's task and used or closed from
# another corrupts. The pool keeps that rule by giving each session its OWN
# task: `_PooledSession._own` enters `_open_session` and exits it in the same
# task, and callers only send requests over it (anyio memory streams are safe
# across tasks of one loop). So:
#
# * one live session per (event loop, server spec); a changed spec (endpoint,
#   headers, command) is a different key, so a rotated header never rides an old
#   session;
# * a dead session is replaced, never waited on: a caller races its request
#   against the owner task, so a transport that dies mid-call fails the call at
#   once instead of after `mcp_call_timeout`; a session found dead before a call
#   is reopened; a "Session terminated" answer (the server restarted and does
#   not know the id -- it ran nothing) retires the session and the call is sent
#   once more on a fresh one;
# * any failure or cancellation retires the session it used: the next call
#   opens a fresh one, and the retired session closes once its last in-flight
#   call is done (a failure never cuts a sibling call off);
# * an idle session closes after `_IDLE_CLOSE_S`, so the pool holds no
#   connection (or stdio child) between bursts.
_IDLE_CLOSE_S = 60.0

#: loop -> {spec key -> session}. Weak on the loop: a closed test loop (or an
#: `asyncio.run` in a worker thread) takes its sessions with it.
_pools: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, _PooledSession]]" = (
    weakref.WeakKeyDictionary()
)
#: §17.3046 — every session whose owner task has not ended, per loop: the pooled ones AND the retired ones still
#: closing (a retired session leaves `_pools` at once). What `aclose_sessions` waits for.
_owners: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, set[_PooledSession]]" = weakref.WeakKeyDictionary()
_open_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _spec_key(spec: Any) -> tuple:
    """Everything that decides what a session talks to. Held in memory only."""
    def _frozen(d: Any) -> tuple:
        return tuple(sorted((str(k), str(v)) for k, v in (d or {}).items()))
    return (
        getattr(spec, "name", None),
        getattr(spec, "transport", None),
        getattr(spec, "endpoint", None),
        getattr(spec, "tls_fingerprint", None),          # §17.2900 — a re-pinned runner is a new session
        _frozen(getattr(spec, "headers", None)),
        getattr(spec, "command", None),
        tuple(getattr(spec, "args", None) or ()),
        _frozen(getattr(spec, "env", None)),
    )


class _PooledSession:
    """One live MCP session owned by its own task (see the block comment)."""

    def __init__(self, spec: Any, key: tuple, loop: asyncio.AbstractEventLoop) -> None:
        self.name = getattr(spec, "name", None)
        self.key = key
        self.loop = loop
        self.session: Any = None
        self.error: BaseException | None = None
        self.in_use = 0
        self.uses = 0
        self.retired = False
        self.closing = False
        self.last_used = time.monotonic()
        self._ready = asyncio.Event()
        self._wake = asyncio.Event()
        # A fresh context: the session outlives the request that opened it, so
        # its transport's log lines must not carry that request's id.
        _owners.setdefault(loop, set()).add(self)
        self.task = loop.create_task(self._own(spec), context=contextvars.Context())
        # a done-callback, not `_own`'s finally: a task cancelled before its first step never runs that
        self.task.add_done_callback(lambda _t: _owners.get(loop, set()).discard(self))

    def alive(self) -> bool:
        return (self.session is not None and not self.retired and not self.closing
                and not self.task.done())

    def retire(self) -> None:
        """Never hand this session out again; close it when its last call ends."""
        self.retired = True
        pool = _pools.get(self.loop)
        if pool is not None and pool.get(self.key) is self:
            del pool[self.key]
        self._wake.set()

    async def _own(self, spec: Any) -> None:
        try:
            async with _open_session(spec) as session:
                self.session = session
                self._ready.set()
                while True:
                    self._wake.clear()
                    if self.in_use == 0:
                        if self.retired:
                            break
                        idle = time.monotonic() - self.last_used
                        if idle >= _IDLE_CLOSE_S:
                            break
                        wait = _IDLE_CLOSE_S - idle
                    else:
                        wait = _IDLE_CLOSE_S
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=wait)
                    except asyncio.TimeoutError:
                        pass
                self.closing = True
        except asyncio.CancelledError:
            raise
        except BaseException as exc:                         # noqa: BLE001 — an ExceptionGroup from anyio
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            self.error = exc
        finally:
            self.closing = True
            self.session = None
            self.retire()
            self._ready.set()

    def release(self) -> None:
        self.in_use -= 1
        self.last_used = time.monotonic()
        self._wake.set()


async def _acquire(spec: Any) -> tuple[_PooledSession, bool]:
    """A live pooled session for ``spec`` with ``in_use`` already counted, and
    whether it was opened for this call. Raises what opening raised."""
    loop = asyncio.get_running_loop()
    key = _spec_key(spec)
    pool = _pools.setdefault(loop, {})
    entry = pool.get(key)
    if entry is not None and entry.alive():
        entry.in_use += 1
        return entry, False
    lock = _open_locks.setdefault(loop, {}).setdefault(key, asyncio.Lock())
    async with lock:
        entry = pool.get(key)
        if entry is not None and entry.alive():
            entry.in_use += 1
            return entry, False
        if entry is not None:
            entry.retire()
        entry = _PooledSession(spec, key, loop)
        pool[key] = entry
        try:
            await entry._ready.wait()
        except BaseException:
            # The caller gave up (a timeout, a cancel) while the handshake ran:
            # stop the opener rather than leave a half-open session behind.
            entry.retire()
            entry.task.cancel()
            raise
        if entry.session is None:
            raise entry.error or McpError(f"mcp server {entry.name!r}: session closed while opening")
        entry.in_use += 1
        return entry, True


#: The server answered 404 to a known session id: it restarted (or expired the
#: session) and ran NOTHING. "Session not found" is the server's JSON-RPC body,
#: "Session terminated" the client's stand-in for a bare 404. Matched whole:
#: "Session terminated before the request completed" means the request WAS
#: running, and is never sent twice.
_SESSION_GONE = frozenset({"Session not found", "Session terminated"})


def _session_terminated(exc: BaseException) -> bool:
    subs = getattr(exc, "exceptions", None)
    if subs:
        return any(_session_terminated(e) for e in subs)
    return str(getattr(exc, "message", None) or exc).strip() in _SESSION_GONE


async def _with_session(spec: Any, op: Any) -> Any:
    """Run ``op(session)`` on the pooled session for ``spec`` (§17.2098)."""
    for attempt in (1, 2):
        entry, fresh = await _acquire(spec)
        entry.uses += 1
        call = asyncio.ensure_future(op(entry.session))
        try:
            done, _ = await asyncio.wait({call, entry.task}, return_when=asyncio.FIRST_COMPLETED)
            if call not in done:
                # The owner ended first: the transport died under the call.
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)
                cause = entry.error
                raise McpError(f"mcp server {entry.name!r}: the session closed mid-call"
                               + (f": {_describe_exc(cause)}" if cause else ""))
            return call.result()
        except BaseException as exc:
            entry.retire()
            if not call.done():
                call.cancel()
            if (attempt == 1 and not fresh and isinstance(exc, Exception)
                    and _session_terminated(exc)):
                logger.info("mcp_session_replaced server=%s why=session terminated by the server", entry.name)
                continue
            raise
        finally:
            entry.release()
    raise AssertionError("unreachable")                    # pragma: no cover


def close_sessions(name: str | None = None) -> None:
    """Retire pooled sessions (all, or one server's): its spec changed or was
    removed. Each closes in its own task once idle."""
    for loop, pool in list(_pools.items()):
        for entry in list(pool.values()):
            if name is None or entry.name == name:
                try:
                    if loop.is_closed():
                        continue
                    if loop is _running_loop():
                        entry.retire()
                    else:
                        loop.call_soon_threadsafe(entry.retire)
                except RuntimeError:                         # pragma: no cover — loop closed under us
                    pass


async def aclose_sessions(timeout: float = 5.0) -> None:
    """§17.3046 — close every session this loop holds and WAIT for it: retire each (pooled and already-retired
    ones alike), let its owner task leave `_open_session` (the transport's GET stream, post writer and dispatcher
    tasks end with it), and cancel an owner still running after ``timeout`` (a call stuck in flight). The
    shutdown counterpart of `close_sessions`, which only retires: without it an idle session's owner task (and
    its transport tasks) lived for `_IDLE_CLOSE_S` after the last call -- past the engine's lifespan, and past
    the test that opened it."""
    loop = asyncio.get_running_loop()
    entries = list(_owners.get(loop, ()))
    for entry in entries:
        entry.retire()
    tasks = [e.task for e in entries if not e.task.done() and e.task is not asyncio.current_task()]
    if not tasks:
        return
    _, pending = await asyncio.wait(tasks, timeout=timeout)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.wait(pending, timeout=1.0)


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _tool_to_dict(tool: Any) -> dict[str, Any]:
    return {
        "name": getattr(tool, "name", None),
        "description": getattr(tool, "description", None) or "",
        "input_schema": getattr(tool, "inputSchema", None)
        or getattr(tool, "input_schema", None)
        or {},
    }


def _is_error(result: Any) -> bool:
    """mcp 2.0 exposes snake_case ``is_error``; older builds used camelCase
    ``isError``. Accept either so a minor SDK bump can't silently mask a tool
    failure as success."""
    flag = getattr(result, "is_error", None)
    if flag is None:
        flag = getattr(result, "isError", False)
    return bool(flag)


def _result_to_text(result: Any) -> str:
    """Flatten a CallToolResult into a single string suitable for a node's
    output_text. Prefers structured content when present."""
    structured = getattr(result, "structured_content", None) or getattr(
        result, "structuredContent", None
    )
    if structured:
        try:
            return json.dumps(structured, indent=2, ensure_ascii=False)
        except (TypeError, ValueError):
            pass
    parts: list[str] = []
    for block in (getattr(result, "content", None) or []):
        txt = getattr(block, "text", None)
        if txt is not None:
            parts.append(txt)
        else:
            data = getattr(block, "data", None)
            parts.append(f"[{getattr(block, 'type', 'content')}]" if data else str(block))
    return "\n".join(parts).strip()


async def list_tools(spec: McpServerSpec, *, use_cache: bool = True) -> list[dict[str, Any]]:
    """Return ``[{name, description, input_schema}, ...]`` for a server."""
    now = time.monotonic()
    if use_cache:
        hit = _tool_cache.get(spec.name)
        if hit and hit[0] > now:
            return hit[1]

    async def _list(session: Any) -> list[dict[str, Any]]:
        resp = await session.list_tools()
        return [_tool_to_dict(t) for t in (resp.tools or [])]

    async def _do() -> list[dict[str, Any]]:
        return await _with_session(spec, _list)               # §17.2098

    try:
        tools = await asyncio.wait_for(_do(), timeout=settings.mcp_call_timeout + 10.0)
    except asyncio.TimeoutError as exc:
        raise McpError(f"mcp server {spec.name!r}: list_tools timed out") from exc
    except Exception as exc:
        err = explain(spec, exc, ": list_tools failed")
        if not isinstance(err, McpRefused):
            err = McpError(f"mcp server {spec.name!r}: list_tools failed: {_describe_exc(exc)}")
        raise err from exc

    _tool_cache[spec.name] = (now + settings.mcp_session_ttl, tools)
    return tools


#: §17.1205 — kept here as a literal rather than imported, so recording cannot
#: make a tool call fail on an import error. `runner_activity.COMMAND_TOOLS` is
#: the same tuple and a test holds them equal.
_COMMAND_TOOLS = ("run_readonly", "run_supervised", "write_file")


def _note_failure(act, spec, tool_name: str, args: dict, exc: BaseException) -> None:
    if act is None:
        return
    try:
        act[0].note_failure(spec, tool_name, args, exc, act[1])
    except Exception as err:                                # pragma: no cover
        logger.warning("runner_activity_note_failed err=%r", err)


#: §17.1475 — a shell builtin is not a program: the runner runs a check as `sudo <command>`, and
#: `sudo command -v ipmitool` answers "sudo: command: command not found" with ipmitool in /usr/bin.
_LOOKUP_BUILTIN_RE = re.compile(r"^(\s*)(?:command\s+-[vV]|type(?:\s+-[aPpt]+)?|hash)\s+([\w.+-]+)\s*$")


def without_lookup_builtins(command: str) -> str:
    """``command -v X`` / ``type X`` / ``hash X`` → ``which X``, per segment of a ``&&``/``||``/``;`` chain.

    Live (ADD155, 2026-10-11): the step's checks `command -v ipmitool` and `command -v ras-mc-ctl` came back
    "sudo: command: command not found" after both were installed, and the step was failed "the work did not land"."""
    parts = re.split(r"((?:(?<!\s)\s+)?(?:&&|\|\||;)\s*)", command or "")
    return "".join(_LOOKUP_BUILTIN_RE.sub(lambda m: f"{m.group(1)}which {m.group(2)}", p) if i % 2 == 0 else p
                   for i, p in enumerate(parts))


async def call_tool(
    spec: McpServerSpec, tool_name: str, arguments: dict[str, Any] | None = None
) -> McpToolResult:
    """Invoke one tool on a server and return its flattened result.

    Raises ``McpError`` on transport failure and ``McpToolError`` when the
    server returns an error result (``isError=True``)."""
    args = arguments or {}
    # §17.1973 — only the UNSIGNED read is rewritten here. A `run_supervised` command carries an approval signed over
    # its exact bytes; rewriting it after signing can only be refused. Live (job 0fb4ea7f LM5): the frame's
    # `command -v ipmitool || echo …` was signed, sent as `which ipmitool || echo …`, and the runner answered
    # "approval signature does not match this command" -- the SEL was never read. A supervised command is drafted in
    # its sent form on the frame (`supervised_runs.lookups_as_programs`), where the operator approves it.
    if tool_name == "run_readonly" and isinstance(args.get("command"), str):
        _cmd = without_lookup_builtins(args["command"])        # §17.1475
        if _cmd != args["command"]:
            args = {**args, "command": _cmd}
        # §17.2354 — and the ONE gate every unsigned read passes, whoever built it. `service_truth`,
        # `machine_truth`, `runbook_preconditions`, `address_watch` and `your_systems` sent their reads straight
        # here; a guest-reported path with a quote in it (`WorkingDirectory=/opt/x'&id&'`) turned a
        # `pct exec N -- sh -c 'ls …'` read into a host command, and nothing on the engine side judged it.
        from app.modules.assist_state_check import read_only_command
        if not read_only_command(_cmd):
            raise McpToolError(
                f"mcp server {spec.name!r} tool 'run_readonly': the engine refused to send a command that is not "
                f"read-only: {_cmd[:200]!r}")

    async def _call(session: Any) -> McpToolResult:
        result = await session.call_tool(tool_name, args)
        return McpToolResult(
            text=_result_to_text(result),
            is_error=_is_error(result),
            structured=getattr(result, "structured_content", None)
            or getattr(result, "structuredContent", None),
            raw_content=list(getattr(result, "content", None) or []),
        )

    async def _do() -> McpToolResult:
        return await _with_session(spec, _call)               # §17.2098

    # §17.1205 — the ONE place every runner command is sent, so the one place it
    # is recorded for the operator to watch. Not at the callers (`run_probes`,
    # `run_block`, the walkthrough look-ups, the guest checks): four sites that
    # would drift. Only the tools that carry a command — the tool listings and
    # `write_policy` are the engine asking a runner about itself, and the probe
    # calls those on every page load.
    _act = None
    if tool_name in _COMMAND_TOOLS:
        try:
            from app.modules import runner_activity as _ra
            _act = (_ra, _ra.started(spec.name))
        except Exception:                                   # never break the call
            _act = None

    try:
        out = await asyncio.wait_for(_do(), timeout=settings.mcp_call_timeout + 10.0)
    except asyncio.CancelledError:
        # §17.2576 — CancelledError is a BaseException: none of the handlers below saw it, `finished` never ran and
        # the runner read "N running now" for good. The cancelled call is closed (no result to record), then re-raised.
        if _act is not None:
            try:
                _act[0].finished(_act[1])
            except Exception as fin_exc:                    # never mask the cancel
                # §17.3290 — the runner's "N running now" keeps this call (the §17.2576 symptom): said.
                from app.utils.best_effort import note_swallowed
                note_swallowed("mcp_call_finish_not_recorded", fin_exc, level=logging.WARNING, log=logger)
        raise
    except asyncio.TimeoutError as exc:
        _note_failure(_act, spec, tool_name, args, exc)
        raise McpError(
            f"mcp server {spec.name!r} tool {tool_name!r}: timed out"
        ) from exc
    except McpError as exc:
        err = explain(spec, exc, f" tool {tool_name!r}")
        _note_failure(_act, spec, tool_name, args, err)
        if err is exc:
            raise
        raise err from exc
    except Exception as exc:
        err = explain(spec, exc, f" tool {tool_name!r}")
        _note_failure(_act, spec, tool_name, args, err)
        raise err from exc
    if _act is not None:
        try:
            _act[0].note_result(spec, tool_name, args, out, _act[1])
        except Exception as exc:
            logger.warning("runner_activity_note_failed err=%r", exc)

    if out.is_error:
        raise McpToolError(
            f"mcp server {spec.name!r} tool {tool_name!r} returned an error: {out.text[:500]}"
        )
    return out
