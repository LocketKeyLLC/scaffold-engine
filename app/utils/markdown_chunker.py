"""Split markdown into separate ``(chunk, kind)`` entries where kind is
``"code"`` or ``"prose"``.

Background: a README typically interleaves prose explanations with
fenced code blocks. Embedding the whole file as one chunk dilutes both
neighborhoods — the code-search-intent query (§17.118) won't preferentially
match a chunk where 80% of the text is English. Splitting on triple-
backtick fences gives the embedder cleaner per-chunk topical signal.

Applied to GH READMEs / CHANGELOGs / issue+PR bodies, HF model+dataset
cards. Forum content (SO/HN/Reddit) is already HTML-flattened with
``<pre>`` tags stripped by §17.108's ``_strip_html`` — no fences to
split — so this helper is a no-op there.

Caller convention: every returned chunk gets the ``kind`` appended to
its entry's ``domain_tags`` so retrieval can filter ``where domain_tags
includes 'code'``.
"""
from __future__ import annotations

import re

# Triple-backtick fenced code block. ``re.DOTALL`` lets ``.*?`` cross
# newlines; ``^``/``$`` are anchored per-line via ``re.MULTILINE``.
# The opening fence may have a language tag (``\`\`\`python``); we drop it.
_FENCE_RE = re.compile(r"^```[^\n]*\n(.*?)^```\s*$", re.MULTILINE | re.DOTALL)


def split_markdown_by_kind(text: str) -> list[tuple[str, str]]:
    """Split ``text`` into a list of ``(chunk, kind)`` tuples.

    - ``kind == "code"`` for the body of each fenced code block.
    - ``kind == "prose"`` for everything outside fences.
    - Whitespace-only segments dropped.
    - Input with no fences returns ``[(text.strip(), "prose")]`` —
      single-tuple result, caller can detect "no split happened" by
      ``len(result) == 1``.
    - Empty / whitespace-only input returns ``[]``.
    """
    if not text or not text.strip():
        return []

    result: list[tuple[str, str]] = []
    last_end = 0
    for m in _FENCE_RE.finditer(text):
        # Prose before this fence (if any).
        prose = text[last_end:m.start()].strip()
        if prose:
            result.append((prose, "prose"))
        code = m.group(1).strip()
        if code:
            result.append((code, "code"))
        last_end = m.end()

    tail = text[last_end:].strip()
    if tail:
        result.append((tail, "prose"))

    if not result:
        # All-whitespace between/after fences but a fence existed
        # somewhere — fall back to a single prose chunk so the caller
        # always gets at least one tuple for non-empty input.
        result = [(text.strip(), "prose")]
    return result


def merge_small_chunks(
    chunks: list[tuple[str, str]], *, min_chars: int, max_chars: int,
) -> list[tuple[str, str]]:
    """§17.2229 — fold chunks shorter than ``min_chars`` into a neighbour.

    The fence split alone left half of every split document as micro-chunks:
    on the live corpus (2026-12-06) 833 of the 1,690 ``#code-N`` / ``#prose-N``
    rows were under 200 characters ("make test-go", a one-line lead-in to the
    next code block). Each is a row the embedder sees without its context and
    the reranker scores alone. Here a chunk joins the one before it while
    either is under ``min_chars`` and the joined text stays within
    ``max_chars``; order is kept, nothing is dropped. A code piece folded into
    other text keeps its fence so the merged chunk still reads as markdown; the
    merged chunk's kind is the kind holding most of its characters.
    ``min_chars <= 0`` returns the chunks unchanged.
    """
    if min_chars <= 0 or len(chunks) < 2:
        return list(chunks)
    groups: list[list[tuple[str, str]]] = []
    for text_, kind in chunks:
        if groups:
            cur = groups[-1]
            cur_len = sum(len(t) + 8 for t, _ in cur)  # + separator / fence
            if ((cur_len < min_chars or len(text_) < min_chars)
                    and cur_len + len(text_) + 8 <= max_chars):
                cur.append((text_, kind))
                continue
        groups.append([(text_, kind)])
    out: list[tuple[str, str]] = []
    for g in groups:
        if len(g) == 1:
            out.append(g[0])
            continue
        if all(k == "code" for _, k in g):
            body = "\n\n".join(t for t, _ in g)
        else:
            body = "\n\n".join(f"```\n{t}\n```" if k == "code" else t for t, k in g)
        code_chars = sum(len(t) for t, k in g if k == "code")
        kind = "code" if code_chars * 2 > sum(len(t) for t, _ in g) else "prose"
        out.append((body, kind))
    return out


def chunk_markdown(text: str) -> list[tuple[str, str]]:
    """The markdown chunking ingest uses: the fence split, then small chunks
    folded into their neighbours (§17.2229, ``rag_chunk_min_chars`` /
    ``rag_chunk_max_chars``)."""
    from app.config import settings
    return merge_small_chunks(
        split_markdown_by_kind(text),
        min_chars=int(settings.rag_chunk_min_chars),
        max_chars=int(settings.rag_chunk_max_chars),
    )
