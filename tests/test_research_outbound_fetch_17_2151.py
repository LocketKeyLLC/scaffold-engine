"""§17.2151/2152 — research_extractors' fetchers ride app.utils.safe_fetch.

The url/topic page fetch (_fetch_url_bounded) and robots.txt (_robots_allowed)
against real httpx clients over MockTransport: a byte-dripping host is cut at the
total deadline, a redirect to a private host is refused before it is requested,
robots.txt is capped and never follows a redirect to a private host.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.config import settings
from app.modules import research_extractors as rx


def _env(handler):
    seen: list[str] = []

    def wrapped(request: httpx.Request):
        seen.append(str(request.url))
        return handler(request)
    # follow_redirects=True like the production generic client: the fetch must
    # override it per request, or the private hop is sent.
    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped), follow_redirects=True)
    ra = MagicMock()
    ra.get_generic_http_client.return_value = client
    return ra, seen


def _private(u: str) -> bool:
    return any(h in u for h in ("://10.", "://192.168.", "://100.84.", "://127."))


@pytest.fixture
def no_pacing():
    with patch.object(settings, "research_fetch_host_min_interval_s", 0.0), \
         patch.object(settings, "research_fetch_host_cooldown_s", 0.0), \
         patch.object(rx, "_is_public_host", side_effect=lambda u: (not _private(u), "t")):
        yield


async def test_a_byte_dripping_page_is_cut_at_the_total_deadline(no_pacing):
    async def drip():
        while True:
            yield b"<"
            await asyncio.sleep(0.25)

    ra, _ = _env(lambda req: httpx.Response(200, content=drip()))
    failure: dict = {}
    t0 = time.monotonic()
    with patch.object(rx, "_ra", return_value=ra), \
         patch.object(settings, "research_fetch_total_deadline_s", 1.0):
        out = await rx._fetch_url_bounded("https://slow.example/page", failure=failure)
    assert out is None and failure["reason"] == "timeout"
    assert time.monotonic() - t0 < 2.5


async def test_three_drippers_do_not_hold_the_fetch_slots(no_pacing):
    """The audit: 3 drip URLs froze a research iteration (concurrency 3)."""
    async def drip():
        while True:
            yield b"x"
            await asyncio.sleep(0.25)

    ra, _ = _env(lambda req: httpx.Response(200, content=drip()))
    t0 = time.monotonic()
    with patch.object(rx, "_ra", return_value=ra), \
         patch.object(settings, "research_fetch_total_deadline_s", 1.0):
        outs = await asyncio.gather(*(rx._fetch_url_bounded(f"https://d{i}.example/") for i in range(3)))
    assert outs == [None, None, None]
    assert time.monotonic() - t0 < 2.5


@pytest.mark.parametrize("target", ["http://192.168.1.10/admin", "http://100.84.253.90:8006/"])
async def test_redirect_to_private_is_refused_before_the_second_request(no_pacing, target):
    ra, seen = _env(lambda req: httpx.Response(302, headers={"location": target}))
    failure: dict = {}
    with patch.object(rx, "_ra", return_value=ra):
        out = await rx._fetch_url_bounded("https://public.example/start", failure=failure)
    assert out is None and failure["reason"] == "ssrf_redirect_rejected"
    assert seen == ["https://public.example/start"]


async def test_public_redirect_still_fetches(no_pacing):
    def handler(req):
        if req.url.path == "/old":
            return httpx.Response(301, headers={"location": "/new"})
        return httpx.Response(200, content=b"<html>moved here</html>",
                              headers={"content-type": "text/html; charset=utf-8"})
    ra, seen = _env(handler)
    with patch.object(rx, "_ra", return_value=ra):
        out = await rx._fetch_url_bounded("https://public.example/old")
    assert out == "<html>moved here</html>"
    assert seen == ["https://public.example/old", "https://public.example/new"]


async def test_robots_never_requests_a_private_redirect_and_is_capped(no_pacing):
    ra, seen = _env(lambda req: httpx.Response(302, headers={"location": "http://10.0.0.7/robots.txt"}))
    with patch.object(rx, "_ra", return_value=ra):
        assert await rx._robots_allowed("https://public.example/page") is True   # fail-open
    assert seen == ["https://public.example/robots.txt"]

    big = b"User-agent: *\nDisallow: /\n" + b"#" * (rx._ROBOTS_MAX_BYTES + 10)
    ra2, _ = _env(lambda req: httpx.Response(200, content=big))
    with patch.object(rx, "_ra", return_value=ra2):
        assert await rx._robots_allowed("https://public.example/page") is True   # over the cap: fail-open

    ra3, _ = _env(lambda req: httpx.Response(200, content=b"User-agent: *\nDisallow: /\n"))
    with patch.object(rx, "_ra", return_value=ra3):
        assert await rx._robots_allowed("https://public.example/page") is False  # the bite: honoured
