"""§17.2150–2154 — the one hardened outbound fetch path (app/utils/safe_fetch.py).

Smoke tier: safe_fetch needs only httpx/httpcore + app.config + net_guard, so
these run in the cloud ci-smoke PR gate. Every URL here is an IP literal
(getaddrinfo on a literal is offline) or the hostname check is patched.
"""
from __future__ import annotations

import asyncio
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.config import settings
from app.utils import safe_fetch
from app.utils.safe_fetch import FetchRefused, bounded_fetch, bounded_fetch_impersonated

pytestmark = pytest.mark.smoke

PUBLIC = "http://8.8.8.8"


def _counting_client(routes: dict[str, httpx.Response | object]):
    """MockTransport client answering by path; ``seen`` lists every request sent."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        r = routes.get(request.url.path)
        if callable(r):
            return r(request)
        return r if r is not None else httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True), seen


# ---------------------------------------------------------------------------
# §17.2152 — redirects: each hop checked BEFORE it is requested
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("target", [
    "http://192.168.1.10/admin",          # RFC1918
    "http://100.84.253.90/",              # Tailscale / CGNAT (the Proxmox host's tailnet address)
    "http://[64:ff9b::a00:1]/",           # NAT64 of 10.0.0.1
    "http://169.254.169.254/latest/meta-data/",
])
async def test_redirect_to_a_private_host_is_refused_before_it_is_requested(target):
    client, seen = _counting_client({"/start": httpx.Response(302, headers={"location": target})})
    async with client:
        with pytest.raises(FetchRefused) as exc:
            await bounded_fetch(client, f"{PUBLIC}/start", max_bytes=1000, timeout=5)
    assert exc.value.reason == "ssrf_redirect_rejected"
    assert seen == [f"{PUBLIC}/start"]          # the private hop was never sent


async def test_public_redirect_is_followed_and_reports_the_final_url():
    client, seen = _counting_client({
        "/a": httpx.Response(301, headers={"location": "/b"}),
        "/b": httpx.Response(302, headers={"location": "http://1.1.1.1/c"}),
        "/c": httpx.Response(200, content=b"hello"),
    })
    async with client:
        r = await bounded_fetch(client, f"{PUBLIC}/a", max_bytes=1000, timeout=5)
    assert (r.status, r.body, r.url) == (200, b"hello", "http://1.1.1.1/c")
    assert seen == [f"{PUBLIC}/a", f"{PUBLIC}/b", "http://1.1.1.1/c"]


async def test_redirect_hops_are_capped():
    loop_ = {"/l": lambda req: httpx.Response(302, headers={"location": "/l"})}
    client, seen = _counting_client(loop_)
    async with client:
        with pytest.raises(FetchRefused) as exc:
            await bounded_fetch(client, f"{PUBLIC}/l", max_bytes=1000, timeout=5, max_redirects=3)
    assert exc.value.reason == "too_many_redirects"
    assert len(seen) == 4


async def test_first_url_refused_without_a_request():
    client, seen = _counting_client({})
    async with client:
        with pytest.raises(FetchRefused) as exc:
            await bounded_fetch(client, "http://10.1.2.3/x", max_bytes=1000, timeout=5)
    assert exc.value.reason == "ssrf_rejected" and seen == []


# ---------------------------------------------------------------------------
# §17.2151 — one total deadline; §17.2153 — streamed cap
# ---------------------------------------------------------------------------

async def test_a_slow_drip_body_is_abandoned_at_the_total_deadline():
    sent = {"n": 0}

    async def drip():
        while True:                       # one byte every 0.2 s, forever: no per-op timeout fires
            sent["n"] += 1
            yield b"x"
            await asyncio.sleep(0.2)

    client, _ = _counting_client({"/slow": lambda req: httpx.Response(200, content=drip())})
    t0 = time.monotonic()
    async with client:
        with pytest.raises(FetchRefused) as exc:
            await bounded_fetch(client, f"{PUBLIC}/slow", max_bytes=10**6, timeout=5, deadline_s=1.0)
    elapsed = time.monotonic() - t0
    assert exc.value.reason == "timeout"
    assert elapsed < 2.0, elapsed
    assert sent["n"] <= 8


async def test_the_body_is_abandoned_once_it_passes_the_cap():
    sent = {"n": 0}

    async def endless():
        while True:
            sent["n"] += 1
            yield b"y" * 1024

    client, _ = _counting_client({"/big": lambda req: httpx.Response(200, content=endless())})
    async with client:
        with pytest.raises(FetchRefused) as exc:
            await bounded_fetch(client, f"{PUBLIC}/big", max_bytes=10 * 1024, timeout=5, deadline_s=5)
    assert exc.value.reason == "size_cap_exceeded"
    assert sent["n"] <= 12


async def test_body_is_not_read_when_body_for_declines():
    client, _ = _counting_client({"/x": httpx.Response(403, content=b"blocked")})
    async with client:
        r = await bounded_fetch(client, f"{PUBLIC}/x", max_bytes=10, timeout=5)
    assert r.status == 403 and r.body is None


# ---------------------------------------------------------------------------
# §17.2152 — connection pin: the guarded pool never connects to a private address
# ---------------------------------------------------------------------------

async def test_guarded_pool_refuses_to_connect_to_a_private_address():
    """A request that skipped every URL check (a rebinding DNS answer) still
    cannot connect: the pool resolves + checks + connects to the checked IP.
    With the opt-out the same request reaches the server — the refusal is the pin."""
    hits = {"n": 0}

    async def handle(reader, writer):
        hits["n"] += 1
        await reader.read(1024)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        client = httpx.AsyncClient(transport=safe_fetch.guard_transport(httpx.AsyncHTTPTransport()))
        async with client:
            with pytest.raises(httpx.ConnectError) as exc:
                await client.get(f"http://127.0.0.1:{port}/")
            assert safe_fetch.is_refused_connect(exc.value)
            assert hits["n"] == 0
            with patch.object(settings, "research_allow_private_hosts", True):
                r = await client.get(f"http://127.0.0.1:{port}/")
            assert r.text == "ok" and hits["n"] == 1
    finally:
        server.close()
        await server.wait_closed()


def test_guard_transport_fails_closed_without_a_direct_pool():
    t = httpx.AsyncHTTPTransport(proxy="http://proxy.invalid:3128")
    with pytest.raises(RuntimeError, match="unpinned"):
        safe_fetch.guard_transport(t)


# ---------------------------------------------------------------------------
# §17.2152/2153 — the curl_cffi (browser fingerprint) path: same bounds
# ---------------------------------------------------------------------------

class _CurlResp:
    def __init__(self, status, headers=None, chunks=()):
        self.status_code = status
        self.headers = headers or {}
        self.encoding = "utf-8"
        self._chunks = list(chunks)
        self.read = 0

    async def aiter_content(self):
        for c in self._chunks:
            self.read += 1
            yield c

    async def aclose(self):
        return None


def _fake_curl(answers: dict[str, _CurlResp], sent: list, options: list):
    def make_session(**kw):
        options.append(kw.get("curl_options"))
        sess = MagicMock()
        sess.__aenter__ = AsyncMock(return_value=sess)
        sess.__aexit__ = AsyncMock(return_value=False)

        async def request(method, url, **_kw):
            sent.append(url)
            return answers[url]
        sess.request = request
        return sess
    fake = MagicMock()
    fake.requests.AsyncSession = MagicMock(side_effect=make_session)
    fake.CurlOpt.RESOLVE = "RESOLVE"
    return fake


async def test_impersonated_redirect_to_private_refused_before_it_is_requested():
    sent: list = []
    opts: list = []
    fake = _fake_curl({f"{PUBLIC}/p": _CurlResp(302, {"location": "http://10.0.0.5/internal"})}, sent, opts)
    with patch.dict(sys.modules, {"curl_cffi": fake, "curl_cffi.requests": fake.requests}):
        with pytest.raises(FetchRefused) as exc:
            await bounded_fetch_impersonated(f"{PUBLIC}/p", max_bytes=100, timeout=5)
    assert exc.value.reason == "ssrf_redirect_rejected"
    assert sent == [f"{PUBLIC}/p"]
    assert opts == [{"RESOLVE": ["8.8.8.8:80:8.8.8.8"]}]     # the connection is pinned


async def test_impersonated_body_is_streamed_against_the_cap():
    sent: list = []
    resp = _CurlResp(200, {}, [b"a" * 10] * 50)
    fake = _fake_curl({f"{PUBLIC}/p": resp}, sent, [])
    with patch.dict(sys.modules, {"curl_cffi": fake, "curl_cffi.requests": fake.requests}):
        with pytest.raises(FetchRefused) as exc:
            await bounded_fetch_impersonated(f"{PUBLIC}/p", max_bytes=35, timeout=5)
        assert exc.value.reason == "size_cap_exceeded"
        assert resp.read == 4                                       # stopped at the cap, not buffered whole
        ok = _CurlResp(200, {}, [b"hi"])
        fake2 = _fake_curl({f"{PUBLIC}/p": ok}, [], [])
    with patch.dict(sys.modules, {"curl_cffi": fake2, "curl_cffi.requests": fake2.requests}):
        r = await bounded_fetch_impersonated(f"{PUBLIC}/p", max_bytes=35, timeout=5)
    assert (r.status, r.body) == (200, b"hi")
