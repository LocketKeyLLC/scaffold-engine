"""§17.2094 — semantic dedup reads a search hit's pk the way pymilvus shapes it.

A MilvusClient search ``Hit`` (pymilvus 3.x) is keyed by the collection's
primary-field name: ``{"entry_id": pk, "distance": d, "entity": {...}}``. It
has no ``"id"`` key. The ingest dedup read
``top_hit["entity"].get("entry_id", str(top_hit["id"]))`` — the default is
evaluated eagerly, so every near-duplicate raised KeyError('id'), was counted as
``dedup_errors`` and inserted as a fresh v1 entry. The older fixtures carried a
made-up ``"id"`` key, which is why they passed.
"""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from pymilvus.client.search_result import Hit

from app.utils.milvus_utils import PRIMARY_FIELD, hit_entry_id


def _hit(pk: str, distance: float, version: int = 1) -> Hit:
    """A real pymilvus Hit, built the way the client builds one (pk_name key)."""
    return Hit(
        {PRIMARY_FIELD: pk, "distance": distance,
         "entity": {"entry_id": pk, "version": version}},
        pk_name=PRIMARY_FIELD,
    )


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


# ── ingest over >1 entries, Hit-shaped results without "id" ──────────────


@pytest.mark.asyncio
async def test_ingest_three_bands_with_real_hit_shape():
    """Reject (≥ dedup), version-chain (version band), and new (below) in one
    batch, every hit a pymilvus Hit with no "id" key. Pre-fix: the first two
    raised KeyError('id'), dedup_errors == 2, and all three were inserted new."""
    from app.config import settings

    dedup_t = float(settings.semantic_dedup_threshold)
    version_t = float(settings.version_chain_threshold)
    above = min(1.0, dedup_t + (1.0 - dedup_t) / 2)
    band = (dedup_t + version_t) / 2
    below = max(0.0, version_t - 0.2)

    by_title = {
        "Reject me": [[_hit("scaffold-old-reject-aaaa1111", above)]],
        "Chain me": [[_hit("scaffold-old-chain-bbbb2222", band, version=2)]],
        "New entry": [[_hit("scaffold-unrelated-cccc3333", below)]],
    }
    order = ["Reject me", "Chain me", "New entry"]
    calls = iter(order)

    collection = MagicMock()
    collection.query.return_value = []  # no exact-hash match; walker finds no successor
    collection.search.side_effect = lambda **_kw: by_title[next(calls)]

    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)

    entries = [
        {"title": t, "content": f"distinct body text for {t} number {i}",
         "domain_tags": ["testing"], "source_type": "tech_docs", "confidence_score": 0.8}
        for i, t in enumerate(order)
    ]

    async def fake_batch(texts):
        return [[0.1] * 512 for _ in texts]

    with patch("app.modules.rag_pipeline._get_client", return_value=collection), \
         patch("app.modules.rag_pipeline._embed_contents_batch",
               new_callable=AsyncMock, side_effect=fake_batch), \
         patch("app.modules.rag_pipeline.async_session", return_value=session):
        from app.modules.rag_pipeline import ingest_entries
        result = await ingest_entries(entries, domain="eng")

    assert result.get("dedup_errors", 0) == 0, result
    assert result["rejected"] == 1, result
    assert result["versioned"] == 1, result
    assert result["new"] == 1, result
    assert collection.search.call_count == 3

    # The version-chain row supersedes the hit's pk at version+1.
    upserted = [c.kwargs["data"][0] for c in collection.upsert.call_args_list]
    chained = [r for r in upserted if r["supersedes_id"]]
    assert len(chained) == 1
    assert chained[0]["supersedes_id"] == "scaffold-old-chain-bbbb2222"
    assert chained[0]["version"] == 3
    # The rejected title was never written.
    assert all(r["title"] != "Reject me" for r in upserted)

    # dedup_log records the rejected pk, not an empty or made-up id.
    logged = [c.args[1] for c in session.execute.await_args_list
              if "dedup_log" in str(c.args[0])]
    by_action = {p["action"]: p for p in logged}
    assert set(by_action) == {"rejected", "versioned"}
    assert "scaffold-old-reject-aaaa1111" in str(by_action["rejected"])
