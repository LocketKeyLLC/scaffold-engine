"""§17.2150–2154 — the one hardened outbound fetch path for research.

Every fetch the engine makes of a URL a token-holder chose (``/research url:``,
topic-mode page fetches, robots.txt, ``/research openapi:``, the browser-
fingerprint retry, ``/research/verify`` rechecks, arXiv/HF doc pulls) goes
through ``bounded_fetch`` (httpx) or ``bounded_fetch_impersonated`` (curl_cffi):

* **Per-hop SSRF check.** Redirects are NOT followed by the client
  (``follow_redirects=False`` / ``allow_redirects=False``): each ``Location`` is
  checked with the §17.93 guard BEFORE it is requested, and hops are capped
  (``research_fetch_max_redirects``). Pre-§17.2152 the clients followed 3xx
  internally and the final URL was checked after the private hop's GET had
  already been sent.
* **Connection pin.** ``GuardedNetworkBackend`` (installed on the generic
  client's connection pool) resolves the host, refuses the connection unless
  EVERY address is public, and connects to one of the addresses it checked —
  so a DNS answer that changes between the URL check and the connect (DNS
  rebinding) cannot land on a private address. The curl_cffi path pins the
  same way with ``CURLOPT_RESOLVE``. (When an HTTP proxy is configured, the
  connection goes to the proxy; the per-hop URL check is then the guard.)
* **Total deadline.** httpx timeouts are per operation; a host dripping a byte
  every few seconds never trips them. ``research_fetch_total_deadline_s``
  bounds every hop + the body read on the wall clock.
* **Streamed byte cap.** The body is read in chunks and abandoned the moment it
  passes ``max_bytes`` — never buffered whole first.

Dependency-light (httpx/httpcore + ``app.config`` + ``net_guard``) so its tests
run in the cloud ci-smoke PR gate.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

import httpcore
import httpx

from app.config import settings
from app.utils import net_guard

logger = logging.getLogger("scaffold.safe_fetch")

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
REFUSED_PREFIX = "outbound_refused_ssrf"


class FetchRefused(Exception):
    """The fetch was refused or abandoned by a bound — never an HTTP answer.

    ``reason`` ∈ ``ssrf_rejected`` (the first URL) / ``ssrf_redirect_rejected``
    (a redirect target) / ``too_many_redirects`` / ``size_cap_exceeded`` /
    ``timeout`` (the total deadline).
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass
class FetchResponse:
    status: int
    url: str                      # the URL that answered (after any redirect hops)
    headers: Mapping[str, str]
    body: bytes | None            # None when the body was not read (see body_for)
    encoding: str | None = None
    hops: list[str] = field(default_factory=list)

    def text(self) -> str:
        data = self.body or b""
        try:
            return data.decode(self.encoding or "utf-8", errors="replace")
        except LookupError:
            return data.decode("utf-8", errors="replace")


def _is_2xx(status: int) -> bool:
    return 200 <= status < 300


Guard = Callable[[str], tuple[bool, str]]


async def _check(url: str, guard: Guard | None, *, first: bool) -> None:
    fn = guard or net_guard._is_public_host
    ok, reason = await asyncio.to_thread(fn, url)
    if not ok:
        raise FetchRefused("ssrf_rejected" if first else "ssrf_redirect_rejected",
                           f"url={url} reason={reason}")


def _next_hop(current: str, status: int, headers: Mapping[str, str]) -> str | None:
    if status not in _REDIRECT_STATUSES:
        return None
    loc = headers.get("location")
    if not loc or not isinstance(loc, str):
        return None
    return urljoin(current, loc.strip())


def _deadline(deadline_s: float | None) -> float:
    return float(deadline_s if deadline_s is not None else settings.research_fetch_total_deadline_s)


async def bounded_fetch(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    timeout: float,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    deadline_s: float | None = None,
    max_redirects: int | None = None,
    body_for: Callable[[int], bool] = _is_2xx,
    guard: Guard | None = None,
) -> FetchResponse:
    """Fetch ``url`` with every bound in the module docstring. Returns the final
    answer (any status); the body is read (capped) only when ``body_for(status)``.
    Raises ``FetchRefused`` for a refusal/bound, httpx errors for transport
    failures. ``guard`` overrides the URL check (callers pass their module's
    ``_is_public_host`` so existing patch targets keep working)."""
    hops_cap = settings.research_fetch_max_redirects if max_redirects is None else max_redirects

    async def _run() -> FetchResponse:
        current = url
        hops: list[str] = []
        for _ in range(hops_cap + 1):
            await _check(current, guard, first=not hops)
            async with client.stream(method, current, headers=dict(headers or {}),
                                     timeout=timeout, follow_redirects=False) as resp:
                status = int(resp.status_code)
                nxt = _next_hop(current, status, resp.headers)
                if nxt is not None:
                    hops.append(current)
                    current = nxt
                    continue
                if not body_for(status):
                    return FetchResponse(status, current, resp.headers, None, resp.encoding, hops)
                cl = resp.headers.get("content-length")
                if isinstance(cl, str) and cl.isdigit() and int(cl) > max_bytes:
                    raise FetchRefused("size_cap_exceeded", f"url={current} content_length={cl}")
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise FetchRefused("size_cap_exceeded", f"url={current} bytes>{max_bytes}")
                return FetchResponse(status, current, resp.headers, bytes(buf), resp.encoding, hops)
        raise FetchRefused("too_many_redirects", f"url={url} hops={hops_cap}")

    limit = _deadline(deadline_s)
    try:
        return await asyncio.wait_for(_run(), timeout=limit)
    except TimeoutError as exc:
        raise FetchRefused("timeout", f"url={url} total_deadline_s={limit:g}") from exc


def _curl_resolve_entry(url: str, ips: list[str]) -> str:
    p = urlparse(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    addrs = ",".join(f"[{ip}]" if ":" in ip else ip for ip in ips)
    return f"{p.hostname}:{port}:{addrs}"


async def bounded_fetch_impersonated(
    url: str,
    *,
    max_bytes: int,
    timeout: float,
    headers: Mapping[str, str] | None = None,
    deadline_s: float | None = None,
    max_redirects: int | None = None,
    body_for: Callable[[int], bool] = _is_2xx,
    guard: Guard | None = None,
) -> FetchResponse:
    """``bounded_fetch`` for the curl_cffi browser-fingerprint client: redirects
    hop by hop, each hop checked first and its connection pinned to the checked
    addresses (CURLOPT_RESOLVE), the body streamed against the cap, one total
    deadline. Raises ``ImportError`` when curl_cffi is unavailable."""
    from curl_cffi import CurlOpt
    from curl_cffi.requests import AsyncSession

    hops_cap = settings.research_fetch_max_redirects if max_redirects is None else max_redirects

    async def _one_hop(current: str) -> tuple[Any, bytes | None, str | None]:
        options: dict[Any, Any] = {}
        if not settings.research_allow_private_hosts:
            ips, reason = await asyncio.to_thread(
                net_guard.resolve_public_ips, urlparse(current).hostname or "")
            if not ips:
                raise FetchRefused("ssrf_rejected", f"url={current} reason={reason}")
            options[CurlOpt.RESOLVE] = [_curl_resolve_entry(current, ips)]
        async with AsyncSession(impersonate=settings.research_fetch_impersonate_profile,
                                timeout=timeout, allow_redirects=False,
                                curl_options=options) as s:
            r = await s.request("GET", current, headers=dict(headers or {}), stream=True,
                                allow_redirects=False)
            try:
                status = int(r.status_code)
                if status in _REDIRECT_STATUSES or not body_for(status):
                    return r, None, None
                cl = (r.headers or {}).get("content-length")
                if isinstance(cl, str) and cl.isdigit() and int(cl) > max_bytes:
                    raise FetchRefused("size_cap_exceeded", f"url={current} content_length={cl}")
                buf = bytearray()
                async for chunk in r.aiter_content():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise FetchRefused("size_cap_exceeded", f"url={current} bytes>{max_bytes}")
                return r, bytes(buf), r.encoding
            finally:
                await r.aclose()

    async def _run() -> FetchResponse:
        current = url
        hops: list[str] = []
        for _ in range(hops_cap + 1):
            await _check(current, guard, first=not hops)
            r, body, enc = await _one_hop(current)
            status = int(r.status_code)
            nxt = _next_hop(current, status, r.headers or {})
            if nxt is not None:
                hops.append(current)
                current = nxt
                continue
            return FetchResponse(status, current, r.headers or {}, body, enc, hops)
        raise FetchRefused("too_many_redirects", f"url={url} hops={hops_cap}")

    limit = _deadline(deadline_s)
    try:
        return await asyncio.wait_for(_run(), timeout=limit)
    except TimeoutError as exc:
        raise FetchRefused("timeout", f"url={url} total_deadline_s={limit:g}") from exc


# =============================================================================
# Connection pin — every TCP connect of the guarded pool lands on a checked IP
# =============================================================================

class GuardedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Wraps httpcore's network backend: ``connect_tcp`` resolves the host with
    ``net_guard.resolve_public_ips`` (refusing unless every address is public)
    and connects to the checked addresses, not to whatever a second resolution
    returns. ``research_allow_private_hosts`` passes connections through."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend) -> None:
        self._inner = inner

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                          local_address: str | None = None,
                          socket_options: Any = None) -> httpcore.AsyncNetworkStream:
        if settings.research_allow_private_hosts:
            return await self._inner.connect_tcp(host, port, timeout=timeout,
                                                 local_address=local_address,
                                                 socket_options=socket_options)
        started = time.monotonic()
        ips, reason = await asyncio.to_thread(net_guard.resolve_public_ips, host)
        if not ips:
            logger.warning("%s: host=%s port=%s reason=%s", REFUSED_PREFIX, host, port, reason)
            raise httpcore.ConnectError(f"{REFUSED_PREFIX}: {reason}")
        last: Exception | None = None
        for ip in ips:
            remaining = None if timeout is None else max(0.1, timeout - (time.monotonic() - started))
            try:
                return await self._inner.connect_tcp(ip, port, timeout=remaining,
                                                     local_address=local_address,
                                                     socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last = exc
        if last is None:                                # §17.3327 — `raise None` is a TypeError under -O
            raise httpcore.ConnectError(f"{REFUSED_PREFIX}: no address to connect to")
        raise last

    async def connect_unix_socket(self, path: str, timeout: float | None = None,
                                  socket_options: Any = None) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError(f"{REFUSED_PREFIX}: unix sockets are not an outbound target")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def guard_transport(transport: httpx.AsyncHTTPTransport) -> httpx.AsyncHTTPTransport:
    """Install ``GuardedNetworkBackend`` on ``transport``'s direct connection pool.

    Fails closed: if httpx/httpcore ever stop exposing the pool's backend where
    this expects it, client construction raises (startup fails loudly) instead
    of silently serving an unpinned pool. tests/test_safe_fetch.py drives a real
    connection to 127.0.0.1 through the guarded client to prove the pin bites."""
    pool = getattr(transport, "_pool", None)
    if type(pool) is not httpcore.AsyncConnectionPool or not hasattr(pool, "_network_backend"):
        raise RuntimeError(
            "safe_fetch.guard_transport: transport has no direct httpcore pool to guard "
            f"(got {type(pool).__name__}) — refusing to build an unpinned outbound client")
    if not isinstance(pool._network_backend, GuardedNetworkBackend):
        pool._network_backend = GuardedNetworkBackend(pool._network_backend)
    return transport


def is_refused_connect(exc: BaseException) -> bool:
    """True when ``exc`` is the pinned backend refusing a non-public address."""
    return REFUSED_PREFIX in str(exc)

