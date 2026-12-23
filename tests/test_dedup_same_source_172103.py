"""§17.2103 — chunks of one document never version-chain onto each other.

On the live corpus about a third of the chains the §17.2094 gate called were two
DIFFERENT chunks of the same ``source_url``: two sections of one README, two facts
extracted from one wiki page, two chunks one ingest wrote from one page. A chain
supersedes (hides) the older entry, so a sibling chain deletes part of the
document from retrieval. A new version of the SAME chunk (the URL re-ingested
later, same title, overlapping text) still chains.

Driven through ``ingest_entries`` (the real decision, fake Milvus hits) and
through ``rag_dedup.decide`` directly. Texts and URLs are invented.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest
from pymilvus.client.search_result import Hit

from app.config import settings
from app.utils.milvus_utils import PRIMARY_FIELD
from app.utils.text_overlap import shingle_jaccard

URL = "https://docs.widget-project.test/guide/server.md"
OTHER_URL = "https://wiki.gizmo-project.test/server"

BASE = ("The widget server listens on port 8080 and keeps its state in a local sqlite "
        "file under the data directory, rotating logs daily.")
SAME = ("The widget server listens on port 8080 and keeps its state in a local SQLite "
        "file under the data directory; rotating logs daily")
UPDATED = ("The widget server listens on port 8080 and keeps its state in a local sqlite "
           "file under the data directory and ships logs to syslog.")

NOW = 1_900_000_000
EARLIER = NOW - 7 * 86400


def _hit(pk: str, distance: float, *, text: str = BASE, url: str = URL,
         title: str = "widget/server: guide/server.md#prose-1",
         created_at: int = EARLIER, version: int = 1) -> Hit:
    return Hit(
        {PRIMARY_FIELD: pk, "distance": distance,
         "entity": {"entry_id": pk, "version": version, "canonical_text": text,
                    "title": title, "source_url": url, "created_at": created_at}},
        pk_name=PRIMARY_FIELD,
    )


def _above():
    d = float(settings.semantic_dedup_threshold)
    return min(1.0, d + (1.0 - d) / 2)


async def _ingest(entries: list[dict], results: list[list]):
    """Ingest ``entries`` (one dedup search each, answered from ``results`` in order)."""
    it = iter(results)
    collection = MagicMock()
    collection.query.return_value = []
    collection.search.side_effect = lambda **_kw: [next(it)]
    session = mock_session()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)

    async def fake_batch(texts):
        return [[0.1] * 512 for _ in texts]

    full = [{"domain_tags": ["testing"], "source_type": "tech_docs",
             "confidence_score": 0.8, **e} for e in entries]
    with patch("app.modules.rag_pipeline._get_client", return_value=collection), \
         patch("app.modules.rag_pipeline._embed_contents_batch",
               new_callable=AsyncMock, side_effect=fake_batch), \
         patch("app.modules.rag_pipeline.async_session", return_value=session), \
         patch("app.modules.rag_pipeline.time.time", return_value=float(NOW)):
        from app.modules.rag_pipeline import ingest_entries
        stats = await ingest_entries(full, domain="eng")
    by_title = {c.kwargs["data"][0]["title"]: c.kwargs["data"][0]
                for c in collection.upsert.call_args_list}
    return stats, by_title


def test_fixture_overlap_bands():
    assert shingle_jaccard(SAME, BASE) >= float(settings.semantic_dedup_min_overlap)
    assert (float(settings.version_chain_min_overlap) <= shingle_jaccard(UPDATED, BASE)
            < float(settings.semantic_dedup_min_overlap))


@pytest.mark.asyncio
async def test_sibling_chunk_of_same_source_is_not_chained_but_its_own_version_is():
    """Four entries, one search each, every hit from the SAME source URL:
      - section #prose-3 vs section #prose-1 (different title)  → new (was: chained)
      - #prose-1 re-ingested a week later, text updated         → chained (the feature)
      - a chunk written by this same ingest call, same title    → new (was: chained)
      - nearest hit is a sibling section; the entry's own older
        version is the next hit                                 → chained to the version
    """
    above = _above()
    entries = [
        {"title": "widget/server: guide/server.md#prose-3", "content": UPDATED, "source_url": URL},
        {"title": "widget/server: guide/server.md#prose-1", "content": UPDATED + " v2", "source_url": URL},
        {"title": "Widget server guide", "content": UPDATED + " v3", "source_url": URL},
        {"title": "widget/server: guide/server.md#prose-5", "content": UPDATED + " v4", "source_url": URL},
    ]
    results = [
        [_hit("scaffold-prose-1-aaaa0001", above)],
        [_hit("scaffold-prose-1-aaaa0002", above)],
        [_hit("scaffold-page-chunk-aaaa0003", above, title="Widget server guide", created_at=NOW)],
        [_hit("scaffold-prose-2-aaaa0004", above + 0.001),
         _hit("scaffold-prose-5-aaaa0005", above,
              title="widget/server: guide/server.md#prose-5", version=2)],
    ]
    stats, by_title = await _ingest(entries, results)

    assert stats.get("dedup_errors", 0) == 0, stats
    assert by_title["widget/server: guide/server.md#prose-3"]["supersedes_id"] == ""
    assert by_title["widget/server: guide/server.md#prose-1"]["supersedes_id"] == "scaffold-prose-1-aaaa0002"
    assert by_title["Widget server guide"]["supersedes_id"] == ""
    p5 = by_title["widget/server: guide/server.md#prose-5"]
    assert p5["supersedes_id"] == "scaffold-prose-5-aaaa0005"
    assert p5["version"] == 3
    assert (stats["versioned"], stats["new"], stats["rejected"]) == (2, 2, 0), stats
    assert stats.get("kept_same_source") == 2, stats


@pytest.mark.asyncio
async def test_sibling_with_the_same_text_is_still_rejected_and_other_source_still_chains():
    above = _above()
    entries = [
        {"title": "widget/server: guide/server.md#code-7", "content": SAME, "source_url": URL},
        {"title": "Gizmo server notes", "content": UPDATED, "source_url": OTHER_URL},
    ]
    results = [
        [_hit("scaffold-code-2-bbbb0001", above, title="widget/server: guide/server.md#code-2")],
        [_hit("scaffold-widget-bbbb0002", above)],
    ]
    stats, by_title = await _ingest(entries, results)
    assert stats["rejected"] == 1, stats
    assert "widget/server: guide/server.md#code-7" not in by_title
    assert by_title["Gizmo server notes"]["supersedes_id"] == "scaffold-widget-bbbb0002"


# ── the decision itself ───────────────────────────────────────────────────


def test_decide_rules():
    from app.modules import rag_dedup as rd
    above = _above()
    t1 = "widget/server: guide/server.md#prose-1"
    # sibling (different title) — no chain
    d = rd.decide(UPDATED, [_hit("a", above)], source_url=URL, title="x#prose-9", created_at=NOW)
    assert (d.action, d.same_source) == (rd.NEW, ["a"])
    # same chunk, later ingest — chain
    d = rd.decide(UPDATED, [_hit("a", above)], source_url=URL, title=t1, created_at=NOW)
    assert (d.action, d.entry_id) == (rd.CHAIN, "a")
    # same chunk title but the same ingest call — sibling
    d = rd.decide(UPDATED, [_hit("a", above, created_at=NOW)], source_url=URL, title=t1, created_at=NOW)
    assert d.action == rd.NEW
    # no source_url on the incoming entry — the rule cannot apply
    d = rd.decide(UPDATED, [_hit("a", above)], source_url="", title="x", created_at=NOW)
    assert d.action == rd.CHAIN
    # identical text, sibling — reject
    d = rd.decide(SAME, [_hit("a", above)], source_url=URL, title="x#code-9", created_at=NOW)
    assert (d.action, d.entry_id) == (rd.REJECT, "a")
    # a reject on a later hit beats a chain on the nearest one
    d = rd.decide(SAME, [_hit("c", above + 0.001, text=UPDATED), _hit("r", above)],
                  source_url=OTHER_URL, title="y", created_at=NOW)
    assert (d.action, d.entry_id) == (rd.REJECT, "r")
    # a hit with no title back cannot be judged a sibling by title
    bare = Hit({PRIMARY_FIELD: "b", "distance": above,
                "entity": {"entry_id": "b", "canonical_text": BASE, "source_url": URL}},
               pk_name=PRIMARY_FIELD)
    assert rd.decide(UPDATED, [bare], source_url=URL, title=t1, created_at=NOW).action == rd.CHAIN


def test_ingest_search_returns_what_decide_reads():
    from app.modules import rag_dedup as rd
    for f in ("canonical_text", "title", "source_url", "created_at", "entry_id", "version"):
        assert f in rd.DEDUP_OUTPUT_FIELDS
