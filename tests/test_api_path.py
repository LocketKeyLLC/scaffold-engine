"""§17.2634 — one path-segment validator for every token-authenticated
GitHub / Hugging Face URL builder (rag-1, rag-19, the HF id parser).

The builders are driven end to end through a real ``httpx.AsyncClient`` on a
``MockTransport`` so the test sees the URL httpx would actually send (httpx
removes dot-segments; that normalisation was the exploit)."""
from __future__ import annotations

import base64

import httpx
import pytest

from app.utils import api_path
from app.utils.api_path import UnsafePathError

_BAD = [
    "../../../../repos/own/priv/contents/secret.txt",
    "%2e%2e/%2E%2E/repos/own/priv",
    "a/./b",
    "a//b",
    "a\\..\\b",
    "%252e%252e/x",          # double-encoded: '%' is outside the allow-list
    "a/\x00/b",
]
_GOOD = ["main", "release/1.0", "v1.2.3", "microsoft/phi-2", "a/b/c"]


@pytest.mark.parametrize("value", _BAD)
def test_safe_segments_refuses_dot_and_encoded_forms(value):
    with pytest.raises(UnsafePathError):
        api_path.safe_segments(value)


def test_safe_segments_accepts_names_and_refs():
    assert [api_path.safe_segments(v) for v in _GOOD] == [
        ["main"], ["release", "1.0"], ["v1.2.3"], ["microsoft", "phi-2"], ["a", "b", "c"]]


def test_multi_segment_quotes_each_segment_once():
    # A blob path from a github.com URL is still percent-encoded: decoded once,
    # re-quoted once (the old quote() double-encoded %20 to %2520).
    assert api_path.multi_segment("docs/My%20File.md", pattern=api_path.FILE_SEGMENT) == \
        "docs/My%20File.md"
    with pytest.raises(UnsafePathError):
        api_path.segment("a/b")


def test_checked_refuses_a_path_httpx_would_rewrite():
    assert api_path.checked("/repos/a/b/readme", "/repos/a/b") == "/repos/a/b/readme"
    with pytest.raises(UnsafePathError):
        api_path.checked("/repos/a/b/contents/../../../../user/emails", "/repos/a/b")
    with pytest.raises(UnsafePathError):
        api_path.checked("/api/other", "/repos/a/b")


# ── github_page (rag-1) ────────────────────────────────────────────────────


def test_github_route_refuses_traversal_but_maps_real_pages():
    from app.utils.github_page import github_route
    bad = [
        "https://github.com/a/b/blob/main/../../../../repos/own/priv/contents/secret.txt",
        "https://github.com/a/b/blob/main/%2e%2e/%2e%2e/%2e%2e/%2e%2e/repos/own/priv/x",
        "https://github.com/a/b/blob/../x.md",
        "https://github.com/a/b/releases/tag/..",
        "https://github.com/a/../readme",
    ]
    assert [github_route(u) for u in bad] == [None] * len(bad)
    good = github_route("https://github.com/a/b/blob/main/docs/My%20File.md")
    assert good == {"owner": "a", "repo": "b", "kind": "blob", "ref": "main",
                    "path": "docs/My%20File.md"}
    assert github_route("https://github.com/a/b/releases/tag/v1.0")["tag"] == "v1.0"


def _gh_client(seen: list[str]) -> httpx.AsyncClient:
    body = "x" * 200

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json={
            "type": "file", "path": "docs/My File.md", "size": len(body),
            "content": base64.b64encode(body.encode()).decode()})
    return httpx.AsyncClient(base_url="https://api.github.invalid",
                             transport=httpx.MockTransport(handler))


async def test_fetch_github_page_sends_only_paths_under_the_named_repo(monkeypatch):
    from app.utils import github_page, http_clients
    seen: list[str] = []
    client = _gh_client(seen)
    monkeypatch.setattr(http_clients, "get_github_client", lambda: client)
    page = await github_page.fetch_github_page(
        "https://github.com/a/b/blob/main/docs/My%20File.md")
    assert page is not None
    bad = await github_page.fetch_github_page(
        "https://github.com/a/b/blob/main/../../../../repos/own/priv/contents/secret.txt")
    assert bad is None
    assert seen == ["/repos/a/b/contents/docs/My%20File.md?ref=main"]


# ── github_ingest ref_hint (rag-19) ────────────────────────────────────────


async def test_resolve_ref_refuses_traversal_before_any_request():
    from app.utils import github_ingest
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"sha": "abc"})
    client = httpx.AsyncClient(base_url="https://api.github.invalid",
                               transport=httpx.MockTransport(handler))
    assert await github_ingest._resolve_ref_to_sha(client, "a", "b", "release/1.0") == "abc"
    for ref in ("../../../../user/emails", "%2e%2e/%2e%2e/user"):
        with pytest.raises(UnsafePathError):
            await github_ingest._resolve_ref_to_sha(client, "a", "b", ref)
    with pytest.raises(UnsafePathError):
        await github_ingest._resolve_ref_to_sha(client, "a", "..", "main")
    assert seen == ["/repos/a/b/commits/release/1.0"]


def test_parse_github_ref_refuses_dot_segments():
    from app.modules.research_extractors import _parse_github_ref
    assert _parse_github_ref("github:a/b@release/1.0") == ("a", "b", "release/1.0")
    for bad in ("github:a/b@../../../../user/emails", "github:a/..", "github:a/b@x/./y"):
        with pytest.raises(ValueError):
            _parse_github_ref(bad)


# ── Hugging Face id ────────────────────────────────────────────────────────


def test_parse_hf_ref_refuses_dot_segments():
    from app.modules.research_extractors import _parse_hf_ref
    assert _parse_hf_ref("hf:model/microsoft/phi-2") == ("model", "microsoft/phi-2")
    for bad in ("hf:model/../../api/whoami-v2", "hf:dataset/a/./b", "hf:model/a/.."):
        with pytest.raises(ValueError):
            _parse_hf_ref(bad)


async def test_hf_api_builder_refuses_traversal(monkeypatch):
    from app.utils import hf_ingest
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(404)
    client = httpx.AsyncClient(base_url="https://hub.invalid",
                               transport=httpx.MockTransport(handler))
    monkeypatch.setattr(hf_ingest, "get_huggingface_client", lambda: client)
    with pytest.raises(UnsafePathError):
        await hf_ingest.fetch_hf_model("../../api/whoami-v2")
    with pytest.raises(UnsafePathError):
        await hf_ingest._fetch_raw_file_cached(client, "models", "a/b", "main", "../../x")
    assert seen == []
