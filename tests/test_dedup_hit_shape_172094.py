"""§17.2094 — semantic dedup reads a search hit's pk the way pymilvus shapes it,
and a cosine match rejects / version-chains only when the texts also overlap.

1. A MilvusClient search ``Hit`` (pymilvus 3.x) is keyed by the collection's
   primary-field name: ``{"entry_id": pk, "distance": d, "entity": {...}}``. It
   has no ``"id"`` key. The ingest dedup read
   ``top_hit["entity"].get("entry_id", str(top_hit["id"]))``. The default is
   evaluated eagerly, so every near-duplicate raised KeyError('id'), was counted
   as ``dedup_errors`` and was inserted as a fresh v1 entry. The older fixtures
   carried a made-up ``"id"`` key, which is why they passed.
2. On the live corpus, cosine alone matched sibling facts about different
   subjects at ≥ 0.95. A reject now also needs word 3-shingle Jaccard ≥
   ``semantic_dedup_min_overlap``, and a chain needs ≥
   ``version_chain_min_overlap``. Anything else is stored as new.
"""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

from pymilvus.client.search_result import Hit

from app.config import settings
from app.utils.milvus_utils import PRIMARY_FIELD, hit_entry_id
from app.utils.text_overlap import shingle_jaccard

# Invented texts (no live data). Overlap with BASE is pinned in
# test_fixture_texts_sit_in_their_overlap_bands.
BASE = ("The widget server listens on port 8080 and keeps its state in a local sqlite "
        "file under the data directory, rotating logs daily.")
SAME = ("The widget server listens on port 8080 and keeps its state in a local SQLite "
        "file under the data directory; rotating logs daily")
UPDATED = ("The widget server listens on port 8080 and keeps its state in a local sqlite "
           "file under the data directory and ships logs to syslog.")
SIBLING = ("The gizmo server listens on port 9090 and keeps its state in a remote postgres "
           "database under the app schema, rotating logs weekly.")
UNRELATED = ("The gadget proxy forwards each request to an upstream pool and caches "
             "responses in memory for five minutes.")


def _hit(pk: str, distance: float, version: int = 1, text: str = BASE) -> Hit:
    """A real pymilvus Hit, built the way the client builds one (pk_name key)."""
    return Hit(
        {PRIMARY_FIELD: pk, "distance": distance,
         "entity": {"entry_id": pk, "version": version, "canonical_text": text}},
        pk_name=PRIMARY_FIELD,
    )


def _bands():
    dedup_t = float(settings.semantic_dedup_threshold)
    version_t = float(settings.version_chain_threshold)
    return (min(1.0, dedup_t + (1.0 - dedup_t) / 2),  # above dedup
            (dedup_t + version_t) / 2,                # version band
            max(0.0, version_t - 0.2))                # below


async def _ingest(script: dict[str, list], order: list[str]):
    """Ingest ``order`` (content strings, one entry each). Every entry's dedup
    search returns ``script[title]`` as its result."""
    calls = iter(order)
    collection = MagicMock()
    collection.query.return_value = []  # no exact-hash match; walker finds no successor
    collection.search.side_effect = lambda **_kw: script[next(calls)]

    session = mock_session()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)

    entries = [{"title": t, "content": c, "domain_tags": ["testing"],
                "source_type": "tech_docs", "confidence_score": 0.8}
               for t, c in order_contents(order)]

    async def fake_batch(texts):
        return [[0.1] * 512 for _ in texts]

    with patch("app.modules.rag_pipeline._get_client", return_value=collection), \
         patch("app.modules.rag_pipeline._embed_contents_batch",
               new_callable=AsyncMock, side_effect=fake_batch), \
         patch("app.modules.rag_pipeline.async_session", return_value=session):
        from app.modules.rag_pipeline import ingest_entries
        result = await ingest_entries(entries, domain="eng")

    upserted = [c.kwargs["data"][0] for c in collection.upsert.call_args_list]
    logged = [c.args[1] for c in session.execute.await_args_list
              if "dedup_log" in str(c.args[0])]
    assert collection.search.call_count == len(order)
    return result, upserted, logged


_CONTENT: dict[str, str] = {}


def order_contents(order):
    return [(t, _CONTENT[t]) for t in order]


# ── the real Hit shape ────────────────────────────────────────────────────


def test_pymilvus_hit_has_no_id_key():
    h = _hit("scaffold-widget-notes-0a1b2c3d", 0.97)
    assert sorted(h.keys()) == ["distance", "entity", "entry_id"]
    with pytest.raises(KeyError):
        h["id"]  # the pre-§17.2094 read
    assert h.id == "scaffold-widget-notes-0a1b2c3d"  # only the property exists


def test_hit_entry_id_reads_hit_entity_and_plain_dicts():
    assert hit_entry_id(_hit("scaffold-a-11111111", 0.9)) == "scaffold-a-11111111"
    # pk only on the hit (entry_id not in output_fields)
    assert hit_entry_id({"entry_id": "scaffold-b", "distance": 0.5, "entity": {}}) == "scaffold-b"
    # pk only in the entity
    assert hit_entry_id({"distance": 0.5, "entity": {"entry_id": "scaffold-c"}}) == "scaffold-c"
    # neither — empty, never a KeyError
    assert hit_entry_id({"distance": 0.5, "entity": {}}) == ""
    assert hit_entry_id({"distance": 0.5}) == ""
    assert hit_entry_id(None) == ""


# ── the overlap measure ───────────────────────────────────────────────────


def test_shingle_jaccard_is_order_sensitive():
    assert shingle_jaccard("a b c d", "a b c d") == 1.0
    # same words, different order: word-set Jaccard would say 1.0
    assert shingle_jaccard("a b c d e f", "f e d c b a") == 0.0
    assert shingle_jaccard("", "") == 1.0
    assert shingle_jaccard("some text here", "") == 0.0
    # case and punctuation do not count
    assert shingle_jaccard("Port 8080, data dir.", "port 8080 data dir") == 1.0


def test_fixture_texts_sit_in_their_overlap_bands():
    reject_min = float(settings.semantic_dedup_min_overlap)
    chain_min = float(settings.version_chain_min_overlap)
    assert shingle_jaccard(SAME, BASE) >= reject_min
    assert chain_min <= shingle_jaccard(UPDATED, BASE) < reject_min
    assert shingle_jaccard(SIBLING, BASE) < chain_min
    assert shingle_jaccard(UNRELATED, BASE) < chain_min


# ── ingest over >1 entries, Hit-shaped results without "id" ──────────────


@pytest.mark.asyncio
async def test_ingest_three_bands_with_real_hit_shape():
    """Reject (≥ dedup), version-chain (version band) and new (below) in one
    batch, every hit a pymilvus Hit with no "id" key. Before the fix the first
    two raised KeyError('id'), dedup_errors == 2, and all three were inserted
    as new."""
    above, band, below = _bands()
    _CONTENT.update({"Reject me": SAME, "Chain me": UPDATED, "New entry": UNRELATED})
    script = {
        "Reject me": [[_hit("scaffold-old-reject-aaaa1111", above)]],
        "Chain me": [[_hit("scaffold-old-chain-bbbb2222", band, version=2)]],
        "New entry": [[_hit("scaffold-unrelated-cccc3333", below)]],
    }
    result, upserted, logged = await _ingest(script, ["Reject me", "Chain me", "New entry"])

    assert result.get("dedup_errors", 0) == 0, result
    assert (result["rejected"], result["versioned"], result["new"]) == (1, 1, 1), result

    chained = [r for r in upserted if r["supersedes_id"]]
    assert len(chained) == 1
    assert chained[0]["supersedes_id"] == "scaffold-old-chain-bbbb2222"
    assert chained[0]["version"] == 3
    assert all(r["title"] != "Reject me" for r in upserted)

    by_action = {p["action"]: p for p in logged}
    assert set(by_action) == {"rejected", "versioned"}
    assert "scaffold-old-reject-aaaa1111" in str(by_action["rejected"])


@pytest.mark.asyncio
async def test_overlap_gate_decides_each_cosine_match():
    """Five entries, each with a cosine match; the texts decide:
      - ≥ dedup cosine + same text          → rejected
      - ≥ dedup cosine + sibling fact        → stored as new (cosine alone
                                               rejected it before the gate)
      - ≥ dedup cosine + updated text        → chained (same fact, changed)
      - version-band cosine + updated text   → chained
      - version-band cosine + unrelated text → stored as new
    """
    above, band, _below = _bands()
    _CONTENT.update({
        "same": SAME, "sibling": SIBLING, "updated-high": UPDATED,
        "updated-band": UPDATED + " Also documented.", "unrelated-band": UNRELATED,
    })
    script = {
        "same": [[_hit("scaffold-base-11110000", above)]],
        "sibling": [[_hit("scaffold-base-22220000", above)]],
        "updated-high": [[_hit("scaffold-base-33330000", above)]],
        "updated-band": [[_hit("scaffold-base-44440000", band)]],
        "unrelated-band": [[_hit("scaffold-base-55550000", band)]],
    }
    order = ["same", "sibling", "updated-high", "updated-band", "unrelated-band"]
    result, upserted, logged = await _ingest(script, order)

    assert result.get("dedup_errors", 0) == 0, result
    assert result["rejected"] == 1, result
    assert result["versioned"] == 2, result
    assert result["new"] == 2, result
    assert result.get("kept_low_overlap") == 2, result

    by_title = {r["title"]: r for r in upserted}
    assert "same" not in by_title
    assert by_title["sibling"]["supersedes_id"] == ""
    assert by_title["sibling"]["version"] == 1
    assert by_title["unrelated-band"]["supersedes_id"] == ""
    assert by_title["updated-high"]["supersedes_id"] == "scaffold-base-33330000"
    assert by_title["updated-band"]["supersedes_id"] == "scaffold-base-44440000"
    assert sorted(p["action"] for p in logged) == ["rejected", "versioned", "versioned"]


@pytest.mark.asyncio
async def test_hit_without_canonical_text_is_not_rejected():
    """A hit whose text did not come back cannot prove overlap → stored as new."""
    above, _band, _below = _bands()
    _CONTENT.update({"no-text-1": SAME, "no-text-2": UPDATED})
    bare = {PRIMARY_FIELD: "scaffold-bare-66660000", "distance": above,
            "entity": {"entry_id": "scaffold-bare-66660000", "version": 1}}
    script = {"no-text-1": [[Hit(dict(bare), pk_name=PRIMARY_FIELD)]],
              "no-text-2": [[Hit(dict(bare), pk_name=PRIMARY_FIELD)]]}
    result, upserted, _logged = await _ingest(script, ["no-text-1", "no-text-2"])
    assert (result["rejected"], result["versioned"], result["new"]) == (0, 0, 2), result
    assert result.get("dedup_errors", 0) == 0, result
