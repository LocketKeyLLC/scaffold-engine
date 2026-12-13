"""§17.2795 — a 3xx response is an error, never a silent '' success.

Both clients disable redirect following (it would leak X-API-Key), so a
307/308 from a trailing-slash drift or a reverse proxy must raise instead of
returning the empty/HTML body as the call's result.
"""
from __future__ import annotations

import httpx
import pytest

from scaffold_client import AsyncClient, Client, RequestError

_BASE = "http://orchestrator.test"


def _handler(req: httpx.Request) -> httpx.Response:
    if req.url.path == "/jobs/":
        return httpx.Response(307, headers={"location": f"{_BASE}/jobs"})
    if req.url.path == "/login-wall":
        return httpx.Response(302, headers={"location": "https://sso.invalid/login"},
                              text="<html>login</html>")
    return httpx.Response(200, json={"ok": True})


def _sync_client() -> Client:
    c = Client(_BASE)
    c._http = httpx.Client(base_url=_BASE, transport=httpx.MockTransport(_handler),
                           headers=c._http.headers, follow_redirects=False)
    return c


@pytest.mark.parametrize("path,code", [("/jobs/", 307), ("/login-wall", 302)])
def test_sync_client_raises_on_redirect(path, code):
    c = _sync_client()
    with pytest.raises(RequestError) as ei:
        c.request("GET", path)
    assert f"({code})" in str(ei.value)
    assert "not followed" in str(ei.value)
    # the 2xx path is untouched
    assert c.request("GET", "/health") == {"ok": True}


async def test_async_client_raises_on_redirect():
    c = AsyncClient(_BASE)
    c._http = httpx.AsyncClient(base_url=_BASE, transport=httpx.MockTransport(_handler),
                                headers=c._http.headers, follow_redirects=False)
    try:
        with pytest.raises(RequestError):
            await c.request("GET", "/jobs/")
        assert await c.request("GET", "/health") == {"ok": True}
    finally:
        await c.aclose()
