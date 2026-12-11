"""§17.2294 — a page is the same page whatever tracking tag its link carried.
Live 2026-12-11 one iteration fetched one very large guide as `guide.html` and as
`guide.html?ref=<a blog's domain>`, and extracted it twice."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.research_agent import _canonical_url


@pytest.mark.parametrize("url,canon", [
    ("https://docs.vendor.test/guide.html?ref=blog.writer.test", "https://docs.vendor.test/guide.html"),
    ("https://docs.vendor.test/a?id=7&utm_source=x&utm_medium=y&page=2", "https://docs.vendor.test/a?id=7&page=2"),
    ("https://docs.vendor.test/a?fbclid=abc&gclid=d&si=e", "https://docs.vendor.test/a"),
    ("https://Docs.Vendor.TEST/a#install", "https://docs.vendor.test/a"),
    ("https://docs.vendor.test/a?source=newsletter.vendor.test&v=3", "https://docs.vendor.test/a?v=3"),
])
def test_tracking_tags_fragments_and_host_case_go(url, canon):
    assert _canonical_url(url) == canon


@pytest.mark.parametrize("url", [
    # GitHub names a branch with ref=; a word or a refs/ path is not a referrer
    "https://api.github.com/repos/o/r/contents?ref=refs/heads/main",
    "https://api.github.com/repos/o/r/contents?ref=main",
    "https://forum.vendor.test/t/x?source=post_page",
    "https://www.youtube.com/watch?v=bbtiuOGcJgg",
    "https://github.com/o/r/issues?q=is:issue%20state:open",     # untouched query stays byte-identical
    "not a url", "/relative/path?ref=blog.writer.test", "",
])
def test_everything_else_is_kept_exactly(url):
    assert _canonical_url(url) == url


@pytest.mark.asyncio
async def test_the_same_page_under_a_tracking_tag_is_searched_once():
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"results": [
        {"title": "Guide", "url": "https://docs.vendor.test/guide.html", "content": "a"},
        {"title": "Guide", "url": "https://docs.vendor.test/guide.html?ref=blog.writer.test", "content": "a"},
        {"title": "Other", "url": "https://docs.vendor.test/other.html?utm_source=feed", "content": "b"},
    ]}
    client = AsyncMock()
    client.get = AsyncMock(return_value=resp)
    from app.modules import research_agent as ra
    with patch("app.utils.http_clients.get_searxng_client", return_value=client), \
         patch.object(ra.settings, "research_searxng_delay", 0), \
         patch.object(ra.settings, "research_relevance_gate_enabled", False), \
         patch.object(ra.settings, "research_recency_query_boost", False), \
         patch.object(ra, "_searxng_cache_get", AsyncMock(return_value=None)), \
         patch.object(ra, "_searxng_cache_set", AsyncMock()), \
         patch("app.modules.research_agent.asyncio.sleep", new_callable=AsyncMock):
        from app.modules.research_agent import ResearchState, _search_queries
        state = ResearchState(topic="guide")
        state.url_history.add("https://docs.vendor.test/other.html")      # fetched in an earlier iteration
        out = await _search_queries([{"query": "guide", "facet": "f", "search_category": "general"}], state)
    assert [r["url"] for r in out] == ["https://docs.vendor.test/guide.html"]
