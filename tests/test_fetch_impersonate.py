"""§17.1066 — the browser-fingerprint retry on 403/429."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.modules import research_extractors as rx


class _Stream:
    def __init__(self, status): self.status_code = status; self.url = "https://x.example/p"; self.headers = {}; self.encoding = "utf-8"
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def aiter_bytes(self):
        yield b""


def _client(status):
    c = MagicMock(); c.stream = MagicMock(return_value=_Stream(status)); return c


@pytest.mark.asyncio
async def test_403_retries_once_with_impersonation_and_clears_the_failure():
    ra = MagicMock(); ra.get_generic_http_client.return_value = _client(403)
    failure = {}
    with patch.object(rx, "_ra", return_value=ra), \
         patch.object(rx, "_is_public_host", return_value=(True, "")), \
         patch.object(settings, "research_fetch_impersonate_enabled", True), \
         patch.object(rx, "_fetch_impersonated", new=AsyncMock(return_value="<html>recovered</html>")) as imp:
        out = await rx._fetch_url_bounded("https://x.example/p", failure=failure)
    assert out == "<html>recovered</html>" and failure == {}
    imp.assert_awaited_once()


@pytest.mark.asyncio
async def test_404_does_not_retry_and_keeps_the_reason():
    ra = MagicMock(); ra.get_generic_http_client.return_value = _client(404)
    failure = {}
    with patch.object(rx, "_ra", return_value=ra), \
         patch.object(rx, "_is_public_host", return_value=(True, "")), \
         patch.object(rx, "_fetch_impersonated", new=AsyncMock()) as imp:
        out = await rx._fetch_url_bounded("https://x.example/p", failure=failure)
    assert out is None and failure["reason"] == "http_404"
    imp.assert_not_awaited()


class _CurlResp:
    def __init__(self, status, body=b"", headers=None):
        self.status_code = status; self.headers = headers or {}; self.encoding = "utf-8"; self._body = body

    async def aiter_content(self):
        for i in range(0, len(self._body), 4):
            yield self._body[i:i + 4]

    async def aclose(self):
        return None


def _fake_curl(by_url: dict, sent: list):
    sess = MagicMock(); sess.__aenter__ = AsyncMock(return_value=sess); sess.__aexit__ = AsyncMock(return_value=False)

    async def request(method, url, **_kw):
        sent.append(url)
        return by_url[url]
    sess.request = request
    fake = MagicMock(); fake.requests.AsyncSession = MagicMock(return_value=sess)
    return fake


@pytest.mark.asyncio
async def test_impersonated_fetch_respects_cap_redirect_ssrf_and_status():
    url = "https://x.example/p"
    sent: list = []
    answers = {url: _CurlResp(200, b"a" * 10)}
    fake = _fake_curl(answers, sent)
    with patch.dict("sys.modules", {"curl_cffi": fake, "curl_cffi.requests": fake.requests}), \
         patch("app.utils.net_guard.resolve_public_ips", return_value=(["93.184.216.34"], "public_host")), \
         patch.object(rx, "_is_public_host", side_effect=lambda u: ("10.0.0.5" not in u, "t")):
        assert await rx._fetch_impersonated(url, cap=100, timeout=5) == "a" * 10
        assert await rx._fetch_impersonated(url, cap=5, timeout=5) is None       # over the cap
        answers[url] = _CurlResp(403, b"blocked")
        out: dict = {}
        assert await rx._fetch_impersonated(url, cap=100, timeout=5, outcome=out) is None  # still blocked
        assert out == {"status": 403}
        # §17.2152 — a redirect to a private host is refused BEFORE it is requested
        answers[url] = _CurlResp(302, b"", {"location": "http://10.0.0.5/internal"})
        sent.clear()
        assert await rx._fetch_impersonated(url, cap=100, timeout=5) is None
        assert sent == [url]
