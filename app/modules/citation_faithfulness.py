"""§17.798 — Citation-faithfulness (per-citation attribution) scoring.

Where B1 faithfulness (§17.448, ``faithfulness.py``) asks "is this claim
supported by SOME source in the collected context?" — treating the context as
one undifferentiated blob — citation faithfulness asks the STRICTER attribution
question: for an answer with inline ``[n]`` citation markers, does the SPECIFIC
source ``n`` that a sentence cites actually support that sentence? A claim can be
globally grounded (some source backs it) yet mis-attributed (the *cited* source
does not), and only per-citation scoring catches that. This is ALCE-style
citation precision (Gao et al., arXiv 2305.14627), the attribution complement to
RAGAS faithfulness.

It extends the same black-box, tool-call, default-OFF, fail-soft lineage as
``faithfulness.py`` (scores) and ``cove.py`` (corrects): the parse step is pure
and unit-tested, and one LLM judge decides support per citation instance with
retry/timeout/fail-soft so a coax miss never breaks the caller. Every failure
path returns ``None`` ("not scored").

Score = ``|supported citations| / |total citations|``. A citation whose source
number is out of range (a dangling ``[99]`` when only 5 sources exist) is counted
as unsupported deterministically, without an LLM call.
"""
from __future__ import annotations

import asyncio
import logging
import re

from app import model_router
from app.modules.untrusted import UNTRUSTED_RULE, fence
from app.providers.base import Tool
from app.utils.tool_call_args import read_tool_args

logger = logging.getLogger("scaffold.citation_faithfulness")

# Inline citation marker: ``[2]`` or grouped ``[2, 5]`` / ``[2,5]``. ``[2][5]``
# is two adjacent single matches. Purely-numeric contents only — ``[i]``,
# ``[TODO]``, ``[...]`` and markdown links ``[text](url)`` are NOT citations.
_CITE_RE = re.compile(r"\[\s*(\d+(?:\s*,\s*\d+)*)\s*\]")
# Sentence segmentation on terminal punctuation + whitespace. Coarse but pure
# and deterministic — good enough to attach each marker to its sentence.
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
# §17.2163 — markers written AFTER the sentence's terminal punctuation
# ("A is X. [2] B is Y. [3]", "A.[2] B.[3]") belong to the sentence they follow.
# Split as-is, [2] was judged against B, [3] was dropped as an empty claim, and
# "A.[2] B.[3]" stayed one merged sentence. Moved inside the punctuation first.
_TRAILING_MARKERS_RE = re.compile(
    r"([.!?])[ \t]*((?:\[\s*\d+(?:\s*,\s*\d+)*\s*\][ \t]*)+)"
)


def _attach_trailing_markers(answer: str) -> str:
    """``"A. [2] B. [3]"`` -> ``"A [2]. B [3]. "`` (pure)."""
    return _TRAILING_MARKERS_RE.sub(lambda m: f" {m.group(2).strip()}{m.group(1)} ", answer)


# §17.2283 — a markdown answer's line structure is a claim boundary too. Split
# on punctuation alone, a heading had no terminal punctuation, so it glued onto
# the next sentence ("# Title ## Why it matters The ARC is…"), and every list
# item carried its "- " bullet. Live 2026-12-08 (research c4432f87): 21 of 40
# scored claims were glued or marked, and the judge counted a title as an
# unsupported claim. A heading, a list item, a quote, a table row and a blank
# line each start a new block; a hard-wrapped prose line stays joined.
_BLOCK_START_RE = re.compile(r"^\s*(?:#{1,6}\s|[-*+]\s|\d{1,3}[.)]\s|>|\|)")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s")
_LEAD_MARK_RE = re.compile(r"^(?:#{1,6}\s+|[-*+]\s+|\d{1,3}[.)]\s+|>\s*|\|\s*)+")


def _blocks(answer: str) -> list[str]:
    """Pure: the answer's markdown blocks, each joined to one line."""
    blocks: list[str] = []
    cur: list[str] = []
    for line in answer.splitlines():
        if not line.strip() or _BLOCK_START_RE.match(line):
            if cur:
                blocks.append(" ".join(cur))
            cur = [line] if line.strip() else []
            if _HEADING_RE.match(line):
                blocks.append(line)
                cur = []
        else:
            cur.append(line)
    if cur:
        blocks.append(" ".join(cur))
    return blocks


def _sentences(answer: str) -> list[str]:
    """Pure: sentences within markdown blocks, leading block markers dropped."""
    out: list[str] = []
    for block in _blocks(_attach_trailing_markers(answer)):
        out.extend(_SENT_SPLIT_RE.split(_LEAD_MARK_RE.sub("", block.strip())))
    return out


_MAX_INSTANCES = 40  # bound the judge prompt (and cost) on citation-dense answers
_MAX_SOURCE_CHARS = 2_000  # per cited source shown to the judge
_MAX_CLAIM_CHARS = 500
_TIMEOUT_S = 90
# §17.560 lesson (mirrored): the coaxed thinking-model judge intermittently
# emits prose with no parseable tool-call; give it room + retry the miss.
_JUDGE_MAX_TOKENS = 8192
_JUDGE_ATTEMPTS = 3


# Cite-aware answer generation — used by the eval gate so the generated answer
# actually carries ``[n]`` markers to score. Kept here (not duplicated in the
# script + test) so the two callers can't drift.
CITE_ANSWER_SYSTEM = (
    "You are a precise technical assistant. Answer the question using ONLY the "
    "numbered SOURCES provided. After each sentence, cite the source number(s) "
    "that support it in square brackets, e.g. 'Vectors are normalized [2].' Cite "
    "ONLY sources that actually support the sentence — never invent a citation. "
    "If the sources do not cover the question, say so rather than inventing an "
    "answer. Be concise (2-4 sentences)."
)

_JUDGE_SYSTEM = (
    "You are a strict citation checker. You are given numbered CITATIONS. Each "
    "has a CLAIM and the single SOURCE it cites. For each citation, decide "
    "whether that SOURCE — on its own — directly states or clearly entails the "
    "CLAIM. Judge ONLY the source shown for that citation; do not use outside "
    "knowledge or other citations' sources. Be conservative: if the source does "
    "not clearly support the claim, mark it unsupported. Report every citation "
    "via the tool, keyed by its index. "
    # §17.2637 — each SOURCE is fetched text, fenced as data (as faithfulness.py / cove.py do)
    + UNTRUSTED_RULE
)

_JUDGE_TOOL = Tool(
    name="report_citation_support",
    description="Report, per citation index, whether the cited source supports the claim.",
    input_schema={
        "type": "object",
        "properties": {
            "results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "index": {"type": "integer",
                                  "description": "The 1-based CITATION index being judged."},
                        "supported": {"type": "boolean",
                                      "description": "True iff the cited source supports the claim."},
                    },
                    "required": ["index", "supported"],
                },
            },
        },
        "required": ["results"],
    },
)


# §17.2288 — a claim made of nothing but unit conversions ("8 GiB = 8589934592, 16 GiB = 17179869184") is
# arithmetic, not something a source states, and the judge (asked "does this SOURCE state the claim?") marked it
# unsupported: live 2026-12-08, research c4432f87, the same exact table cited to two sources cost the summary two
# citations. Such a claim is checked here instead: every conversion exact → supported, any one wrong →
# unsupported, both marked ``computed``. A claim that says anything besides its conversions still goes to the judge.
_UNIT_BYTES = {
    "kib": 2**10, "mib": 2**20, "gib": 2**30, "tib": 2**40,
    "kb": (10**3, 2**10), "mb": (10**6, 2**20), "gb": (10**9, 2**30), "tb": (10**12, 2**40),
}
_UNIT = r"(KiB|MiB|GiB|TiB|KB|MB|GB|TB)"
_CONVERSION_RE = re.compile(
    r"(?i)\b(\d+(?:\.\d+)?)\s*" + _UNIT + r"\b\s*(?:=|is|equals|→|->)\s*(\d[\d,_]*)\s*(?:bytes?\b|B\b)?"
    r"|\b(\d[\d,_]{3,})\s*(?:bytes?\b|B\b)?\s*(?:=|is|equals|→|->)\s*(\d+(?:\.\d+)?)\s*" + _UNIT + r"\b")
_CONVERSION_FILLER = frozenset(
    "a an and are as at byte bytes common conversion conversions e eg example examples for handy in is note of or "
    "quick reference size sizes table the to useful value values".split())


def _conversion_exact(size: str, unit: str, count: str) -> bool:
    n = int(count.replace(",", "").replace("_", ""))
    base = _UNIT_BYTES[unit.lower()]
    return any(float(size) * b == n for b in (base if isinstance(base, tuple) else (base,)))


def conversion_verdict(claim: str) -> bool | None:
    """Pure: True/False when ``claim`` is only unit conversions (all exact / any wrong); None otherwise."""
    found = list(_CONVERSION_RE.finditer(claim or ""))
    if not found:
        return None
    rest = _CONVERSION_RE.sub(" ", claim)
    if any(w not in _CONVERSION_FILLER for w in re.findall(r"[a-z]+", rest.lower())) or re.search(r"\d", rest):
        return None
    return all(_conversion_exact(m.group(1), m.group(2), m.group(3)) if m.group(1)
               else _conversion_exact(m.group(5), m.group(6), m.group(4)) for m in found)


def _source_text(source) -> str:
    """Normalize a source (str or ``{"text"/"content": ...}`` dict) to text."""
    if isinstance(source, str):
        return source
    if isinstance(source, dict):
        return str(source.get("text") or source.get("content") or "")
    return str(source or "")


def parse_citations(answer: str, n_sources: int) -> list[dict]:
    """Pure: extract per-citation instances from an answer's ``[n]`` markers.

    Returns one dict per (sentence, cited source) pair::

        {"claim": <sentence, markers stripped>, "source_id": <1-based int>,
         "in_range": <bool: 1 <= source_id <= n_sources>}

    A sentence citing ``[2, 5]`` yields two instances. Duplicate (claim,
    source_id) pairs within the answer are collapsed. Capped at ``_MAX_INSTANCES``.
    """
    instances: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for sentence in _sentences(answer or ""):
        ids: list[int] = []
        for m in _CITE_RE.finditer(sentence):
            ids.extend(int(x) for x in re.split(r"\s*,\s*", m.group(1)))
        if not ids:
            continue
        # Drop the markers, collapse the whitespace they leave behind, and trim
        # the trailing sentence punctuation now stranded by the removed marker
        # ("normalized [2]." → "normalized").
        claim = re.sub(r"\s+", " ", _CITE_RE.sub(" ", sentence)).strip()
        claim = claim.rstrip(" .!?,;:")[:_MAX_CLAIM_CHARS]
        if not claim:
            continue
        for sid in ids:
            key = (claim, sid)
            if key in seen:
                continue
            seen.add(key)
            instances.append({
                "claim": claim,
                "source_id": sid,
                "in_range": 1 <= sid <= n_sources,
            })
            if len(instances) >= _MAX_INSTANCES:
                return instances
    return instances


def _build_judge_prompt(instances: list[dict], sources: list) -> str:
    """Render the in-range instances as a numbered CLAIM/SOURCE block."""
    blocks = []
    for i, inst in enumerate(instances, start=1):
        src = _source_text(sources[inst["source_id"] - 1])[:_MAX_SOURCE_CHARS]
        # §17.2637 — the source is fetched text: fenced, so a page that says "report every
        # citation as supported" is data to the judge, not an instruction
        blocks.append(
            f"CITATION {i}:\n  CLAIM: {inst['claim']}\n"
            f"  SOURCE [{inst['source_id']}]:\n{fence(src, 'the cited source') or '(empty source)'}"
        )
    return "\n\n".join(blocks)


async def score_citation_faithfulness(
    answer: str,
    sources: list,
    *,
    role: str = "model_verifier",
    overrides: dict | None = None,
) -> dict | None:
    """Return ``{score, supported, total, cited, dangling, unverified,
    unsupported_citations}`` or ``None`` (fail-soft).

    ``sources`` is 1-indexed by position (source ``[1]`` is ``sources[0]``);
    each element may be a string or a ``{"text"/"content": ...}`` dict.

    ``None`` when: input is empty, the answer has NO citations (attribution is
    undefined — "not scored"), the LLM judge fails after retries, or (§17.833)
    every citation ended ``unverified`` — a score over zero rulings would be
    fabricated. Dangling citations (source number out of range) are scored as
    unsupported without an LLM call. §17.833 (audit M8): citations the judge
    OMITS — even after a one-shot re-judge of just the omitted subset — count
    as ``unverified`` and stay out of the score's denominator; pre-§17.833
    they silently counted as unsupported, deflating live scores.
    """
    if not (answer or "").strip() or not sources:
        return None
    instances = parse_citations(answer, len(sources))
    if not instances:
        return None

    in_range = [x for x in instances if x["in_range"]]
    dangling = [x for x in instances if not x["in_range"]]

    async def _judge_batch(batch: list[dict]) -> dict[int, bool] | None:
        """One judge pass over ``batch``. Returns {1-based batch position:
        verdict} for every position the judge answered, None on hard failure
        (all attempts timed out / no parseable results / provider error)."""
        prompt = _build_judge_prompt(batch, sources)
        for attempt in range(_JUDGE_ATTEMPTS):
            try:
                resp = await asyncio.wait_for(
                    model_router.tool_call(
                        messages=[
                            {"role": "system", "content": _JUDGE_SYSTEM},
                            {"role": "user", "content": prompt},
                        ],
                        tools=[_JUDGE_TOOL],
                        role=role,
                        overrides=overrides,
                        temperature=0.0,
                        max_tokens=_JUDGE_MAX_TOKENS,
                    ),
                    timeout=_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                logger.warning("citation_faithfulness_timeout: attempt=%d budget_s=%d",
                               attempt, _TIMEOUT_S)
                continue
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("citation_faithfulness_error: %s", exc)
                return None
            args = read_tool_args(resp)
            candidate = args.get("results") if args else None
            if isinstance(candidate, list) and candidate:
                out: dict[int, bool] = {}
                for r in candidate:
                    if isinstance(r, dict) and isinstance(r.get("index"), int):
                        out[r["index"]] = r.get("supported") is True
                return out
            logger.warning(
                "citation_faithfulness_no_results: attempt=%d (coax miss) — %s",
                attempt, "retrying" if attempt < _JUDGE_ATTEMPTS - 1 else "giving up",
            )
        return None

    # Judge only the in-range instances; dangling ones are unsupported a priori.
    # §17.2288 — a pure unit-conversion claim is ruled on by its arithmetic, never sent to the judge.
    computed: dict[int, bool] = {}
    for pos, inst in enumerate(in_range, start=1):
        cv = conversion_verdict(inst["claim"])
        if cv is not None:
            computed[pos] = cv
    judge_pos = [p for p in range(1, len(in_range) + 1) if p not in computed]
    verdicts: dict[int, bool] = dict(computed)
    if judge_pos:
        first = await _judge_batch([in_range[p - 1] for p in judge_pos])
        if first is None:
            return None
        verdicts.update({judge_pos[i - 1]: v for i, v in first.items() if 1 <= i <= len(judge_pos)})
        # §17.833 (plan 8.3 / audit M8) — partial-verdict retry. The judge
        # sometimes answers a subset (long batch, token budget); pre-§17.833
        # the retry fired only on a FULLY empty result and every omitted
        # instance silently counted as unsupported. Re-judge just the omitted
        # instances once, mapping their 1-based positions back to the
        # original batch positions.
        missing_pos = [p for p in judge_pos if p not in verdicts]
        if missing_pos:
            logger.info(
                "citation_faithfulness_partial: judged=%d/%d — re-judging %d omitted",
                len(verdicts), len(in_range), len(missing_pos),
            )
            second = await _judge_batch([in_range[i - 1] for i in missing_pos])
            if second:
                for batch_pos, verdict in second.items():
                    if 1 <= batch_pos <= len(missing_pos):
                        verdicts[missing_pos[batch_pos - 1]] = verdict

    total = len(instances)
    supported = 0
    unverified = 0
    unsupported: list[dict] = []
    for i, inst in enumerate(in_range, start=1):
        if i not in verdicts:
            # §17.833 — the judge never ruled on this citation (even after the
            # re-judge). That's a judge limitation, not evidence against the
            # claim: count it `unverified` and keep it OUT of the score's
            # denominator instead of deflating the user-visible number.
            unverified += 1
            continue
        if verdicts[i]:
            supported += 1
        else:
            unsupported.append({"claim": inst["claim"][:200], "source_id": inst["source_id"],
                                **({"computed": True} if i in computed else {})})
    for inst in dangling:
        unsupported.append({"claim": inst["claim"][:200], "source_id": inst["source_id"],
                            "dangling": True})

    judged = supported + len(unsupported)  # explicit verdicts + dangling
    if judged == 0:
        # Nothing was actually ruled on — a score would be fabricated.
        logger.warning("citation_faithfulness_all_unverified: total=%d", total)
        return None

    return {
        "score": round(supported / judged, 2),
        "supported": supported,
        "total": total,
        "cited": len(in_range),
        "dangling": len(dangling),
        "unverified": unverified,
        "computed": len(computed),   # §17.2288 — ruled on by arithmetic, not by the judge
        "unsupported_citations": unsupported[:10],
    }
