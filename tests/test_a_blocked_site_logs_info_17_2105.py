"""§17.2105 — a site that blocks the fetcher is an ordinary answer, not a WARNING.

Live (2026-12-04): one diagnosis that researched a Docker error fetched two Stack Exchange
pages (403 every time) and a GitHub issue (404); each URL logged up to three WARNINGs
(url_fetch_status, url_fetch_impersonate_status, fetch_host_cooldown). Now: ONE INFO line per
URL naming the status and what was done; WARNING only when a host reaches the cooldown cap or
when every source of a batch failed.
"""
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.config import settings
from app.modules import fetch_pacing as fp
from app.modules import research_agent as ra_mod
from app.modules import research_extractors as rx


def _client(statuses: dict[str, int]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(statuses.get(request.url.host, 200), text="blocked")
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _curl_cffi_answering(status: int) -> MagicMock:
    class _Resp:
        status_code = status; headers: dict = {}; encoding = "utf-8"

        async def aiter_content(self):
            yield b"blocked"

        async def aclose(self):
            return None
    sess = MagicMock(); sess.__aenter__ = AsyncMock(return_value=sess); sess.__aexit__ = AsyncMock(return_value=False)

    async def _request(method, url, **_kw):
        return _Resp()
    sess.request = _request
    fake = MagicMock(); fake.requests.AsyncSession = MagicMock(return_value=sess)
    return fake


def _scaffold_records(caplog):
    return [r for r in caplog.records if r.name == "scaffold" or r.name.startswith("scaffold.")]


@pytest.fixture
def blocked_env():
    fp.reset_pacer()
    client = _client({"blocked-site.test": 403, "other-blocked.test": 403, "gone-site.test": 404})
    ra = MagicMock(); ra.get_generic_http_client.return_value = client
    fake = _curl_cffi_answering(403)
    with patch.object(rx, "_ra", return_value=ra), \
         patch.object(rx, "_is_public_host", return_value=(True, "")), \
         patch("app.utils.net_guard.resolve_public_ips", return_value=(["93.184.216.34"], "public_host")), \
         patch.dict("sys.modules", {"curl_cffi": fake, "curl_cffi.requests": fake.requests}), \
         patch.object(settings, "research_fetch_impersonate_enabled", True), \
         patch.object(settings, "research_fetch_host_min_interval_s", 0.0), \
         patch.object(settings, "research_fetch_host_cooldown_s", 2.0):
        yield
    fp.reset_pacer()


@pytest.mark.asyncio
async def test_one_403_url_logs_exactly_one_info_line_and_no_warning(blocked_env, caplog):
    failure: dict = {}
    with caplog.at_level(logging.DEBUG, logger="scaffold"):
        out = await rx._fetch_url_bounded("https://blocked-site.test/q/1", failure=failure)
    assert out is None and failure["reason"] == "http_403"            # behaviour unchanged
    recs = _scaffold_records(caplog)
    assert [r.getMessage() for r in recs if r.levelno >= logging.WARNING] == []
    info = [r for r in recs if r.levelno == logging.INFO]
    assert len(info) == 1, [r.getMessage() for r in info]
    msg = info[0].getMessage()
    assert "url=https://blocked-site.test/q/1" in msg and "status=403" in msg
    assert "impersonation=failed(status=403)" in msg and "host_cooldown_s=2" in msg


@pytest.mark.asyncio
async def test_a_404_is_one_info_line_naming_no_retry(blocked_env, caplog):
    with caplog.at_level(logging.DEBUG, logger="scaffold"):
        assert await rx._fetch_url_bounded("https://gone-site.test/issues/9") is None
    recs = _scaffold_records(caplog)
    assert [r.getMessage() for r in recs if r.levelno >= logging.WARNING] == []
    info = [r.getMessage() for r in recs if r.levelno == logging.INFO]
    assert len(info) == 1, info
    assert "status=404" in info[0] and "impersonation=not_tried" in info[0] and "host_cooldown_s=none" in info[0]


@pytest.mark.asyncio
async def test_a_batch_where_every_source_failed_is_one_warning(blocked_env, caplog):
    results = [{"url": "https://blocked-site.test/q/1"}, {"url": "https://other-blocked.test/q/2"},
               {"url": "https://gone-site.test/issues/9"}]
    with caplog.at_level(logging.DEBUG, logger="scaffold"):
        pages = await ra_mod._fetch_and_extract(results)
    assert pages == []
    warns = [r.getMessage() for r in _scaffold_records(caplog) if r.levelno >= logging.WARNING]
    assert len(warns) == 1, warns
    assert warns[0].startswith("fetch_batch_all_failed n=3 ")
    assert "http_403:2" in warns[0] and "http_404:1" in warns[0]


@pytest.mark.asyncio
async def test_a_batch_with_one_good_page_does_not_warn(blocked_env, caplog):
    results = [{"url": "https://blocked-site.test/q/1"}, {"url": "https://fine-site.test/doc"}]
    with caplog.at_level(logging.DEBUG, logger="scaffold"), \
         patch.object(ra_mod, "_extract_text_and_date", return_value=("x" * 200, "")):
        pages = await ra_mod._fetch_and_extract(results)
    assert len(pages) == 1
    assert [r.getMessage() for r in _scaffold_records(caplog) if r.levelno >= logging.WARNING] == []


def test_strikes_are_info_and_the_cooldown_cap_warns_once(caplog):
    p = fp.HostPacer(min_interval_s=0, base_cooldown_s=2.0, max_cooldown_s=120.0)
    with caplog.at_level(logging.DEBUG, logger="scaffold"):
        for _ in range(6):                                  # 2, 4, 8, 16, 32, 64 s — under the cap
            p.record("https://blocked-site.test/q", 403)
        assert [r for r in _scaffold_records(caplog) if r.levelno >= logging.WARNING] == []
        assert len([r for r in _scaffold_records(caplog) if r.levelno == logging.INFO]) == 6
        for _ in range(3):                                  # 7th strike reaches 120 s; 8th, 9th stay there
            p.record("https://blocked-site.test/q", 403)
    warns = [r.getMessage() for r in _scaffold_records(caplog) if r.levelno >= logging.WARNING]
    assert len(warns) == 1, warns
    assert warns[0].startswith("fetch_host_persistently_blocked: host=blocked-site.test") and "strikes=7" in warns[0]
    caplog.clear()
    p.record("https://blocked-site.test/q", 200)            # unblocked → a later cap warns again
    with caplog.at_level(logging.DEBUG, logger="scaffold"):
        for _ in range(7):
            p.record("https://blocked-site.test/q", 403)
    assert len([r for r in _scaffold_records(caplog) if r.levelno >= logging.WARNING]) == 1
