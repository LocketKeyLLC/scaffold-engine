"""Extraction primitives for research_agent — URL/GitHub/OpenAPI ref parsing,
bounded HTTP fetch, PDF extraction, chunking, SearXNG response caching,
source scoring."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import sys
from pathlib import Path
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

from app.config import settings
from app.modules.gt_extractor import TOPIC_KEYWORDS
from app.utils import pdf_extract_worker
from app.utils.api_path import UnsafePathError, safe_segments
from app.utils.http_clients import get_generic_http_client
from app.utils.pdf_extract_worker import extract_pdfplumber, extract_pypdf
from app.utils.page_extract import PageExtractFailed, PageExtractTimeout, run_extract
# §17.2029 / §17.2930 — the PDF-text head lives with the pure page extraction (app/utils/page_text.py)
from app.utils.page_text import PDF_TEXT_HEAD, is_pdf_text  # noqa: F401 (is_pdf_text: re-exported)
# §17.829 — re-export for backward compatibility (see the note at the guard's
# original location, ~:440); the guard itself lives in net_guard now.
from app.utils.net_guard import _PRIVATE_HOSTNAMES, _is_public_host
from app.utils.safe_fetch import (
    FetchRefused,
    bounded_fetch,
    bounded_fetch_impersonated,
    is_refused_connect,
)
from app.utils.topic_detection import detect_topic_id

logger = logging.getLogger("scaffold.research.extractors")


def _ra():
    """Lazy lookup of the research_agent module so tests that patch
    ``app.modules.research_agent.X`` (e.g. ``get_generic_http_client``,
    ``_extract_pypdf``) affect calls made from this module.

    The split on 2026-05-05 moved several helpers out of research_agent;
    tests still target the research_agent namespace, so we resolve the
    relevant dependencies through it at call-time.
    """
    import app.modules.research_agent as _m  # local to avoid import cycle at module load
    return _m


# =============================================================================
# Module constants
# =============================================================================

SEARXNG_CACHE_TTL_SECONDS = 3600

DOMAIN_SCORES: dict[str, float] = {
    "arxiv.org": 0.95, "ieee.org": 0.95, "acm.org": 0.95,
    "docs.python.org": 0.90, "docs.microsoft.com": 0.90,
    "learn.microsoft.com": 0.90, "developer.mozilla.org": 0.90,
    "kubernetes.io": 0.90, "docs.docker.com": 0.90,
    "pytorch.org": 0.90, "huggingface.co": 0.90,
    "github.com": 0.80, "stackoverflow.com": 0.80,
    "wiki.archlinux.org": 0.80,
    "medium.com": 0.60, "dev.to": 0.60, "towardsdatascience.com": 0.60,
    "reddit.com": 0.50,
}
DEFAULT_SOURCE_SCORE = 0.50

# §17.503 — engine lists refreshed to engines that actually respond on this
# SearXNG instance (measured 2026-06-13). The prior lists leaned on `google`
# (Suspended: access denied), `bing`, `stackoverflow`, `pypi`, `crossref`,
# `semantic_scholar`, `google news`, `bing news` — all returning 0 here — so
# `it`/`science`/`news` research got near-zero curated results and fell back to
# whatever the (now-removed) `categories` param dragged in (MDN). Each category
# now carries a reliable general-web backbone (duckduckgo + startpage) plus its
# specialist engines. Revisit if the SearXNG engine roster changes.
# §17.712 — every set leads with a BROAD general-web backbone, because engine
# reliability rotates: duckduckgo/startpage/brave/google/qwant all CAPTCHA or
# rate-limit intermittently, and when the 1-2 engines in a narrow set are all
# blocked the query returns 0 (the reported "is Zenarmor free or paid → 0
# results": the old "it" set was github,duckduckgo,startpage — github is a CODE
# engine, useless for a pricing question, and both general engines were CAPTCHA'd
# while `bing` — not in the set — was up). SearXNG aggregates across engines, so
# breadth is free resilience: a CAPTCHA'd engine just contributes nothing.
# Category-specific engines (github/arxiv/scholar) are ADDED to the backbone,
# not used alone. `bing` is included (the §17.503 "google/bing dead" note is
# stale — bing is currently the most reliable general engine here).
# §17.991 — duckduckgo REMOVED. It blackholes this host: html.duckduckgo.com,
# lite.duckduckgo.com and duckduckgo.com all time out at 20s (3/3 direct
# attempts from the searxng container) while bing (0.41s) and wikipedia (0.30s)
# answer fine from the same place, so it is not egress. SearXNG waits for the
# slowest engine, so naming a dead one cost EVERY search the full 3.0s
# request_timeout: measured back-to-back, 3.006s / 3.006s / 0.181s — the third
# only fast because ddg had finally self-suspended.
#
# Disabling it in searxng's settings.yml is NOT sufficient and that was worth
# learning: `disabled: true` governs the DEFAULT engine set, and every caller
# here passes an explicit `engines=` list, which overrides it. Verified both
# ways — a default-set search does not query ddg; an explicit one still does.
# §17.1005 — the Q&A/code engines added. This engine's queries are
# overwhelmingly technical (it plans and executes build tasks), and SearXNG has
# 88 engines enabled while we were using five. Measured on real work from the
# live homelab job, same query, same minute:
#
#   "proxmox reverse proxy nginx"   bing 10  |  +github,stackoverflow,superuser,askubuntu 32
#   "wireguard vpn server setup"    bing 10  |  +the same four                            58
#
# and the titles are the difference between a vendor download page and "Why
# can't I get Nginx reverse proxy...". These four also have no commercial
# incentive to rate-limit a self-hoster, which is the failure mode that took
# out brave/mojeek/startpage/qwant/google here.
#
# NOT added, though they answer: `mdn` and `docker hub` return 20 results for
# anything, with titles like "Setup | Environment Setup" — loose keyword
# matches, the same shape as the §17.988 Best Buy corpus. Responsive is not the
# same as useful.
#
# `brave`/`mojeek` are kept in the list on purpose: they are
# currently refused by IP or CAPTCHA, but §17.1003's cooldown drops them
# automatically after three consecutive failures and retries them later, so
# they cost little while blocked and return on their own if the block lifts.
# §17.3550 — `startpage` (and `startpage news`) are NOT: searxng 2026.12 marks them `inactive` (a proof-of-work
# captcha it cannot answer), so SearXNG never loads them. An engine it never loaded is dropped from `engines=`
# without appearing in `unresponsive_engines`, so the cooldown never sees it fail and it never comes back on its
# own — it only kept /health's missing_engines warning lit. Re-add it only with `inactive: false` in settings.yml.
# §17.1435 — `google cse` FIRST: the instance enables it by default (use_default_settings), and on
# 2026-10-08 it was the ONLY general engine answering -- brave/mojeek/stackoverflow/superuser/askubuntu
# suspended, startpage failing -- while it was absent from this list. Every walkthrough's research then
# came from Bing alone, which answered "Spectrum SAX1V1K port forwarding My Spectrum app steps" with
# Spectrum's homepage, and the router walkthrough asked the operator to describe their screens.
_GENERAL_BACKBONE = ("google cse,bing,brave,mojeek,"
                     "github,stackoverflow,superuser,askubuntu")
CATEGORY_ENGINES: dict[str, str] = {
    # §17.1005 — github/stackoverflow/superuser/askubuntu moved INTO the
    # backbone, so `it` no longer needs to append them. Kept as a distinct
    # entry (rather than aliasing the backbone) so a future IT-only engine has
    # somewhere obvious to go.
    "it": _GENERAL_BACKBONE,
    "science": f"arxiv,google scholar,{_GENERAL_BACKBONE}",
    # §17.991 — "duckduckgo news" is the same blocked host and times out
    # identically; dropped with the rest of the ddg engines.
    # §17.2089 — the NEWS engines, not the general backbone. "news" used to be
    # the backbone itself, which carries `github`: the paper lab's "CAT stock
    # news" filed GitHub repos ("<user>/Catalyst", ...) as Caterpillar news, 22
    # of 187 stored items. Measured 2026-11-30 on this instance for "Dominion
    # Energy stock": these six returned 45 results, all articles (bing news +
    # brave.news answering; google news "access denied" and reuters "HTTP
    # error", which §17.1003's cooldown drops on its own). Mixing the general
    # web engines back in pushed quote pages to the top (bing outranks every
    # news engine), so breadth here is the callers' 0-results fallback to
    # SEARXNG_FALLBACK_ENGINES, not the backbone.
    "news": "bing news,brave.news,google news,reuters,wikinews",   # §17.3550
    "general": _GENERAL_BACKBONE,
}
# §17.712 — the 0-results fallback set: the widest general net (adds qwant +
# wikipedia). Retried once when the category engines return nothing, so a single
# transient CAPTCHA can't zero a query.
SEARXNG_FALLBACK_ENGINES = "google cse,bing,brave,mojeek,qwant,wikipedia"   # §17.991 · §17.1435 · §17.3550

# §17.729 — generic filler that carries no topic signal, so a result matching
# ONLY these isn't really relevant. Kept small + deliberately tech-flavored:
# `bing` (an aggressive keyword-matcher and, per rotation, often the sole live
# engine) latches onto words like "current"/"install"/"download" and returns
# navigational junk ("Current | Future of Banking", "Download Google Chrome")
# for technical queries. Dropping filler-only matches is what makes that junk
# fall out of the relevance gate below.
_QUERY_FILLER = frozenset({
    "the", "a", "an", "to", "of", "for", "on", "in", "and", "or", "with", "how",
    "do", "i", "my", "is", "are", "can", "you", "me", "step", "steps", "walk",
    "through", "guide", "help", "need", "want", "get", "set", "up", "setup",
    "install", "installing", "installation", "download", "configure", "current",
    "latest", "new", "version", "release", "server", "using", "use", "make",
    "run", "running", "it", "this", "that", "what", "which", "best", "way",
})


def _query_tokens(query: str) -> set[str]:
    """Distinctive content tokens of a query (lowercased, ≥3 chars, filler +
    pure-number tokens removed) — the words a relevant result should actually
    share. Splits on non-alphanumerics so 'Pi-hole' → {'pi','hole'}."""
    toks = {t for t in re.split(r"[^a-z0-9]+", query.lower()) if len(t) >= 3}
    return {t for t in toks if t not in _QUERY_FILLER and not t.isdigit()}


def relevant_search_results(
    query: str, results: list[dict], *,
    title_key: str = "title", content_key: str = "content",
) -> list[dict]:
    """§17.729 — drop results that share NO distinctive token with the query.

    Defends every SearXNG path against keyword-matcher pollution regardless of
    which engines are live this minute. Conservative by construction: when the
    query has no distinctive tokens (all filler) there's nothing to judge on, so
    ALL results are kept — the filter only ever removes clearly-off-topic hits,
    never returns fewer than the query lets it judge. Order preserved.
    """
    want = _query_tokens(query)
    if not want:
        return results
    # §17.1436 — one shared word was enough, so "Spectrum" alone let Spectrum's HOMEPAGE and BILLING page
    # through for "Spectrum SAX1V1K port forwarding My Spectrum app steps" -- ranked first, they were the
    # pages the deep fetch read, while the support page with the exact steps sat lower. Now: a query with
    # 4+ distinctive words needs 2 of them (a short query keeps 1: "Zenarmor pricing" answers "Zenarmor free
    # vs paid"); a bare homepage ranks behind every page with content; and within that, by how many of the
    # query's words a result shares (stable within a tie).
    need = 2 if len(want) >= 4 else 1
    scored: list[tuple[int, int, int, dict]] = []
    for i, r in enumerate(results):
        hay = f"{r.get(title_key, '')} {r.get(content_key, '')}".lower()
        have = {t for t in re.split(r"[^a-z0-9]+", hay) if len(t) >= 3}
        n = len(want & have)
        if n >= need:
            # a bare homepage ranks LAST (kept when it is all there is: it can be the answer to "what is X")
            scored.append((1 if _is_bare_homepage(str(r.get("url") or "")) else 0, -n, i, r))
    return [r for *_k, r in sorted(scored, key=lambda x: (x[0], x[1], x[2]))]


def _is_bare_homepage(url: str) -> bool:
    """`https://www.spectrum.com/` or `https://www.spectrum.net/?msockid=…` -- a site's front door."""
    if not url:
        return False
    from urllib.parse import urlparse
    try:
        u = urlparse(url)
    except Exception:
        return False
    return bool(u.netloc) and u.path in ("", "/")

_EXTRACT_BATCH_FULL_PAGE = 5
_EXTRACT_BATCH_SNIPPET = 10

# §17.854 (audit D3) — per-entry char budget the distiller actually SEES. The old
# extract loops sliced ``content[:600]`` while ``_chunk_text`` produces chunks up
# to ``1500*4 = 6000`` chars, so the LLM distiller saw ~10% of each fetched chunk
# (the non-LLM bypass path ingested the FULL chunk — the fallback was better
# grounded than the primary path). Matched to the chunk bound so a full chunk
# passes through untruncated; short SearXNG snippets are unaffected (< budget).
_EXTRACT_CONTENT_CHARS = 6000


# =============================================================================
# Helpers: source scoring, domain detection, confidence resolution
# =============================================================================

def _score_source(url: str) -> float:
    """Reliability score (0.0–1.0) based on URL domain.

    Item 11 — Matches on exact host or registrable-suffix only. Substring
    matching (``if domain_key in hostname``) is vulnerable to lookalike
    hostnames such as ``fake-github.com.evil.tld`` scoring as ``github.com``.
    """
    try:
        hostname = urlparse(url).hostname or ""
    except Exception:
        return DEFAULT_SOURCE_SCORE
    host = hostname.lower().removeprefix("www.")
    if not host:
        return DEFAULT_SOURCE_SCORE
    for domain_key, score in DOMAIN_SCORES.items():
        if host == domain_key or host.endswith("." + domain_key):
            return score
    return DEFAULT_SOURCE_SCORE


def _detect_domain(topic: str) -> str:
    """Map research topic to Milvus partition domain via keyword scoring.

    §17.501 — pass ``default=0`` (a topic_id NOT in ``topic_to_domain``,
    whose keys are 1-6) so a topic that matches NO keywords falls through
    to ``settings.default_domain`` ("eng") via the ``.get`` fallback below.
    Previously ``default=1`` routed every keyword-less topic to topic_id 1
    → the "llm" partition, contradicting the documented ``default_domain``
    and stranding e.g. homelab/infra research in "llm" where domain-pinned
    queries miss it. (Cross-domain ``domain=None`` retrieval still found it,
    which is why the mis-routing was silent.)
    """
    topic_id = detect_topic_id(topic, TOPIC_KEYWORDS, default=0)
    return settings.topic_to_domain.get(topic_id, settings.default_domain)


def _resolve_confidence(entry_value, source_url: str) -> float:
    """Prefer LLM-provided confidence if valid [0.0, 1.0]; fall back to URL heuristic.

    Logs a warning when the LLM value is out of range.
    """
    if isinstance(entry_value, (int, float)):
        v = float(entry_value)
        if 0.0 <= v <= 1.0:
            return v
        logger.warning(
            "confidence_out_of_range: got=%s url=%s falling_back_to_url_score",
            entry_value, source_url,
        )
    return _score_source(source_url)


# =============================================================================
# URL / GitHub / OpenAPI parsing + fetching
# =============================================================================

def _is_url(s: str) -> bool:
    try:
        p = urlparse(s.strip())
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


_GITHUB_REF_RE = re.compile(r"^[A-Za-z0-9._\-/]{1,128}$")


def _is_github_ref(s: str) -> bool:
    if not s.startswith("github:"):
        return False
    rest = s[len("github:"):].strip()
    # Strip optional @<ref> suffix before validating owner/repo shape.
    repo_part = rest.split("@", 1)[0]
    parts = repo_part.split("/")
    return len(parts) == 2 and all(parts) and "." not in parts[0]


def _parse_github_ref(s: str) -> tuple[str, str, str | None]:
    """Parse ``github:owner/repo[@<tag|sha>]``.

    Returns ``(owner, repo, ref_hint)``. ``ref_hint`` is ``None`` when no
    ``@<ref>`` is given (caller resolves to latest release / default
    branch). Raises ``ValueError`` on malformed input.
    """
    if not _is_github_ref(s):
        raise ValueError(f"Malformed GitHub ref: {s!r} (expected 'github:owner/repo[@<ref>]')")
    rest = s[len("github:"):].strip()
    if "@" in rest:
        repo_part, ref_hint = rest.split("@", 1)
        ref_hint = ref_hint.strip() or None
        if ref_hint is not None and not _GITHUB_REF_RE.match(ref_hint):
            raise ValueError(
                f"Malformed GitHub ref: {s!r} (ref_hint {ref_hint!r} fails "
                f"{_GITHUB_REF_RE.pattern})"
            )
    else:
        repo_part = rest
        ref_hint = None
    owner, repo = repo_part.split("/", 1)
    owner, repo = owner.strip(), repo.strip()
    if not owner or not repo:
        raise ValueError(f"Malformed GitHub ref: {s!r} (empty owner or repo)")
    # §17.2634 — the shared segment validator: no '.'/'..' (literal or
    # percent-encoded) reaches the token-authenticated GitHub client.
    try:
        safe_segments(owner, max_segments=1)
        safe_segments(repo, max_segments=1)
        if ref_hint is not None:
            safe_segments(ref_hint)
    except UnsafePathError as e:
        raise ValueError(f"Malformed GitHub ref: {s!r} ({e})") from e
    return owner, repo, ref_hint


_HF_KINDS: frozenset[str] = frozenset({"model", "dataset", "paper", "space", "doc"})
_HF_ID_RE = re.compile(r"^[A-Za-z0-9._\-/]{1,128}$")


def _is_hf_ref(s: str) -> bool:
    if not s.startswith("hf:"):
        return False
    rest = s[len("hf:"):].strip()
    if "/" not in rest:
        return False
    kind, _ = rest.split("/", 1)
    return kind in _HF_KINDS


def _parse_hf_ref(s: str) -> tuple[str, str]:
    """Parse ``hf:<kind>/<id>`` → ``(kind, id_)``.

    ``kind`` ∈ {model, dataset, paper, space}. ``id_`` may contain slashes
    (e.g., ``microsoft/phi-2``) but is constrained to alphanumerics, `.`,
    `_`, `-`, `/`, capped at 128 chars.

    Raises ``ValueError`` on malformed input.
    """
    if not _is_hf_ref(s):
        raise ValueError(
            f"Malformed HF ref: {s!r} (expected 'hf:<kind>/<id>' where kind ∈ "
            f"{sorted(_HF_KINDS)})"
        )
    rest = s[len("hf:"):].strip()
    kind, id_ = rest.split("/", 1)
    id_ = id_.strip()
    if not id_:
        raise ValueError(f"Malformed HF ref: {s!r} (empty id)")
    if not _HF_ID_RE.match(id_):
        raise ValueError(f"Malformed HF ref: {s!r} (id {id_!r} fails {_HF_ID_RE.pattern})")
    # §17.2634 — the shared segment validator: no '.'/'..' segment reaches
    # the token-authenticated HF client.
    try:
        safe_segments(id_)
    except UnsafePathError as e:
        raise ValueError(f"Malformed HF ref: {s!r} ({e})") from e
    return kind, id_


# Forum prefixes — value after the prefix is a free-form query string.
# We allow spaces / mixed case so users can write `so:list comprehension python`.

_ARXIV_ID_RE = re.compile(
    r"^[0-9]{4}\.[0-9]{4,5}(v[0-9]+)?$|^[a-z\-]+(\.[A-Za-z\-]+)?/[0-9]{7}$"
)


def _is_so_ref(s: str) -> bool:
    return s.startswith("so:") and bool(s[len("so:"):].strip())


def _parse_so_ref(s: str) -> str:
    if not _is_so_ref(s):
        raise ValueError(f"Malformed SO ref: {s!r} (expected 'so:<query>')")
    return s[len("so:"):].strip()


def _is_hn_ref(s: str) -> bool:
    return s.startswith("hn:") and bool(s[len("hn:"):].strip())


def _parse_hn_ref(s: str) -> str:
    if not _is_hn_ref(s):
        raise ValueError(f"Malformed HN ref: {s!r} (expected 'hn:<query>')")
    return s[len("hn:"):].strip()


# Allowlist locked in code (not config) so widening trust requires a
# code change, not an env-var override. Lowercased for case-insensitive
# compare.
REDDIT_ALLOWLIST_LOWER: frozenset[str] = frozenset({
    "machinelearning",
    "localllama",
})


def _is_reddit_ref(s: str) -> bool:
    if not s.startswith("reddit:"):
        return False
    rest = s[len("reddit:"):].strip()
    return ":" in rest and all(part.strip() for part in rest.split(":", 1))


def _parse_reddit_ref(s: str) -> tuple[str, str]:
    """Parse ``reddit:<subreddit>:<query>`` → ``(subreddit, query)``.

    Subreddit is checked against ``REDDIT_ALLOWLIST_LOWER``; anything
    outside is rejected at parse time. Case is preserved in the returned
    tuple (Reddit URLs are case-sensitive for display) but matched
    case-insensitively against the allowlist.
    """
    if not _is_reddit_ref(s):
        raise ValueError(
            f"Malformed Reddit ref: {s!r} (expected 'reddit:<subreddit>:<query>')"
        )
    rest = s[len("reddit:"):].strip()
    sub, query = rest.split(":", 1)
    sub = sub.strip()
    query = query.strip()
    if not query:
        raise ValueError(f"Malformed Reddit ref: {s!r} (empty query)")
    if sub.lower() not in REDDIT_ALLOWLIST_LOWER:
        raise ValueError(
            f"Subreddit {sub!r} not in allowlist "
            f"({sorted(REDDIT_ALLOWLIST_LOWER)})"
        )
    return sub, query


def _is_wiki_ref(s: str) -> bool:
    return s.startswith("wiki:") and bool(s[len("wiki:"):].strip())


def _parse_wiki_ref(s: str) -> str:
    if not _is_wiki_ref(s):
        raise ValueError(f"Malformed Wiki ref: {s!r} (expected 'wiki:<topic>')")
    return s[len("wiki:"):].strip()


def _is_arxiv_ref(s: str) -> bool:
    return s.startswith("arxiv:") and bool(s[len("arxiv:"):].strip())


def _parse_arxiv_ref(s: str) -> tuple[str, str]:
    """Parse ``arxiv:<value>[:full]`` → ``(mode, value)``.

    ``mode`` ∈ ``{"id", "id_full", "query"}``:

    - ``id``       — value matches the arXiv ID format (``YYYY.NNNNN``
      with optional ``vN`` suffix, or legacy ``cat/0501001``). Abstract
      only; existing default behavior.
    - ``id_full``  — same as ``id`` but with a ``:full`` suffix.
      Triggers the full-PDF ingest path (§17.123): fetches
      ``arxiv.org/pdf/<id>.pdf``, extracts via pypdf, chunks, ingests.
    - ``query``    — free-text search.

    ``:full`` after a non-ID value is malformed.
    """
    if not _is_arxiv_ref(s):
        raise ValueError(f"Malformed arXiv ref: {s!r} (expected 'arxiv:<id|query>[:full]')")
    value = s[len("arxiv:"):].strip()

    if value.endswith(":full"):
        candidate = value[:-len(":full")].strip()
        if _ARXIV_ID_RE.match(candidate):
            return ("id_full", candidate)
        raise ValueError(
            f"Malformed arXiv ref: {s!r} "
            "(`:full` suffix requires a valid arXiv ID prefix)"
        )

    mode = "id" if _ARXIV_ID_RE.match(value) else "query"
    return mode, value


def _is_openapi_ref(s: str) -> bool:
    if not s.startswith("openapi:"):
        return False
    rest = s[len("openapi:"):].strip()
    return rest.startswith("http://") or rest.startswith("https://")


def _parse_openapi_ref(s: str) -> str:
    if not _is_openapi_ref(s):
        raise ValueError(f"Malformed OpenAPI ref: {s!r}")
    return s[len("openapi:"):].strip()


_ROBOTS_MAX_BYTES = 512 * 1024


def _guard(u: str) -> tuple[bool, str]:
    """The URL check every hop of every fetch here runs — resolved through this
    module's ``_is_public_host`` at call time so its patch target keeps working."""
    return _is_public_host(u)


async def _robots_allowed(url: str, user_agent: str = "ScaffoldEngine/1.0") -> bool:
    """Fail-open robots.txt check.

    Item 12 — Uses shared persistent client with per-call timeout override.
    §17.854 (audit D2) — a private/link-local target is never fetched (fail-open
    WITHOUT fetching: the main fetch's own guard rejects it right after).
    §17.2152 — through ``safe_fetch.bounded_fetch``: redirects hop by hop with
    each hop checked first (it followed them inside httpx before), a 512 KiB
    cap (it buffered the whole answer), and the total deadline.
    """
    try:
        p = urlparse(url)
        robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
        client = _ra().get_generic_http_client()
        try:
            r = await bounded_fetch(
                client, robots_url, max_bytes=_ROBOTS_MAX_BYTES,
                timeout=settings.research_fetch_timeout,
                body_for=lambda st: st < 400, guard=_guard,
            )
        except FetchRefused as e:
            logger.debug("robots_check_refused: url=%s reason=%s", url, e.reason)
            return True
        if r.status >= 400:
            return True
        rp = RobotFileParser()
        rp.parse(r.text().splitlines())
        return rp.can_fetch(user_agent, url)
    except Exception as e:
        logger.debug("robots_check_failed: url=%s error=%s", url, e)
        return True


# §17.829 (plan 7.4) — the §17.93 SSRF guard (_is_public_host and its
# _PRIVATE_HOSTNAMES set) moved to app/utils/net_guard.py: dependency-light,
# so the guard tests run in the cloud ci-smoke PR gate (this module's
# pdfplumber/trafilatura imports kept them out). Re-exported via the top-of-
# file import so existing callers and mock patch targets keep working.


async def _fetch_impersonated(url: str, *, cap: int, timeout: float,
                              outcome: dict | None = None,
                              deadline_s: float | None = None) -> str | None:
    """§17.1066 — the one retry with a browser fingerprint (curl_cffi).
    Fingerprint-based bot blocks (Stack Exchange, Medium, Quora) answer a
    plain client with 403; the same request with a Chrome TLS/HTTP2
    fingerprint usually succeeds. Returns None on any failure; never raises.

    §17.2105 — a non-200 answer is reported in ``outcome["status"]`` for the
    caller's one line per URL; logged (INFO) here only when no ``outcome``.

    §17.2152/2153 — through ``safe_fetch.bounded_fetch_impersonated``: each
    redirect hop checked BEFORE it is requested and its connection pinned to
    the checked addresses (curl followed up to 5 hops itself and the final URL
    was checked after), the body streamed against ``cap`` (it was buffered
    whole first), and the total deadline."""
    try:
        r = await bounded_fetch_impersonated(
            url, max_bytes=cap, timeout=timeout, deadline_s=deadline_s,
            headers={"Accept-Language": "en-US,en;q=0.9"},
            body_for=lambda st: st == 200, guard=_guard,
        )
    except ImportError as exc:
        logger.warning("url_fetch_impersonate_unavailable: %s", exc)
        return None
    except FetchRefused as exc:
        logger.warning("url_fetch_impersonate_refused: url=%s reason=%s", url, exc)
        return None
    except Exception as exc:
        logger.warning("url_fetch_impersonate_failed: url=%s error=%s", url, exc)
        return None
    if r.status != 200:
        if outcome is not None:
            outcome["status"] = r.status
        else:
            logger.info("url_fetch_impersonate_status: url=%s status=%d", url, r.status)
        return None
    body = r.body or b""
    try:
        if _is_pdf(body, r.headers.get("content-type", "")):
            return await _pdf_body_text(body, url)                     # §17.2029
        return r.text()
    except Exception as exc:
        logger.warning("url_fetch_impersonate_failed: url=%s error=%s", url, exc)
        return None


async def _fetch_url_bounded(
    url: str, max_bytes: int | None = None, timeout: float | None = None,
    failure: dict | None = None,
) -> str | None:
    """Stream-fetch with hard byte cap. Returns text or None on failure/cap.

    §17.612 — ``timeout`` overrides ``settings.research_url_fetch_timeout`` so
    callers with a tighter budget (topic-mode fetch uses research_fetch_timeout)
    can route through this single hardened choke point without loosening it.

    §17.831 (plan 8.1) — pass ``failure={}`` to learn WHY a fetch returned
    None: ``failure["reason"]`` is set to one of ``ssrf_rejected`` /
    ``ssrf_redirect_rejected`` / ``too_many_redirects`` / ``http_<status>`` /
    ``size_cap_exceeded`` / ``timeout`` / ``fetch_error``. Callers that don't
    care pass nothing and see the exact pre-§17.831 behavior.

    §17.2151/2152 — the fetch is ``safe_fetch.bounded_fetch``: every redirect
    hop checked before it is requested, connections pinned to checked
    addresses, and ONE wall-clock deadline (``research_fetch_total_deadline_s``)
    over the plain fetch, every hop, the body and the impersonated retry — the
    httpx timeout is per operation, so a byte-dripping host held a fetch slot
    indefinitely.
    """
    def _fail(reason: str) -> None:
        if failure is not None:
            failure["reason"] = reason
    # §17.93 — SSRF guard, up front (before pacing). §17.597 — off the event
    # loop (blocking getaddrinfo). bounded_fetch re-checks every hop.
    ok, reason = await asyncio.to_thread(_is_public_host, url)
    if not ok:
        logger.warning("url_fetch_rejected_ssrf: url=%s reason=%s", url, reason)
        _fail("ssrf_rejected")
        return None
    cap = max_bytes or settings.research_max_url_bytes
    op_timeout = timeout if timeout is not None else settings.research_url_fetch_timeout
    # §17.1069 — per-host pacing + cooldown (the Stack Exchange throttle was
    # earned by volume, not by fingerprint).
    pacer = None
    if settings.research_fetch_host_min_interval_s > 0 or settings.research_fetch_host_cooldown_s > 0:
        from app.modules.fetch_pacing import get_pacer, host_of
        pacer = get_pacer()
        waited = await pacer.acquire(url)
        if waited is None:
            logger.info("url_fetch_skipped_cooldown: url=%s cooldown_s=%.0f", url, pacer.cooldown_remaining(host_of(url)))
            _fail("host_cooldown")
            return None
    loop = asyncio.get_running_loop()
    deadline_at = loop.time() + settings.research_fetch_total_deadline_s
    try:
        # Item 12 — shared persistent client; per-call timeout override.
        client = _ra().get_generic_http_client()
        resp = await bounded_fetch(
            client, url, max_bytes=cap, timeout=op_timeout,
            headers={"User-Agent": "ScaffoldEngine/1.0"},
            deadline_s=settings.research_fetch_total_deadline_s,
            body_for=lambda st: st == 200, guard=_guard,
        )
    except FetchRefused as e:
        if e.reason in ("ssrf_redirect_rejected", "ssrf_rejected"):
            logger.warning("url_fetch_rejected_ssrf_after_redirect: initial=%s %s", url, e.detail)
            _fail(e.reason)
        elif e.reason == "size_cap_exceeded":
            logger.warning("url_fetch_cap_exceeded: url=%s %s", url, e.detail)
            _fail("size_cap_exceeded")
        elif e.reason == "timeout":
            logger.warning("url_fetch_timeout: url=%s total_deadline_s=%s", url,
                           settings.research_fetch_total_deadline_s)
            _fail("timeout")
        else:
            logger.warning("url_fetch_refused: url=%s reason=%s", url, e)
            _fail(e.reason)
        return None
    except httpx.TimeoutException as e:
        logger.warning("url_fetch_timeout: url=%s error=%s", url, e)
        _fail("timeout")
        return None
    except Exception as e:
        if is_refused_connect(e):
            # The pinned connection refused a non-public address that the URL
            # check passed (the DNS answer changed between check and connect).
            logger.warning("url_fetch_rejected_ssrf_at_connect: url=%s error=%s", url, e)
            _fail("ssrf_redirect_rejected")
            return None
        logger.warning("url_fetch_failed: url=%s error=%s", url, e)
        _fail("fetch_error")
        return None
    # §17.2105 — an HTTP answer that isn't 200 (403/404/429 …) is ordinary: ONE INFO line per
    # URL naming the status and what was done (impersonation, host cooldown). The host's
    # persistent-block WARNING comes from the pacer; an all-failed batch warns in research_agent.
    cooldown_s = pacer.record(url, resp.status, log=False) if pacer is not None else None
    if resp.status != 200:
        _fail(f"http_{resp.status}")
        imp_note = "not_tried"
        remaining = deadline_at - loop.time()
        if resp.status in (403, 429) and settings.research_fetch_impersonate_enabled and remaining > 0:
            imp_out: dict = {}
            recovered = await _fetch_impersonated(
                url, cap=cap, timeout=op_timeout, outcome=imp_out, deadline_s=remaining,
            )
            if recovered is not None:
                logger.info("url_fetch_recovered: url=%s via=impersonate status_was=%d",
                            url, resp.status)
                if pacer is not None:
                    pacer.record(url, 200)
                if failure is not None:
                    failure.pop("reason", None)
                return recovered
            imp_note = f"failed(status={imp_out['status']})" if "status" in imp_out else "failed"
        logger.info(
            "url_fetch_status: url=%s status=%d impersonation=%s host_cooldown_s=%s",
            url, resp.status, imp_note,
            f"{cooldown_s:.0f}" if cooldown_s is not None else "none",
        )
        return None
    body = resp.body or b""
    # §17.2029 — a PDF is read as its text; decoded as a string it was bytes nothing could read.
    if _is_pdf(body, resp.headers.get("content-type", "")):
        text_out = await _pdf_body_text(body, url)
        if text_out is None:
            _fail("pdf_unreadable")
        return text_out
    return resp.text()


async def _extract_page_title(html: str, url: str) -> str:
    """trafilatura metadata → <title> regex → URL. Always returns a string.

    §17.2930 — the metadata parse runs in a page-extraction child killed at `research_page_extract_timeout`."""
    try:
        title = await run_extract("title", html)
        if title:
            return title.strip()[:200]
    except PageExtractTimeout as e:
        logger.warning("page_title_extract_timeout: url=%s %s", url, e)
    except (PageExtractFailed, ValueError) as e:
        logger.debug("trafilatura_metadata_failed: url=%s error=%s", url, e)

    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
    if match:
        title = re.sub(r"\s+", " ", match.group(1)).strip()
        if title:
            return title[:200]

    return url[:200]


# =============================================================================
# Chunking
# =============================================================================

def _chunk_text(text_in: str, max_tokens: int = 1500, overlap_tokens: int = 200) -> list[str]:
    """Paragraph-aware chunking (~4 chars/token). Oversized paragraphs hard-split.

    Guarantees no chunk exceeds max_chars.
    """
    max_chars = max_tokens * 4
    overlap_chars = overlap_tokens * 4

    if len(text_in) <= max_chars:
        return [text_in]

    # Pre-split oversized paragraphs
    paragraphs: list[str] = []
    for p in text_in.split("\n\n"):
        if len(p) <= max_chars:
            paragraphs.append(p)
            continue
        pieces = re.split(r"(?<=[.!?])\s+", p)
        buf = ""
        for piece in pieces:
            if len(piece) > max_chars:
                for i in range(0, len(piece), max_chars):
                    paragraphs.append(piece[i:i + max_chars])
                continue
            if len(buf) + len(piece) + 1 <= max_chars:
                buf = f"{buf} {piece}" if buf else piece
            else:
                if buf:
                    paragraphs.append(buf)
                buf = piece
        if buf:
            paragraphs.append(buf)

    chunks: list[str] = []
    current = ""
    for p in paragraphs:
        if len(current) + len(p) + 2 <= max_chars:
            current = f"{current}\n\n{p}" if current else p
        else:
            if current:
                chunks.append(current)
            if chunks and overlap_chars > 0:
                tail = chunks[-1][-overlap_chars:]
                current = f"{tail}\n\n{p}"
            else:
                current = p

    if current:
        chunks.append(current)

    # Item 9 — final post-overlap split pass.
    # Prepending tail-overlap can push a chunk past ``max_chars``. Enforce
    # the documented guarantee by hard-splitting any oversized chunk here.
    final: list[str] = []
    for c in chunks:
        if len(c) <= max_chars:
            final.append(c)
            continue
        for i in range(0, len(c), max_chars):
            final.append(c[i:i + max_chars])
    return final


# =============================================================================
# SearXNG cache + engine routing
# =============================================================================

def _searxng_cache_key(query: str) -> str:
    h = hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]
    return f"searxng:{h}"


async def _searxng_cache_get(query: str):
    try:
        from app.utils.embedding_cache import get_cache
        r = await get_cache()._get_redis()
        raw = await r.get(_searxng_cache_key(query))
        if raw:
            return json.loads(raw)
    except Exception as e:
        logger.debug("searxng_cache_get_failed: query=%s error=%s", query, e)
    return None


async def _searxng_cache_set(query: str, results) -> None:
    try:
        from app.utils.embedding_cache import get_cache
        r = await get_cache()._get_redis()
        await r.setex(_searxng_cache_key(query), SEARXNG_CACHE_TTL_SECONDS, json.dumps(results))
    except Exception as e:
        logger.debug("searxng_cache_set_failed: query=%s error=%s", query, e)


# §17.1003 — adaptive engine cooldown.
#
# SearXNG suspends an engine that refuses it, but the ENGINE still names that
# engine in every `engines=` list, so each query pays for it again: a request is
# attempted, refused, and the suspension refreshed. §17.991 handled the extreme
# case by hand — duckduckgo blackholes this host, so it was removed from the
# lists outright — but a hand-edit only works for a permanent block someone
# noticed. `mojeek` has been 403-ing for a day; `startpage` cycles in and out on
# its own. Neither deserves a code change, and both deserve to stop being asked
# every single query.
#
# So: an engine that comes back unresponsive `_COOLDOWN_AFTER_STREAK` times in a
# row is dropped from the PRIMARY engine list for `_COOLDOWN_S`, then tried
# again. Purely in-process and advisory — a restart forgets everything, which is
# the right default for a transient upstream.
#
# Two deliberate limits:
#   * The 0-results FALLBACK is never filtered. That path exists to be the
#     widest possible net, and narrowing the rescue is how §17.984 happened.
#   * Filtering never drops below `_MIN_ENGINES`. A total outage would
#     otherwise cool everything down and query nothing at all, converting a
#     transient upstream failure into a self-inflicted one.
_COOLDOWN_AFTER_STREAK = 3
_COOLDOWN_S = 900.0
_MIN_ENGINES = 2
_engine_streak: dict[str, int] = {}
_engine_cooldown_until: dict[str, float] = {}
_last_search: dict = {"at": 0.0, "asked": [], "dead": [], "error": None}


def engine_health_snapshot(category: str = "general", loaded: set[str] | None = None) -> dict:
    """§17.2178 — what real research searches have said about the engines, for /health to report WITHOUT searching.

    ``{"backbone", "cooling", "missing", "answering", "degraded", "last_search": {"age_s", "asked", "suspended"} | None}``.
    Degraded when fewer than ``_MIN_ENGINES`` of the category's engines are out of cooldown (research has fallen back
    onto engines that keep failing), or the last real search found every engine it asked unresponsive.

    §17.3480 — ``loaded`` is the engine set SearXNG itself loaded (its ``/config``). An engine it never loaded (marked
    ``inactive`` upstream, or its setup failed) is dropped from an explicit ``engines=`` list WITHOUT appearing in
    ``unresponsive_engines``, so nothing above ever saw it fail: searxng 2026.12 made startpage + mojeek inactive and
    wikipedia/wikidata refuse to load without ``general.contact_url``, and all four still counted as answering.
    ``missing`` names them (backbone and the 0-results fallback); ``None`` = not known, nothing is assumed."""
    import time as _t

    backbone = [e.strip() for e in CATEGORY_ENGINES.get(category, _GENERAL_BACKBONE).split(",") if e.strip()]
    cooling = sorted(_engines_in_cooldown() & set(backbone))
    asked = list(dict.fromkeys(backbone + [e.strip() for e in SEARXNG_FALLBACK_ENGINES.split(",") if e.strip()]))
    missing = [e for e in asked if loaded is not None and e not in loaded]
    answering = [e for e in backbone if e not in cooling and e not in missing]
    last = None
    if _last_search["at"]:
        last = {"age_s": int(_t.monotonic() - _last_search["at"]), "asked": list(_last_search["asked"]),
                "suspended": [list(p) for p in _last_search["dead"]],
                # §17.2221 — SearXNG itself refused or failed the last search (HTTP 429/5xx, timeout)
                "error": _last_search.get("error")}
    all_dead = bool(last and last["asked"] and {p[0] for p in last["suspended"]} >= set(last["asked"]))
    failed = bool(last and last["error"])
    return {"backbone": backbone, "cooling": cooling, "missing": missing, "answering": answering,
            "degraded": len(answering) < _MIN_ENGINES or all_dead or failed, "last_search": last}


def note_search_failure(requested: str, reason: str) -> None:
    """§17.2221 — the last search got no engine answer at all: SearXNG returned
    a non-200 or the request failed. Recorded for /health (which reads it, not
    a search of its own); engines' streaks are untouched — this is SearXNG's
    failure, not an engine's."""
    import time as _t

    asked = sorted({e.strip() for e in (requested or "").split(",") if e.strip()})
    _last_search.update(at=_t.monotonic(), asked=asked, dead=[], error=reason[:120])


def note_engine_health(requested: str, unresponsive: list) -> None:
    """Record which of the engines we ASKED for actually answered.

    ``unresponsive`` is SearXNG's own ``unresponsive_engines`` — a list of
    ``[name, reason]`` pairs. Engines we asked for that are absent from it
    answered, and their streak resets: recovery is as important to notice as
    failure, or a blip becomes a permanent exclusion.
    """
    import time as _t

    asked = {e.strip() for e in (requested or "").split(",") if e.strip()}
    if not asked:
        return
    dead = set()
    pairs = []
    for item in unresponsive or ():
        name = item[0] if isinstance(item, (list, tuple)) and item else item
        if isinstance(name, str):
            dead.add(name.strip())
            pairs.append([name.strip(), str(item[1]) if isinstance(item, (list, tuple)) and len(item) > 1 else ""])
    # §17.2178 — the last REAL search's answer, which /health reads instead of searching itself
    _last_search.update(at=_t.monotonic(), asked=sorted(asked), dead=pairs, error=None)
    for engine in asked:
        if engine in dead:
            _engine_streak[engine] = _engine_streak.get(engine, 0) + 1
            if _engine_streak[engine] >= _COOLDOWN_AFTER_STREAK:
                _engine_cooldown_until[engine] = _t.monotonic() + _COOLDOWN_S
                logger.info(
                    "searxng_engine_cooldown: engine=%s streak=%d for=%ds",
                    engine, _engine_streak[engine], int(_COOLDOWN_S))
        else:
            if _engine_streak.pop(engine, 0):
                _engine_cooldown_until.pop(engine, None)
                logger.info("searxng_engine_recovered: engine=%s", engine)


def _engines_in_cooldown() -> set[str]:
    import time as _t

    now = _t.monotonic()
    return {e for e, until in _engine_cooldown_until.items() if until > now}


def _engines_for_category(category: str) -> str:
    # §17.712 — unmapped categories fall back to the broad general backbone.
    engines = CATEGORY_ENGINES.get(category, _GENERAL_BACKBONE)
    # §17.1003 — drop engines in cooldown, but never below the floor.
    cooling = _engines_in_cooldown()
    if not cooling:
        return engines
    listed = [e.strip() for e in engines.split(",") if e.strip()]
    kept = [e for e in listed if e not in cooling]
    if len(kept) < _MIN_ENGINES:
        return engines
    return ",".join(kept)


class SearxResult:
    """§17.2221 — one SearXNG search's answer.

    ``results`` — what the caller keeps (relevance-gated + ``keep``-filtered,
    capped); ``raw`` — the answering response's unfiltered results (research
    caches these so a later flag flip re-gates them); ``error`` — why the
    PRIMARY request got no engine answer (``http_<status>`` / exception name),
    None when SearXNG answered; ``fallback_used`` — the wide net was asked."""

    __slots__ = ("results", "raw", "error", "fallback_used")

    def __init__(self, results: list[dict], raw: list[dict], error: str | None, fallback_used: bool):
        self.results = results
        self.raw = raw
        self.error = error
        self.fallback_used = fallback_used


async def searxng_search(
    query: str, *,
    category: str = "general",
    relevance: bool = True,
    keep=None,
    max_results: int = 10,
) -> SearxResult:
    """§17.2221 — THE SearXNG search. Four copies of this lived in research
    (`_search_queries`), planning (`gt_extractor.search_searxng`), node
    execution (`execution_agent._searxng_search`) and assist
    (`assist_research_lib._searxng_structured`), each fixed separately
    (§17.712, §17.729, §17.983, §17.984, §17.988, §17.1435, §17.2203) and each
    still different: assist and execution raised on a non-200 and recorded
    nothing, no copy recorded the FALLBACK's answer, and a SearXNG 429 never
    reached /health — the engine snapshot only ever heard from 200s, so
    /health said ``up`` through a refusal.

    One path now: the curated ``engines`` for the category (never
    ``categories``, §17.503) → every answer and every failure recorded for
    /health (``note_engine_health`` / ``note_search_failure``) → relevance gate
    (§17.729) and the caller's ``keep`` → ONE retry on the widest net when
    nothing the caller would keep survived (§17.712 / §17.1435) → the outage
    line when still empty (§17.983). Never raises."""
    from app.modules.redaction import mask_secret_formats
    from app.utils.http_clients import get_searxng_client

    # §17.2557 — a query distilled from an operator's paste must not carry a credential to the search engines.
    query, _masked_kinds = mask_secret_formats(query or "")
    if _masked_kinds:
        logger.warning("searxng_query_secret_masked kinds=%s", sorted(set(_masked_kinds)))

    def _kept(raw: list[dict]) -> list[dict]:
        out = relevant_search_results(query, raw) if relevance else list(raw)
        return [r for r in out if keep is None or keep(r)]

    async def _ask(engines: str) -> tuple[list[dict] | None, list, str | None]:
        try:
            resp = await get_searxng_client().get(
                "/search", params={"q": query, "format": "json", "engines": engines},
            )
        except Exception as e:  # noqa: BLE001 — recorded, never raised
            reason = type(e).__name__
            note_search_failure(engines, reason)
            logger.warning("searxng_request_failed: query=%r err=%s: %s", query[:100], reason, e)
            return None, [], reason
        if resp.status_code != 200:
            reason = f"http_{resp.status_code}"
            note_search_failure(engines, reason)
            logger.warning("searxng_non_200: query=%r status=%d", query[:100], resp.status_code)
            return None, [], reason
        try:
            body = resp.json()
        except ValueError:
            note_search_failure(engines, "bad_json")
            return None, [], "bad_json"
        dead = body.get("unresponsive_engines") or []
        note_engine_health(engines, dead)
        return list(body.get("results") or []), dead, None

    primary = _engines_for_category(category)
    raw, dead, error = await _ask(primary)
    raw = raw or []
    results = _kept(raw)
    fallback_used = False
    if not results:
        fallback_used = True
        fb_raw, fb_dead, _fb_err = await _ask(SEARXNG_FALLBACK_ENGINES)
        if fb_raw:
            fb_kept = _kept(fb_raw)
            if fb_kept:
                logger.info("searxng_fallback_recovered: query=%r results=%d", query[:100], len(fb_kept))
            raw, results = fb_raw, fb_kept
        dead = fb_dead or dead
    if not results:
        logger.warning(
            "searxng_empty: query=%r error=%s suspended_engines=%r — an empty "
            "result with engines suspended is an outage, not an absence of material",
            query[:120], error, [list(d)[:2] for d in dead][:6])
    return SearxResult(results[:max_results], raw, error, fallback_used)


# =============================================================================
# PDF extraction
# =============================================================================

# §17.2635 — the extractors live in a module with no app imports so they can run in a killable child process.
_extract_pypdf = extract_pypdf
_extract_pdfplumber = extract_pdfplumber
_WORKER_KIND = {extract_pypdf: "pypdf", extract_pdfplumber: "plumber"}
_PDF_WORKER = str(Path(pdf_extract_worker.__file__).resolve())
_PDF_CHILDREN_MAX = 2
_pdf_sem: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _pdf_semaphore() -> asyncio.Semaphore:
    """At most ``_PDF_CHILDREN_MAX`` extraction children at once (one per running loop)."""
    global _pdf_sem
    loop = asyncio.get_running_loop()
    if _pdf_sem is None or _pdf_sem[0] is not loop:
        _pdf_sem = (loop, asyncio.Semaphore(_PDF_CHILDREN_MAX))
    return _pdf_sem[1]


async def _extract_in_child(kind: str, pdf_bytes: bytes, timeout: float) -> tuple[str, int]:
    """Run ``pdf_extract_worker.py <kind>`` with the PDF on stdin; kill it at ``timeout``."""
    async with _pdf_semaphore():
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", _PDF_WORKER, kind,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(pdf_bytes), timeout=timeout)
        except BaseException:
            # timeout or cancellation: the parse must not outlive the caller
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
    if proc.returncode != 0:
        tail = (err or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        raise RuntimeError(f"PDF text extraction failed ({kind}, exit {proc.returncode}): {tail[0][:200]}")
    data = json.loads(out)
    return str(data.get("text") or ""), int(data.get("pages") or 0)


def _extract_threshold(page_count: int) -> int:
    return max(200, page_count * 50)


async def _bounded_extract(fn, pdf_bytes: bytes) -> tuple[str, int]:
    """Run a PDF extractor off-loop with a wall-clock bound (§17.406).

    §17.2635 — the two real extractors run in a child process
    (``_extract_in_child``) that is KILLED at the deadline, at most
    ``_PDF_CHILDREN_MAX`` at a time: a thread cannot be cancelled, and a
    timed-out parse used to keep a worker of the shared default executor (the
    Milvus search / reranker / DNS pool) busy until the library returned. Any
    other callable (a test's stand-in) runs in a thread as before.
    """
    timeout = settings.research_pdf_extract_timeout
    try:
        kind = _WORKER_KIND.get(fn)
        if kind is not None:
            return await _extract_in_child(kind, pdf_bytes, timeout)
        return await asyncio.wait_for(asyncio.to_thread(fn, pdf_bytes), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            f"PDF text extraction exceeded "
            f"{settings.research_pdf_extract_timeout}s "
            f"(corrupt or adversarially large PDF)"
        ) from exc


async def _extract_pdf_text(
    pdf_bytes: bytes,
    extractor: str = "auto",
) -> tuple[str, int, str, bool]:
    """Extract text. Returns (text, page_count, extractor_used, fell_back)."""
    extractor = (extractor or "auto").lower()
    if extractor not in ("auto", "pypdf", "plumber"):
        extractor = "auto"

    _m = _ra()
    if extractor == "pypdf":
        text_out, pages = await _bounded_extract(_m._extract_pypdf, pdf_bytes)
        return (text_out, pages, "pypdf", False)

    if extractor == "plumber":
        text_out, pages = await _bounded_extract(_m._extract_pdfplumber, pdf_bytes)
        return (text_out, pages, "plumber", False)

    text_out, pages = await _bounded_extract(_m._extract_pypdf, pdf_bytes)
    if len(text_out) >= _extract_threshold(pages):
        return (text_out, pages, "pypdf", False)

    logger.info(
        "pdf_extract_fallback: pypdf_chars=%d pages=%d threshold=%d",
        len(text_out), pages, _extract_threshold(pages),
    )
    plumber_text, _ = await _bounded_extract(_m._extract_pdfplumber, pdf_bytes)
    if len(plumber_text) >= _extract_threshold(pages):
        return (plumber_text, pages, "plumber", True)

    raise RuntimeError(
        f"PDF appears to be scanned or unreadable: "
        f"pypdf={len(text_out)} chars, plumber={len(plumber_text)} chars, pages={pages}"
    )




def _is_pdf(body: bytes, content_type: str) -> bool:
    """§17.2029 — a PDF by its own magic bytes or by the server's declared type."""
    return body[:1024].lstrip().startswith(b"%PDF-") or "application/pdf" in (content_type or "").lower()


async def _pdf_body_text(body: bytes, url: str) -> str | None:
    """§17.2029 — a fetched PDF as its text, under the head `is_pdf_text` knows; None when it has no readable text.
    Live (2026-11-21, §17.1975): `sec.gov/files/form_13f_readme.pdf` loaded 200 through the engine's fetch and was
    decoded as a string -- 300 kB of PDF bytes that nothing read. Extraction runs off the event loop under
    `research_pdf_extract_timeout` (`_bounded_extract`), pypdf first and pdfplumber when pypdf reads too little."""
    try:
        text_out, pages, used, _fell_back = await _extract_pdf_text(body, "auto")
    except Exception as exc:
        logger.warning("url_fetch_pdf_unreadable: url=%s bytes=%d error=%s", url, len(body), exc)
        return None
    logger.info("url_fetch_pdf_read: url=%s bytes=%d pages=%d chars=%d extractor=%s",
                url, len(body), pages, len(text_out), used)
    return f"{PDF_TEXT_HEAD}{pages} page{'s' if pages != 1 else ''}, read with {used}; its text:\n{text_out}"
