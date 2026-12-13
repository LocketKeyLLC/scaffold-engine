"""Scaffold Engine — autonomous research agent.

Dispatches a research topic to one of five modes based on prefix:
- openapi:<url>      — OpenAPI/Swagger spec ingestion
- github:owner/repo  — GitHub repo docs + docstring ingestion
- http(s)://...      — single-URL direct ingestion
- (any other string) — topic mode: SearXNG-driven decompose/search/distill loop

PDF uploads go through run_research_pdf() (called from /research/pdf endpoint).

Topic-mode architecture: planner-executor loop with fan-out search / fan-in
extraction. Two-tier model strategy: model_verifier (7b) for decomposition/
extraction/summary; model_general (235b) is avoided in research loops
because of CPU-only serving constraints.

Pause/resume: topic-mode may pause on LLM-initiated clarifying question
(status='paused_awaiting_reply'). resume_research() re-enters the loop with
the user's reply injected as gap_focus into a fresh _decompose_topic() call.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import AsyncGenerator

import trafilatura

from app import model_router
from app.config import settings, get_model
from app.utils.progress import ProgressTracker
from app.database import async_session
from app.modules.rag_pipeline import ingest_entries
from app.providers.base import ModelResponse, Tool

# via _ra().get_generic_http_client(); also the patch target for url-mode tests.
from app.utils.http_clients import get_generic_http_client
from app.utils.github_page import fetch_github_page  # §17.2217 — patch target for tests
from app.utils.llm_parsing import parse_json_array, parse_json_object, strip_think_tags
from app.utils.tool_call_args import read_tool_args
from app.utils.exc_text import describe_exc  # §17.2084
from app.modules.untrusted import fence as _fence  # §17.2163

# Re-exports for test patches and existing call sites — keeps
# `app.modules.research_agent.X` working after the 2026-05-05 split.
from app.modules.research_extractors import (
    DEFAULT_SOURCE_SCORE,
    _EXTRACT_BATCH_FULL_PAGE,
    _EXTRACT_BATCH_SNIPPET,
    _EXTRACT_CONTENT_CHARS,
    SEARXNG_CACHE_TTL_SECONDS,
    _chunk_text,
    _detect_domain,
    _engines_for_category,
    _extract_page_title,
    _extract_pdf_text,
    _extract_pdfplumber,
    _extract_pypdf,
    _extract_threshold,
    _fetch_url_bounded,
    _is_arxiv_ref,
    is_pdf_text,
    _is_github_ref,
    _is_hf_ref,
    _is_hn_ref,
    _is_openapi_ref,
    _is_reddit_ref,
    _is_so_ref,
    _is_url,
    _is_wiki_ref,
    _parse_arxiv_ref,
    _parse_github_ref,
    _parse_hf_ref,
    _parse_hn_ref,
    _parse_openapi_ref,
    _parse_reddit_ref,
    _parse_so_ref,
    _parse_wiki_ref,
    _resolve_confidence,
    relevant_search_results,
    _robots_allowed,
    _score_source,
    _searxng_cache_get,
    _searxng_cache_key,
    _searxng_cache_set,
    SEARXNG_FALLBACK_ENGINES,
)
from app.modules.research_state import (
    HEARTBEAT_INTERVAL_SECONDS,
    SNAPSHOT_SCHEMA_VERSION,
    ResearchState,
    _atomic_claim_for_resume,
    _await_with_heartbeat,
    _build_snapshot,
    _finalize_session,
    _guard_and_create_session,
    _load_session_for_resume,
    _pause_session,
    _rehydrate_state,
    _run_with_session_lifecycle,
    _sse,
    _touch_last_activity,
    _update_session_iteration,
)

logger = logging.getLogger("scaffold.research.agent")


# =============================================================================
# Contradiction check (sync — no await needed)
# =============================================================================

# §17.1175 — what a contradiction actually needs. The previous version flagged
# any two entry TITLES sharing ≥2 words, with no stopword filter and no look at
# the content, so on six realistic titles every pair "contradicted":
#
#   ['how','on','to']   "How to install Docker on Ubuntu"
#                     ↔ "How to configure Nginx on Debian"
#   ['getting','started','with']
#                       "Getting started with the Proxmox web UI"
#                     ↔ "Getting started with Kubernetes"
#
# With a 5-pair cap and the loop breaking at the first five hits, a real run
# showed the operator five fabricated contradictions and no real one — emitted
# as `contradictions_detected` and rendered with a ⚡ by views/research.js.
#
# A contradiction is two entries about the SAME subject making OPPOSITE claims.
# Both halves are now required, deterministically: the subjects must overlap on
# distinctive (non-stopword) terms, AND the two contents must disagree on a
# concrete value or carry opposed polarity about the same thing.
_CONTRADICTION_STOPWORDS = frozenset({
    "a", "an", "and", "the", "to", "of", "in", "on", "for", "with", "by", "is",
    "are", "was", "were", "be", "how", "what", "why", "when", "where", "which",
    "using", "use", "guide", "tutorial", "intro", "introduction", "overview",
    "getting", "started", "setup", "set", "up", "best", "practices", "your",
    "from", "into", "about", "vs", "versus", "at", "it", "its", "this", "that",
})
#: Opposed claims about the same thing: "X supports Y" vs "X does not support Y".
_NEGATION_RE = re.compile(
    r"\b(?:not|no|never|cannot|can't|won't|doesn'?t|does not|isn'?t|is not|"
    r"unsupported|unavailable|deprecated|removed|dropped)\b", re.I)


def _subject_terms(title: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9.+-]{2,}", (title or "").lower())
            if w not in _CONTRADICTION_STOPWORDS}


def _check_contradictions(entries: list[dict]) -> list[dict]:
    """Entry pairs that are about the same subject and claim opposite things.

    Requires BOTH halves — a shared distinctive subject AND a concrete
    disagreement — because either alone is the false-positive machine the
    previous version was. Capped at 5.
    """
    contradictions: list[dict] = []
    for i, e1 in enumerate(entries):
        s1, c1 = _subject_terms(e1.get("title", "")), str(e1.get("content") or "")
        if len(s1) < 2 or not c1:
            continue
        for e2 in entries[i + 1:]:
            s2, c2 = _subject_terms(e2.get("title", "")), str(e2.get("content") or "")
            if len(s2) < 2 or not c2:
                continue
            shared = s1 & s2
            if len(shared) < 2:          # same subject, judged on distinctive terms
                continue
            # …and an actual disagreement: one negates where the other does not,
            # or they state different values for the same version/port/address.
            neg1, neg2 = bool(_NEGATION_RE.search(c1)), bool(_NEGATION_RE.search(c2))
            v1 = {f["value"] for f in _specifics_for_contradiction(c1)}
            v2 = {f["value"] for f in _specifics_for_contradiction(c2)}
            opposed = (neg1 != neg2) or bool(v1 and v2 and v1.isdisjoint(v2))
            if not opposed:
                continue
            contradictions.append({
                "entry_a": e1.get("title", ""),
                "entry_b": e2.get("title", ""),
                "shared_concepts": sorted(shared),
                "why": ("one states the negative and the other does not"
                        if neg1 != neg2 else
                        f"different concrete values: {sorted(v1)[:3]} vs {sorted(v2)[:3]}"),
            })
            if len(contradictions) >= 5:
                return contradictions[:5]
    return contradictions[:5]


def _specifics_for_contradiction(content: str) -> list[dict]:
    """The concrete values a claim states — versions, ports, addresses. Shared
    with the evidence layer so "a value" means one thing in this codebase."""
    from app.modules.assist_evidence import extract_specifics
    return [f for f in extract_specifics(content) if f["kind"] in ("version", "port", "ip")]


# =============================================================================
# Web fetch + extract
# =============================================================================

def _json_outline(v, path: str = "", depth: int = 0, out: list[str] | None = None) -> list[str]:
    """§17.1947 — a JSON document as the fields it has: `filings.recent.accessionNumber: list of str, e.g.
    "0000320193-25-000079"` -- one line per key, a list read by its first item, a value cut short."""
    out = [] if out is None else out
    if len(out) >= 400 or depth > 6:
        return out
    if isinstance(v, dict):
        for k, x in list(v.items())[:80]:
            _json_outline(x, f"{path}.{k}" if path else str(k), depth + 1, out)
    elif isinstance(v, list):
        first = v[0] if v else None
        if isinstance(first, (dict, list)):
            _json_outline(first, f"{path}[]", depth + 1, out)
        else:
            kind = type(first).__name__ if v else "empty"
            out.append(f"{path}: list of {kind}" + (f", e.g. {str(first)[:80]!r}" if v else ""))
    else:
        out.append(f"{path}: {type(v).__name__}, e.g. {str(v)[:80]!r}")
    return out


def _xml_outline(el, path: str = "", depth: int = 0, out: list[str] | None = None,
                 seen: set[str] | None = None, many: bool = False) -> list[str]:
    """§17.1975 — an XML document as the elements it has, like `_json_outline`: `informationTable.infoTable[].cusip:
    e.g. '02005N100'` -- one line per element path, namespaces dropped, a repeated element read by its first item, an
    attribute as `@name`."""
    out = [] if out is None else out
    seen = set() if seen is None else seen
    if len(out) >= 400 or depth > 8:
        return out
    name = str(el.tag).rsplit("}", 1)[-1]
    here = (f"{path}.{name}" if path else name) + ("[]" if many else "")
    for k, v in list(el.attrib.items())[:20]:
        at = f"{here}@{str(k).rsplit('}', 1)[-1]}"
        if at not in seen:
            seen.add(at)
            out.append(f"{at}: e.g. {str(v)[:80]!r}")
    kids = list(el)
    if not kids:
        if here not in seen:
            seen.add(here)
            out.append(f"{here}: e.g. {(el.text or '').strip()[:80]!r}")
        return out
    tags = [str(k.tag) for k in kids]
    done: set[str] = set()
    for k in kids:
        if str(k.tag) in done:
            continue                                                   # a repeated element: its first item
        done.add(str(k.tag))
        _xml_outline(k, here, depth + 1, out, seen, many=tags.count(str(k.tag)) > 1)
    return out


def _xml_text(body: str) -> str | None:
    """§17.1975 — an XML body that is not an HTML page, as its element outline; None for HTML or what does not parse.
    Live (2026-11-21): a real 13F information table (`Archives/edgar/data/…/….xml`) loaded through the engine's fetch
    and trafilatura kept the values and dropped every tag -- `ALLY FINL INC / COM / 02005N100`, no `nameOfIssuer`."""
    if re.search(r"<!doctype\s+html|<html[\s>]", body[:2000], re.I):
        return None
    import defusedxml.ElementTree as _det                              # untrusted XML (XXE / entity expansion)
    try:
        root = _det.fromstring(body.lstrip().encode("utf-8"))
    except Exception:
        return None
    lines = _xml_outline(root)
    tags = [str(k.tag) for k in root]
    reps = ", ".join(f"{t.rsplit('}', 1)[-1]} ×{tags.count(t)}" for t in dict.fromkeys(tags) if tags.count(t) > 1)
    ns = str(root.tag)[1:].split("}", 1)[0] if str(root.tag).startswith("{") else ""
    return (f"XML document `{str(root.tag).rsplit('}', 1)[-1]}`" + (f", namespace `{ns}`" if ns else "")
            + (f" ({reps})" if reps else "")
            + "; its elements (a repeated element read by its first item):\n" + "\n".join(lines))


def _non_html_text(body: str) -> str | None:
    """§17.1947 — a body that is not HTML, as text the research can read: a JSON document as its field outline, plain
    text (a pipe-delimited file, a CSV) as its first lines. None for HTML. Live (5b4880c0, 2026-11-19): the SEC's own
    submissions JSON (`data.sec.gov/submissions/CIK….json`, the field names three audit lines called UNVERIFIED) and
    FINRA's daily short-sale file (`Date|Symbol|ShortVolume|…`) both loaded and both came back empty -- trafilatura
    extracts HTML only."""
    if is_pdf_text(body):
        return body                                                    # §17.2029 a PDF's text, read whole
    head = body.lstrip()[:1]
    if head == "<":
        return _xml_text(body)                                         # §17.1975 an XML document; HTML stays None
    if body.lstrip().startswith("%PDF"):
        return None
    sample = body[:4000]
    if sample and sum(1 for ch in sample if not ch.isprintable() and ch not in "\r\n\t") > len(sample) // 20:
        return None                                                    # a binary body read as text
    if head in "{[":
        import json as _json
        try:
            doc = _json.loads(body)
        except ValueError:
            return None
        return "JSON document; its fields (a list read by its first item):\n" + "\n".join(_json_outline(doc))
    lines = body.splitlines()
    if not lines:
        return None
    shown = lines[:40]
    return (f"Plain-text file, {len(lines)} lines; the first {len(shown)}:\n" + "\n".join(x[:300] for x in shown))


def _extract_text_and_date(html: str) -> tuple[str, str]:
    """Body text plus the page's declared publication date (§17.1027), in ONE
    worker thread — trafilatura parses the tree once per call, so the metadata
    pass is a second parse; bounded by the same byte cap as the fetch."""
    if (plain := _non_html_text(html)) is not None:                  # §17.1947 a JSON document, a data file
        return plain, ""
    from app.utils.html_extract import extract_text, extract_metadata  # §17.1442 — one parse at a time
    text_out = extract_text(html, output_format="txt", with_metadata=False)
    # §17.1929 — an API reference page's endpoint as its embedded OpenAPI document states it (method, path, parameters,
    # body and response fields): text extraction keeps only the summary line of such a page
    from app.utils.openapi_embedded import SECTION_HEAD, embedded_openapi_text
    api = embedded_openapi_text(html)
    if api:
        text_out = (text_out or "").rstrip() + "\n\n" + SECTION_HEAD + api
    date = ""
    if text_out:
        try:
            md = extract_metadata(html)
            date = str(getattr(md, "date", "") or "") if md else ""
        except Exception:
            date = ""
    return text_out or "", date


#: §17.812 / §17.2645 — the honest summary of a run that collected nothing.
NO_SOURCES_SUMMARY = (
    "No sources were collected for this topic — the web search "
    "returned no usable results (often a transient block/rate-limit "
    "or an over-narrow query). Nothing was ingested. Try again, "
    "broaden the topic, or check the search backend."
)


def _url_mode_text(html: str) -> str:
    """§17.2642 — URL mode's page text, through the same extraction as topic mode."""
    return _extract_text_and_date(html)[0]


def _ingest_lost(stats: dict) -> int:
    """§17.2636 — entries ``ingest_entries`` dropped (no embedding, or the write raised)."""
    return int(stats.get("embed_failed", 0) or 0) + int(stats.get("upsert_failed", 0) or 0)


def _telemetry(state) -> dict:
    """§17.2218 — the state's telemetry record, created on first use (test
    stubs and pre-§17.2218 states carry none)."""
    tel = getattr(state, "telemetry", None)
    if not isinstance(tel, dict) or not isinstance(tel.get("iterations"), list):
        tel = {"stop_reason": None, "iterations": []}
        try:
            state.telemetry = tel
        except AttributeError:  # pragma: no cover - a frozen stub
            pass
    return tel


def _coverage_pct(gaps: dict | None) -> float:
    """§17.1059 — the gap-analysis coverage as a number, never None (model
    JSON may carry the key with a null or a non-numeric value)."""
    try:
        v = (gaps or {}).get("coverage_pct")
        return float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


# §17.2260 — gap follow-up: when gap analysis names no further query while
# coverage is still low, the uncovered facets become the next queries.
_FOLLOWUP_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "cover", "does",
    "do", "for", "from", "how", "in", "into", "is", "it", "its", "of", "on",
    "or", "partial", "people", "the", "their", "them", "these", "this", "those",
    "to", "via", "vs", "what", "when", "where", "which", "while", "who", "why",
    "with", "without", "etc", "e.g", "i.e", "now", "still", "that", "than",
    "then", "there", "they", "should", "would", "could", "will", "about",
    "after", "before", "even", "every", "each", "same", "such", "also", "not",
    "no", "yes", "have", "has", "had", "get", "need", "needed", "using", "use",
})
_FOLLOWUP_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+._/-]*[A-Za-z0-9+]|[A-Za-z0-9]")
_FOLLOWUP_FACET_WORDS = 7
_FOLLOWUP_ANCHOR_WORDS = 2
_GAP_FOLLOWUP_MAX_QUERIES = 8


def _followup_keywords(text: str) -> list[str]:
    """Content tokens of ``text`` in order, case-insensitively deduplicated,
    stopwords and bare numbers dropped."""
    out: list[str] = []
    seen: set[str] = set()
    for tok in _FOLLOWUP_TOKEN_RE.findall(text or ""):
        low = tok.lower()
        if low in _FOLLOWUP_STOPWORDS or low.isdigit() or low in seen:
            continue
        seen.add(low)
        out.append(tok)
    return out


def _facet_key(facet: str) -> str:
    """A facet label without its parenthetical qualifier, lowercased — the gap
    analyzer reports "Usenet alternative (partial: …)" for the outline's
    "Usenet alternative"."""
    return re.sub(r"\s+", " ", re.sub(r"\([^)]*\)", " ", facet or "")).strip(" .:;-").lower()


def _gap_followup_facets(gaps: dict, outline_facets: list, covered_facets) -> list[str]:
    """§17.2260 — the facets a follow-up should search: the analyzer's own
    ``gap_facets`` when it named any, else the outline facets no covered facet
    matches (by label without its parenthetical)."""
    named = [str(f).strip() for f in (gaps.get("gap_facets") or []) if str(f or "").strip()]
    if named:
        return named
    covered = {_facet_key(str(f)) for f in (covered_facets or [])}
    return [
        str(f).strip() for f in (outline_facets or [])
        if str(f or "").strip() and _facet_key(str(f)) not in covered
    ]


def _gap_followup_queries(
    topic: str, facets: list[str], search_history,
) -> list[dict]:
    """§17.2260 — deterministic follow-up queries: each facet's first content
    words plus up to two topic anchor terms (the topic's proper nouns — product
    and project names — absent from the facet), so "semi-private trackers"
    searches as "Prowlarr Sonarr semi-private trackers" rather than bare. A
    query already searched this run (after the recency cue the search step
    adds) is skipped."""
    topic_words = _followup_keywords(topic)
    proper = [w for w in topic_words if w[0].isupper() or any(c.isdigit() for c in w)]
    anchors_pool = proper or topic_words
    history = {str(h).lower() for h in (search_history or ())}
    seen: set[str] = set()
    out: list[dict] = []
    for facet in facets:
        words = _followup_keywords(facet)[:_FOLLOWUP_FACET_WORDS]
        if not words:
            continue
        lower = {w.lower() for w in words}
        anchors = [a for a in anchors_pool if a.lower() not in lower][:_FOLLOWUP_ANCHOR_WORDS]
        query = " ".join(anchors + words)
        key = query.lower()
        if key in seen or key in history or _apply_recency_cue(query).lower() in history:
            continue
        seen.add(key)
        out.append({
            "query": query, "facet": facet, "priority": "high",
            "search_category": "general",
        })
        if len(out) >= _GAP_FOLLOWUP_MAX_QUERIES:
            break
    return out


async def _fetch_and_extract(
    results: list[dict], progress: dict | None = None,
) -> list[dict]:
    """Fetch URLs concurrently, extract clean text via trafilatura.

    Returns [{"url", "content"}] for pages with ≥100 chars extracted.

    §17.831 (plan 8.1) — pass ``progress={}`` to watch the fan-out live: the
    dict is mutated in place (single event loop — plain dict ops, no lock)
    with ``total`` / ``done`` / ``ok`` / ``failed`` / ``last_url`` plus a
    ``failed_reasons`` counter keyed by the `_fetch_url_bounded` failure
    reason (``no_content`` = fetched but nothing extractable). The iteration
    loop drains it into `research_fetch` SSE frames.
    """
    if not results:
        return []

    sem = asyncio.Semaphore(settings.research_fetch_concurrency)
    urls = [r["url"] for r in results if r.get("url")]
    if progress is not None:
        progress.update(
            total=len(urls), done=0, ok=0, failed=0,
            last_url="", failed_reasons={},
        )

    # §17.2105 — failure reasons kept for the all-failed WARNING below (``progress`` is optional).
    batch_reasons: dict[str, int] = {}

    def _tick(url: str, ok: bool, reason: str | None = None) -> None:
        if not ok:
            key = reason or "unknown"
            batch_reasons[key] = batch_reasons.get(key, 0) + 1
        if progress is None:
            return
        progress["done"] += 1
        progress["last_url"] = url
        if ok:
            progress["ok"] += 1
        else:
            progress["failed"] += 1
            if reason:
                progress["failed_reasons"][reason] = (
                    progress["failed_reasons"].get(reason, 0) + 1
                )

    async def _fetch_one(url: str) -> dict | None:
        async with sem:
            try:
                # §17.2217 — a github.com issue / README / file / release is
                # read through the API (its content), not scraped (its chrome).
                # None → not such a URL, or the API failed: fetch it as before.
                gh = await fetch_github_page(url)
                if gh is not None:
                    _tick(url, ok=True)
                    return {"url": url, "content": gh["text"], "date": gh["date"]}
                # §17.612 (audit #6) — route through the §17.93 hardened fetch
                # (SSRF pre/post-redirect host check + streamed research_max_url_bytes
                # cap) instead of a raw client.get whose full body buffered into
                # orchestrator RAM and whose follow_redirects could reach a
                # private/metadata IP. Keep the tighter topic-fetch timeout.
                fail: dict = {}
                html = await _fetch_url_bounded(
                    url, timeout=settings.research_fetch_timeout, failure=fail,
                )
                if not html:
                    _tick(url, ok=False, reason=fail.get("reason", "fetch_error"))
                    return None
                text_out, page_date = await asyncio.to_thread(_extract_text_and_date, html)
                if not text_out or len(text_out) < 100:
                    _tick(url, ok=False, reason="no_content")
                    return None
                _tick(url, ok=True)
                # §17.1027 — the page's own publication date rides along so a
                # consumer can rank fresh material first and SAY how old a
                # source is. "" when the page declares none.
                return {"url": url, "content": text_out, "date": page_date}
            except Exception as e:
                logger.debug("trafilatura_fetch_failed: url=%s error=%s", url, e)
                _tick(url, ok=False, reason="fetch_error")
                return None

    fetched = await asyncio.gather(*[_fetch_one(u) for u in urls])

    pages = [f for f in fetched if f is not None]
    # §17.2105 — one URL's 403/404 is INFO (research_extractors); EVERY source failing is the line the
    # operator should look at: the step goes on with snippets or nothing.
    if urls and not pages:
        logger.warning(
            "fetch_batch_all_failed n=%d statuses=%s", len(urls),
            ",".join(f"{k}:{v}" for k, v in sorted(batch_reasons.items())) or "none",
        )
    return pages


# §17.831 — poll cadence for the fetch-progress drain below. Finer than the
# heartbeat interval so per-URL movement shows within a couple of seconds,
# coarse enough to stay negligible next to network fetches.
_FETCH_PROGRESS_POLL_S = 2


async def _await_extract_with_fetch_progress(
    task: asyncio.Task,
    heartbeat_payload: dict,
    fetch_progress: dict,
    *,
    iteration: int,
    session_id: str | None = None,
) -> AsyncGenerator[str, None]:
    """`_await_with_heartbeat`, plus live `research_fetch` frames (§17.831).

    While ``task`` (the extract stage) runs, watch the shared
    ``fetch_progress`` dict that `_fetch_and_extract` mutates and yield a
    `research_fetch` SSE frame whenever the done-count moved — the event the
    docs promised for years while the name existed only in log lines. Between
    movements, plain heartbeats keep the old cadence so proxies stay open and
    the LLM-distill tail (after all URLs are fetched) behaves exactly as
    before. Caller reads ``task.result()`` afterwards, same contract as
    `_await_with_heartbeat`.
    """
    hb_interval = HEARTBEAT_INTERVAL_SECONDS
    last_done = -1
    since_heartbeat = 0.0
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=_FETCH_PROGRESS_POLL_S)
            if task.done():
                break
            done = fetch_progress.get("done", 0)
            total = fetch_progress.get("total", 0)
            if total and done != last_done:
                last_done = done
                since_heartbeat = 0.0
                yield _sse("research_fetch", {
                    "iteration": iteration,
                    "fetched": done,
                    "total": total,
                    "ok": fetch_progress.get("ok", 0),
                    "failed": fetch_progress.get("failed", 0),
                    "failed_reasons": dict(fetch_progress.get("failed_reasons", {})),
                    "last_url": fetch_progress.get("last_url", ""),
                })
            else:
                since_heartbeat += _FETCH_PROGRESS_POLL_S
                if since_heartbeat >= hb_interval:
                    since_heartbeat = 0.0
                    yield _sse("heartbeat", heartbeat_payload)
        if session_id is not None:
            await _touch_last_activity(session_id)
    finally:
        # §17.854 (audit D1) — cancel the detached extract task if the consumer
        # closed the generator (client disconnect). See _await_with_heartbeat.
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


# =============================================================================
# Prompts (V1 — bump suffix on prompt-level changes)
# =============================================================================

DECOMPOSE_SYSTEM_V1 = """You are a research planner. Decompose the given topic into
keyword-based search engine queries (3-8 words each, NOT natural language questions).

Rules:
- Produce 5-12 distinct facets covering DIFFERENT aspects of the topic (break the topic into as many genuinely distinct sub-topics as it warrants)
- Each query targets DIFFERENT information (no overlap)
- Include the topic's core terms for relevance
- Mix overview queries with specific detail queries
- Simple topics: 3-4 queries. Medium: 5-6. Complex: 7-8.
- search_category must be one of: general, news, science, it

EXAMPLE 1 — Topic: "Redis caching strategies"
{
  "topic_complexity": "medium",
  "facets": ["eviction policies", "cache patterns", "persistence", "cluster scaling", "monitoring"],
  "queries": [
    {"query": "Redis eviction policy LRU LFU comparison", "facet": "eviction policies", "search_category": "it"},
    {"query": "Redis cache aside write through patterns", "facet": "cache patterns", "search_category": "it"},
    {"query": "Redis RDB AOF persistence tradeoffs", "facet": "persistence", "search_category": "it"},
    {"query": "Redis cluster sharding horizontal scaling", "facet": "cluster scaling", "search_category": "it"},
    {"query": "Redis monitoring latency metrics tools", "facet": "monitoring", "search_category": "it"}
  ]
}

OUTPUT FORMAT (strict JSON, no markdown fences):
{
  "topic_complexity": "simple|medium|complex",
  "facets": ["facet1", "facet2", "facet3", "..."],
  "queries": [
    {"query": "keyword search terms", "facet": "which facet this covers", "priority": "high|medium|low", "search_category": "general"}
  ]
}"""

# §17.1954 — the extract call's output cap; scripts/model_ab.py imports it, so the A/B measures this call.
EXTRACT_MAX_TOKENS = 4096

EXTRACT_SYSTEM_V1 = """You are a knowledge extraction engine. Given search results about a topic,
extract atomic, self-contained factual entries and record them by calling the
`record_entries` tool.

Rules:
- Each entry is ONE fact that can be understood without surrounding context
- Be specific: include numbers, names, versions, dates where applicable
- Assign confidence: 1.0 = verified fact, 0.7 = secondary source, 0.4 = opinion/speculation
- Discard noise, opinions, marketing language
- 5-15 entries per batch
- Content must NOT contain escaped quotes or backslashes

Call `record_entries` with an `entries` array; each entry has:
- title: Short descriptive title
- content: Self-contained factual statement. Technically precise.
- tags: comma,separated,tags
- source: the URL the fact came from
- confidence_score: 0.0-1.0 (see the confidence rule above)
- source_type: one of tech_docs|news|community|official_docs|curated
- facet: which facet of the topic this covers

Respond ONLY by calling the tool — do not write a prose answer."""

EXTRACT_PROMPT_V1 = """Extract factual knowledge entries from these search results about: {topic}

Search results:
---
{results}
---

Return ONLY the JSON array."""

GAP_SYSTEM_V1 = """You are a research coverage analyst. Given a topic, its facets, and
the knowledge entries collected so far, identify what's missing.

You may OPTIONALLY request user clarification if — and only if — a specific
ambiguity in the topic is actively blocking good coverage AND a one-sentence
answer from the user would materially change which queries to run next.
Do NOT pause for generic "would you like more detail" questions. Default to
no pause; only set needs_clarification=true when you have a concrete question.

OUTPUT FORMAT (strict JSON, no markdown fences):
{
  "coverage_pct": 75,
  "covered_facets": ["facet1", "facet2"],
  "gap_facets": ["facet3"],
  "gap_queries": [
    {"query": "keyword search terms", "facet": "gap_facet", "priority": "high", "search_category": "general"}
  ],
  "assessment": "One paragraph on what's well covered and what's missing",
  "needs_clarification": false,
  "clarifying_question": ""
}"""

SUMMARY_SYSTEM_V1 = """You are a research summarizer. Given collected knowledge entries,
produce a concise summary organized by facet/theme.

CRITICAL: Summarize ONLY the provided entries. Do NOT add facts, names, numbers,
or claims that are not present in the entries — no outside or recalled knowledge.
If the entries are thin or off-topic, say so plainly rather than filling the gap
from memory. (This prevents the summary from bleeding unrelated training-data
content — e.g. a "kubernetes" run that drifted into a Svelte tutorial.)

Write in clear prose paragraphs. Include key facts, numbers, and specifics
DRAWN FROM THE ENTRIES. Keep it under 500 words. No markdown headers — just
flowing text with topic transitions."""


# §17.662 — after summarizing, decide whether the topic presents the user with a
# real DECISION between distinct viable approaches, and if so lay out the
# options tailored to their needs. The hard rule is ONLY-WHEN-APPLICABLE: a
# straightforward factual / single-answer topic ("what port does postgres use",
# "how does TLS work") has NO options — return has_options=false rather than
# manufacturing false choices. Tone mirrors the §17.654 assist decision nodes:
# suggest a default, framed explicitly as the user's call.
OPTIONS_SYSTEM_V1 = """You help a user turn research into a DECISION. Given a topic (and often a \
"User's goal / needs"), decide whether the user genuinely faces a meaningful CHOICE \
— one where reasonable people would pick differently and it materially changes what \
they do next.

THE TEST for a real decision: the options must lead to MATERIALLY DIFFERENT \
outcomes the operator would actually weigh — different data safety, cost, \
performance, complexity, hardware needs, or what becomes possible later. Different \
ways to do the SAME thing with no real consequence are NOT a decision.

Set has_options=true when there IS such a branch. This covers TWO cases:
1. An explicit comparison the research raises ("firewall" → OPNsense vs pfSense vs \
a Linux box; "store time-series data" → Postgres+Timescale vs InfluxDB vs \
Prometheus).
2. A consequential decision the GOAL forces even if the research reads as \
step-by-step how-to. When the goal is to BUILD or SET UP something, the operator \
often faces key choices the plan should not silently pick — e.g. a home lab: how to \
lay out storage (ZFS vs LVM-thin vs a single disk — differ on redundancy, RAM, \
snapshots), where backups go (on-host vzdump vs a NAS vs offsite/cloud — differ on \
disaster recovery), how media transcoding is handled (CPU vs GPU passthrough). \
Surface the SINGLE most consequential such decision, using the concrete approaches \
the research actually describes as the options.

Set has_options=FALSE when there is no consequential choice: a purely \
factual/single-answer topic ("what port does postgres use", "how does TLS work"); \
a task with one obvious path; OR when the 'alternatives' are interchangeable ways \
to do the same thing with no real consequence — which library function to call \
(os.rename vs pathlib.rename), trivial style choices, or steps that simply all have \
to be done. A decision CHANGES the outcome, not just the syntax. Do NOT invent \
choices to fill the field. When torn, choose false.

When true: name the ONE core decision, then 2-4 options grounded in the research \
(real tools/approaches it mentions). For each: a short label, who/what it best FITS \
(tailored to the "User's goal / needs" when given, else to what the topic implies), \
and its main TRADE-OFF. Then suggest which you'd lean toward — it MUST be one of the \
options you listed — and the ONE main reason, framed as a suggestion the user is \
free to reject ("I'd lean X because Y — but it's your call"). Base the options on \
the research provided; don't add outside facts. Call surface_options exactly once."""

SURFACE_OPTIONS_TOOL = Tool(
    name="surface_options",
    description=(
        "Report whether the researched topic presents the user with a real "
        "decision between distinct viable approaches, and if so lay out the "
        "options tailored to their needs. has_options=false for a straightforward "
        "factual/single-answer topic — do not fabricate choices."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "has_options": {
                "type": "boolean",
                "description": "true ONLY if 2+ meaningfully-distinct viable paths exist.",
            },
            "decision": {
                "type": "string",
                "description": "The ONE core choice the user faces (empty if has_options=false).",
            },
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "description": "Short name for the approach"},
                        "fit": {"type": "string", "description": "Who/what it best suits"},
                        "tradeoff": {"type": "string", "description": "Its main downside/cost"},
                    },
                    "required": ["label", "fit", "tradeoff"],
                },
            },
            "suggested": {
                "type": "string",
                "description": "The label of the option you'd lean toward (must match one above).",
            },
            "why": {"type": "string", "description": "One-line reason for the suggestion."},
        },
        "required": ["has_options"],
    },
)


# Sprint W.6 — native tool-call schemas. The wrapper falls back to
# JSON-coaxing on providers without native tool support, so callers
# always read structured output via resp.tool_calls[0].arguments
# regardless of provider capability.

_QUERY_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "3-8 keyword search terms (NOT a natural-language question)"},
        "facet": {"type": "string", "description": "Which facet of the topic this query covers"},
        "priority": {"type": "string", "enum": ["high", "medium", "low"]},
        "search_category": {"type": "string", "enum": ["general", "news", "science", "it"]},
    },
    "required": ["query", "facet", "search_category"],
}

PLAN_RESEARCH_TOOL = Tool(
    name="plan_research",
    description="Decompose a research topic into facets and search queries.",
    input_schema={
        "type": "object",
        "properties": {
            "topic_complexity": {"type": "string", "enum": ["simple", "medium", "complex"]},
            "facets": {
                "type": "array",
                "items": {"type": "string"},
                "description": "5-12 distinct facets covering different aspects/sub-topics of the topic",
            },
            "queries": {
                "type": "array",
                "items": _QUERY_ITEM_SCHEMA,
                "description": "Searches to run for the topic; each query targets a single facet",
            },
        },
        "required": ["topic_complexity", "facets", "queries"],
    },
)

RECORD_ENTRIES_TOOL = Tool(
    name="record_entries",
    description="Record extracted factual knowledge entries from search results.",
    input_schema={
        "type": "object",
        "properties": {
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "content": {"type": "string", "description": "Self-contained factual statement"},
                        "tags": {"type": "string", "description": "Comma-separated tags"},
                        "source": {"type": "string", "description": "Source URL"},
                        "confidence_score": {"type": "number"},
                        "source_type": {
                            "type": "string",
                            "description": "tech_docs | news | community | official_docs | curated",
                        },
                        "facet": {"type": "string"},
                    },
                    "required": ["title", "content"],
                },
            },
        },
        "required": ["entries"],
    },
)

ASSESS_COVERAGE_TOOL = Tool(
    name="assess_coverage",
    description="Report which facets of the topic are covered, what's missing, and any gap queries to run next.",
    input_schema={
        "type": "object",
        "properties": {
            "coverage_pct": {"type": "integer", "minimum": 0, "maximum": 100},
            "covered_facets": {"type": "array", "items": {"type": "string"}},
            "gap_facets": {"type": "array", "items": {"type": "string"}},
            "gap_queries": {"type": "array", "items": _QUERY_ITEM_SCHEMA},
            "assessment": {"type": "string", "description": "One paragraph on coverage state"},
            "needs_clarification": {"type": "boolean"},
            "clarifying_question": {"type": "string"},
        },
        "required": ["coverage_pct", "covered_facets", "gap_facets"],
    },
)


# =============================================================================
# Decomposition, search, extraction, gap analysis, summary
# =============================================================================

def _recency_directive() -> str:
    """§17.549 — soft recency bias at the SYNTHESIS stage (what the model
    reliably applies): tells it today's date so decompose/extract favor the
    most up-to-date information. Query-side recency is handled deterministically
    by ``_apply_recency_cue`` (the model proved unreliable at adding cues to
    queries). No SearXNG ``time_range`` — older sources aren't hard-filtered."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return (
        f"Today's date is {today}. Prioritize the most up-to-date information: "
        f"prefer current stable versions, recent releases, and recent sources; "
        f"when sources conflict or duplicate, favor the newer one. Treat older "
        f"information as potentially outdated unless it is foundational."
    )


def _sys(prompt: str) -> str:
    """Prepend the §17.549 recency directive to a system prompt.

    §17.2163 — and append the untrusted-content rule: every research prompt
    that carries page text carries it fenced (``_fenced_result``)."""
    from app.modules.untrusted import UNTRUSTED_RULE
    return f"{_recency_directive()}\n\n{prompt}\n\n{UNTRUSTED_RULE}"


def _fenced_result(title: str, url: str, snippet: str) -> str:
    """§17.2163 — one fetched result for an extraction prompt. The URL stays
    outside the fence (the engine chose it); title and page text are the
    page's own words, fenced as untrusted data."""
    from app.modules.untrusted import fence
    return f"URL: {url}\n" + fence(f"Title: {title}\nSnippet: {snippet}", url)


_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")


def _apply_recency_cue(query_text: str) -> str:
    """§17.549 — soft, deterministic recency: append the current year to a
    search query that doesn't already name a year, biasing SearXNG toward fresh
    results without a hard ``time_range`` filter. Gated on
    ``settings.research_recency_query_boost``."""
    if not query_text or not settings.research_recency_query_boost:
        return query_text
    if _YEAR_RE.search(query_text):
        return query_text
    return f"{query_text} {datetime.now(timezone.utc).strftime('%Y')}"


async def _decompose_topic(
    topic: str,
    *,
    role: str = "model_verifier",
    overrides: dict | None = None,
    existing_facets: list | None = None,
    gap_focus: str | None = None,
    session_id: str | None = None,
) -> dict:
    """Decompose topic into queries. Retries once on <2 facets; falls back.

    §17.89 Pattern 3 — dispatch via role= so MODEL_VERIFIER_PROVIDER is honored.
    """
    prompt = f"Decompose this research topic into search queries:\n\nTOPIC: {topic}"
    if existing_facets:
        prompt += f"\n\nAlready covered facets (do NOT repeat): {', '.join(existing_facets)}"
    if gap_focus:
        prompt += f"\n\nFocus specifically on these gaps: {gap_focus}"

    resp = await _bounded_tool_call(
        messages=[
            {"role": "system", "content": _sys(DECOMPOSE_SYSTEM_V1)},
            {"role": "user", "content": prompt},
        ],
        tools=[PLAN_RESEARCH_TOOL],
        role=role, overrides=overrides, temperature=0.4, max_tokens=2048,
        session_id=session_id,
    )
    parsed = read_tool_args(resp)
    if parsed and "queries" in parsed:
        facets = parsed.get("facets", [])
        if len(facets) >= 2:
            return parsed
        logger.info("decomposition_retry: got %d facets, retrying", len(facets))
        retry_prompt = (
            f"Decompose this research topic into search queries:\n\n"
            f"TOPIC: {topic}\n\n"
            f"IMPORTANT: Break into at least 3 distinct subtopics. "
            f"Your previous attempt only produced {len(facets)} facet(s). "
            f"Each facet must cover a DIFFERENT aspect of the topic."
        )
        retry_resp = await _bounded_tool_call(
            messages=[
                {"role": "system", "content": _sys(DECOMPOSE_SYSTEM_V1)},
                {"role": "user", "content": retry_prompt},
            ],
            tools=[PLAN_RESEARCH_TOOL],
            role=role, overrides=overrides, temperature=0.5, max_tokens=2048,
            session_id=session_id,
        )
        retry_parsed = read_tool_args(retry_resp)
        if retry_parsed and "queries" in retry_parsed:
            return retry_parsed

    # §17.1180 — these four queries are CONCATENATION, not decomposition: the
    # model failed twice and this fabricates "<topic> best practices" and
    # friends. That is a reasonable last resort, but nothing downstream could
    # tell it apart from a real decomposition, so a run that had already lost
    # its planner reported its results with the same confidence as one that had
    # not. `degraded` says which, and the reason says why — the same discipline
    # the evidence layer applies to values it cannot source.
    logger.warning(
        "research_decompose_fallback topic=%r — the planner returned no usable "
        "queries twice; using %d concatenated queries and marking the run degraded",
        topic[:120], 4)
    return {
        "topic_complexity": "medium",
        "facets": [topic],
        "degraded": True,
        "degraded_reason": "query decomposition failed; searched the topic verbatim plus three generic variants",
        "queries": [
            {"query": topic, "facet": topic, "priority": "high", "search_category": "general"},
            {"query": f"{topic} best practices", "facet": topic, "priority": "medium", "search_category": "general"},
            {"query": f"{topic} implementation guide", "facet": topic, "priority": "medium", "search_category": "it"},
            {"query": f"{topic} common issues", "facet": topic, "priority": "low", "search_category": "general"},
        ],
    }


async def _search_queries(
    queries: list[dict],
    state: ResearchState,
) -> list[dict]:
    """Run SearXNG searches with URL + case-insensitive query dedup."""
    from app.modules.research_extractors import searxng_search

    def _gate(query_text: str, results: list[dict]) -> list[dict]:
        """§17.837 (plan 8.2 / audit M10) — the §17.729 relevance gate on the
        primary research path. Applied on READ (both cache-hit and fresh
        paths) rather than before the cache write, so cached raw results
        survive valve flips. Default off; flip gated on a golden-eval A/B."""
        if not settings.research_relevance_gate_enabled or not results:
            return results
        kept = relevant_search_results(query_text, results)
        if len(kept) < len(results):
            logger.info(
                "research_relevance_gate: query='%s' kept=%d/%d",
                query_text, len(kept), len(results),
            )
        return kept

    # §17.543 — Phase 1: dedup queries + resolve cache hits sequentially (cheap
    # Redis gets). Each result group is (facet, [result dicts]); facet travels
    # with its results so the concurrent fan-out below stays order-independent.
    cache_groups: list[tuple[str, list[dict]]] = []
    pending: list[dict] = []
    seen_in_batch: set[str] = set()
    for q in queries[:settings.research_max_queries]:
        # §17.549 — soft recency: bias the query toward fresh results, and store
        # it back on q so the Phase-2 fetch + cache key use the same text.
        q["query"] = _apply_recency_cue((q["query"] or "").strip())
        query_text = q["query"]
        query_key = query_text.lower()
        if not query_key or query_key in state.search_history or query_key in seen_in_batch:
            continue
        seen_in_batch.add(query_key)
        cached = await _searxng_cache_get(query_text)
        if cached is not None:
            logger.info("searxng_cache_hit: query=%s results=%d", query_text, len(cached))
            state.search_history.add(query_key)
            cache_groups.append((q.get("facet", ""), _gate(query_text, cached)))
        else:
            pending.append(q)

    # §17.543 — Phase 2: fetch cache-MISS queries concurrently, bounded by a
    # semaphore. The per-query delay is held INSIDE the slot as a cooldown, so
    # the effective request rate stays ~concurrency/delay — politeness to the
    # upstream engines SearXNG fans out to, just no longer a strict serial wait.
    sem = asyncio.Semaphore(settings.research_searxng_concurrency)

    async def _fetch_one(q: dict) -> tuple[str, list[dict]]:
        query_text = (q["query"] or "").strip()
        query_key = query_text.lower()
        async with sem:
            try:
                # §17.2221 — the one SearXNG search (research_extractors.searxng_search):
                # curated engines (§17.503), every answer AND failure recorded for
                # /health, the §17.837 relevance gate, one wide-net retry when
                # nothing relevant survived (§17.712/§17.1435), the outage line
                # (§17.983). This copy used to differ: its fallback fired only on
                # an EMPTY answer, so ten irrelevant hits never reached the wider net.
                sr = await searxng_search(
                    query_text,
                    category=q.get("search_category", "general"),
                    relevance=settings.research_relevance_gate_enabled,
                    max_results=10,
                )
                if sr.error is not None:
                    # §17.812 (audit C5) — a non-200 / failed request is a blocked
                    # backend: flag it so the caller emits the SSE warning.
                    state.search_degraded = True
                if sr.error is not None and not sr.results:
                    # The query stays un-added so a later iteration may retry it.
                    return q.get("facet", ""), []
                # §17.812 (audit C5) — never cache an EMPTY list (a transient
                # block would be served for the whole TTL); cache the RAW answer
                # so the §17.837 gate re-applies on read after a flag flip.
                if sr.raw and sr.results:
                    await _searxng_cache_set(query_text, sr.raw[:10])
                logger.info("searxng_cache_miss: query=%s results=%d", query_text, len(sr.results))
                state.search_history.add(query_key)
                return q.get("facet", ""), sr.results
            except Exception as e:
                # Exception leaves query_key un-added so a later iteration may retry.
                # §17.854 (audit D6) — flag degradation like the non-200 branch.
                logger.warning("research_search_failed: query='%s' error=%s", query_text, describe_exc(e))
                state.search_degraded = True
            finally:
                await asyncio.sleep(settings.research_searxng_delay)
        return q.get("facet", ""), []

    miss_groups = await asyncio.gather(*[_fetch_one(q) for q in pending]) if pending else []

    # §17.543 — Phase 3: dedup URLs sequentially across all groups. Done after
    # the gather (single coroutine) so url_history stays race-free and the
    # winning duplicate is deterministic (cache hits first, then misses).
    all_results: list[dict] = []
    for facet, results in [*cache_groups, *miss_groups]:
        for r in results:
            url = _canonical_url(r.get("url", ""))
            if url and url not in state.url_history:
                state.url_history.add(url)
                all_results.append({
                    "title": r.get("title", ""),
                    "url": url,
                    "content": r.get("content", ""),
                    "facet": facet,
                })

    # §17.802 — depth-scaled cap: shallow stays lean, deeper runs get more breadth.
    return all_results[:settings.research_max_urls_for_depth(state.depth)]


# §17.2294 — a page is the same page whatever tracking tag a link carried. Live 2026-12-11 (ed407e02):
# one iteration fetched the Proxmox admin guide — one very large page — as `pve-admin-guide.html` AND as
# `pve-admin-guide.html?ref=peterszasz.com`, and extracted it twice (hundreds of batches, ~20 minutes).
# `ref`/`source` go only when the value is a domain: GitHub's `contents?ref=refs/heads/main` names a branch.
_TRACKING_PARAMS = frozenset({
    "fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid", "yclid", "mc_cid", "mc_eid", "igshid",
    "_hsenc", "_hsmi", "ref_src", "ref_url", "spm", "si",
})
_REFERRER_PARAMS = frozenset({"ref", "source"})
_DOMAIN_VALUE_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)+$", re.I)


def _canonical_url(url: str) -> str:
    """The URL with tracking parameters and the fragment removed and the host lower-cased; every other
    parameter is kept in order. A URL that does not parse is returned unchanged."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    url = str(url or "").strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.scheme or not parts.netloc:
        return url
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_PARAMS
                    or (k.lower() in _REFERRER_PARAMS and _DOMAIN_VALUE_RE.match(v)))]
    query = parts.query if len(kept) == len(parse_qsl(parts.query, keep_blank_values=True)) else urlencode(kept)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, query, ""))


async def _extract_entries(
    results: list[dict],
    topic: str,
    *,
    role: str = "model_research_extract",
    overrides: dict | None = None,
    session_id: str | None = None,
    fetch_progress: dict | None = None,
) -> list[dict]:
    """Distill search results into knowledge entries.

    Fetches full pages via trafilatura; chunks long pages; snippet fallback.
    §17.89 Pattern 3 — dispatch via role= so MODEL_VERIFIER_PROVIDER is honored.
    §17.831 — ``fetch_progress`` is threaded to `_fetch_and_extract` for the
    live `research_fetch` SSE frames; this function also bumps its
    ``fallback_entries`` counter when the LLM distill falls back to raw
    snippet chunks (`source_type="community"`), so research_complete can
    report how much of the corpus skipped distillation.
    """
    if not results:
        return []

    fetched = await _fetch_and_extract(results, progress=fetch_progress)
    url_to_text: dict[str, str] = {f["url"]: f["content"] for f in fetched}
    if fetched:
        logger.info(
            "research_fetch: %d/%d URLs extracted via trafilatura",
            len(fetched), len(results),
        )
    else:
        # §17.2105 — INFO: `fetch_batch_all_failed` (in _fetch_and_extract) is the WARNING for this case.
        logger.info("research_fetch: trafilatura returned nothing; snippet fallback")

    # §17.113 — classifier-driven distill bypass. URLs that classify_url
    # recognizes as a curated source (SO answer, HF model card, arXiv, GH
    # release/CI/test, Wikipedia, etc.) skip the 7b LLM extract pass:
    # chunks of the fetched body are ingested directly with the classified
    # source_type and §17.104 provenance. Non-curated URLs (and unfetched
    # ones) fall through to the existing LLM batch loop unchanged.
    from app.utils.url_classifier import classify_url, should_distill
    from app.modules.provenance import build_provenance

    all_entries: list[dict] = []
    expanded_results: list[dict] = []
    bypass_url_count = 0
    bypass_entry_count = 0
    for r in results:
        url = r.get("url", "")
        full = url_to_text.get(url)
        classified = classify_url(url)
        is_bypass = (
            classified is not None
            and not should_distill(classified)
            and bool(full)
        )
        if is_bypass:
            bypass_url_count += 1
            for chunk in _chunk_text(full):
                if len(chunk) > 50:
                    all_entries.append({
                        "title": r.get("title", "")[:100],
                        "content": chunk,
                        "tags": "",
                        "source": url,
                        "source_type": classified,
                        "facet": r.get("facet", ""),
                        "provenance": build_provenance(source_ref=url),
                    })
                    bypass_entry_count += 1
        elif full:
            for chunk in _chunk_text(full):
                expanded_results.append({
                    "title": r.get("title", ""),
                    "url": url,
                    "content": chunk,
                    "facet": r.get("facet", ""),
                })
        else:
            expanded_results.append(r)

    if bypass_url_count > 0:
        # §17.291 — `total_urls` is the denominator the operator needs:
        # `bypassed_urls=5` is ambiguous without it (5/5 = broken
        # classifier eligible-everything, vs 5/100 = 5% bypass rate
        # which is normal). `bypassed_entries` is a per-chunk count
        # from the bypass path only; the corresponding total isn't
        # knowable here because the distill loop below hasn't run yet
        # — operators read it in the context of the bypass path.
        logger.info(
            "topic_classifier_bypass: total_urls=%d bypassed_urls=%d "
            "bypassed_entries=%d distill_urls=%d",
            len(results), bypass_url_count, bypass_entry_count,
            len({r.get("url") for r in expanded_results if r.get("url")}),
        )

    batch_size = _EXTRACT_BATCH_FULL_PAGE if fetched else _EXTRACT_BATCH_SNIPPET

    for i in range(0, len(expanded_results), batch_size):
        batch = expanded_results[i:i + batch_size]
        results_text = "\n\n".join(
            _fenced_result(r['title'], r['url'], r['content'][:_EXTRACT_CONTENT_CHARS])
            for r in batch
        )
        resp = await _bounded_tool_call(
            messages=[
                {"role": "system", "content": _sys(EXTRACT_SYSTEM_V1)},
                {"role": "user", "content": EXTRACT_PROMPT_V1.format(topic=topic, results=results_text)},
            ],
            tools=[RECORD_ENTRIES_TOOL],
            role=role, overrides=overrides, temperature=0.1, max_tokens=EXTRACT_MAX_TOKENS,
            session_id=session_id,
        )

        entries: list[dict] = []
        parsed_args = read_tool_args(resp)
        if parsed_args and isinstance(parsed_args.get("entries"), list):
            entries = [e for e in parsed_args["entries"] if isinstance(e, dict)]
            if entries:
                # §17.854 (audit D4) — the model chooses `source` per entry, and
                # _resolve_confidence then TRUSTS that URL's domain (docs.python.org
                # → 0.90). Fetched-page content can instruct the model to attribute
                # a fabricated fact to a high-trust URL that wasn't even in the
                # batch. Pin every source to a URL actually present in this batch:
                # one-URL batch → that URL; otherwise blank it (no domain boost, so
                # the confidence falls back to the model's own claim, not a spoof).
                batch_urls = {r.get("url", "") for r in batch if r.get("url")}
                sole_batch_url = next(iter(batch_urls)) if len(batch_urls) == 1 else ""
                for entry in entries:
                    src_url = entry.get("source", "")
                    if src_url not in batch_urls:
                        src_url = sole_batch_url
                        entry["source"] = src_url
                    if src_url:
                        entry["confidence_score"] = _resolve_confidence(
                            entry.get("confidence_score"), src_url,
                        )
                        # §17.2640 — the distilled entry carries its source like the bypass, raw-fallback
                        # and URL-mode entries do, so ingest writes its rag_entry_provenance row (§17.564
                        # said this path already did; it never had) and /research/verify can see it.
                        entry.setdefault("provenance", build_provenance(source_ref=src_url))
                all_entries.extend(entries)
                logger.info(
                    "extraction_batch: %d entries from batch %d",
                    len(entries), i // batch_size + 1,
                )
            else:
                logger.warning(
                    "extraction_parse_failed: batch=%d raw_len=%d",
                    i // batch_size + 1, len(resp.text),
                )
        elif resp and resp.success:
            # The LLM call succeeded but returned no parseable `entries`
            # tool-call — a tool-calling miss, NOT a transport/LLM failure.
            # Mislabeling this as extraction_llm_failed (with success=True)
            # obscured a real signal: a high rate here means the extractor
            # model is dropping to the non-LLM fallback. (§17.546)
            logger.warning(
                "extraction_no_tool_args: batch=%d (LLM responded but emitted "
                "no parseable `entries` tool-call; batch not extracted)",
                i // batch_size + 1,
            )
        else:
            logger.warning(
                "extraction_llm_failed: batch=%d success=%s error=%s",
                i // batch_size + 1,
                resp.success if resp else False,
                resp.error if resp else "no-resp",
            )

        if not entries and not settings.research_ingest_raw_on_extract_failure:
            # §17.2216 — a failed extract is not a reason to ingest the page
            # UNREAD: the raw chunk is whatever trafilatura kept (GitHub's
            # "You signed in with another tab…" chrome, forum timestamps) and
            # it landed in the KB as a 0.60-confidence `community` fact.
            # Count it; never ingest it.
            dropped = sum(1 for r in batch if len(r.get("content", "")) > 50)
            logger.warning(
                "extraction_failed_dropped: batch=%d chunks=%d urls=%s",
                i // batch_size + 1, dropped,
                sorted({r.get("url", "") for r in batch})[:5],
            )
            if fetch_progress is not None:
                fetch_progress["extract_failed_batches"] = (
                    fetch_progress.get("extract_failed_batches", 0) + 1
                )
                fetch_progress["extract_dropped_chunks"] = (
                    fetch_progress.get("extract_dropped_chunks", 0) + dropped
                )
        elif not entries:
            for r in batch:
                content = r.get("content", "")
                if len(content) > 50:
                    all_entries.append({
                        "title": r.get("title", "")[:100],
                        "content": content,
                        "tags": "",
                        "source": r.get("url", ""),
                        "confidence_score": _score_source(r.get("url", "")),
                        "source_type": "community",
                        "facet": r.get("facet", ""),
                        # §17.564 — provenance on the topic extraction-fallback
                        # path (the LLM-success path above already sets it).
                        "provenance": build_provenance(source_ref=r.get("url", "")),
                    })
                    logger.info("extraction_fallback: url='%s'", r.get("url", ""))
                    # §17.831 — count raw-chunk fallbacks for research_complete.
                    if fetch_progress is not None:
                        fetch_progress["fallback_entries"] = (
                            fetch_progress.get("fallback_entries", 0) + 1
                        )

    return all_entries


async def _analyze_gaps(
    state: ResearchState,
    *,
    role: str = "model_verifier",
    overrides: dict | None = None,
    session_id: str | None = None,
) -> dict:
    """Analyze coverage gaps. Retries once on parse failure.

    Item 7 — On parse failure, return ``coverage_pct=0`` with an explicit
    ``reason="gap_analysis_failed"``. The convergence check in
    ``_execute_iteration_loop`` must NOT treat this as 100% coverage; a
    failed gap analysis should not silently terminate the run early.

    Item 10 — Sample the last 30 entries directly (``[-30:]``), not
    ``[-50:][:30]`` which drops entries ``-50..-31`` before re-slicing.
    """
    entry_summaries = [
        f"[{e.get('facet', '?')}] {e.get('title', '')}: {e.get('content', '')[:100]}"
        for e in state.all_entries[-30:]
    ]

    prompt = (
        f"Topic: {state.topic}\n"
        f"Expected facets: {', '.join(state.outline_facets)}\n"
        f"Entries collected: {len(state.all_entries)}\n"
        f"Iterations completed: {state.iteration}\n\n"
        f"Sample entries:\n" + _fence("\n".join(entry_summaries), "facts extracted from fetched pages")
    )

    for attempt in range(2):
        resp = await _bounded_tool_call(
            messages=[
                {"role": "system", "content": _sys(GAP_SYSTEM_V1)},
                {"role": "user", "content": prompt},
            ],
            tools=[ASSESS_COVERAGE_TOOL],
            role=role, overrides=overrides, temperature=0.3, max_tokens=2048,
            session_id=session_id,
        )
        parsed = read_tool_args(resp)
        if parsed:
            return parsed
        if attempt == 0:
            logger.info("gap_analysis_retry: attempt 1 failed, retrying")

    logger.warning(
        "gap_analysis_failed: topic=%s iter=%s entries=%d — "
        "returning coverage_pct=0 so convergence does not trip",
        state.topic, state.iteration, len(state.all_entries),
    )
    return {
        "coverage_pct": 0,
        "covered_facets": sorted(state.covered_facets),
        "gap_facets": [f for f in state.outline_facets if f not in state.covered_facets],
        "gap_queries": [],
        "assessment": "Gap analysis failed to parse; continuing iteration.",
        "reason": "gap_analysis_failed",
    }


# §17.169 — per-LLM-call timeout for the research path. Each individual
# model_router.tool_call inside _extract_entries / _analyze_gaps /
# _decompose_topic / URL-mode + PDF-mode extract has model_router's
# 30-min local_timeout HTTP ceiling but no shorter client-side bound.
# A single hung call stalled the whole iteration for the full 30 min
# (§17.166 caught the summary half; this catches everything else).
# 300 s (5 min) is 5× the summary cap and well under the HTTP ceiling.
# On timeout the helpers return a synthetic failed ModelResponse so the
# callers' existing fallback paths (chunk-based ingest, retry, etc.)
# fire automatically without per-call-site special-casing.
_RESEARCH_LLM_TIMEOUT_S = 300


async def _bounded_tool_call(
    *, session_id: str | None = None, **kwargs,
) -> ModelResponse:
    """§17.169 — timeout-bounded wrapper around model_router.tool_call.

    Returns a synthetic failed ModelResponse on timeout so callers'
    existing success=False fallback branches handle it cleanly.

    §17.208 — when ``session_id`` is provided and the underlying call
    returns ``success=True``, tickles ``research_sessions.last_activity_at``
    so the §17.85 reaper sees per-LLM-call forward progress during
    multi-batch topic-mode iterations. Gated on ``resp.success`` so the
    §17.169 synthetic-failure response does NOT count as progress —
    preserves §17.167's "wedged calls let the reaper kill the session"
    invariant. The touch is fail-soft inside ``_touch_last_activity``.
    """
    try:
        resp = await asyncio.wait_for(
            model_router.tool_call(**kwargs),
            timeout=_RESEARCH_LLM_TIMEOUT_S,
        )
        if session_id is not None and resp.success:
            await _touch_last_activity(session_id)
        return resp
    except asyncio.TimeoutError:
        logger.warning(
            "research_llm_timeout: kind=tool_call role=%s timeout_s=%d",
            kwargs.get("role") or kwargs.get("model"),
            _RESEARCH_LLM_TIMEOUT_S,
        )
        return ModelResponse(
            model="<timeout>",
            success=False,
            error=f"research_llm_timeout after {_RESEARCH_LLM_TIMEOUT_S}s",
            provider="<timeout>",
        )


# §17.166 — summary prompt budget. Pre-fix the prompt concatenated up
# to 60 entries verbatim, which on content-heavy Wikipedia pages
# (Software_design_pattern, etc.) easily blew past qwen2.5:7b's 4K
# context. Ollama's behavior on context overflow can be to hang
# indefinitely rather than error cleanly; combined with the
# 30-min local_timeout this turned every overflowed summary into a
# 30-min stall, blocking subsequent ingests via the single-running-
# session guard. Hard cap at ~6 KB total prompt body keeps us well
# under context with overhead for the system prompt + topic header.
_SUMMARY_PROMPT_BUDGET_CHARS = 6000
# Per-call timeout (seconds). qwen2.5:7b on this host produces ~2 KB
# summaries from a 6 KB prompt in 15-45 s. 120 s gives 2-8× margin
# without letting a wedged Ollama hold the session running for the
# full 30-min HTTP local_timeout.
_SUMMARY_PROMPT_TIMEOUT_S = 120
# §17.559 — output budget for the summary generation. Was 2048; the cloud
# default model_verifier (qwen3.5:397b-cloud) is a THINKING model that spends
# num_predict on reasoning before emitting content, so 2048 returned
# success=True + EMPTY text on some topics (score_research.py §17.558 caught
# `analog-filters` empty 2/2 runs). 8192 gives the reasoning room to still
# leave a real summary; paired with retry-on-empty below. See the
# "thinking model empty content" issue.
_SUMMARY_MAX_TOKENS = 8192


# §17.445 (Phase A / A2) — research summaries were an UN-ATTRIBUTED synthesis:
# per-entry source URLs live in state.all_entries but were stripped before the
# summarizer and absent from the complete payload. These helpers surface them as
# post-hoc citation (the SOTA-preferred attribution for synthesis tasks) without
# touching summary generation.
_MAX_SOURCES_RENDERED = 15


def _build_sources_list(state: "ResearchState") -> list[dict]:
    """Deduped, confidence-ranked source list from collected entries.

    Returns ``[{"url", "source_type", "confidence_score"}]`` best-first; one
    row per distinct URL (keeps the highest-confidence occurrence).
    """
    by_url: dict[str, dict] = {}
    for e in state.all_entries:
        url = (e.get("source") or "").strip()
        if not url:
            continue
        conf = e.get("confidence_score")
        conf = float(conf) if isinstance(conf, (int, float)) else 0.0
        existing = by_url.get(url)
        if existing is None or conf > existing["confidence_score"]:
            by_url[url] = {
                "url": url,
                "source_type": e.get("source_type") or "unknown",
                "confidence_score": round(conf, 2),
            }
    return sorted(
        by_url.values(), key=lambda s: s["confidence_score"], reverse=True
    )


def _attach_sources_block(
    summary: str, state: "ResearchState", cite_sources: list[dict] | None = None,
) -> str:
    """Append a deterministic ``**Sources**`` markdown block to a summary.

    §17.833 (plan 8.3 / audit M8) — when ``cite_sources`` is given (the
    cite-aware path), the block is rendered FROM that list, numbered to match
    the inline ``[n]`` markers exactly: ``[3]`` in the text is line ``3.`` in
    the block, guaranteed, because they are the same list in the same order.
    Pre-§17.833 the block came from `_build_sources_list` (different content
    filter, different cap, both confidence-sorted independently) so ``[3]``
    could cite a different URL than bullet 3. Sources the model could NOT
    cite (not in the numbered list) still appear, unnumbered, below the
    numbered ones. Default path (no cite_sources) is byte-unchanged.
    """
    srcs = _build_sources_list(state)
    if cite_sources:
        cited_lines = "\n".join(
            f"{i}. {s['url']} ({s['source_type']}, confidence "
            f"{s['confidence_score']:.2f})"
            for i, s in enumerate(cite_sources, start=1)
        )
        cited_urls = {s["url"] for s in cite_sources}
        extras = [s for s in srcs if s["url"] not in cited_urls]
        shown_extras = extras[:max(0, _MAX_SOURCES_RENDERED - len(cite_sources))]
        extra_lines = "".join(
            f"\n- {s['url']} ({s['source_type']}, confidence "
            f"{s['confidence_score']:.2f})"
            for s in shown_extras
        )
        more = (
            f"\n…and {len(extras) - len(shown_extras)} more."
            if len(extras) > len(shown_extras) else ""
        )
        total = len(cited_urls | {s["url"] for s in srcs})
        return (
            f"{summary}\n\n**Sources** ({total}; numbered = citeable as [n])"
            f":\n{cited_lines}{extra_lines}{more}"
        )
    if not srcs:
        return summary
    shown = srcs[:_MAX_SOURCES_RENDERED]
    lines = "\n".join(
        f"- {s['url']} ({s['source_type']}, confidence {s['confidence_score']:.2f})"
        for s in shown
    )
    more = (
        f"\n…and {len(srcs) - len(shown)} more."
        if len(srcs) > len(shown) else ""
    )
    return f"{summary}\n\n**Sources** ({len(srcs)}):\n{lines}{more}"


# §17.799 — cite-aware summary. When citation_faithfulness_check_enabled is on,
# the summary is generated over NUMBERED sources with a prompt that asks for
# inline [n] markers, then scored per-citation (does source [n] actually support
# the sentence it's attached to?). Default path (flag off) is byte-unchanged.
# Bounded so the numbered body fits the summary prompt budget and the model can
# realistically cite each source.
# §17.1663 — live (research ce31a443, 2026-10-19, "where to sign up for indexers…"): 756 facts were extracted, among them
# "NZB Finder … open registration, no invite … $15 per year", "NZB Geek has open registration", "NinjaCentral opens
# registration a few times per year" -- and the summary said "the collected sources do not document current registration
# status". It was handed 10 sources ranked by SOURCE TYPE (official docs 1.00 beat the review sites' 0.70 every time),
# ONE fact per URL, 500 chars each, under a 6,000-char budget. Now: every distinct fact of a URL, ranked by confidence
# weighted by how many facts the source carries, more of them, under the cite path's own budget.
_CITE_SUMMARY_MAX_SOURCES = 16
_CITE_SUMMARY_SRC_CHARS = 1000
_CITE_SUMMARY_BUDGET_CHARS = 16_500
#: a source's weight counts its facts up to this many (one page restating a point 40 times is not 40 sources)
_CITE_SUMMARY_FACTS_CAP = 8
_CITE_SUMMARY_SYSTEM = (
    "You are a research summarizer. Write a concise, well-structured summary of "
    "the NUMBERED sources provided. After each sentence, cite the source "
    "number(s) that support it in square brackets, e.g. 'Vectors are normalized "
    "[2].' Cite ONLY sources that actually support the sentence — never invent a "
    "citation or cite a number not in the list. Base every statement on the "
    "sources; do not add outside knowledge."
)


def _build_numbered_summary_sources(state: "ResearchState") -> list[dict]:
    """Ordered, confidence-ranked, deduped-by-URL sources WITH content, for
    cite-aware summary generation + scoring. The list index defines the ``[n]``
    numbering (source ``[1]`` == ``result[0]``); ``text`` is the citeable content.
    """
    by_url: dict[str, dict] = {}
    for e in state.all_entries:
        url = (e.get("source") or "").strip()
        content = (e.get("content") or "").strip()
        if not url or not content:
            continue
        conf = e.get("confidence_score")
        conf = float(conf) if isinstance(conf, (int, float)) else 0.0
        cur = by_url.setdefault(url, {"url": url, "source_type": e.get("source_type") or "unknown",
                                      "confidence_score": 0.0, "facts": []})
        if conf > cur["confidence_score"]:
            cur["confidence_score"] = round(conf, 2)
            cur["source_type"] = e.get("source_type") or cur["source_type"]
        if content not in cur["facts"]:
            cur["facts"].append(content)                 # §17.1663 — every distinct fact the page gave, not one
    for src in by_url.values():
        text, kept = "", 0
        for fact in src["facts"]:
            piece = (" " if text else "") + fact
            if len(text) + len(piece) > _CITE_SUMMARY_SRC_CHARS:
                break
            text += piece
            kept += 1
        src["text"] = text or src["facts"][0][:_CITE_SUMMARY_SRC_CHARS]
        src["weight"] = src["confidence_score"] * min(len(src["facts"]), _CITE_SUMMARY_FACTS_CAP)
    ranked = sorted(by_url.values(), key=lambda s: (s["weight"], s["confidence_score"]), reverse=True)
    return [{k: v for k, v in s.items() if k not in ("facts", "weight")} for s in ranked[:_CITE_SUMMARY_MAX_SOURCES]]


def _build_cite_summary_prompt_body(sources: list[dict]) -> str:
    """Render numbered sources as ``[1] <text>`` blocks under the char budget."""
    out: list[str] = []
    used = 0
    for i, s in enumerate(sources, start=1):
        line = f"[{i}] " + _fence(s['text'], s.get('url') or f"source {i}")   # §17.2163
        if used + len(line) + 2 > _CITE_SUMMARY_BUDGET_CHARS:          # §17.1663 — the cite path's own budget
            break
        out.append(line)
        used += len(line) + 2
    return "\n\n".join(out)


async def _maybe_score_citation_faithfulness(
    summary_text: str, sources: list[dict], overrides: dict | None,
) -> dict | None:
    """§17.799 — gate + run the per-citation attribution check on the cite-aware
    summary. Default-off, fail-soft (→ None on disable/no-sources/error)."""
    if not settings.citation_faithfulness_check_enabled or not sources:
        return None
    try:
        from app.modules.citation_faithfulness import score_citation_faithfulness
        return await score_citation_faithfulness(
            summary_text,
            [s.get("text", "") for s in sources],  # 1-indexed to match the [n] prompt
            role=settings.citation_faithfulness_model_role,
            overrides=overrides,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("citation_faithfulness_wire_error: %s", exc)
        return None


async def _maybe_score_faithfulness(
    summary_text: str, state: "ResearchState", overrides: dict | None,
) -> dict | None:
    """§17.448 (B1) — gate + run the faithfulness check. Default-off, fail-soft."""
    if not settings.faithfulness_check_enabled or not state.all_entries:
        return None
    try:
        from app.modules.faithfulness import score_faithfulness
        return await score_faithfulness(
            summary_text,
            _build_summary_prompt_body(state),  # the same source content the summary was built from
            role=settings.faithfulness_model_role,
            overrides=overrides,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("faithfulness_wire_error: %s", exc)
        return None


async def _maybe_cove_revise(
    summary_text: str, state: "ResearchState", overrides: dict | None,
) -> str:
    """§17.452 (CoVe) — gate + run the revision pass. Default-off, fail-soft;
    returns the revised summary, or the original unchanged on disable/error."""
    if not settings.cove_check_enabled or not state.all_entries:
        return summary_text
    try:
        from app.modules.cove import cove_revise
        result = await cove_revise(
            summary_text,
            _build_summary_prompt_body(state),
            role=settings.cove_model_role,
            overrides=overrides,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("cove_wire_error: %s", exc)
        return summary_text
    if result and result.get("revised"):
        state.cove = {"changed": bool(result.get("changed")),
                      "questions": len(result.get("questions") or [])}
        return result["revised"]
    return summary_text


def _finalize_summary_text(
    summary_text: str, state: "ResearchState",
    cite_sources: list[dict] | None = None,
) -> str:
    """Attach the Sources block (A2) + CoVe (C) + faithfulness (B1) notes.

    §17.833 — ``cite_sources`` threads the cite-aware numbered list through to
    `_attach_sources_block` so the rendered block matches the inline [n]s.
    """
    out = _attach_sources_block(summary_text, state, cite_sources=cite_sources)
    c = getattr(state, "cove", None)
    if c and c.get("changed"):
        out += (
            f"\n\n_Chain-of-Verification: revised after {c['questions']} "
            "verification checks against the sources._"
        )
    f = getattr(state, "faithfulness", None)
    if f:
        out += (
            f"\n\n_Faithfulness: {f['score']:.2f} — "
            f"{f['supported']}/{f['total']} summary claims grounded in the collected sources._"
        )
    cf = getattr(state, "citation_faithfulness", None)
    if cf:
        out += (
            f"\n\n_Citation faithfulness: {cf['score']:.2f} — "
            f"{cf['supported']}/{cf['total']} inline citations supported by their cited source"
            + (f" ({cf['dangling']} dangling)" if cf.get("dangling") else "")
            + "._"
        )
    return out


def _build_summary_prompt_body(state: "ResearchState") -> str:
    """Pack as many ``[facet] content`` lines as fit under the char budget.

    Trims by char count (a coarse-but-safe proxy for token count) instead
    of by entry count. A 60-entry cap on content-rich pages overflows the
    model context; this version stops adding entries when the running body
    would push past the budget. Returns the concatenated body (without
    the topic / entry-count header — caller prepends those).
    """
    out: list[str] = []
    used = 0
    for e in state.all_entries:
        line = f"[{e.get('facet', '?')}] {e.get('content', '')}"
        if used + len(line) + 1 > _SUMMARY_PROMPT_BUDGET_CHARS:
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


async def _generate_options(
    state: ResearchState,
    summary_text: str,
    *,
    overrides: dict | None = None,
    context: str | None = None,
) -> dict | None:
    """§17.662 — surface user-tailored decision options from the research, but
    ONLY when the topic is decision-shaped. Returns a normalized dict
    ``{decision, options:[{label,fit,tradeoff}], suggested, why}`` or ``None``
    (not applicable / disabled / error). Fail-soft: never raises, never blocks
    finalize. Requires ≥2 distinct options — a single 'choice' is not a branch.

    §17.664 — ``context`` (the user's goal/brief, when known) is threaded into
    the prompt so the ``fit`` lines and the suggestion are tailored to *their*
    needs, not just the bare topic. The DAG-job path (§17.663) passes the brief
    description here."""
    if not settings.research_options_enabled:
        return None
    role = settings.research_options_model_role or "model_general"
    facets = ", ".join(
        sorted({str(e.get("facet", "")) for e in state.all_entries if e.get("facet")})[:12]
    )
    ctx_line = ""
    if context and context.strip():
        ctx_line = f"User's goal / needs: {context.strip()[:600]}\n"
    prompt = (
        f"Topic: {state.topic}\n"
        f"{ctx_line}"
        f"Facets covered: {facets}\n\n"
        f"Research summary:\n{summary_text[:4000]}\n\n"
        "Call surface_options."
    )
    try:
        resp = await _bounded_tool_call(
            messages=[
                {"role": "system", "content": _sys(OPTIONS_SYSTEM_V1)},
                {"role": "user", "content": prompt},
            ],
            tools=[SURFACE_OPTIONS_TOOL],
            role=role, overrides=overrides, temperature=0.3, max_tokens=1536,
        )
    except Exception as exc:  # never block finalize on the options step
        logger.warning("research_options_failed: topic=%s err=%s", state.topic, exc)
        return None
    parsed = read_tool_args(resp)
    if not parsed or not parsed.get("has_options"):
        return None
    opts = [
        {
            "label": str(o.get("label", "")).strip(),
            "fit": str(o.get("fit", "")).strip(),
            "tradeoff": str(o.get("tradeoff", "")).strip(),
        }
        for o in (parsed.get("options") or [])
        if isinstance(o, dict) and str(o.get("label", "")).strip()
    ][: max(2, int(settings.research_options_max))]
    if len(opts) < 2:  # a real branch needs at least two distinct paths
        return None
    # §17.664 — a suggestion must name one of the listed options; otherwise the
    # "I'd lean X" render would point at an option that isn't shown. Drop it.
    labels = {o["label"] for o in opts}
    suggested = str(parsed.get("suggested", "")).strip()
    if suggested not in labels:
        suggested = ""
    return {
        "decision": str(parsed.get("decision", "")).strip(),
        "options": opts,
        "suggested": suggested,
        "why": str(parsed.get("why", "")).strip() if suggested else "",
    }


def _render_options_block(data: dict) -> str:
    """§17.662 — the '🔀 Your options' section appended to a research summary."""
    decision = (data.get("decision") or "").strip() or "Which approach fits you best?"
    lines = ["", "---", "", f"### 🔀 Your options — {decision}", ""]
    for o in data.get("options") or []:
        lines.append(
            f"- **{o.get('label', '')}** — fits: {o.get('fit', '')} "
            f"_Trade-off:_ {o.get('tradeoff', '')}"
        )
    suggested = (data.get("suggested") or "").strip()
    if suggested:
        why = (data.get("why") or "").strip()
        tail = f" because {why}" if why else ""
        lines += ["", f"_I'd lean **{suggested}**{tail} — but it's your call._"]
    return "\n".join(lines)


def _citation_regen_prompt(prompt: str, cf: dict) -> str:
    """§17.2220 — the original cite-aware prompt plus the citations the judge
    found unsupported, so the second draft knows what to fix."""
    lines = []
    for u in (cf.get("unsupported_citations") or [])[:10]:
        tag = "a source number not in the list" if u.get("dangling") else f"source [{u.get('source_id')}]"
        lines.append(f"- \"{(u.get('claim') or '')[:200]}\" cited {tag}, which does not support it")
    return (
        prompt
        + "\n\nA previous draft of this summary cited sources that do not support "
        "the sentence they were attached to:\n" + "\n".join(lines)
        + "\n\nWrite the summary again. Cite a source only for what that numbered "
        "source itself says; drop a sentence no source supports."
    )


async def _maybe_regenerate_low_citation_summary(
    summary_text: str,
    state: ResearchState,
    cite_sources: list[dict],
    *,
    prompt: str,
    system: str,
    role: str,
    overrides: dict | None,
) -> str:
    """§17.2220 — ONE bounded regeneration when the citation-faithfulness score
    is below ``research_citation_regen_below`` (0 = off). Live 2026-12-05 a run
    delivered 0.60 — four in ten citations unsupported — and nothing acted on
    it. The second draft is re-scored and kept only when it scores HIGHER; any
    failure (timeout, dead model, empty text, no score) keeps the first draft.
    The outcome lands in ``state.telemetry["summary"]``."""
    threshold = settings.research_citation_regen_below
    cf = state.citation_faithfulness
    if threshold <= 0 or not cf or not isinstance(cf.get("score"), (int, float)):
        return summary_text
    first = float(cf["score"])
    if first >= threshold:
        return summary_text
    record: dict = {"citation_regen": True, "first_score": first, "kept": "first"}
    _telemetry(state)["summary"] = record
    try:
        resp = await asyncio.wait_for(
            model_router.generate(
                _citation_regen_prompt(prompt, cf), role=role, overrides=overrides,
                system=system, temperature=0.2, max_tokens=_SUMMARY_MAX_TOKENS,
            ),
            timeout=_SUMMARY_PROMPT_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        record["error"] = "timeout"
        logger.warning("citation_regen_timeout: topic=%s first=%.2f", state.topic, first)
        return summary_text
    second_text = strip_think_tags(resp.text or "") if resp.success else ""
    if not second_text:
        record["error"] = "empty" if resp.success else "llm_failed"
        return summary_text
    second = await _maybe_score_citation_faithfulness(second_text, cite_sources, overrides)
    second_score = second.get("score") if second else None
    record["second_score"] = second_score
    logger.info(
        "citation_regen: topic=%s first=%.2f second=%s threshold=%.2f",
        state.topic, first, second_score, threshold,
    )
    if second and isinstance(second_score, (int, float)) and second_score > first:
        state.citation_faithfulness = second
        record["kept"] = "second"
        return second_text
    return summary_text


async def _generate_summary(
    state: ResearchState,
    *,
    role: str = "model_verifier",
    overrides: dict | None = None,
) -> str:
    """Generate human-readable summary of all collected research.

    §17.89 Pattern 3 — dispatch via role= so MODEL_VERIFIER_PROVIDER is honored.
    §17.166 — char-budgeted prompt + per-call timeout, so the LLM call path
    always reaches finalize_session within bounded wall time.
    §17.831 (plan 8.1) — the fallback now SAYS why (timeout vs failed model
    vs empty content) both in the stub text and in ``state.summary_fallback``
    (→ research_complete). §17.166 originally made them indistinguishable on
    purpose; the audit reversed that call — "model dead" and "model slow"
    have different operator fixes.
    """
    if not state.all_entries:
        # §17.812 (audit C5) / §17.2645 — never ask the model to "summarize" ZERO entries: an unconstrained
        # summary prompt over an empty corpus hallucinates (training-data recall presented as research findings —
        # the documented "kubernetes → Svelte tutorial" bleed). The guard sat in run_research only, so a resumed
        # session that collected nothing was summarized anyway; here it covers every caller.
        logger.info("summary_skipped_no_entries: topic=%s", state.topic)
        return NO_SOURCES_SUMMARY
    # §17.799 — cite-aware mode: generate over NUMBERED sources with a prompt that
    # asks for inline [n] markers, so the per-citation check below has citations to
    # score. Falls back to the normal un-attributed summary if there are no usable
    # numbered sources. Flag off → default path, byte-unchanged.
    cite_sources: list[dict] = (
        _build_numbered_summary_sources(state)
        if settings.citation_faithfulness_check_enabled else []
    )
    cite_mode = bool(cite_sources)
    if cite_mode:
        system = _CITE_SUMMARY_SYSTEM
        prompt = (
            f"Summarize the research collected on: {state.topic}\n\n"
            f"Numbered sources ({len(cite_sources)}):\n\n"
            + _build_cite_summary_prompt_body(cite_sources)
        )
    else:
        system = SUMMARY_SYSTEM_V1
        prompt = (
            f"Summarize the research collected on: {state.topic}\n\n"
            f"Total entries: {len(state.all_entries)}\n\n"
            + _fence(_build_summary_prompt_body(state), "facts extracted from fetched pages")   # §17.2163
        )

    def _fallback(reason: str, detail: str) -> str:
        # §17.831 — stamp the machine-readable reason for research_complete
        # and say it in the stub so a reader of just the summary knows too.
        state.summary_fallback = reason
        return _attach_sources_block(
            f"Research collected {len(state.all_entries)} entries on "
            f"'{state.topic}'. (Full summary unavailable: {detail}.)",
            state,
        )

    # §17.559 — retry-on-empty. A thinking model can return success=True with
    # EMPTY content (budget spent on reasoning); one extra draw usually lands a
    # real summary. Timeout and genuine success=False fall back immediately (no
    # retry) — preserving the §17.166 fallback contract. Only the empty-success
    # case retries.
    summary_text = ""
    for attempt in range(2):
        try:
            resp = await asyncio.wait_for(
                model_router.generate(
                    prompt, role=role, overrides=overrides, system=system,
                    temperature=0.3, max_tokens=_SUMMARY_MAX_TOKENS,
                ),
                timeout=_SUMMARY_PROMPT_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "summary_timeout: topic=%s entries=%d budget_s=%d — falling back",
                state.topic, len(state.all_entries), _SUMMARY_PROMPT_TIMEOUT_S,
            )
            return _fallback(
                "summary_timeout",
                f"the summary model timed out after {_SUMMARY_PROMPT_TIMEOUT_S}s",
            )
        if not resp.success:
            return _fallback(
                "summary_llm_failed",
                f"the summary model call failed ({resp.error or 'no error detail'})",
            )
        # §17.1642 — the reasoning of a thinking model whose template opened the block is not the summary
        summary_text = strip_think_tags(resp.text or "")
        if summary_text:
            break
        logger.warning(
            "summary_empty_content: topic=%s attempt=%d max_tokens=%d — %s",
            state.topic, attempt, _SUMMARY_MAX_TOKENS,
            "retrying" if attempt == 0 else "falling back",
        )

    if not summary_text:
        return _fallback(
            "summary_empty",
            "the summary model returned empty content twice "
            "(likely a thinking model spending its token budget on reasoning)",
        )

    # §17.452 (Phase C / CoVe) — revise the summary against the sources FIRST,
    # so the faithfulness score below reflects the revised text (default-off).
    summary_text = await _maybe_cove_revise(summary_text, state, overrides)
    # §17.448 (Phase B / B1) — score the (possibly revised) summary against
    # the collected sources (default-off, fail-soft → None when disabled).
    state.faithfulness = await _maybe_score_faithfulness(
        summary_text, state, overrides,
    )
    # §17.799 — per-citation ATTRIBUTION score of the cite-aware summary against
    # the SPECIFIC source each [n] cites (default-off; None in the normal path
    # since it carries no citations). Scored on the delivered (post-CoVe) text.
    if cite_mode:
        state.citation_faithfulness = await _maybe_score_citation_faithfulness(
            summary_text, cite_sources, overrides,
        )
        _first_draft = summary_text
        summary_text = await _maybe_regenerate_low_citation_summary(
            summary_text, state, cite_sources,
            prompt=prompt, system=system, role=role, overrides=overrides,
        )
        if summary_text is not _first_draft:
            # §17.2638 — the regenerated draft is the one delivered: the CoVe note described a revision of
            # the discarded draft (this one was never CoVe-revised, and revising it now would unpin the
            # citation score just computed), and the B1 score was computed on the discarded draft.
            state.cove = None
            state.faithfulness = await _maybe_score_faithfulness(summary_text, state, overrides)
        # §17.2293 — the delivered draft's citation score is kept with the session. It rode only the
        # research_complete stream: the 2026-12-08 ZFS run (c4432f87) was scored, and afterwards nothing
        # said whether 0.7 regeneration had been due — no score was stored, only a regen record when one ran.
        _cf = state.citation_faithfulness
        if isinstance(_cf, dict):
            _telemetry(state)["citation"] = {
                k: _cf.get(k) for k in
                ("score", "supported", "total", "cited", "dangling", "unverified", "computed")
            }
    # §17.833 — record the numbered list (sans bulky text) for the payload and
    # pass it through so the rendered Sources block matches the inline [n]s.
    if cite_mode:
        state.cited_sources = [
            {k: s[k] for k in ("url", "source_type", "confidence_score")}
            for s in cite_sources
        ]
    finalized = _finalize_summary_text(
        summary_text, state, cite_sources=cite_sources if cite_mode else None,
    )
    # §17.662 — branch out into user-tailored options when the topic is
    # decision-shaped (only-when-applicable → None for factual topics). Appended
    # AFTER the sources/notes so the factual summary stays clean above the choices.
    state.options = await _generate_options(state, summary_text, overrides=overrides)
    if state.options:
        finalized += "\n" + _render_options_block(state.options)
    return finalized


# =============================================================================
# Canonical research_complete payload (#141)
# =============================================================================

def _build_research_complete_payload(
    state: ResearchState,
    session_id: str,
    *,
    mode: str,
    duration_ms: int,
    topic: str | None = None,
    summary: str | None = None,
    **mode_extras,
) -> dict:
    """Common keys across all modes + mode-specific extras."""
    payload = {
        "session_id": session_id,
        "topic": topic if topic is not None else state.topic,
        "mode": mode,
        "domain": state.domain,
        "depth": state.depth,
        "duration_ms": duration_ms,
        "iterations": state.iteration,
        "total_entries": len(state.all_entries),
        "total_ingested": state.total_ingested,
        "new": state.total_new,
        "versioned": state.total_versioned,
        "rejected": state.total_rejected,
        "skipped_hash": state.total_skipped_hash,
        "ingest_failed": getattr(state, "total_ingest_failed", 0),   # §17.2636
        "total_urls_searched": len(state.url_history),
        "total_queries": len(state.search_history),
        # §17.831 (plan 8.1) — run-level fetch tally: a fetch outage (ok≈0)
        # or a snippet-degraded corpus (high fallback_entries, entries built
        # from raw chunks with source_type=community) is visible here instead
        # of only in server logs.
        # getattr like the sibling fields below — test stubs (and any pickled
        # pre-§17.831 resume snapshot) may lack the new attributes.
        "fetch_stats": {
            "attempted": getattr(state, "fetch_attempted", 0),
            "ok": getattr(state, "fetch_ok", 0),
            "failed": getattr(state, "fetch_failed", 0),
            "fallback_entries": getattr(state, "fallback_entries", 0),
            # §17.2216 — extract failures whose raw chunks were NOT ingested.
            "extract_failed_batches": getattr(state, "extract_failed_batches", 0),
            "extract_dropped_chunks": getattr(state, "extract_dropped_chunks", 0),
        },
        # §17.2218 — why the run stopped, and its per-iteration record (also
        # persisted in research_sessions.state_snapshot["telemetry"]).
        "stop_reason": (getattr(state, "telemetry", None) or {}).get("stop_reason"),
        "telemetry": getattr(state, "telemetry", None),
        # §17.831 — non-None when the summary is the fallback stub:
        # summary_timeout | summary_llm_failed | summary_empty.
        "summary_fallback": getattr(state, "summary_fallback", None),
        # §17.445 (A2) — post-hoc source attribution for any consumer.
        "sources": _build_sources_list(state),
        # §17.448 (B1) — faithfulness of the summary vs sources (None if the
        # check is disabled or didn't run). Structured for programmatic readers.
        "faithfulness": getattr(state, "faithfulness", None),
        # §17.452 (CoVe) — whether the summary was revised by Chain-of-Verification.
        "cove": getattr(state, "cove", None),
        # §17.799 — per-citation attribution score (None unless the cite-aware
        # summary path ran). Structured for programmatic readers.
        "citation_faithfulness": getattr(state, "citation_faithfulness", None),
        # §17.833 (audit M8) — the numbered source list the inline [n] markers
        # actually cite (index = n-1); None on the default path. `sources`
        # above stays the full deduped list for back-compat.
        "cited_sources": getattr(state, "cited_sources", None),
        # §17.662 — user-tailored decision options (None when the topic isn't
        # decision-shaped). Structured for programmatic readers; also rendered
        # into the summary text as a "🔀 Your options" block.
        "options": getattr(state, "options", None),
    }
    if summary is not None:
        payload["summary"] = summary
    payload.update(mode_extras)
    return payload


# =============================================================================
# Iteration loop (shared by run_research + resume_research, #50)
# =============================================================================


async def _gap_followup_model_queries(
    state: ResearchState,
    gaps: dict,
    *,
    overrides: dict | None,
    session_id: str | None,
) -> list[dict]:
    """§17.2260 — the follow-up's ONE model call, made only when the facets
    give no new query (none is known, or each facet's query already ran) yet
    coverage is low: a single plan_research call (no retry) asked
    for queries on what the assessment says is missing. Fail-soft: [] stops
    the run as before."""
    covered = sorted(str(f) for f in state.covered_facets)
    prompt = (
        f"Decompose this research topic into search queries:\n\nTOPIC: {state.topic}"
        + (f"\n\nAlready covered facets (do NOT repeat): {', '.join(covered)}" if covered else "")
        + "\n\nFocus specifically on what the coverage assessment says is missing: "
        + _fence(str(gaps.get("assessment") or "uncovered aspects of the topic")[:1500],
                 "coverage assessment")
    )
    resp = await _bounded_tool_call(
        messages=[
            {"role": "system", "content": _sys(DECOMPOSE_SYSTEM_V1)},
            {"role": "user", "content": prompt},
        ],
        tools=[PLAN_RESEARCH_TOOL],
        role="model_verifier", overrides=overrides, temperature=0.4, max_tokens=2048,
        session_id=session_id,
    )
    parsed = read_tool_args(resp) or {}
    history = {str(h).lower() for h in state.search_history}
    out: list[dict] = []
    for q in parsed.get("queries") or []:
        if not isinstance(q, dict) or not str(q.get("query") or "").strip():
            continue
        text = str(q["query"]).strip()
        if text.lower() in history or _apply_recency_cue(text).lower() in history:
            continue
        out.append({
            "query": text, "facet": str(q.get("facet") or ""),
            "priority": "high", "search_category": q.get("search_category") or "general",
        })
        if len(out) >= _GAP_FOLLOWUP_MAX_QUERIES:
            break
    return out


async def _execute_iteration_loop(
    state: ResearchState,
    session_id: str,
    initial_queries: list[dict],
    *,
    overrides: dict | None,
    topic: str,
    allow_pause: bool,
) -> AsyncGenerator[str, None]:
    """Search → extract → contradictions → ingest → gap-analysis loop.

    Mutates state in place. Sets state.paused=True if the gap analyzer
    requested clarification (only when allow_pause=True). Does NOT emit
    research_started or research_complete — caller owns those.
    """
    queries = initial_queries
    coverage: float | None = None

    # §17.811 — progress + ETA over research iterations. soft_total: the loop
    # can early-exit on convergence, so max_iterations is an upper bound and the
    # ETA renders as "≤". initial_completed carries a resumed session's prior
    # iterations. One `progress` frame per iteration (coarse cadence — no
    # throttle needed); the snapshot is also persisted via state.progress.
    _rp = (
        ProgressTracker(
            state.max_iterations,
            phase="researching",
            unit="iterations",
            label=f"Researching: {topic[:60]}",
            soft_total=True,
            initial_completed=state.iteration,
            alpha=settings.progress_ewma_alpha,
        )
        if settings.progress_eta_enabled and state.max_iterations >= 2
        else None
    )

    # §17.2218 — the stop reason defaults to the budget; every early exit
    # below overwrites it with its own.
    _tel = _telemetry(state)
    _tel["stop_reason"] = "max_iterations"
    # §17.2260 — gap follow-up bookkeeping. Rounds already taken survive a
    # pause/resume through the telemetry record; `_followup_from` holds the
    # coverage the last follow-up started from until its iteration is judged.
    _fu_tel = _tel.get("gap_followup") if isinstance(_tel.get("gap_followup"), dict) else None
    _followups_used = len((_fu_tel or {}).get("rounds") or [])
    _followup_from: float | None = None
    # §17.2292 — iterations a budget-end follow-up added past max_iterations.
    _extra = 0
    while state.iteration < state.max_iterations + _extra:
        state.iteration += 1
        _it_data = {
            "iteration": state.iteration,
            "query_count": len(queries),
        }
        _it_t0 = time.monotonic()
        _it_tel: dict = {"iteration": state.iteration, "queries": len(queries)}
        _tel["iterations"].append(_it_tel)
        if _rp is not None:
            _rp.current_item = f"iteration {state.iteration}: searching"
            state.progress = _rp.snapshot()
            _it_data["progress"] = state.progress
            yield _sse("progress", {"session_id": session_id, **state.progress})
        yield _sse("iteration_started", _it_data)

        state.search_degraded = False  # §17.812 — reset per iteration
        results = await _search_queries(queries, state)
        _it_tel["results"] = len(results)
        _it_tel["search_degraded"] = bool(state.search_degraded)
        yield _sse("search_complete", {
            "iteration": state.iteration,
            "results_found": len(results),
            "total_urls": len(state.url_history),
        })

        # §17.812 (audit C5) — surface a blocked/rate-limited backend instead of
        # letting it pass as a quietly-empty iteration.
        if state.search_degraded:
            yield _sse("warning", {
                "iteration": state.iteration,
                "stage": "search",
                "code": "search_degraded",
                "message": (
                    "The web search backend blocked or rate-limited one or more "
                    "queries (CAPTCHA / 429 / 403); results this iteration may be "
                    "incomplete. Affected queries will be retried."
                ),
            })

        if not results:
            yield _sse("iteration_complete", {
                "iteration": state.iteration,
                "entries_extracted": 0,
                "entries_ingested": 0,
                "reason": "no_results",
            })
            _tel["stop_reason"] = "no_results"
            _it_tel["ms"] = int((time.monotonic() - _it_t0) * 1000)
            break

        # §17.831 (plan 8.1) — live fetch feedback. The extract stage opens with
        # a fan-out over up to research_max_urls_for_depth URLs (the longest
        # silent stretch in a run); a shared counter dict is mutated by
        # _fetch_and_extract and drained here into `research_fetch` frames.
        fetch_prog: dict = {}
        extract_task = asyncio.create_task(
            _extract_entries(
                results, topic, overrides=overrides, session_id=session_id,
                fetch_progress=fetch_prog,
            )
        )
        async for frame in _await_extract_with_fetch_progress(
            extract_task,
            {
                "status": "extracting",
                "iteration": state.iteration,
                # §17.811 — carry the current ETA snapshot on the heartbeat so a
                # long extraction still shows "≤ Xm left" between iteration ticks.
                **({"progress": state.progress} if state.progress else {}),
            },
            fetch_prog,
            iteration=state.iteration,
            session_id=session_id,
        ):
            yield frame
        entries = extract_task.result()
        # §17.831 — accumulate the run-level fetch tally for research_complete.
        state.fetch_attempted += fetch_prog.get("total", 0)
        state.fetch_ok += fetch_prog.get("ok", 0)
        state.fetch_failed += fetch_prog.get("failed", 0)
        state.fallback_entries += fetch_prog.get("fallback_entries", 0)
        state.extract_failed_batches += fetch_prog.get("extract_failed_batches", 0)
        state.extract_dropped_chunks += fetch_prog.get("extract_dropped_chunks", 0)
        _it_tel["results"] = len(results)
        _it_tel["fetch"] = {k: fetch_prog.get(k, 0) for k in ("total", "ok", "failed")}
        _it_tel["fetch"]["failed_reasons"] = dict(fetch_prog.get("failed_reasons") or {})
        _it_tel["extracted"] = len(entries)
        _it_tel["extract_failed_batches"] = fetch_prog.get("extract_failed_batches", 0)
        _it_tel["extract_dropped_chunks"] = fetch_prog.get("extract_dropped_chunks", 0)

        yield _sse("extraction_complete", {
            "iteration": state.iteration,
            "entries_extracted": len(entries),
        })
        if fetch_prog.get("extract_failed_batches"):
            # §17.2216 — the operator sees that pages went unread, and how many.
            yield _sse("warning", {
                "iteration": state.iteration,
                "stage": "extract",
                "code": "extract_failed",
                "message": (
                    f"The extractor failed on {fetch_prog['extract_failed_batches']} "
                    f"batch(es); {fetch_prog.get('extract_dropped_chunks', 0)} page "
                    "chunk(s) were not ingested."
                ),
            })

        if entries:
            contradictions = _check_contradictions(entries)
            if contradictions:
                yield _sse("contradictions_detected", {
                    "count": len(contradictions),
                    "pairs": contradictions,
                })

        ingested = 0
        lost = 0
        if entries:
            state.all_entries.extend(entries)
            # §17.811 — reflect ingest sub-progress in the persisted snapshot so
            # a long ingest updates "now: ingesting X/N" between iteration ticks.
            def _ingest_cb(done: int, total: int, _it=state.iteration) -> None:
                if _rp is not None and state.progress is not None:
                    state.progress = {
                        **state.progress,
                        "current_item": f"iteration {_it}: ingesting {done}/{total}",
                    }
            stats = await ingest_entries(
                entries, domain=state.domain, session_id=session_id,
                progress_cb=_ingest_cb,
            )
            ingested = stats["new"] + stats["versioned"]
            state.total_new += stats["new"]
            state.total_versioned += stats["versioned"]
            state.total_rejected += stats["rejected"]
            state.total_skipped_hash += stats["skipped_hash"]
            state.total_ingested += ingested
            lost = _ingest_lost(stats)
            state.total_ingest_failed = getattr(state, "total_ingest_failed", 0) + lost
        _it_tel["ingested"] = ingested
        if lost:
            _it_tel["ingest_failed"] = lost
        _it_tel["ms"] = int((time.monotonic() - _it_t0) * 1000)

        yield _sse("ingestion_complete", {
            "iteration": state.iteration,
            "entries_ingested": ingested,
            "entries_failed": lost,
            "total_ingested": state.total_ingested,
            "total_rejected": state.total_rejected,
        })

        _ic_data = {
            "iteration": state.iteration,
            "entries_extracted": len(entries),
            "entries_ingested": ingested,
        }
        if _rp is not None:  # §17.811 — advance the ETA one iteration
            state.progress = _rp.tick(
                current_item=f"iteration {state.iteration}: done",
            )
            _ic_data["progress"] = state.progress
        yield _sse("iteration_complete", _ic_data)

        # §17.811 — state.progress is persisted into state_snapshot here.
        await _update_session_iteration(session_id, state, coverage)

        # §17.2292 — at the budget's end the loop used to stop before gap analysis, so the stored coverage
        # was the figure from BEFORE the last iteration, and a run out of budget below the follow-up threshold
        # got no follow-up (live 2026-12-08, c4432f87 ZFS ARC, medium: stopped 3/3 on a stale 65% with six
        # gap queries unsearched). Measure once more when a follow-up round is left or one is to be judged.
        _at_budget = state.iteration >= state.max_iterations + _extra
        if _at_budget and not (
            settings.research_gap_followup_below > 0
            and (_followup_from is not None
                 or _followups_used < settings.research_gap_followup_max)
        ):
            break

        if ingested == 0 and len(entries) > 0 and lost > 0:
            # §17.2636 — nothing stored because the embedder or the vector store failed, not because every
            # entry was already known: say so (the run used to end "All extracted entries were duplicates.")
            _tel["stop_reason"] = "ingest_failed"
            yield _sse("convergence", {
                "reason": "ingest_failed",
                "message": (f"{lost} of {len(entries)} extracted entries could not be stored "
                            "(the embedder or the vector store failed); nothing was ingested."),
            })
            break
        if ingested == 0 and len(entries) > 0:
            _tel["stop_reason"] = "all_duplicates"
            yield _sse("convergence", {
                "reason": "all_duplicates",
                "message": "All extracted entries were duplicates.",
            })
            break

        gap_task = asyncio.create_task(_analyze_gaps(state, overrides=overrides, session_id=session_id))
        async for hb in _await_with_heartbeat(
            gap_task, {"status": "analyzing_gaps"},
            session_id=session_id,
        ):
            yield hb
        gaps = gap_task.result()
        # §17.1059 — gap analysis is model JSON; a present-but-null field made
        # this `None >= 85` (a hard TypeError mid-iteration, found by pyright).
        coverage = _coverage_pct(gaps)
        if gaps.get("reason") != "gap_analysis_failed":
            _tel["coverage_pct"] = coverage   # §17.2293 — the end-of-run save stores the last real figure
        state.covered_facets.update(gaps.get("covered_facets", []))
        _it_tel["gap"] = {
            "coverage_pct": coverage,
            "gap_queries": len(gaps.get("gap_queries") or []),
            "gap_facets": len(gaps.get("gap_facets") or []),
            "failed": gaps.get("reason") == "gap_analysis_failed",
        }
        _it_tel["ms"] = int((time.monotonic() - _it_t0) * 1000)

        yield _sse("gap_analysis", {
            "iteration": state.iteration,
            "coverage_pct": coverage,
            "covered_facets": list(state.covered_facets),
            "gap_facets": gaps.get("gap_facets", []),
            "assessment": gaps.get("assessment", ""),
        })

        if (
            allow_pause
            and state.iteration < state.max_iterations
            and gaps.get("needs_clarification") is True
            and (gaps.get("clarifying_question") or "").strip()
        ):
            question = gaps["clarifying_question"].strip()
            _tel["stop_reason"] = "paused"
            await _pause_session(session_id, state, question)
            state.paused = True
            yield _sse("awaiting_reply", {
                "session_id": session_id,
                "question": question,
                "topic": topic,
                "iteration": state.iteration,
                "expires_in_seconds": 3600,
            })
            return

        if coverage >= 85 and not gaps.get("gap_queries"):
            _tel["stop_reason"] = "coverage_threshold"
            yield _sse("convergence", {
                "reason": "coverage_threshold",
                "coverage_pct": coverage,
            })
            break

        # §17.2260 — judge the follow-up iteration that just ran: one that
        # adds no coverage ends the run (a failed gap analysis is no verdict).
        if _followup_from is not None and gaps.get("reason") != "gap_analysis_failed":
            _from, _followup_from = _followup_from, None
            _rounds = (_tel.get("gap_followup") or {}).get("rounds") or []
            if _rounds:
                _rounds[-1]["coverage_after"] = coverage
            if coverage <= _from:
                _tel["stop_reason"] = "gap_followup_no_gain"
                yield _sse("convergence", {
                    "reason": "gap_followup_no_gain",
                    "coverage_pct": coverage,
                    "coverage_before": _from,
                    "gap_facets": gaps.get("gap_facets", []),
                })
                break

        if _at_budget:
            # §17.2292 — out of budget: one follow-up round on what the analysis still names, while
            # coverage is below the threshold; otherwise the budget's stop stands.
            _below = settings.research_gap_followup_below
            if (
                gaps.get("reason") != "gap_analysis_failed"
                and coverage < _below * 100
                and _followups_used < settings.research_gap_followup_max
            ):
                _fu_facets = _gap_followup_facets(gaps, state.outline_facets, state.covered_facets)
                _fu_source = "budget"
                _fu_queries = [q for q in (gaps.get("gap_queries") or [])
                               if isinstance(q, dict) and str(q.get("query") or "").strip()]
                if not _fu_queries:
                    _fu_queries = _gap_followup_queries(topic, _fu_facets, state.search_history)
                if _fu_queries:
                    _extra += 1
                    _followups_used += 1
                    _followup_from = coverage
                    if _rp is not None:
                        _rp.total += 1
                    _tel.setdefault("gap_followup", {"rounds": []}).setdefault("rounds", []).append({
                        "after_iteration": state.iteration,
                        "coverage_pct": coverage,
                        "source": _fu_source,
                        "facets": _fu_facets[:_GAP_FOLLOWUP_MAX_QUERIES],
                        "queries": [q["query"] for q in _fu_queries],
                    })
                    _it_tel["gap_followup"] = {"source": _fu_source, "queries": len(_fu_queries)}
                    logger.info(
                        "research_gap_followup: session=%s iter=%s coverage=%s "
                        "source=%s queries=%d", session_id, state.iteration,
                        coverage, _fu_source, len(_fu_queries),
                    )
                    yield _sse("gap_followup", {
                        "iteration": state.iteration,
                        "round": _followups_used,
                        "coverage_pct": coverage,
                        "source": _fu_source,
                        "gap_facets": _fu_facets,
                        "queries": [q["query"] for q in _fu_queries],
                        "message": (
                            f"The iteration budget ran out at {coverage:g}% coverage; "
                            f"one more iteration follows up {len(_fu_queries)} gap(s)."
                        ),
                    })
                    queries = _fu_queries
                    continue
            if (coverage < _below * 100 and gaps.get("reason") != "gap_analysis_failed"
                    and (_tel.get("gap_followup") or {}).get("rounds")):
                _tel["stop_reason"] = "gap_followup_exhausted"
            _tel["stop_gap_facets"] = [str(f) for f in (gaps.get("gap_facets") or [])][:12]
            break

        new_queries = gaps.get("gap_queries", [])
        if not new_queries:
            # §17.613 (audit #28) — distinguish a parse FAILURE from a genuine
            # no-gaps result. _analyze_gaps returns the gap_analysis_failed
            # sentinel (coverage=0, gap_queries=[]) whose docstring promises NOT
            # to terminate early; but `if not queries: break` did exactly that,
            # ending the run after one pass (common on the CPU verifier model).
            # On the sentinel, reuse this iteration's queries for one more pass
            # (max_iterations bounds the loop). A real no-gaps result still breaks.
            if gaps.get("reason") == "gap_analysis_failed":
                # §17.2641 — "reuse this iteration's queries" searched nothing: every one is already in
                # state.search_history, which _search_queries skips, so the next pass found no results and
                # the run ended `no_results`. Derive NEW queries from the facets not yet covered; with none
                # left, stop and say the gap analysis failed.
                _retry_facets = _gap_followup_facets(gaps, state.outline_facets, state.covered_facets)
                _retry_queries = _gap_followup_queries(topic, _retry_facets, state.search_history)
                if _retry_queries:
                    logger.info(
                        "gap_analysis_failed_retry: %d new facet queries for another pass "
                        "(iter=%s/%s)", len(_retry_queries), state.iteration, state.max_iterations,
                    )
                    queries = _retry_queries
                    continue
                _tel["stop_reason"] = "gap_analysis_failed"
                yield _sse("convergence", {
                    "reason": "gap_analysis_failed",
                    "coverage_pct": coverage,
                    "message": "Gap analysis failed and every uncovered facet was already searched.",
                })
                break
            # §17.2219 — the analyzer named no further query: the run stops
            # here (live 2026-10-18/19: ce31a443 deep stopped at iteration 2/6
            # on 55% coverage, 5f3aeb19 medium at 2/3 on 65%). It stopped SILENTLY — no
            # convergence frame, no recorded reason — so a 55%-covered stop
            # read the same as a budget-exhausted one. Say it, and record it.
            # §17.2260 — unless coverage is still below the follow-up
            # threshold: then the uncovered facets become the next queries.
            _below = settings.research_gap_followup_below
            if _below > 0 and coverage < _below * 100:
                if _followups_used < settings.research_gap_followup_max:
                    _fu_facets = _gap_followup_facets(
                        gaps, state.outline_facets, state.covered_facets,
                    )
                    _fu_source = "facets"
                    _fu_queries = _gap_followup_queries(
                        topic, _fu_facets, state.search_history,
                    )
                    if not _fu_queries:
                        # no facet known, or every facet query already ran
                        _fu_source = "model"
                        _fu_queries = await _gap_followup_model_queries(
                            state, gaps, overrides=overrides, session_id=session_id,
                        )
                    if _fu_queries:
                        _followups_used += 1
                        _followup_from = coverage
                        _fu = _tel.setdefault("gap_followup", {"rounds": []})
                        _fu.setdefault("rounds", []).append({
                            "after_iteration": state.iteration,
                            "coverage_pct": coverage,
                            "source": _fu_source,
                            "facets": _fu_facets[:_GAP_FOLLOWUP_MAX_QUERIES],
                            "queries": [q["query"] for q in _fu_queries],
                        })
                        _it_tel["gap_followup"] = {
                            "source": _fu_source, "queries": len(_fu_queries),
                        }
                        logger.info(
                            "research_gap_followup: session=%s iter=%s coverage=%s "
                            "source=%s queries=%d", session_id, state.iteration,
                            coverage, _fu_source, len(_fu_queries),
                        )
                        yield _sse("gap_followup", {
                            "iteration": state.iteration,
                            "round": _followups_used,
                            "coverage_pct": coverage,
                            "source": _fu_source,
                            "gap_facets": _fu_facets,
                            "queries": [q["query"] for q in _fu_queries],
                            "message": (
                                f"Gap analysis named no new query at {coverage:g}% "
                                f"coverage; following up {len(_fu_queries)} "
                                "uncovered facet(s)."
                            ),
                        })
                        queries = _fu_queries
                        continue
                    _tel.setdefault("gap_followup", {"rounds": []})["skipped"] = "no_new_queries"
                    _tel["stop_reason"] = "no_gap_queries"
                else:
                    _tel["stop_reason"] = "gap_followup_exhausted"
            else:
                _tel["stop_reason"] = "no_gap_queries"
            # §17.2260 — keep the facet NAMES this stop left open (the per-
            # iteration record holds only their count), so a later replay can
            # say what a follow-up would have searched.
            _tel["stop_gap_facets"] = [str(f) for f in (gaps.get("gap_facets") or [])][:12]
            yield _sse("convergence", {
                "reason": _tel["stop_reason"],
                "coverage_pct": coverage,
                "gap_facets": gaps.get("gap_facets", []),
            })
            break
        queries = new_queries


# =============================================================================
# Shared direct-mode finalizer (#51, #55, #56, #57)
# =============================================================================

async def _ingest_and_finalize_direct(
    *,
    state: ResearchState,
    session_id: str,
    entries: list[dict],
    mode: str,
    topic: str,
    t0: float,
    summary_overrides: dict | None = None,
    summarize: bool = False,
    extra_complete_fields: dict | None = None,
) -> AsyncGenerator[str, None]:
    """Truncate → ingest → (optional summary) → finalize. Caller already emitted
    `extraction_complete`. Populates state.all_entries (#56). Emits
    content_truncated (#57), ingestion_complete, iteration_complete,
    research_complete with unified payload (#141)."""
    max_chars = settings.research_max_entry_chars
    truncated_count = 0
    for e in entries:
        content = e.get("content") or ""
        if len(content) > max_chars:
            e["content"] = content[:max_chars]
            truncated_count += 1

    if truncated_count > 0:
        yield _sse("content_truncated", {
            "count": truncated_count,
            "max_chars": max_chars,
            "mode": mode,
        })

    state.all_entries.extend(entries)

    # Audit Finding B fix — wrap the ingest_entries await in a heartbeat
    # generator so the SSE stream stays alive during embed + Milvus upsert.
    # Pre-fix the stream went silent for the entire ingest phase; if Ollama
    # wedged on the embedder runner, consumers saw 30 minutes of silence
    # before curl timed out at the orchestrator's 1800s local_timeout.
    # Heartbeats here let the operator see "ingesting" status and surface
    # an Ollama hang via `make logs-research` instead of a black-box stall.
    ingested = 0
    if entries:
        ingest_task = asyncio.create_task(
            ingest_entries(entries, domain=state.domain, session_id=session_id)
        )
        async for hb in _await_with_heartbeat(
            ingest_task,
            {"status": "ingesting", "iteration": state.iteration, "entries": len(entries)},
            session_id=session_id,
        ):
            yield hb
        stats = ingest_task.result()
        state.total_new += stats.get("new", 0)
        state.total_versioned += stats.get("versioned", 0)
        state.total_rejected += stats.get("rejected", 0)
        state.total_skipped_hash += stats.get("skipped_hash", 0)
        ingested = stats.get("new", 0) + stats.get("versioned", 0)
        state.total_ingested = state.total_new + state.total_versioned
        state.total_ingest_failed = getattr(state, "total_ingest_failed", 0) + _ingest_lost(stats)

    yield _sse("ingestion_complete", {
        "iteration": state.iteration,
        "entries_ingested": ingested,
        "total_ingested": state.total_ingested,
        "total_rejected": state.total_rejected,
        "new": state.total_new,
        "versioned": state.total_versioned,
        "rejected": state.total_rejected,
        "skipped_hash": state.total_skipped_hash,
        "ingest_failed": getattr(state, "total_ingest_failed", 0),
    })

    yield _sse("iteration_complete", {
        "iteration": state.iteration,
        "entries_extracted": len(entries),
        "entries_ingested": ingested,
    })

    summary: str | None = None
    if summarize and state.all_entries:
        summary_task = asyncio.create_task(
            _generate_summary(state, overrides=summary_overrides)
        )
        async for hb in _await_with_heartbeat(
            summary_task, {"status": "summarizing"},
            session_id=session_id,
        ):
            yield hb
        summary = summary_task.result()

    duration_ms = int((time.monotonic() - t0) * 1000)
    # §17.2218 — a direct mode is one pass; say so rather than leave it unset.
    _tel = _telemetry(state)
    if not _tel.get("stop_reason"):
        _tel["stop_reason"] = "direct_complete"
    if not _tel["iterations"]:
        _tel["iterations"].append({
            "iteration": 1, "extracted": len(entries), "ingested": ingested,
            "extract_failed_batches": getattr(state, "extract_failed_batches", 0),
            "extract_dropped_chunks": getattr(state, "extract_dropped_chunks", 0),
            "ms": duration_ms,
        })
    await _update_session_iteration(session_id, state)
    await _finalize_session(session_id, "completed", duration_ms, summary)

    yield _sse("research_complete", _build_research_complete_payload(
        state, session_id,
        mode=mode,
        duration_ms=duration_ms,
        topic=topic,
        summary=summary,
        **(extra_complete_fields or {}),
    ))


# =============================================================================
# Direct modes: OpenAPI / GitHub / HF / Forum / URL / PDF
# =============================================================================
#
# §17.298 — the OpenAPI / GitHub / HF / Forum producer modes live in
# ``app/modules/research_modes/<mode>.py``. Each module exports a single
# ``run_research_<mode>_mode`` coroutine; we re-bind them here under
# their pre-§17.298 underscore-private aliases so the ``run_research``
# dispatch + every test that patches ``_run_research_*_mode`` keeps
# working byte-for-byte.
#
# URL + PDF modes stay inline below — they share the topic-loop's LLM
# extract path (``_extract_entries``, ``_unload_ollama_model``,
# ``_classify_extract_no_entries_reason``) which doesn't separate
# cleanly into a mode module. Future audit work can lift them
# separately if it becomes valuable.

from app.modules.research_modes import (
    forum as _forum_mode,
    github as _github_mode,
    hf as _hf_mode,
    openapi as _openapi_mode,
)

_run_research_openapi_mode = _openapi_mode.run_research_openapi_mode
_run_research_github_mode = _github_mode.run_research_github_mode
_run_research_hf_mode = _hf_mode.run_research_hf_mode
_run_research_forum_mode = _forum_mode.run_research_forum_mode



async def _unload_ollama_model(model: str) -> None:
    """Force-unload an Ollama model via ``keep_alive=0``.

    Audit Finding C (2026-05-09 follow-up to Finding B). On RAM-tight
    CPU-only hosts (~16 GB) the extract model (qwen2.5:7b, ~5 GB
    resident) and embedder (qwen3-embedding:8b, ~6 GB) loaded
    simultaneously trigger swap thrashing that wedges the embedder
    runner. The Ollama default 5-min keepalive guarantees both stay
    in memory while the embedder cold-loads — that's the squeeze.

    Calling this between the extract loop and the ingest/embed phase
    forces Ollama to free the extractor before the embedder runs.
    Failure is non-fatal: logged at warning, never raised. If the
    unload fails for any reason, Audit Finding B's bounded
    ``embed_timeout`` (120s × n_texts, capped 600s) still surfaces a
    subsequent wedge within minutes rather than the legacy 30 min.
    """
    if not model:
        return
    try:
        from app import model_router
        from app.config import settings
        from app.modules import ollama_pool
        client = model_router._get_client()
        # §17.1727 — the extractor may have run on any pool member; free it wherever it can be loaded.
        bases = [settings.ollama_base_url.rstrip("/"), *ollama_pool.pool_urls()]
        results = await asyncio.gather(*(asyncio.wait_for(
            client.post(
                f"{base}/api/generate",
                json={
                    "model": model,
                    "prompt": "",
                    "keep_alive": 0,
                    "stream": False,
                },
            ),
            timeout=15,
        ) for base in bases), return_exceptions=True)
        if isinstance(results[0], BaseException):
            raise results[0]
        logger.info("ollama_model_unloaded: model=%s servers=%d", model, len(bases))
    except Exception as exc:
        logger.warning(
            "ollama_model_unload_failed: model=%s err=%s "
            "(embed may wedge under memory pressure)",
            model, exc,
        )


def _classify_extract_no_entries_reason(resp, parsed_args) -> str:
    """Audit Finding A — explain *why* a tool_call extract returned no entries.

    Pre-fix the URL/PDF extract sites logged ``…extract_failed: success=True
    error=None`` in the most common case (model returned 200 OK but didn't
    invoke the structured tool — typical W.6 brittleness on smaller CPU
    models). Operators couldn't tell that scenario from a real LLM failure.
    This helper returns a tight string distinguishing four cases:

      - ``no_response``                — wrapper returned None (defensive).
      - ``llm_error:<short>``          — actual dispatch / transport failure.
      - ``no_tool_calls``              — 200 OK but model produced no tool_calls
                                         (the W.6 case the fallback is for).
      - ``tool_args_missing_entries``  — tool was invoked but the args dict
                                         lacked the required ``entries`` key.
    """
    if resp is None:
        return "no_response"
    if not getattr(resp, "success", False):
        err = (getattr(resp, "error", "") or "")[:80]
        return f"llm_error:{err}" if err else "llm_error:unknown"
    if not parsed_args:
        return "no_tool_calls"
    return "tool_args_missing_entries"


async def _run_research_url_mode(
    url: str,
    state: ResearchState,
    session_id: str,
    *,
    overrides: dict | None,
    t0: float,
) -> AsyncGenerator[str, None]:
    """URL-mode: fetch one URL, extract via trafilatura, chunk, distill, ingest."""
    state.outline_facets = ["direct_url"]
    state.iteration = 1
    yield _sse("decomposition_complete", {
        "complexity": "direct",
        "facets": state.outline_facets,
        "query_count": 0,
    })
    yield _sse("iteration_started", {
        "iteration": 1,
        "query_count": 0,
        "mode": "direct_url",
    })

    # §17.2217 — a github.com issue / README / file / release: its content
    # through the API (no page fetch, so no robots/HTML step); None → as before.
    gh_page = await fetch_github_page(url)
    html: str | None = ""
    # §17.831 (plan 8.1) — surface WHICH failure it was. The old message
    # guessed "non-200 or exceeded cap" without knowing; the failure dict
    # carries the real reason from the fetch choke point.
    _url_fail: dict = {}
    if gh_page is None:
        if not await _robots_allowed(url):
            raise RuntimeError(f"robots.txt disallows fetching {url}")
        html = await _fetch_url_bounded(url, failure=_url_fail)
    if gh_page is None and not html:
        reason = _url_fail.get("reason", "fetch_error")
        cap_mb = settings.research_max_url_bytes // (1024 * 1024)
        detail = {
            "size_cap_exceeded": f"page exceeded the {cap_mb}MB fetch cap",
            "timeout": "fetch timed out",
            "ssrf_rejected": "target host is private/loopback (SSRF guard)",
            "ssrf_redirect_rejected":
                "redirect target is private/loopback (SSRF guard)",
        }.get(reason)
        if detail is None and reason.startswith("http_"):
            detail = f"server returned HTTP {reason.removeprefix('http_')}"
        raise RuntimeError(
            f"Failed to fetch {url} ({detail or reason})"
        )

    if gh_page is not None:
        text_content = gh_page["text"]                                 # §17.2217 the API's content
    elif is_pdf_text(html or ""):
        text_content = html                                            # §17.2029 a PDF, already its text
    else:
        # §17.2642 — the one extraction path topic mode uses (`_extract_text_and_date`): a JSON / XML / plain-text
        # URL reads through `_non_html_text`, an API reference page gains its embedded OpenAPI text. URL mode ran
        # trafilatura alone, so a JSON URL failed "No extractable content" while topic mode read it.
        text_content = await asyncio.to_thread(_url_mode_text, html or "")
    if not text_content or len(text_content) < 100:
        raise RuntimeError(
            f"No extractable content at {url} "
            f"(got {len(text_content or '')} chars)"
        )

    page_title = gh_page["title"] if gh_page is not None else await _extract_page_title(html or "", url)

    yield _sse("search_complete", {
        "iteration": 1,
        "results_found": 1,
        "total_urls": 1,
        "mode": "direct_url",
    })

    state.url_history.add(url)
    state.search_history.add(f"direct:{url}".lower())

    chunks = _chunk_text(text_content)
    prompt_topic = page_title if page_title != url[:200] else f"content at {url}"
    batch_size = _EXTRACT_BATCH_FULL_PAGE
    entries: list[dict] = []

    # §17.112 — distill bypass. URLs that classify to a curated source_type
    # (SO answer, HF model card, arXiv abstract, GH release notes/CI/tests,
    # Wikipedia, etc.) are already structured; the 7b extract pass adds
    # nothing. Build entries directly from chunks with the classified
    # source_type + §17.104 provenance; guard the LLM loop below so each
    # iteration is a cheap no-op when bypassed.
    from app.utils.url_classifier import classify_url, should_distill
    from app.modules.provenance import build_provenance

    classified_source_type = classify_url(url)
    distill_bypass = (
        classified_source_type is not None
        and not should_distill(classified_source_type)
    )
    if distill_bypass:
        yield _sse("distill_bypassed", {
            "iteration": 1,
            "source_type": classified_source_type,
            "url": url,
            "chunks": len(chunks),
        })
        for c in chunks:
            if len(c) > 50:
                entries.append({
                    "title": page_title,
                    "content": c,
                    "tags": "",
                    "source": url,
                    "source_type": classified_source_type,
                    "facet": "direct_url",
                    "provenance": build_provenance(source_ref=url),
                })
        logger.info(
            "url_mode_distill_bypassed: source_type=%s entries=%d url=%s",
            classified_source_type, len(entries), url,
        )

    # Audit Finding B — explicit batch counters so a future hang can be
    # localized via `make logs-research`. The pre-fix code logged nothing
    # between the first batch's warning and `extraction_complete`, so an
    # operator inspecting an indefinitely-running session had no signal
    # for which iteration was in flight.
    total_batches = (len(chunks) + batch_size - 1) // batch_size
    logger.info(
        "url_mode_extract_loop_start: chunks=%d batches=%d batch_size=%d url=%s bypass=%s",
        len(chunks), total_batches, batch_size, url, distill_bypass,
    )

    for i in range(0, len(chunks), batch_size):
        if distill_bypass:
            continue  # §17.112 — entries already built above; skip the LLM
        batch_idx = i // batch_size
        batch_chunks = chunks[i:i + batch_size]
        logger.info(
            "url_mode_extract_batch_start: batch=%d/%d chunks_in_batch=%d",
            batch_idx, total_batches, len(batch_chunks),
        )
        results_text = "\n\n".join(
            _fenced_result(page_title, url, c[:_EXTRACT_CONTENT_CHARS])
            for c in batch_chunks
        )
        # §17.209 — pass session_id to _bounded_tool_call (touch gated on
        # resp.success per §17.208); drop session_id from the outer heartbeat
        # so an all-timeout extract doesn't tickle last_activity_at via the
        # unconditional touch-on-task-completion path. A doomed session must
        # age out via the §17.85 reaper, not get spuriously kept alive.
        task = asyncio.create_task(_bounded_tool_call(
            messages=[
                {"role": "system", "content": _sys(EXTRACT_SYSTEM_V1)},
                {"role": "user", "content": EXTRACT_PROMPT_V1.format(topic=prompt_topic, results=results_text)},
            ],
            tools=[RECORD_ENTRIES_TOOL],
            role="model_research_extract",
            overrides=overrides,
            temperature=0.1,
            max_tokens=EXTRACT_MAX_TOKENS,
            session_id=session_id,
        ))
        async for hb in _await_with_heartbeat(
            task, {"status": "extracting", "iteration": 1},
        ):
            yield hb
        resp = task.result()

        batch_entries: list[dict] = []
        parsed_args = read_tool_args(resp)
        if parsed_args and isinstance(parsed_args.get("entries"), list):
            batch_entries = [e for e in parsed_args["entries"] if isinstance(e, dict)]
            for entry in batch_entries:
                # §17.2160 — URL mode fetched exactly one page: every entry's
                # source IS that page. The model's per-entry `source` is not
                # trusted (the §17.854 D4 spoof: page text naming a high-trust
                # URL to borrow its confidence boost and source_url).
                src_url = url
                entry["source"] = src_url
                entry["confidence_score"] = _resolve_confidence(
                    entry.get("confidence_score"), src_url,
                )
                entry["facet"] = "direct_url"
                entry.setdefault("source_type", "community")
                # §17.563 — attach provenance so ingest_entries writes a
                # rag_entry_provenance row (the distill path previously omitted
                # it, so distilled URL entries had no provenance/audit linkage).
                entry.setdefault("provenance", build_provenance(source_ref=src_url))
            entries.extend(batch_entries)
        else:
            # Audit Finding A — distinguish "model declined to use the
            # structured tool" from a genuine LLM dispatch failure. Pre-
            # fix the warning logged "url_mode_extract_failed: success=True
            # error=None" with no signal for which path fell through.
            reason = _classify_extract_no_entries_reason(resp, parsed_args)
            logger.warning(
                "url_mode_extract_no_entries: batch=%d reason=%s",
                batch_idx, reason,
            )

        if not batch_entries and not settings.research_ingest_raw_on_extract_failure:
            # §17.2216 — same rule as topic mode: an unread chunk is not a fact.
            dropped = sum(1 for c in batch_chunks if len(c) > 50)
            state.extract_failed_batches += 1
            state.extract_dropped_chunks += dropped
            logger.warning(
                "url_mode_extract_dropped: batch=%d/%d chunks=%d url=%s",
                batch_idx, total_batches, dropped, url,
            )
            logger.info(
                "url_mode_extract_batch_done: batch=%d/%d "
                "entries_from_llm=0 entries_from_chunks=0 dropped=%d total_entries_so_far=%d",
                batch_idx, total_batches, dropped, len(entries),
            )
        elif not batch_entries:
            fallback_count = 0
            for c in batch_chunks:
                if len(c) > 50:
                    entries.append({
                        "title": page_title,
                        "content": c,
                        "tags": "",
                        "source": url,
                        "confidence_score": _score_source(url),
                        "source_type": "community",
                        "facet": "direct_url",
                        # §17.563 — provenance on the chunk-fallback path too.
                        "provenance": build_provenance(source_ref=url),
                    })
                    fallback_count += 1
            logger.info(
                "url_mode_extract_batch_done: batch=%d/%d "
                "entries_from_llm=0 entries_from_chunks=%d total_entries_so_far=%d",
                batch_idx, total_batches, fallback_count, len(entries),
            )
        else:
            logger.info(
                "url_mode_extract_batch_done: batch=%d/%d "
                "entries_from_llm=%d entries_from_chunks=0 total_entries_so_far=%d",
                batch_idx, total_batches, len(batch_entries), len(entries),
            )

    logger.info(
        "url_mode_extract_loop_complete: total_entries=%d batches=%d url=%s",
        len(entries), total_batches, url,
    )
    yield _sse("extraction_complete", {
        "iteration": 1,
        "entries_extracted": len(entries),
    })
    if state.extract_failed_batches:
        yield _sse("warning", {
            "iteration": 1,
            "stage": "extract",
            "code": "extract_failed",
            "message": (
                f"The extractor failed on {state.extract_failed_batches} of "
                f"{total_batches} batch(es); {state.extract_dropped_chunks} page "
                "chunk(s) were not ingested."
            ),
        })

    # Audit Finding C — unload extract model before embed loads. See
    # _unload_ollama_model docstring for context. §17.89 — resolve the model
    # name for the unload helper from the same role+overrides used above.
    # §17.1180 — "the same role used above" is `model_research_extract`; this
    # read `model_verifier`. Those were ONE role until §17.348 split them, and
    # the split never reached here. Live: verifier=glm-5.3-flash:cloud,
    # extract=deepseek-v4-flash:cloud — so the guard freed a model the extract
    # loop had not loaded and left the one it had. `ollama_model_unload*`
    # appears ZERO times in this host's logs: neither the success nor the
    # failure of this guard has ever been observed since §17.348.
    await _unload_ollama_model(get_model("model_research_extract", overrides))

    async for evt in _ingest_and_finalize_direct(
        state=state,
        session_id=session_id,
        entries=entries,
        mode="direct_url",
        topic=url,
        t0=t0,
        summary_overrides=overrides,
        summarize=True,
    ):
        yield evt


async def _run_research_pdf_mode(
    pdf_bytes: bytes,
    filename: str,
    extractor: str,
    state: ResearchState,
    session_id: str,
    *,
    overrides: dict | None,
    t0: float,
) -> AsyncGenerator[str, None]:
    """PDF-mode: extract bytes via pypdf (or plumber fallback), distill, ingest."""
    from app.modules.provenance import build_provenance
    if len(pdf_bytes) > settings.research_max_pdf_bytes:
        cap_mb = settings.research_max_pdf_bytes // (1024 * 1024)
        raise RuntimeError(
            f"PDF exceeds {cap_mb}MB cap ({len(pdf_bytes)} bytes)"
        )

    state.outline_facets = ["direct_pdf"]
    state.iteration = 1
    yield _sse("decomposition_complete", {
        "complexity": "direct",
        "facets": state.outline_facets,
        "query_count": 0,
    })
    yield _sse("iteration_started", {
        "iteration": 1,
        "query_count": 0,
        "mode": "direct_pdf",
    })

    try:
        text_content, page_count, used, fell_back = await _extract_pdf_text(
            pdf_bytes, extractor=extractor,
        )
    except RuntimeError as e:
        raise RuntimeError(
            f"{e}. Scanned PDFs require OCR (not yet supported)."
        ) from e

    if fell_back:  # #60
        yield _sse("extractor_fallback", {
            "iteration": 1,
            "from": "pypdf",
            "to": "plumber",
            "reason": "insufficient_text",
        })

    yield _sse("search_complete", {
        "iteration": 1,
        "results_found": 1,
        "total_urls": 1,
        "mode": "direct_pdf",
        "page_count": page_count,
        "extractor_used": used,
        "char_count": len(text_content),
    })

    virtual_url = f"pdf://{filename}"
    state.url_history.add(virtual_url)
    state.search_history.add(f"direct_pdf:{filename}".lower())

    chunks = _chunk_text(text_content)
    batch_size = _EXTRACT_BATCH_FULL_PAGE
    entries: list[dict] = []
    pdf_default_confidence = 0.8  # local upload, reasonably trusted

    for i in range(0, len(chunks), batch_size):
        batch_chunks = chunks[i:i + batch_size]
        # #59: label clarifies meaning (total pages, not page marker)
        results_text = "\n\n".join(
            _fenced_result(f"{filename} (total pages: {page_count})", virtual_url,
                           c[:_EXTRACT_CONTENT_CHARS])
            for c in batch_chunks
        )
        # §17.209 — same gating as URL-mode (§17.208 + comment at line 1840).
        task = asyncio.create_task(_bounded_tool_call(
            messages=[
                {"role": "system", "content": _sys(EXTRACT_SYSTEM_V1)},
                {"role": "user", "content": EXTRACT_PROMPT_V1.format(topic=filename, results=results_text)},
            ],
            tools=[RECORD_ENTRIES_TOOL],
            role="model_research_extract",
            overrides=overrides,
            temperature=0.1,
            max_tokens=EXTRACT_MAX_TOKENS,
            session_id=session_id,
        ))
        async for hb in _await_with_heartbeat(
            task, {"status": "extracting", "iteration": 1},
        ):
            yield hb
        resp = task.result()

        batch_entries: list[dict] = []
        parsed_args = read_tool_args(resp)
        if parsed_args and isinstance(parsed_args.get("entries"), list):
            batch_entries = [e for e in parsed_args["entries"] if isinstance(e, dict)]
            for entry in batch_entries:
                entry["source"] = virtual_url
                llm_conf = entry.get("confidence_score")
                if (
                    isinstance(llm_conf, (int, float))
                    and 0.0 <= float(llm_conf) <= 1.0
                ):
                    entry["confidence_score"] = float(llm_conf)
                else:
                    if llm_conf is not None:
                        logger.warning(
                            "confidence_out_of_range: got=%s pdf=%s "
                            "falling_back_to=%.2f",
                            llm_conf, virtual_url, pdf_default_confidence,
                        )
                    entry["confidence_score"] = pdf_default_confidence
                entry["facet"] = "direct_pdf"
                entry["source_type"] = entry.get("source_type") or "tech_docs"
                # §17.564 — provenance so ingest_entries writes a
                # rag_entry_provenance row for PDF distill entries too.
                entry.setdefault(
                    "provenance", build_provenance(source_ref=virtual_url)
                )
            entries.extend(batch_entries)
        else:
            # Audit Finding A — same wording fix as the URL-mode site.
            reason = _classify_extract_no_entries_reason(resp, parsed_args)
            logger.warning(
                "pdf_mode_extract_no_entries: batch=%d reason=%s falling_back_to_chunks",
                i // batch_size, reason,
            )

        if not batch_entries:
            for c in batch_chunks:
                if len(c) > 50:
                    entries.append({
                        "title": filename,
                        "content": c,
                        "tags": "",
                        "source": virtual_url,
                        "confidence_score": pdf_default_confidence,
                        "source_type": "tech_docs",
                        "facet": "direct_pdf",
                        # §17.564 — provenance on the PDF chunk-fallback path.
                        "provenance": build_provenance(source_ref=virtual_url),
                    })

    yield _sse("extraction_complete", {
        "iteration": 1,
        "entries_extracted": len(entries),
    })

    # Audit Finding C — unload extract model before embed loads. See
    # _unload_ollama_model docstring for context. §17.89 — resolve the
    # model name for unload from the same role+overrides used above.
    # §17.1180 — see the identical fix in the URL-mode path: this named
    # `model_verifier`, which the extract loop above never loaded.
    await _unload_ollama_model(get_model("model_research_extract", overrides))

    async for evt in _ingest_and_finalize_direct(
        state=state,
        session_id=session_id,
        entries=entries,
        mode="direct_pdf",
        topic=filename,
        t0=t0,
        summary_overrides=overrides,
        summarize=True,
        extra_complete_fields={
            "page_count": page_count,
            "extractor_used": used,
        },
    ):
        yield evt


# =============================================================================
# Public entry points
# =============================================================================

async def run_research(
    topic: str,
    depth: str = "medium",
    domain: str | None = None,
    model_overrides: dict | None = None,
    owner: str | None = None,
) -> AsyncGenerator[str, None]:
    """Execute research, yielding SSE events. Dispatches to direct modes by prefix.

    Lifecycle is delegated to ``_run_with_session_lifecycle`` so
    ``CancelledError`` from a disconnected SSE client transitions the
    session to ``cancelled`` (not stuck in ``running`` for 30 min).
    """
    t0 = time.monotonic()
    research_domain = domain or _detect_domain(topic)

    # Determine mode + persisted depth label
    if _is_openapi_ref(topic):
        mode, state_depth = "openapi", "direct_openapi"
    elif _is_github_ref(topic):
        mode, state_depth = "github", "direct_github"
    elif _is_hf_ref(topic):
        mode, state_depth = "hf", "direct_hf"
    elif _is_so_ref(topic):
        mode, state_depth = "so", "direct_so"
    elif _is_hn_ref(topic):
        mode, state_depth = "hn", "direct_hn"
    elif _is_arxiv_ref(topic):
        mode, state_depth = "arxiv", "direct_arxiv"
    elif _is_reddit_ref(topic):
        mode, state_depth = "reddit", "direct_reddit"
    elif _is_wiki_ref(topic):
        mode, state_depth = "wiki", "direct_wiki"
    elif _is_url(topic):
        mode, state_depth = "direct_url", "direct_url"
    else:
        mode, state_depth = "topic", depth

    session_id, existing = await _guard_and_create_session(
        topic, state_depth, research_domain, owner,
    )
    if session_id is None:
        payload = {
            "message": (
                f"Research already in progress: '{existing['topic']}'"
                if existing else "Research already in progress"
            ),
            "http_status": 409,
        }
        if existing:
            payload["existing_session"] = str(existing["id"])
        yield _sse("error", payload)
        return

    state = ResearchState(topic=topic, depth=state_depth, domain=research_domain)

    # --- Direct modes: single-iteration ---
    if mode != "topic":
        async def _direct_inner():
            yield _sse("research_started", {
                "topic": topic,
                "depth": state_depth,
                "domain": state.domain,
                "max_iterations": 1,
                "session_id": session_id,
                "mode": mode,
            })
            if mode == "openapi":
                async for evt in _run_research_openapi_mode(
                    _parse_openapi_ref(topic), state, session_id, t0,
                ):
                    yield evt
            elif mode == "github":
                owner, repo, ref_hint = _parse_github_ref(topic)
                async for evt in _run_research_github_mode(
                    owner, repo, state, session_id, t0, ref_hint=ref_hint,
                ):
                    yield evt
            elif mode == "hf":
                kind, hf_id = _parse_hf_ref(topic)
                async for evt in _run_research_hf_mode(
                    kind, hf_id, state, session_id, t0,
                ):
                    yield evt
            elif mode in ("so", "hn", "arxiv", "reddit", "wiki"):
                if mode == "so":
                    value = _parse_so_ref(topic)
                elif mode == "hn":
                    value = _parse_hn_ref(topic)
                elif mode == "arxiv":
                    # arxiv keeps an (id|query) tuple — pack into a single string
                    # for the forum-mode runner; the runner re-parses to dispatch.
                    arx_mode, arx_val = _parse_arxiv_ref(topic)
                    value = f"{arx_mode}:{arx_val}"
                elif mode == "reddit":
                    # reddit: pack (subreddit, query) the same way; runner unpacks.
                    sub, q = _parse_reddit_ref(topic)
                    value = f"{sub}:{q}"
                else:  # wiki
                    value = _parse_wiki_ref(topic)
                async for evt in _run_research_forum_mode(
                    mode, value, state, session_id, t0,
                ):
                    yield evt
            elif mode == "direct_url":
                async for evt in _run_research_url_mode(
                    topic, state, session_id,
                    overrides=model_overrides, t0=t0,
                ):
                    yield evt

        async for evt in _run_with_session_lifecycle(
            session_id, _direct_inner, t0, topic,
        ):
            yield evt
        return

    # --- Topic mode (§17.89: pre-resolved model_* names dropped; helpers
    # route via role= and the same overrides dict.) ---
    async def _topic_inner():
        yield _sse("research_started", {
            "topic": topic,
            "depth": depth,
            "domain": state.domain,
            "max_iterations": state.max_iterations,
            "session_id": session_id,
        })

        decomposition = await _decompose_topic(
            topic, overrides=model_overrides, session_id=session_id,
        )
        state.outline_facets = decomposition.get("facets", [topic])
        queries = decomposition.get("queries", [])

        yield _sse("decomposition_complete", {
            "complexity": decomposition.get("topic_complexity", "medium"),
            "facets": state.outline_facets,
            "query_count": len(queries),
            # §17.1180 — when the planner failed twice and the queries are
            # concatenated from the topic, say so on the operator's surface.
            # A degraded run that looks identical to a good one is the shape
            # the evidence layer exists to prevent, one component over.
            "degraded": bool(decomposition.get("degraded")),
            "degraded_reason": decomposition.get("degraded_reason") or "",
        })

        async for evt in _execute_iteration_loop(
            state=state,
            session_id=session_id,
            initial_queries=queries,
            overrides=model_overrides,
            topic=topic,
            allow_pause=True,
        ):
            yield evt

        if state.paused:
            return

        # Item 8: summary failure must not fail the whole run.
        summary: str | None = None
        # §17.812 — the empty-corpus guard lives in `_generate_summary` itself (§17.2645), so every caller has it.
        try:
            summary_task = asyncio.create_task(
                _generate_summary(state, overrides=model_overrides)
            )
            async for hb in _await_with_heartbeat(
                summary_task, {"status": "summarizing"},
                session_id=session_id,
            ):
                yield hb
            summary = summary_task.result()
        except Exception as summary_exc:
            logger.warning(
                "summary_failed: session=%s error=%s",
                session_id, summary_exc, exc_info=True,
            )
            yield _sse("warning", {
                "stage": "summary",
                "message": f"Summary generation failed: {summary_exc}",
                "session_id": session_id,
            })

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        await _update_session_iteration(session_id, state)
        await _finalize_session(session_id, "completed", elapsed_ms, summary)

        yield _sse("research_complete", _build_research_complete_payload(
            state, session_id,
            mode="topic",
            duration_ms=elapsed_ms,
            topic=topic,
            summary=summary,
        ))

    async for evt in _run_with_session_lifecycle(
        session_id, _topic_inner, t0, topic,
    ):
        yield evt


async def resume_research(
    session_id: str,
    user_reply: str,
    model_overrides: dict | None = None,
) -> AsyncGenerator[str, None]:
    """Resume paused session. Atomic claim prevents two concurrent resumers (#3)."""
    t0 = time.monotonic()

    row = await _load_session_for_resume(session_id)
    if row is None:
        yield _sse("error", {
            "message": f"Session not found: {session_id}",
            "http_status": 404,
        })
        return

    if row["status"] != "paused_awaiting_reply":
        yield _sse("error", {
            "message": f"Session is not awaiting reply (status={row['status']})",
            "session_id": session_id,
            "http_status": 409,
        })
        return

    expires = row.get("pause_expires_at")
    if expires is not None:
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) >= expires:
            await _finalize_session(
                session_id, "cancelled",
                int((time.monotonic() - t0) * 1000),
                error_message="Pause expired before reply received",
                only_if_live=True,   # §17.2646
            )
            yield _sse("error", {
                "message": "Pause expired; session cancelled",
                "session_id": session_id,
                "http_status": 410,
            })
            return

    reply = (user_reply or "").strip()
    if not reply:
        yield _sse("error", {
            "message": "Reply cannot be empty",
            "session_id": session_id,
            "http_status": 400,
        })
        return

    # Atomic claim — loses to any concurrent resumer on the same session
    claimed = await _atomic_claim_for_resume(session_id, reply)
    if not claimed:
        yield _sse("error", {
            "message": "Session was claimed by another resumer or changed status",
            "session_id": session_id,
            "http_status": 409,
        })
        return

    state = _rehydrate_state(row)
    topic = row["topic"]

    async def _resume_inner():
        yield _sse("research_resumed", {
            "session_id": session_id,
            "topic": topic,
            "iteration": state.iteration,
            "reply": reply,
        })

        # #142: targeted decompose with reply as gap_focus (replaces 2-query seed)
        decomposition = await _decompose_topic(
            topic,
            overrides=model_overrides,
            existing_facets=state.outline_facets,
            gap_focus=reply,
            session_id=session_id,
        )
        new_queries = decomposition.get("queries", [])

        yield _sse("decomposition_complete", {
            "complexity": decomposition.get("topic_complexity", "medium"),
            "facets": decomposition.get("facets", []),
            "query_count": len(new_queries),
            "resumed": True,
        })

        async for evt in _execute_iteration_loop(
            state=state,
            session_id=session_id,
            initial_queries=new_queries,
            overrides=model_overrides,
            topic=topic,
            allow_pause=False,
        ):
            yield evt

        # Item 8: summary failure must not fail the whole resume.
        summary: str | None = None
        try:
            summary_task = asyncio.create_task(
                _generate_summary(state, overrides=model_overrides)
            )
            async for hb in _await_with_heartbeat(
                summary_task, {"status": "summarizing"},
                session_id=session_id,
            ):
                yield hb
            summary = summary_task.result()
        except Exception as summary_exc:
            logger.warning(
                "resume_summary_failed: session=%s error=%s",
                session_id, summary_exc, exc_info=True,
            )
            yield _sse("warning", {
                "stage": "summary",
                "message": f"Summary generation failed: {summary_exc}",
                "session_id": session_id,
            })

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        await _update_session_iteration(session_id, state)
        await _finalize_session(session_id, "completed", elapsed_ms, summary)

        yield _sse("research_complete", _build_research_complete_payload(
            state, session_id,
            mode="topic",
            duration_ms=elapsed_ms,
            topic=topic,
            summary=summary,
            resumed_from_pause=True,
        ))

    async for evt in _run_with_session_lifecycle(
        session_id, _resume_inner, t0, topic,
    ):
        yield evt


async def run_research_pdf(
    pdf_bytes: bytes,
    filename: str,
    extractor: str = "auto",
    domain: str | None = None,
    model_overrides: dict | None = None,
    owner: str | None = None,
) -> AsyncGenerator[str, None]:
    """Entry point for PDF research (called from /research/pdf endpoint).

    Lifecycle is delegated to ``_run_with_session_lifecycle`` so client
    disconnect finalizes the session as ``cancelled`` instead of orphaning
    it in ``running`` until the 30-min reaper.
    """
    t0 = time.monotonic()
    research_domain = domain or _detect_domain(filename)

    session_id, existing = await _guard_and_create_session(
        filename, "direct_pdf", research_domain, owner,
    )
    if session_id is None:
        payload = {
            "message": (
                f"Research already in progress: '{existing['topic']}'"
                if existing else "Research already in progress"
            ),
            "http_status": 409,
        }
        if existing:
            payload["existing_session"] = str(existing["id"])
        yield _sse("error", payload)
        return

    state = ResearchState(
        topic=filename, depth="direct_pdf", domain=research_domain,
    )

    async def _pdf_inner():
        yield _sse("research_started", {
            "topic": filename,
            "depth": "direct_pdf",
            "domain": state.domain,
            "max_iterations": 1,
            "session_id": session_id,
            "mode": "direct_pdf",
            "bytes": len(pdf_bytes),
        })
        async for evt in _run_research_pdf_mode(
            pdf_bytes=pdf_bytes,
            filename=filename,
            extractor=extractor,
            state=state,
            session_id=session_id,
            overrides=model_overrides,
            t0=t0,
        ):
            yield evt

    async for evt in _run_with_session_lifecycle(
        session_id, _pdf_inner, t0, filename,
    ):
        yield evt


# ---------------------------------------------------------------------------
# §17.481 — background research kickoff (web launcher / fire-and-forget)
# ---------------------------------------------------------------------------

# Strong refs to in-flight background research tasks. asyncio.create_task only
# holds a weak ref, so without this the GC could collect a task mid-research
# and strand its session in 'running'. Mirrors §17.454's Phase-1 pattern.
_RESEARCH_BACKGROUND_TASKS: set[asyncio.Task] = set()


async def run_research_in_background(
    topic: str,
    depth: str = "medium",
    domain: str | None = None,
    model_overrides: dict | None = None,
    owner: str | None = None,
) -> None:
    """§17.481 — drain ``run_research`` to completion off the request path so a
    web/CLI caller can fire-and-forget. ``run_research`` owns its session
    lifecycle (``_run_with_session_lifecycle`` finalizes the row on success,
    error, or cancellation), so we just consume the generator; any unexpected
    error is logged. §17.820 — ``owner`` threads the creating principal into
    the session row (the old /web caller ran as admin and never stamped it)."""
    try:
        async for _ in run_research(
            topic=topic, depth=depth, domain=domain,
            model_overrides=model_overrides, owner=owner,
        ):
            pass
    except Exception:
        logger.exception("research_background_failed: topic=%s", (topic or "")[:80])


def spawn_research_background(
    topic: str,
    depth: str = "medium",
    domain: str | None = None,
    model_overrides: dict | None = None,
    owner: str | None = None,
) -> asyncio.Task:
    """§17.481 — fire-and-forget background research with a strong ref so it
    survives GC, plus a done-callback to release the ref on completion."""
    task = asyncio.create_task(
        run_research_in_background(
            topic, depth=depth, domain=domain, model_overrides=model_overrides,
            owner=owner,
        )
    )
    _RESEARCH_BACKGROUND_TASKS.add(task)
    task.add_done_callback(_RESEARCH_BACKGROUND_TASKS.discard)
    return task
