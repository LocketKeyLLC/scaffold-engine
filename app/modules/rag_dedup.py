"""The ingest dedup decision: reject, version-chain or store as new.

§17.2094 — a cosine match rejects or chains only when the texts also overlap
(word 3-shingle Jaccard, ``app/utils/text_overlap.py``): reject needs cosine ≥
``semantic_dedup_threshold`` AND overlap ≥ ``semantic_dedup_min_overlap``; chain
needs cosine ≥ ``version_chain_threshold`` AND overlap ≥
``version_chain_min_overlap``; anything else is new.

§17.2103 — chunks of one document never chain. On the live corpus about a third
of the chains the gate called were two DIFFERENT pieces of the same source: two
sections of one README (``owner/repo: README.md#code-1`` vs ``#code-3``), two
facts extracted from one wiki page ("<tracker A> is a private HD tracker" vs
"<tracker B> is ..." -- overlap 0.85), or two chunks of one page written by the
same ingest. A chain marks the older entry superseded, and retrieval hides it,
so a sibling chain deletes half the document from search. A hit is a SIBLING of
the incoming entry when both name the same (non-empty) ``source_url`` and

  - their titles differ (ingest titles a chunk by its section:
    ``research_modes/github.py`` appends ``#<kind>-<i>``; an extracted fact is
    titled by its subject), or
  - the hit was written by the same ingest call (``created_at`` equal: one call
    stamps every row with one ``now``) -- two chunks of one page that share the
    page title.

A sibling is never chained to. A new version of the SAME chunk -- the same URL
re-ingested later, same title, overlapping text -- still chains: that is what the
version chain is for. A sibling is still REJECTED when its text is the same
(cosine ≥ dedup AND overlap ≥ the reject overlap): a repeated block is a
duplicate for retrieval whichever section held it, and keeping both only shows
the reader the same text twice.

Every hit at or above the version-chain cosine is considered, not only the top
one: a sibling chunk is often the nearest neighbour, and the entry's own older
version sits right behind it. A reject on any hit wins over a chain (the text is
already stored); among chain candidates the nearest wins.

``decide`` is the one decision both ingest (``rag_pipeline.ingest_entries``) and
``scripts/dedup_backfill.py`` apply; neither re-implements a threshold.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.config import settings
from app.utils.milvus_utils import hit_entry_id
from app.utils.text_overlap import shingle_jaccard

#: How many neighbours the ingest dedup search returns (the backfill mirrors it).
INGEST_DEDUP_SEARCH_LIMIT = 5
#: Fields the dedup search must return for ``decide`` to judge a hit.
DEDUP_OUTPUT_FIELDS = ["entry_id", "content_hash", "version", "supersedes_id",
                       "canonical_text", "title", "source_url", "created_at"]

REJECT = "reject"
CHAIN = "chain"
NEW = "new"

_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class Thresholds:
    dedup: float
    version: float
    reject_overlap: float
    chain_overlap: float

    @classmethod
    def from_settings(cls) -> "Thresholds":
        return cls(
            dedup=float(settings.semantic_dedup_threshold),
            version=float(settings.version_chain_threshold),
            reject_overlap=float(settings.semantic_dedup_min_overlap),
            chain_overlap=float(settings.version_chain_min_overlap),
        )


@dataclass(frozen=True)
class Decision:
    action: str                      # REJECT | CHAIN | NEW
    hit: Any = None                  # the hit rejected against / chained onto
    entry_id: str = ""
    sim: float = 0.0
    overlap: float = 0.0
    #: hits at or above the version cosine whose text did not overlap enough
    low_overlap: int = 0
    #: hits that would have chained but are a sibling chunk of the same source
    same_source: list[str] = field(default_factory=list)


def _entity(hit: Any) -> dict:
    ent = hit.get("entity") if hasattr(hit, "get") else None
    return ent if hasattr(ent, "get") else {}


def _norm_title(t: Any) -> str:
    return _WS.sub(" ", str(t or "")).strip().lower()


def is_sibling_chunk(hit: Any, *, source_url: str, title: str,
                     created_at: int | None = None) -> bool:
    """True when ``hit`` is a different chunk of the incoming entry's document."""
    url = str(source_url or "").strip()
    ent = _entity(hit)
    if not url or str(ent.get("source_url") or "").strip() != url:
        return False
    hit_title = ent.get("title")
    if hit_title is not None and _norm_title(hit_title) != _norm_title(title):
        return True
    hit_created = ent.get("created_at")
    return created_at is not None and hit_created is not None and int(hit_created) == int(created_at)


def decide(content: str, hits: list, *, source_url: str = "", title: str = "",
           created_at: int | None = None, thresholds: Thresholds | None = None) -> Decision:
    """Decide what ingest does with ``content`` given its nearest ``hits``.

    ``hits`` are MilvusClient search hits (``{"entry_id", "distance", "entity":
    {...}}``), the entity carrying ``DEDUP_OUTPUT_FIELDS``. ``created_at`` is the
    incoming entry's ingest stamp (ingest's ``now``)."""
    th = thresholds or Thresholds.from_settings()
    cands: list[tuple[Any, float, float]] = []
    for hit in sorted(hits or [], key=lambda h: -float(h.get("distance", 0.0) or 0.0)):
        sim = float(hit.get("distance", 0.0) or 0.0)
        if sim < th.version:
            break
        text = str(_entity(hit).get("canonical_text") or "")
        cands.append((hit, sim, shingle_jaccard(content, text)))

    for hit, sim, ov in cands:
        if sim >= th.dedup and ov >= th.reject_overlap:
            return Decision(REJECT, hit, hit_entry_id(hit), sim, ov)

    low = 0
    same_source: list[str] = []
    for hit, sim, ov in cands:
        if ov < th.chain_overlap:
            low += 1
            continue
        eid = hit_entry_id(hit)
        if is_sibling_chunk(hit, source_url=source_url, title=title, created_at=created_at):
            same_source.append(eid)
            continue
        if not eid:
            # §17.2094 -- no predecessor to chain onto; say so (ingest counts it
            # as a dedup error) rather than chaining to "".
            raise ValueError("version-band hit carries no entry_id")
        return Decision(CHAIN, hit, eid, sim, ov, low_overlap=low, same_source=same_source)
    top_sim, top_ov = (cands[0][1], cands[0][2]) if cands else (0.0, 0.0)
    return Decision(NEW, None, "", top_sim, top_ov, low_overlap=low, same_source=same_source)
