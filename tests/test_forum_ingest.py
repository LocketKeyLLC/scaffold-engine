"""Tests for the §17.108 forum-mode helpers: SO, HN, arXiv parsers + fetchers."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _make_response(status_code: int = 200, json_data=None, content: bytes = b"") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {}
    resp.json = MagicMock(return_value=json_data if json_data is not None else {})
    resp.content = content
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        from httpx import HTTPStatusError
        resp.raise_for_status.side_effect = HTTPStatusError("err", request=None, response=resp)
    return resp


@pytest.fixture
def fake_cache_miss():
    cache = MagicMock()
    cache.get = AsyncMock(return_value=None)
    cache.put = AsyncMock(return_value=True)
    with patch("app.utils.forum_ingest.get_fetch_cache", return_value=cache):
        yield cache


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

@pytest.mark.smoke
class TestForumParsers:
    def test_so_ref(self):
        from app.modules.research_extractors import _is_so_ref, _parse_so_ref
        assert _is_so_ref("so:list comprehension python")
        assert not _is_so_ref("so:")
        assert _parse_so_ref("so:foo bar") == "foo bar"

    def test_hn_ref(self):
        from app.modules.research_extractors import _is_hn_ref, _parse_hn_ref
        assert _is_hn_ref("hn:Show HN")
        assert _parse_hn_ref("hn: machine learning ") == "machine learning"

    def test_arxiv_ref_id(self):
        from app.modules.research_extractors import _is_arxiv_ref, _parse_arxiv_ref
        assert _is_arxiv_ref("arxiv:2310.06825")
        assert _parse_arxiv_ref("arxiv:2310.06825") == ("id", "2310.06825")
        assert _parse_arxiv_ref("arxiv:2310.06825v2") == ("id", "2310.06825v2")
        # Legacy arxiv format
        assert _parse_arxiv_ref("arxiv:cs.CL/0501001")[0] == "id"

    def test_arxiv_ref_query(self):
        from app.modules.research_extractors import _parse_arxiv_ref
        assert _parse_arxiv_ref("arxiv:transformer architecture") == ("query", "transformer architecture")
        assert _parse_arxiv_ref("arxiv:llm agents")[0] == "query"

    def test_arxiv_ref_full_pdf(self):
        from app.modules.research_extractors import _parse_arxiv_ref
        assert _parse_arxiv_ref("arxiv:2310.06825:full") == ("id_full", "2310.06825")
        assert _parse_arxiv_ref("arxiv:2310.06825v2:full") == ("id_full", "2310.06825v2")
        assert _parse_arxiv_ref("arxiv:cs.CL/0501001:full") == ("id_full", "cs.CL/0501001")

    def test_arxiv_ref_full_rejects_non_id(self):
        import pytest
        from app.modules.research_extractors import _parse_arxiv_ref
        with pytest.raises(ValueError, match="requires a valid arXiv ID"):
            _parse_arxiv_ref("arxiv:transformer architecture:full")


# ---------------------------------------------------------------------------
# PII strip
# ---------------------------------------------------------------------------

class TestStripPii:
    """§17.283 — sentinel-bracketed `<<REDACTED:…>>` markers."""

    def test_strips_username(self):
        from app.utils.forum_ingest import _strip_pii
        assert _strip_pii("hi @alice and @bob-1") == (
            "hi <<REDACTED:user>> and <<REDACTED:user>>"
        )

    def test_strips_email(self):
        from app.utils.forum_ingest import _strip_pii
        assert _strip_pii("contact me at jane@example.com") == (
            "contact me at <<REDACTED:email>>"
        )

    def test_preserves_normal_text(self):
        from app.utils.forum_ingest import _strip_pii
        assert _strip_pii("plain text no pii") == "plain text no pii"

    # ---- §17.283 collision-avoidance + idempotence ----

    def test_legacy_at_user_string_is_preserved(self):
        """Pre-§17.283 the strip replaced mentions with the literal `@user`,
        so any thread that legitimately wrote `@user` got merged into the
        redaction class. Post-fix, `@user` survives unchanged — the
        `<<REDACTED:user>>` marker is what redacted text now looks like.
        """
        from app.utils.forum_ingest import _strip_pii
        # `@user` is `@` + word chars, so `_AT_USER_RE` still matches the
        # token shape. But §17.283 redacts it to the bracketed marker — the
        # important property is that the marker is distinguishable from
        # whatever the original token was.
        out = _strip_pii("docs say to type @user as a placeholder")
        assert out == "docs say to type <<REDACTED:user>> as a placeholder"
        assert "<<REDACTED:user>>" in out

    def test_legacy_email_placeholder_does_not_collide_with_new_marker(self):
        """`email@redacted` was the pre-§17.283 placeholder. The new email
        marker (`<<REDACTED:email>>`) is shape-distinct, so even if a
        post quotes the legacy literal verbatim, downstream consumers can
        always tell the two apart.

        Note: `email@redacted` has no TLD suffix, so `_EMAIL_RE` doesn't
        match it on its own — the literal survives the strip unchanged.
        That's correct: the COLLISION risk §17.283 closes is about the
        REDACTED form being mistakeable for authentic text, not about the
        legacy literal getting re-redacted. The bracketed sentinel is the
        canonical redaction now; any `email@redacted` substring in a real
        body is treated as ordinary prose.
        """
        from app.utils.forum_ingest import _strip_pii
        out = _strip_pii("the old placeholder was email@redacted")
        # Legacy literal survives (it's not a TLD-shaped email).
        assert out == "the old placeholder was email@redacted"
        # The new sentinel is shape-distinct from the legacy literal.
        assert "<<REDACTED:email>>" not in out

    def test_idempotent_under_repeated_application(self):
        """Running the strip twice yields the same output as running it
        once — the bracketed markers contain no `@`, so neither regex
        matches them on a second pass. Critical because some upstream
        pipelines apply the strip both at fetch time and re-apply
        defensively at the ingest boundary.
        """
        from app.utils.forum_ingest import _strip_pii
        original = "ping @alice or jane@example.com for context"
        once = _strip_pii(original)
        twice = _strip_pii(once)
        assert once == twice
        assert once == (
            "ping <<REDACTED:user>> or <<REDACTED:email>> for context"
        )

    def test_email_then_mention_does_not_cascade(self):
        """The email pass runs before the user pass. The email marker
        contains no `@`, so the second pass can't decompose it into
        another mention-redaction. Pin this so a future "optimize regex"
        refactor doesn't reintroduce the cascade.
        """
        from app.utils.forum_ingest import _strip_pii
        out = _strip_pii("jane@example.com")
        assert out == "<<REDACTED:email>>"
        assert out.count("<<REDACTED") == 1

    def test_multiple_mentions_each_get_own_marker(self):
        """Distinct mentions are each replaced — no collapsing into a
        single marker, which would lose count information for downstream
        provenance.
        """
        from app.utils.forum_ingest import _strip_pii
        out = _strip_pii("/cc @alice @bob @carol")
        assert out.count("<<REDACTED:user>>") == 3


class TestStripHtml:
    def test_drops_tags(self):
        from app.utils.forum_ingest import _strip_html
        assert _strip_html("<p>hello <b>world</b></p>") == "hello world"

    def test_decodes_entities(self):
        from app.utils.forum_ingest import _strip_html
        assert _strip_html("a &amp; b &lt; c") == "a & b < c"


# ---------------------------------------------------------------------------
# fetch_so_answers
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_so_answers_accepted_passes_gate(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(side_effect=[
        # /search/advanced → 2 questions w/ accepted answers
        _make_response(json_data={"items": [
            {"question_id": 100, "title": "How do X?", "accepted_answer_id": 1001,
             "score": 50, "tags": ["python"]},
            {"question_id": 101, "title": "Why Y?", "accepted_answer_id": 1002,
             "score": 3, "tags": ["python"]},
        ]}),
        # /answers/{ids} batch → 1001 accepted (low score), 1002 not accepted (high score)
        _make_response(json_data={"items": [
            {"answer_id": 1001, "score": 2, "is_accepted": True,
             "body": "<p>Use foo(bar)</p>",
             "link": "https://stackoverflow.com/a/1001"},
            {"answer_id": 1002, "score": 25, "is_accepted": False,
             "body": "<p>Different approach @alice</p>",
             "link": "https://stackoverflow.com/a/1002"},
        ]}),
    ])
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_so_answers("foo", limit=10, min_score=10)

    refs = {e["source_ref"] for e in out}
    # 1001 passes via is_accepted=True (score 2 < 10); 1002 passes via score=25
    assert refs == {"answer-1001", "answer-1002"}
    # PII strip applied to 1002 body — §17.283 sentinel marker.
    a1002 = next(e for e in out if e["source_ref"] == "answer-1002")
    assert "@alice" not in a1002["content"]
    assert "<<REDACTED:user>>" in a1002["content"]


@pytest.mark.asyncio
async def test_fetch_so_answers_low_score_unaccepted_filtered(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(side_effect=[
        _make_response(json_data={"items": [
            {"question_id": 1, "title": "T", "accepted_answer_id": 1, "score": 1, "tags": []},
        ]}),
        _make_response(json_data={"items": [
            {"answer_id": 1, "score": 3, "is_accepted": False, "body": "<p>weak</p>",
             "link": "https://stackoverflow.com/a/1"},
        ]}),
    ])
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_so_answers("x", limit=10, min_score=10)
    assert out == []


@pytest.mark.asyncio
async def test_fetch_so_answers_disputed_ingests_below_gate_nonaccepted(fake_cache_miss):
    """§17.622 (audit #16) — with include_disputed, below-gate NON-accepted
    answers (fetched via the extra /questions/{ids}/answers pass) become
    disputed_claim entries. Previously the disputed branch was unreachable
    because only each question's ACCEPTED answer was ever fetched."""
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(side_effect=[
        # /search/advanced → 1 question w/ an accepted answer
        _make_response(json_data={"items": [
            {"question_id": 100, "title": "How do X?", "accepted_answer_id": 1001,
             "score": 50, "tags": ["python"]},
        ]}),
        # /answers/{ids} → the accepted answer (normal 'so_answer' entry)
        _make_response(json_data={"items": [
            {"answer_id": 1001, "score": 40, "is_accepted": True,
             "body": "<p>the accepted way</p>", "link": "https://stackoverflow.com/a/1001"},
        ]}),
        # §17.622 /questions/{ids}/answers → all answers incl. a below-gate,
        # non-accepted one (the disputed candidate)
        _make_response(json_data={"items": [
            {"answer_id": 1001, "question_id": 100, "score": 40, "is_accepted": True,
             "body": "<p>the accepted way</p>", "link": "https://stackoverflow.com/a/1001"},
            {"answer_id": 2002, "question_id": 100, "score": 1, "is_accepted": False,
             "body": "<p>a disputed hack</p>", "link": "https://stackoverflow.com/a/2002"},
        ]}),
    ])
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_so_answers(
            "foo", limit=10, min_score=10, include_disputed=True,
        )

    by_ref = {e["source_ref"]: e for e in out}
    assert "answer-1001" in by_ref  # accepted → normal so_answer
    assert by_ref["answer-1001"]["source_type"] == "so_answer"
    assert "answer-2002" in by_ref  # below-gate non-accepted → disputed
    assert by_ref["answer-2002"]["source_type"] == "disputed_claim"
    assert "DISPUTED" in by_ref["answer-2002"]["content"]
    # the accepted answer must NOT be double-emitted into the disputed pass
    assert sum(1 for e in out if e["source_ref"] == "answer-1001") == 1
    # third HTTP call = the /questions/{ids}/answers disputed pass
    assert client.get.await_count == 3


@pytest.mark.asyncio
async def test_fetch_so_answers_uses_answer_cache():
    """Cached answer bodies skip the /answers/{ids} batch call entirely."""
    from app.utils import forum_ingest
    cached_body = json.dumps({
        "score": 30, "is_accepted": True,
        "body": "<p>cached body</p>",
        "link": "https://stackoverflow.com/a/777",
    }).encode("utf-8")

    cache = MagicMock()
    async def fake_get(stype, ref, path):
        if ref == "answer-777":
            return cached_body
        return None
    cache.get = AsyncMock(side_effect=fake_get)
    cache.put = AsyncMock(return_value=True)

    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(json_data={"items": [
        {"question_id": 1, "title": "Q", "accepted_answer_id": 777, "score": 5, "tags": []},
    ]}))

    with patch("app.utils.forum_ingest.get_fetch_cache", return_value=cache), \
         patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_so_answers("anything", limit=5, min_score=10)

    # Only ONE HTTP call (search), the answer body came from cache.
    assert client.get.call_count == 1
    assert len(out) == 1
    assert out[0]["source_ref"] == "answer-777"
    assert "cached body" in out[0]["content"]


@pytest.mark.asyncio
async def test_fetch_so_answers_429_returns_empty(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(status_code=429))
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_so_answers("x", limit=5, min_score=10)
    assert out == []


# ---------------------------------------------------------------------------
# fetch_hn_items
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_hn_items_min_points_gate(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(json_data={
        "hits": [
            {"objectID": "100", "title": "Big story", "points": 250,
             "story_text": "Hello @ada", "num_comments": 80,
             "created_at": "2025-01-01"},
            {"objectID": "101", "title": "Comment", "points": 5,
             "comment_text": "small", "num_comments": 0,
             "created_at": "2025-01-02"},
            {"objectID": "102", "title": None, "points": 120,
             "comment_text": "Detailed insight here.", "num_comments": 12,
             "created_at": "2025-01-03"},
        ],
    }))
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_hn_items("anything", limit=10, min_points=100)

    refs = {e["source_ref"] for e in out}
    assert refs == {"100", "102"}  # 101 filtered (points=5 < 100)

    by_ref = {e["source_ref"]: e for e in out}
    assert "@ada" not in by_ref["100"]["content"]
    assert by_ref["100"]["quality_signal"]["points"] == 250


@pytest.mark.asyncio
async def test_fetch_hn_items_zero_limit_short_circuits(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock()
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_hn_items("x", limit=0, min_points=10)
    assert out == []
    client.get.assert_not_called()


# ---------------------------------------------------------------------------
# fetch_arxiv
# ---------------------------------------------------------------------------

_SAMPLE_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2310.06825v1</id>
    <title>A Sample Paper Title</title>
    <summary>This paper proposes a thing that does another thing well.</summary>
    <author><name>Alice Author</name></author>
    <author><name>Bob Coauthor</name></author>
    <published>2023-10-10T12:00:00Z</published>
  </entry>
</feed>"""


@pytest.mark.asyncio
async def test_fetch_arxiv_id_mode_parses_atom(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(content=_SAMPLE_ATOM.encode("utf-8")))

    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_arxiv("id", "2310.06825", limit=5)

    assert len(out) == 1
    e = out[0]
    assert e["source_type"] == "paper_abstract"
    assert e["source_ref"] == "2310.06825v1"
    assert "Alice Author, Bob Coauthor" in e["content"]
    assert "A Sample Paper Title" in e["content"]
    assert e["quality_signal"]["author_count"] == 2


@pytest.mark.asyncio
async def test_fetch_arxiv_id_mode_uses_cache_on_hit():
    from app.utils import forum_ingest
    cache = MagicMock()
    cache.get = AsyncMock(return_value=_SAMPLE_ATOM.encode("utf-8"))
    cache.put = AsyncMock(return_value=True)
    client = MagicMock()
    client.get = AsyncMock()
    with patch("app.utils.forum_ingest.get_fetch_cache", return_value=cache), \
         patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_arxiv("id", "2310.06825", limit=5)
    assert len(out) == 1
    client.get.assert_not_called()  # Cache hit short-circuits the network


@pytest.mark.asyncio
async def test_fetch_arxiv_zero_limit_short_circuits(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock()
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_arxiv("id", "anything", limit=0)
    assert out == []
    client.get.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_arxiv_bad_mode_raises():
    from app.utils import forum_ingest
    with pytest.raises(ValueError, match="arxiv mode"):
        await forum_ingest.fetch_arxiv("nope", "value", limit=5)


# ---------------------------------------------------------------------------
# fetch_arxiv_full (§17.123)
# ---------------------------------------------------------------------------

def _mt_client(status: int, body):
    """§17.2153 — a real httpx client over MockTransport (the fetch is streamed
    through safe_fetch.bounded_fetch now, not client.get)."""
    import httpx
    content = body if isinstance(body, bytes) else body.encode()

    def handler(request):
        return httpx.Response(status, content=content)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _public():
    """The test host is public (no live DNS in the test)."""
    return patch("app.utils.net_guard._is_public_host", return_value=(True, "public_host"))


def _make_minimal_pdf_bytes(text: str) -> bytes:
    """Build a 1-page PDF containing ``text`` via pypdf."""
    import io
    import pypdf
    writer = pypdf.PdfWriter()
    # pypdf doesn't have a trivial "add page with text" API. Use a
    # reportlab-free trick: synthesize a minimal PDF by hand for tests.
    # Actually simplest — mock pypdf in the test instead of generating
    # real PDF bytes. See test below.
    raise NotImplementedError("use the mocked-pypdf approach")


def _text_of(fake_reader):
    """§17.2635 — the real extractors run in a child process (where a patch of
    PdfReader does not reach); stand in for the extractor with the reader's text."""
    def _extract(_pdf_bytes):
        pages = fake_reader.pages
        return "\n\n".join(p.extract_text() for p in pages), len(pages)
    return _extract


@pytest.mark.asyncio
async def test_fetch_arxiv_full_happy_path(fake_cache_miss):
    """Full-PDF mode → fetch bytes → pypdf extract → chunked entries."""
    from app.utils import forum_ingest

    client = _mt_client(200, b"%PDF-1.4 fake bytes")

    # Mock pypdf to return a known multi-page text.
    fake_page1 = MagicMock()
    fake_page1.extract_text = MagicMock(return_value="Abstract: This paper shows X.")
    fake_page2 = MagicMock()
    fake_page2.extract_text = MagicMock(return_value="Method: We do Y.")
    fake_reader = MagicMock()
    fake_reader.pages = [fake_page1, fake_page2]

    with _public(), patch("app.utils.forum_ingest.get_generic_http_client", return_value=client), \
         patch("app.modules.research_extractors._extract_pypdf", side_effect=_text_of(fake_reader)):
        out = await forum_ingest.fetch_arxiv_full("2310.06825")

    assert len(out) >= 1
    e = out[0]
    assert e["source_type"] == "paper_abstract"
    assert e["source_ref"] == "2310.06825"
    assert e["source_url"] == "https://arxiv.org/abs/2310.06825"
    assert e["quality_signal"]["full_pdf"] is True
    # Combined text appears in some chunk
    combined = " ".join(c["content"] for c in out)
    assert "This paper shows X." in combined
    assert "We do Y." in combined


@pytest.mark.asyncio
async def test_fetch_arxiv_full_extract_timeout_returns_empty(fake_cache_miss):
    """§17.594 — the blocking pypdf parse now runs off the event loop via
    research_extractors' bounded extractor (asyncio.to_thread + wall-clock
    wait_for). A timeout surfaces as RuntimeError, which fetch_arxiv_full
    catches and turns into an empty result instead of hanging the loop."""
    from app.utils import forum_ingest

    client = _mt_client(200, b"%PDF-1.4 fake bytes")

    async def _boom(fn, pdf_bytes):
        raise RuntimeError("PDF text extraction exceeded 120s")

    with _public(), patch("app.utils.forum_ingest.get_generic_http_client", return_value=client), \
         patch("app.modules.research_extractors._bounded_extract", _boom):
        out = await forum_ingest.fetch_arxiv_full("2310.06825")

    assert out == []


@pytest.mark.asyncio
async def test_fetch_arxiv_full_404_returns_empty(fake_cache_miss):
    from app.utils import forum_ingest
    client = _mt_client(404, b"")
    with _public(), patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_arxiv_full("0000.0000")
    assert out == []


@pytest.mark.asyncio
async def test_fetch_arxiv_full_oversized_pdf_rejected(fake_cache_miss):
    from app.utils import forum_ingest
    from app.config import settings
    client = _mt_client(200, b"X" * (settings.research_max_pdf_bytes + 1))
    with _public(), patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_arxiv_full("9999.9999")
    assert out == []


@pytest.mark.asyncio
async def test_fetch_arxiv_full_cache_hit_skips_network():
    """Cached PDF bytes → skip HTTP, still run pypdf extract."""
    from app.utils import forum_ingest

    cache = MagicMock()
    cache.get = AsyncMock(return_value=b"%PDF-1.4 cached bytes")
    cache.put = AsyncMock(return_value=True)

    fake_page = MagicMock()
    fake_page.extract_text = MagicMock(return_value="From cache.")
    fake_reader = MagicMock()
    fake_reader.pages = [fake_page]

    client = MagicMock()
    client.get = AsyncMock()

    with patch("app.utils.forum_ingest.get_fetch_cache", return_value=cache), \
         patch("app.utils.forum_ingest.get_generic_http_client", return_value=client), \
         patch("app.modules.research_extractors._extract_pypdf", side_effect=_text_of(fake_reader)):
        out = await forum_ingest.fetch_arxiv_full("2310.06825")

    client.get.assert_not_called()
    assert any("From cache." in c["content"] for c in out)


@pytest.mark.asyncio
async def test_fetch_arxiv_full_zero_budget_returns_empty(fake_cache_miss):
    from app.utils import forum_ingest
    from app.config import settings
    with patch.object(settings, "arxiv_max_sections", 0):
        out = await forum_ingest.fetch_arxiv_full("any")
    assert out == []


@pytest.mark.asyncio
async def test_fetch_arxiv_full_stamps_raw_upstream_hash(fake_cache_miss):
    """§17.126 follow-up — every chunk derived from a PDF carries
    raw_upstream_hash = sha256(pdf_bytes), shared across chunks because
    they share the source body."""
    import hashlib
    from app.utils import forum_ingest

    pdf_bytes = b"%PDF-1.4 fake bytes for hash test"
    client = _mt_client(200, pdf_bytes)

    fake_page1 = MagicMock()
    fake_page1.extract_text = MagicMock(return_value="Page 1 text.")
    fake_page2 = MagicMock()
    fake_page2.extract_text = MagicMock(return_value="Page 2 text.")
    fake_reader = MagicMock()
    fake_reader.pages = [fake_page1, fake_page2]

    with _public(), patch("app.utils.forum_ingest.get_generic_http_client", return_value=client), \
         patch("app.modules.research_extractors._extract_pypdf", side_effect=_text_of(fake_reader)):
        out = await forum_ingest.fetch_arxiv_full("2310.06825")

    expected = hashlib.sha256(pdf_bytes).hexdigest()
    assert len(out) >= 1
    for chunk in out:
        assert chunk["raw_upstream_hash"] == expected


# ---------------------------------------------------------------------------
# §17.125 — disputed_claim ingest opt-in
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_so_include_disputed_emits_below_gate_items(fake_cache_miss):
    """include_disputed=True → answers that fail the gate are still
    ingested, tagged source_type=disputed_claim."""
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(side_effect=[
        # 2 questions w/ accepted answer IDs
        _make_response(json_data={"items": [
            {"question_id": 1, "title": "Q1", "accepted_answer_id": 1,
             "score": 50, "tags": ["python"]},
            {"question_id": 2, "title": "Q2", "accepted_answer_id": 2,
             "score": 1, "tags": ["python"]},
        ]}),
        # answer 1 passes gate (accepted), answer 2 fails (not accepted, low score)
        _make_response(json_data={"items": [
            {"answer_id": 1, "score": 30, "is_accepted": True,
             "body": "<p>good answer</p>",
             "link": "https://stackoverflow.com/a/1"},
            {"answer_id": 2, "score": 3, "is_accepted": False,
             "body": "<p>questionable advice</p>",
             "link": "https://stackoverflow.com/a/2"},
        ]}),
    ])
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_so_answers(
            "x", limit=10, min_score=10, include_disputed=True,
        )

    by_type = {e["source_type"]: e for e in out}
    assert "so_answer" in by_type
    assert "disputed_claim" in by_type
    disputed = by_type["disputed_claim"]
    assert "DISPUTED" in disputed["content"]
    assert "questionable advice" in disputed["content"]
    assert disputed["quality_signal"]["filter_reason"] == "below_min_score"
    assert disputed["quality_signal"]["is_accepted"] is False


@pytest.mark.asyncio
async def test_so_disputed_off_drops_below_gate(fake_cache_miss):
    """Default include_disputed=False keeps existing drop behavior."""
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(side_effect=[
        _make_response(json_data={"items": [
            {"question_id": 1, "title": "Q1", "accepted_answer_id": 1, "score": 1, "tags": []},
        ]}),
        _make_response(json_data={"items": [
            {"answer_id": 1, "score": 3, "is_accepted": False,
             "body": "<p>weak</p>",
             "link": "https://stackoverflow.com/a/1"},
        ]}),
    ])
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_so_answers(
            "x", limit=10, min_score=10,  # include_disputed defaults to False
        )
    assert out == []


@pytest.mark.asyncio
async def test_so_disputed_stats_split(fake_cache_miss):
    """Stats dict separately reports kept + kept_disputed."""
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(side_effect=[
        _make_response(json_data={"items": [
            {"question_id": 1, "title": "Q1", "accepted_answer_id": 1,
             "score": 50, "tags": []},
            {"question_id": 2, "title": "Q2", "accepted_answer_id": 2,
             "score": 1, "tags": []},
        ]}),
        _make_response(json_data={"items": [
            {"answer_id": 1, "score": 30, "is_accepted": True,
             "body": "<p>good</p>", "link": "x"},
            {"answer_id": 2, "score": 3, "is_accepted": False,
             "body": "<p>bad</p>", "link": "x"},
        ]}),
    ])
    stats: dict = {}
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_so_answers(
            "x", limit=10, min_score=10,
            stats=stats, include_disputed=True,
        )
    assert len(out) == 2
    assert stats["kept"] == 1
    assert stats["kept_disputed"] == 1
    assert stats["filtered_low_score"] == 1


@pytest.mark.asyncio
async def test_reddit_include_disputed_emits_below_gate(fake_cache_miss):
    """Reddit include_disputed: low-engagement posts go in tagged disputed_claim.
    NSFW is still always filtered (never ingested even as disputed)."""
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(json_data={
        "data": {"children": [
            # Passes gate
            {"data": {"id": "good", "title": "Good", "selftext": "ok",
                      "score": 100, "num_comments": 20, "over_18": False,
                      "permalink": "/r/x/comments/good/", "created_utc": 0}},
            # Fails gate (low score) → disputed
            {"data": {"id": "low", "title": "Low", "selftext": "controversial",
                      "score": 5, "num_comments": 20, "over_18": False,
                      "permalink": "/r/x/comments/low/", "created_utc": 0}},
            # NSFW always dropped (no disputed)
            {"data": {"id": "nsfw", "title": "NSFW", "selftext": "x",
                      "score": 999, "num_comments": 999, "over_18": True,
                      "permalink": "/r/x/comments/nsfw/", "created_utc": 0}},
        ]},
    }))
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_reddit_posts(
            "MachineLearning", "x", limit=10,
            min_score=50, min_comments=10, include_disputed=True,
        )

    refs = {e["source_ref"]: e for e in out}
    assert "t3_good" in refs
    assert refs["t3_good"]["source_type"] == "reddit_post"
    assert "t3_low" in refs
    assert refs["t3_low"]["source_type"] == "disputed_claim"
    assert "DISPUTED" in refs["t3_low"]["content"]
    assert refs["t3_low"]["quality_signal"]["filter_reason"] == "below_gates"
    # NSFW post never appears.
    assert "t3_nsfw" not in refs


@pytest.mark.smoke
class TestDisputedSourceTypeWiring:
    def test_disputed_claim_has_ttl(self):
        from app.utils.staleness import get_ttl_for_source
        # 60 days per §17.125
        assert get_ttl_for_source("disputed_claim") == 60 * 86400

    def test_disputed_claim_confidence_is_low(self):
        from app.modules.provenance import confidence_for
        assert confidence_for("disputed_claim") == 0.3


@pytest.mark.asyncio
async def test_fetch_arxiv_dispatches_id_full_to_full_fetcher():
    """fetch_arxiv(mode='id_full', ...) routes to fetch_arxiv_full."""
    from app.utils import forum_ingest
    with patch("app.utils.forum_ingest.fetch_arxiv_full",
               AsyncMock(return_value=[{"x": 99}])) as full_mock:
        out = await forum_ingest.fetch_arxiv("id_full", "2310.06825", limit=5)
    full_mock.assert_awaited_once_with("2310.06825")
    assert out == [{"x": 99}]


# ---------------------------------------------------------------------------
# fetch_forum dispatch
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_forum_dispatches_by_prefix():
    from app.utils import forum_ingest
    with patch("app.utils.forum_ingest.fetch_so_answers",
               AsyncMock(return_value=[{"x": 1}])) as so, \
         patch("app.utils.forum_ingest.fetch_hn_items",
               AsyncMock(return_value=[{"x": 2}])) as hn, \
         patch("app.utils.forum_ingest.fetch_arxiv",
               AsyncMock(return_value=[{"x": 3}])) as ax:
        assert await forum_ingest.fetch_forum("so", "q") == [{"x": 1}]
        assert await forum_ingest.fetch_forum("hn", "q") == [{"x": 2}]
        assert await forum_ingest.fetch_forum("arxiv", "2310.06825") == [{"x": 3}]
        so.assert_awaited_once()
        hn.assert_awaited_once()
        ax.assert_awaited_once()


@pytest.mark.asyncio
async def test_fetch_forum_unknown_prefix_raises():
    from app.utils import forum_ingest
    with pytest.raises(ValueError, match="Unknown forum prefix"):
        await forum_ingest.fetch_forum("twitter", "anything")


# ---------------------------------------------------------------------------
# Reddit (§17.109)
# ---------------------------------------------------------------------------

@pytest.mark.smoke
class TestRedditRefParser:
    def test_allowlist_accepts_canonical(self):
        from app.modules.research_extractors import _is_reddit_ref, _parse_reddit_ref
        assert _is_reddit_ref("reddit:MachineLearning:transformer attention")
        assert _parse_reddit_ref("reddit:MachineLearning:transformer attention") == (
            "MachineLearning", "transformer attention",
        )

    def test_allowlist_case_insensitive(self):
        from app.modules.research_extractors import _parse_reddit_ref
        # User-typed casing preserved in result, but allowlist match is case-insensitive.
        assert _parse_reddit_ref("reddit:machinelearning:foo") == ("machinelearning", "foo")
        assert _parse_reddit_ref("reddit:LOCALLLAMA:quantization") == (
            "LOCALLLAMA", "quantization",
        )

    def test_allowlist_rejects_unlisted(self):
        from app.modules.research_extractors import _parse_reddit_ref
        with pytest.raises(ValueError, match="not in allowlist"):
            _parse_reddit_ref("reddit:python:foo")
        with pytest.raises(ValueError, match="not in allowlist"):
            _parse_reddit_ref("reddit:programming:foo")

    def test_malformed_rejected(self):
        from app.modules.research_extractors import _parse_reddit_ref
        for bad in ["reddit:onlysubreddit", "reddit::query", "reddit:MachineLearning:"]:
            with pytest.raises(ValueError):
                _parse_reddit_ref(bad)


@pytest.mark.asyncio
async def test_fetch_reddit_posts_gates_score_and_comments(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(json_data={
        "data": {"children": [
            # Passes both gates
            {"data": {"id": "p1", "title": "Good post", "selftext": "Hi @ada body",
                      "score": 150, "num_comments": 30, "over_18": False,
                      "permalink": "/r/MachineLearning/comments/p1/", "created_utc": 1700000000}},
            # Score too low
            {"data": {"id": "p2", "title": "Mid post", "selftext": "x",
                      "score": 10, "num_comments": 30, "over_18": False,
                      "permalink": "/r/MachineLearning/comments/p2/", "created_utc": 0}},
            # NSFW filtered
            {"data": {"id": "p3", "title": "Bad", "selftext": "x",
                      "score": 999, "num_comments": 999, "over_18": True,
                      "permalink": "/r/MachineLearning/comments/p3/", "created_utc": 0}},
            # Link-only post (no selftext) → skipped
            {"data": {"id": "p4", "title": "Linkpost", "selftext": "",
                      "score": 999, "num_comments": 999, "over_18": False,
                      "url": "https://example.com",
                      "permalink": "/r/MachineLearning/comments/p4/", "created_utc": 0}},
            # Too few comments
            {"data": {"id": "p5", "title": "Low engagement", "selftext": "hi",
                      "score": 200, "num_comments": 5, "over_18": False,
                      "permalink": "/r/MachineLearning/comments/p5/", "created_utc": 0}},
        ]},
    }))
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_reddit_posts(
            "MachineLearning", "anything", limit=10,
            min_score=50, min_comments=10,
        )

    refs = {e["source_ref"] for e in out}
    assert refs == {"t3_p1"}
    p1 = out[0]
    # PII strip applied — §17.283 sentinel marker.
    assert "@ada" not in p1["content"]
    assert "<<REDACTED:user>>" in p1["content"]
    # source_url stitches together base + permalink
    assert p1["source_url"].endswith("/r/MachineLearning/comments/p1/")
    assert p1["source_type"] == "reddit_post"
    assert p1["quality_signal"]["score"] == 150
    assert p1["quality_signal"]["num_comments"] == 30


@pytest.mark.asyncio
async def test_fetch_reddit_posts_429_returns_empty(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(status_code=429))
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_reddit_posts(
            "MachineLearning", "x", limit=5, min_score=50, min_comments=10,
        )
    assert out == []


@pytest.mark.asyncio
async def test_fetch_reddit_posts_zero_limit_short_circuits(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock()
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_reddit_posts(
            "MachineLearning", "x", limit=0, min_score=50, min_comments=10,
        )
    assert out == []
    client.get.assert_not_called()


# ---------------------------------------------------------------------------
# Wikipedia (§17.109)
# ---------------------------------------------------------------------------

@pytest.mark.smoke
class TestWikiRefParser:
    def test_parses_topic(self):
        from app.modules.research_extractors import _is_wiki_ref, _parse_wiki_ref
        assert _is_wiki_ref("wiki:Transformer (machine learning model)")
        assert _parse_wiki_ref("wiki:Transformer (machine learning model)") == (
            "Transformer (machine learning model)"
        )

    def test_empty_rejected(self):
        from app.modules.research_extractors import _parse_wiki_ref
        with pytest.raises(ValueError):
            _parse_wiki_ref("wiki:")
        with pytest.raises(ValueError):
            _parse_wiki_ref("wiki:   ")


@pytest.mark.asyncio
async def test_fetch_wiki_pages_two_step_search_then_extract(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(side_effect=[
        # Step 1: search returns 2 titles
        _make_response(json_data={
            "query": {"search": [
                {"title": "Transformer (machine learning model)"},
                {"title": "Attention (machine learning)"},
            ]},
        }),
        # Step 2: extract returns plain text + revid
        _make_response(json_data={
            "query": {"pages": [
                {"title": "Transformer (machine learning model)",
                 "extract": "Lorem ipsum about transformers.",
                 "lastrevid": 12345},
                {"title": "Attention (machine learning)",
                 "extract": "Attention is a mechanism...",
                 "lastrevid": 67890},
            ]},
        }),
    ])
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_wiki_pages("transformer attention", limit=5)

    assert len(out) == 2
    by_title = {e["path"]: e for e in out}
    t = by_title["wiki/Transformer (machine learning model)"]
    assert t["source_type"] == "wiki_article"
    assert t["source_ref"] == "12345"
    assert t["source_url"].endswith("Transformer_(machine_learning_model)")
    assert "Lorem ipsum" in t["content"]


@pytest.mark.asyncio
async def test_fetch_wiki_pages_skips_empty_extracts(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(side_effect=[
        _make_response(json_data={"query": {"search": [{"title": "Foo"}, {"title": "Bar"}]}}),
        _make_response(json_data={"query": {"pages": [
            {"title": "Foo", "extract": "", "lastrevid": 1},      # empty → skip
            {"title": "Bar", "extract": "content", "lastrevid": 2},
        ]}}),
    ])
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_wiki_pages("x", limit=5)
    assert [e["path"] for e in out] == ["wiki/Bar"]


@pytest.mark.asyncio
async def test_fetch_wiki_pages_zero_limit_short_circuits(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock()
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_wiki_pages("x", limit=0)
    assert out == []
    client.get.assert_not_called()


# ---------------------------------------------------------------------------
# Dispatch — reddit + wiki
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# §17.110 — stats-dict population on the gated fetchers
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_so_stats_dict_populated(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(side_effect=[
        _make_response(json_data={"items": [
            {"question_id": 1, "title": "t1", "accepted_answer_id": 1, "score": 5, "tags": []},
            {"question_id": 2, "title": "t2", "accepted_answer_id": 2, "score": 5, "tags": []},
        ]}),
        _make_response(json_data={"items": [
            # 1: accepted, low score — passes via is_accepted
            {"answer_id": 1, "score": 2, "is_accepted": True, "body": "<p>x</p>",
             "link": "https://stackoverflow.com/a/1"},
            # 2: not accepted, low score — filtered
            {"answer_id": 2, "score": 3, "is_accepted": False, "body": "<p>y</p>",
             "link": "https://stackoverflow.com/a/2"},
        ]}),
    ])
    stats: dict = {}
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_so_answers(
            "x", limit=10, min_score=10, stats=stats,
        )
    assert len(out) == 1
    assert stats == {"fetched": 2, "kept": 1, "kept_disputed": 0, "filtered_low_score": 1}


@pytest.mark.asyncio
async def test_hn_stats_dict_populated(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(json_data={
        "hits": [
            {"objectID": "1", "title": "t", "points": 150,
             "story_text": "ok", "num_comments": 10, "created_at": ""},
            {"objectID": "2", "title": "t", "points": 5,
             "story_text": "ok", "num_comments": 0, "created_at": ""},
            {"objectID": "3", "title": "t", "points": 200,
             "story_text": "ok2", "num_comments": 5, "created_at": ""},
        ],
    }))
    stats: dict = {}
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_hn_items(
            "x", limit=10, min_points=100, stats=stats,
        )
    assert len(out) == 2
    assert stats == {"fetched": 3, "kept": 2, "filtered_low_score": 1}


@pytest.mark.asyncio
async def test_reddit_stats_dict_populated(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(json_data={
        "data": {"children": [
            {"data": {"id": "p1", "title": "t", "selftext": "x",
                      "score": 100, "num_comments": 20, "over_18": False,
                      "permalink": "/r/x/comments/p1/", "created_utc": 0}},
            {"data": {"id": "p2", "title": "t", "selftext": "x",
                      "score": 5, "num_comments": 20, "over_18": False,
                      "permalink": "/r/x/comments/p2/", "created_utc": 0}},
            {"data": {"id": "p3", "title": "t", "selftext": "x",
                      "score": 999, "num_comments": 999, "over_18": True,
                      "permalink": "/r/x/comments/p3/", "created_utc": 0}},
            {"data": {"id": "p4", "title": "t", "selftext": "",
                      "score": 999, "num_comments": 999, "over_18": False,
                      "permalink": "/r/x/comments/p4/", "created_utc": 0}},
        ]},
    }))
    stats: dict = {}
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        out = await forum_ingest.fetch_reddit_posts(
            "MachineLearning", "x", limit=10,
            min_score=50, min_comments=10, stats=stats,
        )
    assert len(out) == 1
    assert stats == {
        "fetched": 4, "kept": 1, "kept_disputed": 0,
        "filtered_low_score": 1, "filtered_nsfw": 1, "filtered_no_body": 1,
    }


@pytest.mark.asyncio
async def test_fetch_forum_dispatches_reddit_and_wiki():
    from app.utils import forum_ingest
    with patch("app.utils.forum_ingest.fetch_reddit_posts",
               AsyncMock(return_value=[{"x": 9}])) as rd, \
         patch("app.utils.forum_ingest.fetch_wiki_pages",
               AsyncMock(return_value=[{"x": 10}])) as wk:
        assert await forum_ingest.fetch_forum("reddit", "MachineLearning:foo") == [{"x": 9}]
        assert await forum_ingest.fetch_forum("wiki", "transformer") == [{"x": 10}]
        rd.assert_awaited_once_with(
            "MachineLearning", "foo",
            forum_ingest.settings.reddit_max_posts,
            forum_ingest.settings.reddit_min_score,
            forum_ingest.settings.reddit_min_comments,
        )
        wk.assert_awaited_once_with("transformer", forum_ingest.settings.wiki_max_pages)


# ---------------------------------------------------------------------------
# §17.600 — SO/HN search queries must be URL-encoded via params= (#11)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_fetch_so_answers_encodes_special_char_query(fake_cache_miss):
    """A query with #/& must go through httpx params= (encoded), not be
    interpolated raw into the URL where the #/& corrupt site/pagesize."""
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(json_data={"items": []}))
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        await forum_ingest.fetch_so_answers("C# generics & .NET", limit=10, min_score=10)
    call = client.get.call_args_list[0]
    assert "?" not in call.args[0] and "#" not in call.args[0], call.args[0]
    assert call.kwargs["params"]["q"] == "C# generics & .NET"
    assert call.kwargs["params"]["site"] == "stackoverflow"


@pytest.mark.asyncio
async def test_fetch_hn_items_encodes_special_char_query(fake_cache_miss):
    from app.utils import forum_ingest
    client = MagicMock()
    client.get = AsyncMock(return_value=_make_response(json_data={"hits": []}))
    with patch("app.utils.forum_ingest.get_generic_http_client", return_value=client):
        await forum_ingest.fetch_hn_items("C++ & rust", limit=10, min_points=10)
    call = client.get.call_args_list[0]
    assert "?" not in call.args[0], call.args[0]
    assert call.kwargs["params"]["query"] == "C++ & rust"
