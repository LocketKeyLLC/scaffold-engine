"""Lexical overlap between two texts — the second check behind semantic dedup.

§17.2094 — on the live corpus, cosine alone over-calls duplicates: entries that
state the same kind of fact about DIFFERENT subjects from one page (one tracker's
"Prowlarr definition" vs another's, sibling code chunks of one doc) embed at
≥ 0.95. Word-set Jaccard did not separate them either (two release notes that
differ only in version numbers share every word). Word 3-shingle Jaccard is
order-sensitive: it is high only when the two texts say the same thing in
largely the same words.
"""
from __future__ import annotations

import re

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _shingles(text: str, k: int) -> set[tuple[str, ...]]:
    toks = _TOKEN_RE.findall((text or "").lower())
    if not toks:
        return set()
    # A text shorter than k words is one shingle (all its words).
    return {tuple(toks[i:i + k]) for i in range(max(1, len(toks) - k + 1))}


def shingle_jaccard(a: str, b: str, k: int = 3) -> float:
    """Jaccard similarity of the two texts' word k-shingles, in [0, 1].

    Two empty texts are identical (1.0); one empty text overlaps nothing (0.0).
    """
    sa, sb = _shingles(a, k), _shingles(b, k)
    if not sa or not sb:
        return 1.0 if sa == sb else 0.0
    return len(sa & sb) / len(sa | sb)
