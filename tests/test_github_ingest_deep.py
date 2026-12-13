"""Tests for the §17.106 GitHub deep-mode extensions:

- ``_classify_path`` heuristic (filename → source_type)
- ``_select_tree_files`` picks tests/*.py + .github/workflows/*.yml
- ``_resolve_ref_to_sha`` (commit-resolution path)
- ``fetch_repo_content(..., ref_hint=...)`` (pinned-ref behavior)
- ``fetch_repo_releases`` (release-notes endpoint)
- ``fetch_repo_issues_and_prs`` (closed-thread reaction gate)
"""
from __future__ import annotations

import base64
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr


# ---------------------------------------------------------------------------
# helpers (mirror tests/test_github_ingest.py conventions)
# ---------------------------------------------------------------------------

def _b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


@pytest.fixture(autouse=True)
def _stub_github_fetch_cache():
    """§17.111 wired fetch_cache into fetch_repo_releases + fetch_repo_issues_and_prs.
    Stub it for tests so they don't touch the real Redis (and so cache misses
    don't pollute the test container with leftover entries between runs).
    """
    cache = MagicMock()
    cache.get = AsyncMock(return_value=None)
    cache.put = AsyncMock(return_value=True)
    with patch("app.utils.github_ingest.get_fetch_cache", return_value=cache):
        yield cache


def _make_response(status_code: int = 200, json_data=None, headers=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {"X-RateLimit-Remaining": "4999"}
    resp.json = MagicMock(return_value=json_data if json_data is not None else {})
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        from httpx import HTTPStatusError
        resp.raise_for_status.side_effect = HTTPStatusError("err", request=None, response=resp)
    return resp


# ---------------------------------------------------------------------------
# _classify_path
# ---------------------------------------------------------------------------

@pytest.mark.smoke
class TestClassifyPath:
    @pytest.mark.parametrize("path,expected", [
        # release_notes — exact basename match, case-insensitive
        ("CHANGELOG.md", "release_notes"),
        ("changelog.md", "release_notes"),
        ("docs/CHANGELOG.md", "release_notes"),  # nested still matches
        ("RELEASES.md", "release_notes"),
        ("HISTORY.md", "release_notes"),
        ("CHANGES.md", "release_notes"),
        ("NEWS.md", "release_notes"),
        # ci_config
        (".github/workflows/ci.yml", "ci_config"),
        (".github/workflows/release.yaml", "ci_config"),
        # test_code — must be .py AND under tests/|test/|spec/
        ("tests/test_foo.py", "test_code"),
        ("test/test_bar.py", "test_code"),
        ("spec/baz_spec.py", "test_code"),
        # tech_docs — fallback
        ("README.md", "tech_docs"),
        ("docs/guide.md", "tech_docs"),
        ("main.py", "tech_docs"),
        ("foo/bar.md", "tech_docs"),  # md outside docs/ + root still tech_docs (selector excludes)
    ])
    def test_classification(self, path, expected):
        from app.utils.github_ingest import _classify_path
        assert _classify_path(path) == expected

    def test_release_notes_wins_over_tech_docs(self):
        # CHANGELOG inside docs/ should NOT be tech_docs.
        from app.utils.github_ingest import _classify_path
        assert _classify_path("docs/CHANGELOG.md") == "release_notes"


# ---------------------------------------------------------------------------
# _select_tree_files
# ---------------------------------------------------------------------------

@pytest.mark.smoke
class TestSelectTreeFiles:
    def test_picks_tests_one_level(self):
        from app.utils.github_ingest import _select_tree_files
        tree = [
            {"path": "tests/test_a.py", "type": "blob", "sha": "a"},
            {"path": "tests/sub/test_deep.py", "type": "blob", "sha": "b"},
            {"path": "test/test_b.py", "type": "blob", "sha": "c"},
            {"path": "spec/test_c.py", "type": "blob", "sha": "d"},
        ]
        paths = [e["path"] for e in _select_tree_files(tree, 100)]
        assert "tests/test_a.py" in paths
        assert "test/test_b.py" in paths
        assert "spec/test_c.py" in paths
        # deeper than one level → excluded
        assert "tests/sub/test_deep.py" not in paths

    def test_picks_workflows(self):
        from app.utils.github_ingest import _select_tree_files
        tree = [
            {"path": ".github/workflows/ci.yml", "type": "blob", "sha": "a"},
            {"path": ".github/workflows/release.yaml", "type": "blob", "sha": "b"},
            {"path": ".github/dependabot.yml", "type": "blob", "sha": "c"},  # NOT a workflow
        ]
        paths = [e["path"] for e in _select_tree_files(tree, 100)]
        assert ".github/workflows/ci.yml" in paths
        assert ".github/workflows/release.yaml" in paths
        assert ".github/dependabot.yml" not in paths

    def test_existing_behavior_preserved(self):
        # Original selector picked docs/**/*.md, top-level *.md, top-level *.py.
        from app.utils.github_ingest import _select_tree_files
        tree = [
            {"path": "README.md", "type": "blob", "sha": "a"},
            {"path": "docs/guide.md", "type": "blob", "sha": "b"},
            {"path": "main.py", "type": "blob", "sha": "c"},
            {"path": "src/internal.py", "type": "blob", "sha": "d"},  # excluded
        ]
        paths = [e["path"] for e in _select_tree_files(tree, 100)]
        assert "README.md" in paths
        assert "docs/guide.md" in paths
        assert "main.py" in paths
        assert "src/internal.py" not in paths


# ---------------------------------------------------------------------------
# _resolve_ref_to_sha
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_resolve_ref_to_sha_returns_sha():
    from app.utils import github_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(
        json_data={"sha": "abc123def456789"},
    ))
    sha = await github_ingest._resolve_ref_to_sha(client, "owner", "repo", "v1.2.3")
    assert sha == "abc123def456789"
    client.get.assert_called_with("/repos/owner/repo/commits/v1.2.3")


@pytest.mark.asyncio
async def test_resolve_ref_to_sha_404_raises_not_found():
    from app.utils import github_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(status_code=404))
    with pytest.raises(github_ingest.GitHubRepoNotFoundError, match="@nope"):
        await github_ingest._resolve_ref_to_sha(client, "owner", "repo", "nope")


# ---------------------------------------------------------------------------
# fetch_repo_content with ref_hint — pinned path resolves SHA
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_repo_content_with_ref_resolves_sha_and_pins():
    from app.utils import github_ingest

    # Blob fetch order matches _select_tree_files: docs(.md) + pyfiles
    # + test_py + ci_yaml. With this tree that's README.md, CHANGELOG.md,
    # tests/test_x.py, .github/workflows/ci.yml.
    responses = [
        # commits/{ref_hint} → SHA
        _make_response(json_data={"sha": "shabeef" + "0" * 33}),
        # README (404 path — tree-based README ingest takes over)
        _make_response(status_code=404),
        # tree at sha
        _make_response(json_data={"tree": [
            {"path": "README.md", "type": "blob", "sha": "blobRA"},
            {"path": "tests/test_x.py", "type": "blob", "sha": "blobTX"},
            {"path": ".github/workflows/ci.yml", "type": "blob", "sha": "blobCI"},
            {"path": "CHANGELOG.md", "type": "blob", "sha": "blobCL"},
        ]}, headers={"X-RateLimit-Remaining": "4999"}),
        # blobs in selector order
        _make_response(json_data={"encoding": "base64", "content": _b64("# README\n")}),
        _make_response(json_data={"encoding": "base64", "content": _b64("# Changelog\n## 1.0\n")}),
        _make_response(json_data={"encoding": "base64", "content": _b64('"""Tests for x."""\n')}),
        _make_response(json_data={"encoding": "base64", "content": _b64("name: ci\non: push\n")}),
    ]
    mock_client = MagicMock()
    mock_client.get = AsyncMock(side_effect=responses)

    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        results = await github_ingest.fetch_repo_content("owner", "repo", ref_hint="v1.2.3")

    by_path = {r["path"]: r for r in results}
    # All entries pinned to resolved SHA in source_ref
    for r in results:
        assert r["source_ref"] == "shabeef" + "0" * 33
        assert "blob/" + ("shabeef" + "0" * 33) in r["source_url"]
    # Source-type classification
    assert by_path["README.md"]["source_type"] == "tech_docs"
    assert by_path["tests/test_x.py"]["source_type"] == "test_code"
    assert by_path[".github/workflows/ci.yml"]["source_type"] == "ci_config"
    assert by_path["CHANGELOG.md"]["source_type"] == "release_notes"


# ---------------------------------------------------------------------------
# §17.126 follow-up — raw_upstream_hash on pinned-SHA GitHub blobs
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_repo_content_pinned_ref_stamps_raw_upstream_hash():
    """When ref_hint pins source_ref to a commit SHA, every entry derived
    from a blob carries raw_upstream_hash = sha256(blob_bytes)."""
    import hashlib
    from app.utils import github_ingest

    readme_body = b"# Readme\nhello"
    docs_body = b"# Guide\nbody"
    pinned_sha = "deadbeef" + "0" * 32
    responses = [
        # commits/{ref_hint} → SHA
        _make_response(json_data={"sha": pinned_sha}),
        # README (200)
        _make_response(json_data={"path": "README.md", "content": _b64(readme_body.decode())}),
        # tree at sha
        _make_response(json_data={"tree": [
            {"path": "docs/guide.md", "type": "blob", "sha": "blobG"},
        ]}, headers={"X-RateLimit-Remaining": "4999"}),
        # blob for docs/guide.md
        _make_response(json_data={"encoding": "base64", "content": _b64(docs_body.decode())}),
    ]
    mock_client = MagicMock()
    mock_client.get = AsyncMock(side_effect=responses)

    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        results = await github_ingest.fetch_repo_content("owner", "repo", ref_hint="v1.0")

    by_path = {r["path"]: r for r in results}
    assert by_path["README.md"]["raw_upstream_hash"] == hashlib.sha256(readme_body).hexdigest()
    assert by_path["docs/guide.md"]["raw_upstream_hash"] == hashlib.sha256(docs_body).hexdigest()


@pytest.mark.asyncio
async def test_fetch_repo_content_default_branch_omits_raw_upstream_hash():
    """Without ref_hint (default-branch path), source_ref is a mutable
    branch name — verify-mode would re-fetch a moving target, so we do
    NOT stamp raw_upstream_hash."""
    from app.utils import github_ingest

    responses = [
        _make_response(json_data={"default_branch": "main"}),
        _make_response(json_data={"path": "README.md", "content": _b64("# R\nbody")}),
        _make_response(json_data={"tree": [
            {"path": "docs/guide.md", "type": "blob", "sha": "blobG"},
        ]}),
        _make_response(json_data={"encoding": "base64", "content": _b64("# Guide")}),
    ]
    mock_client = MagicMock()
    mock_client.get = AsyncMock(side_effect=responses)
    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        results = await github_ingest.fetch_repo_content("owner", "repo")
    for r in results:
        assert "raw_upstream_hash" not in r


# ---------------------------------------------------------------------------
# fetch_repo_releases
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_repo_releases_happy_path():
    from app.utils import github_ingest
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_response(json_data=[
        {"tag_name": "v2.0.0", "name": "2.0", "body": "Big release notes",
         "html_url": "https://github.com/o/r/releases/tag/v2.0.0",
         "draft": False, "prerelease": False, "published_at": "2026-05-01T00:00:00Z"},
        {"tag_name": "v1.9.0", "name": "", "body": "Minor",
         "html_url": "https://github.com/o/r/releases/tag/v1.9.0",
         "draft": False, "prerelease": False, "published_at": "2026-04-01T00:00:00Z"},
    ]))
    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        rs = await github_ingest.fetch_repo_releases("o", "r", limit=5)
    assert len(rs) == 2
    assert rs[0]["source_type"] == "release_notes"
    assert rs[0]["source_ref"] == "v2.0.0"
    assert "Big release notes" in rs[0]["content"]


@pytest.mark.asyncio
async def test_fetch_repo_releases_skips_drafts_and_bodyless():
    from app.utils import github_ingest
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_response(json_data=[
        {"tag_name": "v1", "name": "1", "body": "", "draft": False,  # bodyless
         "html_url": "x", "prerelease": False, "published_at": ""},
        {"tag_name": "v2", "name": "2", "body": "real", "draft": True,  # draft
         "html_url": "x", "prerelease": False, "published_at": ""},
        {"tag_name": "v3", "name": "3", "body": "kept", "draft": False,
         "html_url": "x", "prerelease": False, "published_at": ""},
    ]))
    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        rs = await github_ingest.fetch_repo_releases("o", "r", limit=10)
    assert [r["source_ref"] for r in rs] == ["v3"]


@pytest.mark.asyncio
async def test_fetch_repo_releases_zero_limit_short_circuits():
    from app.utils import github_ingest
    mock_client = MagicMock()
    mock_client.get = AsyncMock()
    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        rs = await github_ingest.fetch_repo_releases("o", "r", limit=0)
    assert rs == []
    mock_client.get.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_repo_releases_404_returns_empty():
    from app.utils import github_ingest
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_response(status_code=404))
    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        rs = await github_ingest.fetch_repo_releases("o", "r", limit=5)
    assert rs == []


# ---------------------------------------------------------------------------
# fetch_repo_issues_and_prs
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_repo_issues_and_prs_reaction_gate():
    from app.utils import github_ingest
    mock_client = MagicMock()
    # §17.2649 — the Search API's shape: {"total_count", "items": [...]}
    mock_client.get = AsyncMock(return_value=_make_response(json_data={"total_count": 3, "items": [
        # Gated out: 0 positive reactions
        {"number": 1, "title": "low", "body": "x",
         "reactions": {"+1": 0, "heart": 0, "hooray": 0},
         "state": "closed", "closed_at": "", "html_url": ""},
        # Issue, passes gate (5 +1)
        {"number": 42, "title": "popular issue", "body": "details",
         "reactions": {"+1": 5, "heart": 0, "hooray": 0},
         "state": "closed", "closed_at": "2026-04-15T00:00:00Z",
         "html_url": "https://github.com/o/r/issues/42"},
        # PR, passes gate (heart counts)
        {"number": 99, "title": "fix", "body": "patch",
         "reactions": {"+1": 0, "heart": 3, "hooray": 0},
         "pull_request": {"url": "..."},
         "state": "closed", "closed_at": "2026-05-01T00:00:00Z",
         "html_url": "https://github.com/o/r/pull/99"},
    ]}))
    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        items = await github_ingest.fetch_repo_issues_and_prs(
            "o", "r", limit=10, min_reactions=2,
        )
    # §17.2649 — the reaction sort is the Search API's (list-issues ignores it)
    (path,), kw = mock_client.get.await_args
    assert path == "/search/issues"
    assert kw["params"]["q"] == "repo:o/r is:closed" and kw["params"]["sort"] == "reactions-+1"
    assert kw["params"]["order"] == "desc"
    by_ref = {it["source_ref"]: it for it in items}
    assert "issue-42" in by_ref
    assert "pr-99" in by_ref
    assert "issue-1" not in by_ref
    assert by_ref["issue-42"]["quality_signal"]["positive_reactions"] == 5
    assert by_ref["pr-99"]["quality_signal"]["kind"] == "pr"
    assert by_ref["issue-42"]["source_type"] == "community"


@pytest.mark.asyncio
async def test_fetch_repo_issues_and_prs_zero_limit_short_circuits():
    from app.utils import github_ingest
    mock_client = MagicMock()
    mock_client.get = AsyncMock()
    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        items = await github_ingest.fetch_repo_issues_and_prs("o", "r", limit=0, min_reactions=1)
    assert items == []
    mock_client.get.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_repo_issues_and_prs_respects_limit_after_filter():
    from app.utils import github_ingest
    # Over-fetch (limit*2) returns 6, but limit=2 caps post-filter.
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_response(json_data={"items": [
        {"number": i, "title": f"t{i}", "body": "body",
         "reactions": {"+1": 10, "heart": 0, "hooray": 0},
         "state": "closed", "closed_at": "", "html_url": ""}
        for i in range(6)
    ]}))
    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        items = await github_ingest.fetch_repo_issues_and_prs(
            "o", "r", limit=2, min_reactions=1,
        )
    assert len(items) == 2


# ---------------------------------------------------------------------------
# §17.111 — fetch_cache integration for releases + issues
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_repo_releases_cache_hit_skips_network():
    """Cached releases response → no HTTP call."""
    from app.utils import github_ingest
    cached = json.dumps([
        {"tag_name": "v9.9", "name": "9.9", "body": "from-cache",
         "draft": False, "prerelease": False,
         "html_url": "x", "published_at": ""},
    ]).encode("utf-8")
    cache = MagicMock()
    cache.get = AsyncMock(return_value=cached)
    cache.put = AsyncMock(return_value=True)
    mock_client = MagicMock()
    mock_client.get = AsyncMock()
    with patch("app.utils.github_ingest.get_fetch_cache", return_value=cache), \
         patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        rs = await github_ingest.fetch_repo_releases("o", "r", limit=5)
    assert [r["source_ref"] for r in rs] == ["v9.9"]
    assert "from-cache" in rs[0]["content"]
    mock_client.get.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_repo_releases_cache_miss_then_write():
    """Cache miss → HTTP fetch → cache.put called with response body."""
    from app.utils import github_ingest
    cache = MagicMock()
    cache.get = AsyncMock(return_value=None)
    cache.put = AsyncMock(return_value=True)
    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=_make_response(json_data=[
        {"tag_name": "v1", "name": "1", "body": "fresh",
         "draft": False, "prerelease": False,
         "html_url": "x", "published_at": ""},
    ]))
    with patch("app.utils.github_ingest.get_fetch_cache", return_value=cache), \
         patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        rs = await github_ingest.fetch_repo_releases("o", "r", limit=5)
    assert len(rs) == 1
    mock_client.get.assert_called_once()
    cache.put.assert_awaited_once()
    # cache key shape: ttl is the short default
    _, kwargs = cache.put.call_args
    assert "ttl_seconds" in kwargs


# ---------------------------------------------------------------------------
# §17.124 — GitHub Discussions (GraphQL)
# ---------------------------------------------------------------------------

def _gql_response(nodes, status_code=200, errors=None):
    body = {"data": {"repository": {"discussions": {"nodes": nodes}}}}
    if errors:
        body["errors"] = errors
    return _make_response(status_code=status_code, json_data=body)


@pytest.mark.asyncio
async def test_fetch_repo_discussions_happy_path():
    """Answered discussions returned with answer body concatenated."""
    from app.utils import github_ingest
    from app.config import settings

    nodes = [
        {
            "number": 42,
            "title": "How do I X?",
            "body": "I'm trying to do X. Has anyone done this?",
            "url": "https://github.com/o/r/discussions/42",
            "upvoteCount": 7,
            "category": {"name": "Q&A"},
            "answer": {"body": "Yes, you do X by calling Y."},
        },
        {
            "number": 50,
            "title": "Another thread",
            "body": "Body here.",
            "url": "https://github.com/o/r/discussions/50",
            "upvoteCount": 2,
            "category": {"name": "General"},
            "answer": {"body": "Answer text."},
        },
    ]
    mock_client = MagicMock()
    mock_client.post = AsyncMock(return_value=_gql_response(nodes))
    with patch.object(settings, "github_token", SecretStr("fake-token")), \
         patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        out = await github_ingest.fetch_repo_discussions("o", "r", limit=10)

    assert len(out) == 2
    e = out[0]
    assert e["source_type"] == "community"
    assert e["source_ref"] == "discussion-42"
    assert "How do I X?" in e["content"]
    assert "Yes, you do X by calling Y." in e["content"]
    assert e["quality_signal"]["kind"] == "discussion"
    assert e["quality_signal"]["upvotes"] == 7
    assert e["quality_signal"]["has_answer"] is True
    assert e["quality_signal"]["category"] == "Q&A"


@pytest.mark.asyncio
async def test_fetch_repo_discussions_no_token_returns_empty():
    """Anonymous GraphQL is rejected by GitHub — bail early on missing token."""
    from app.utils import github_ingest
    from app.config import settings
    mock_client = MagicMock()
    mock_client.post = AsyncMock()
    with patch.object(settings, "github_token", SecretStr("")), \
         patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        out = await github_ingest.fetch_repo_discussions("o", "r", limit=10)
    assert out == []
    mock_client.post.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_repo_discussions_graphql_errors_returns_empty():
    """GraphQL returns errors in body['errors'] with status=200. Treated as no-data."""
    from app.utils import github_ingest
    from app.config import settings
    mock_client = MagicMock()
    mock_client.post = AsyncMock(return_value=_gql_response(
        nodes=[],
        errors=[{"message": "Could not resolve to a Repository"}],
    ))
    with patch.object(settings, "github_token", SecretStr("fake")), \
         patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        out = await github_ingest.fetch_repo_discussions("nope", "nope", limit=10)
    assert out == []


@pytest.mark.asyncio
async def test_fetch_repo_discussions_zero_limit_short_circuits():
    from app.utils import github_ingest
    from app.config import settings
    mock_client = MagicMock()
    mock_client.post = AsyncMock()
    with patch.object(settings, "github_token", SecretStr("fake")), \
         patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        out = await github_ingest.fetch_repo_discussions("o", "r", limit=0)
    assert out == []
    mock_client.post.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_repo_discussions_skips_bodyless_and_answerless():
    """Threads with neither body nor answer text are dropped."""
    from app.utils import github_ingest
    from app.config import settings
    nodes = [
        {"number": 1, "title": "Empty everything", "body": "", "answer": None,
         "url": "x", "upvoteCount": 0, "category": {"name": "X"}},
        {"number": 2, "title": "Body only", "body": "actual content",
         "answer": None,
         "url": "x", "upvoteCount": 0, "category": {"name": "X"}},
    ]
    mock_client = MagicMock()
    mock_client.post = AsyncMock(return_value=_gql_response(nodes))
    with patch.object(settings, "github_token", SecretStr("fake")), \
         patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        out = await github_ingest.fetch_repo_discussions("o", "r", limit=10)
    assert [e["source_ref"] for e in out] == ["discussion-2"]


@pytest.mark.asyncio
async def test_fetch_repo_discussions_cache_hit_skips_graphql():
    """Cached nodes → no /graphql POST."""
    from app.utils import github_ingest
    from app.config import settings

    cached = json.dumps([
        {"number": 99, "title": "Cached", "body": "cached body",
         "url": "x", "upvoteCount": 1,
         "category": {"name": "General"},
         "answer": {"body": "cached answer"}},
    ]).encode("utf-8")
    cache = MagicMock()
    cache.get = AsyncMock(return_value=cached)
    cache.put = AsyncMock(return_value=True)
    mock_client = MagicMock()
    mock_client.post = AsyncMock()

    with patch.object(settings, "github_token", SecretStr("fake")), \
         patch("app.utils.github_ingest.get_fetch_cache", return_value=cache), \
         patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        out = await github_ingest.fetch_repo_discussions("o", "r", limit=5)
    assert len(out) == 1
    assert out[0]["source_ref"] == "discussion-99"
    mock_client.post.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_repo_issues_cache_hit_skips_network():
    """Cached issues response → no HTTP call."""
    from app.utils import github_ingest
    cached = json.dumps([
        {"number": 1, "title": "cached issue", "body": "cached body",
         "reactions": {"+1": 99, "heart": 0, "hooray": 0},
         "state": "closed", "closed_at": "", "html_url": ""},
    ]).encode("utf-8")
    cache = MagicMock()
    cache.get = AsyncMock(return_value=cached)
    cache.put = AsyncMock(return_value=True)
    mock_client = MagicMock()
    mock_client.get = AsyncMock()
    with patch("app.utils.github_ingest.get_fetch_cache", return_value=cache), \
         patch("app.utils.github_ingest.get_github_client", return_value=mock_client):
        items = await github_ingest.fetch_repo_issues_and_prs(
            "o", "r", limit=5, min_reactions=10,
        )
    assert len(items) == 1
    assert items[0]["source_ref"] == "issue-1"
    mock_client.get.assert_not_called()


# ---------------------------------------------------------------------------
# §17.2154 — oversize blobs skipped; the docstring parse runs off the loop
# ---------------------------------------------------------------------------

@pytest.mark.smoke
def test_select_tree_files_skips_blobs_over_the_size_cap():
    from app.config import settings
    from app.utils.github_ingest import _select_tree_files
    cap = settings.github_max_blob_bytes
    tree = [
        {"path": "README.md", "type": "blob", "sha": "a", "size": 1200},
        {"path": "huge.py", "type": "blob", "sha": "b", "size": cap + 1},
        {"path": "docs/huge.md", "type": "blob", "sha": "c", "size": 50 * cap},
        {"path": "main.py", "type": "blob", "sha": "d", "size": cap},       # at the cap: kept
        {"path": "docs/nosize.md", "type": "blob", "sha": "e"},             # no size: kept
    ]
    paths = [e["path"] for e in _select_tree_files(tree, 100)]
    assert sorted(paths) == ["README.md", "docs/nosize.md", "main.py"]


@pytest.mark.asyncio
async def test_docstring_parse_runs_off_the_event_loop():
    import threading
    from app.utils import github_ingest
    responses = [
        _make_response(json_data={"sha": "c" * 40}),
        _make_response(status_code=404),
        _make_response(json_data={"tree": [
            {"path": "a.py", "type": "blob", "sha": "b1", "size": 40},
            {"path": "b.py", "type": "blob", "sha": "b2", "size": 40},
        ]}, headers={"X-RateLimit-Remaining": "4999"}),
        _make_response(json_data={"encoding": "base64", "content": _b64('"""Doc A."""\n')}),
        _make_response(json_data={"encoding": "base64", "content": _b64('"""Doc B."""\n')}),
    ]
    mock_client = MagicMock()
    mock_client.get = AsyncMock(side_effect=responses)
    threads: list[str] = []
    real = github_ingest._extract_docstring

    def recording(src: str) -> str:
        threads.append(threading.current_thread().name)
        return real(src)
    with patch("app.utils.github_ingest.get_github_client", return_value=mock_client), \
         patch.object(github_ingest, "_extract_docstring", recording):
        results = await github_ingest.fetch_repo_content("o", "r", ref_hint="v1")
    assert sorted(r["content"] for r in results) == ["Doc A.", "Doc B."]
    assert len(threads) == 2 and threading.main_thread().name not in threads
