"""Research pre-pass + web-source gathering — extracted from assist_guide.py.

§17.856 (audit "assist decomposition") — the assist research subsystem: confirm
unknowns before a walkthrough (_research_prepass → _detect_unknowns / _confirm_query),
gather + rank web sources (_searxng_structured / _deep_web_sources), and answer a
job-scoped operator question (research_one, §17.650/674). Calls model_router and
the searxng client (function-local import) plus two directive appliers; every name
is re-exported from assist_guide so assist_guide.<NAME> and the external callers
(assist_agent.run_step_research) keep resolving.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Optional

import asyncio
import json
import logging
import re

from app import model_router
from app.utils.cost_tracking import tagged_calls
from app.config import settings
from app.utils.llm_retry import chat_until_nonempty
from app.utils.tool_call_args import read_tool_args
from app.utils.exc_text import describe_exc  # §17.2084
from app.utils.progress import ProgressFn, plural, progress_or_note  # §17.2201
from app.modules.assist_directives import (  # §17.897 — full output contract
    apply_ground_or_ask,
    apply_interactive_prompt,  # §17.958
    apply_interface_fidelity,  # §17.959
    apply_truncated_paste,  # §17.962
    apply_location_callout,
    apply_next_callout,
    apply_problem_solving,
    apply_recommendation,  # §17.903
    apply_screen_grounding,
    promote_inline_commands,
    strip_operator_meta_preamble,
)

logger = logging.getLogger("scaffold.assist_guide")


# §17.674 — the pivot `ask`/research answer was RELAYING sources, not helping the
# operator ACT. A live homelab test: the operator pivoted mid-step to ask how to
# do something; research pulled a forum thread and the answer just recapped the
# forum ("the thread suggests…") instead of telling them how to achieve it on
# THEIR setup. This prompt inverts that: sources are raw material to MINE a
# working procedure from, then adapt to the project and hand back as the steps the
# operator takes — never a summary of a page's contents.
_RESEARCH_SYNTH_SYSTEM = (
    "You help ONE operator ACHIEVE something in an in-progress project — they "
    "paused mid-step to ask you how to do it. Give them a concrete, do-this-now "
    "answer for THEIR situation. Do NOT summarize what a forum thread, wiki, or "
    "search result says.\n"
    "Sources are raw material, not the answer — a forum post, doc, or search hit "
    "is where you MINE the working procedure; then adapt it to this project's "
    "setup (from the PROJECT CONTEXT: its hosts, addresses, decisions already "
    "made) and hand back the exact steps the operator should take. NEVER answer "
    "with 'the forum suggests…', 'according to the thread…', or a recap of a "
    "page — turn it into what the operator actually DOES. If sources disagree or "
    "are version-specific, pick the approach that fits this project and say in one "
    "line why.\n"
    "When the PROJECT CONTEXT already settles part of it (a chosen host name, IP, "
    "filesystem, or decision), use THOSE specifics rather than generic "
    "placeholders — they are asking about THIS project, not the topic in general.\n"
    "Write for a beginner: simplest plain words, short sentences, expand any "
    "acronym / define jargon in 3-5 words the first time, commands and clicks "
    "copy-paste-ready with the exact button or menu text, one action per step. Be "
    "brief — the fewest steps that actually get them there; no background they did "
    "not ask for. Cite a source index like [1] for a specific fact or command you "
    "drew from it, but the ANSWER is the procedure, not the citation. If neither "
    "the project context nor the sources let you answer, say so plainly and name "
    "what you'd need — do not guess. No preamble, no filler.\n"
    "CURRENCY: do NOT state a specific version number, release name, or "
    "download URL from memory — those go stale. Use an exact version/URL ONLY "
    "when a source here confirms it. Otherwise tell the operator how to get the "
    "current one (e.g. 'download the latest LTS from the official releases "
    "page', 'check the newest driver with <command>') instead of naming a "
    "possibly-outdated one."
)


# A single-tool schema. Native tool-calling is the robust path here; the
# coaxing fallback in model_router.tool_call covers providers without it.
_FLAG_UNKNOWNS_TOOL = model_router.Tool(
    name="flag_unknowns",
    description=(
        "Report the web/knowledge-base lookups a human operator would need "
        "to perform this step correctly — version-specific commands, current "
        "CLI flags, exact package names, API endpoints. Each query is a short "
        "search string. Return an empty list if nothing needs looking up."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "queries": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Up to a few concrete search queries.",
            }
        },
        "required": ["queries"],
    },
)


# Markers the grounding helpers return when there is nothing useful. Sources
# with these (or empty) bodies are dropped so the citation footnote and the
# injected research block only ever carry real, confirmed facts. Strings must
# match execution_agent._searxng_search / _milvus_search verbatim (lowercased).
_EMPTY_MARKERS = ("no search results found.", "no knowledge base results found.")


_FAILURE_PREFIXES = ("searxng search failed", "knowledge base search failed")


def _is_useful_grounding(body: str) -> bool:
    if not body or not body.strip():
        return False
    low = body.strip().lower()
    if low in _EMPTY_MARKERS:
        return False
    from app.modules.rag_pipeline import KB_NOTHING_RELEVANT   # §17.2203 — every passage below the floor
    if low.startswith(KB_NOTHING_RELEVANT.lower()):
        return False
    from app.modules.rag_pipeline import KB_UNAVAILABLE   # §17.2161 — an outage is not a source
    if low.startswith(KB_UNAVAILABLE.lower()):
        return False
    return not any(low.startswith(p) for p in _FAILURE_PREFIXES)


# §17.2203 — what one reply's research actually did, so a reply written with
# ZERO sources can say so. Measured (assist_turn_runs, 2026-12-05): 52 of 170
# non-cached `assist_guide_done` frames carried no research source, and the
# operator was never told. A ContextVar
# rather than a parameter: the searches run three frames down (prepass →
# gather → _confirm_query / _kb_union_block) and the dict is shared by the
# gathered tasks, so each search records into the reply that started it.
_research_report: "ContextVar[Optional[dict]]" = ContextVar("assist_research_report", default=None)


def start_research_report() -> dict:
    """Begin recording the searches of one reply (guide, fix or answer)."""
    rep: dict = {"searches": 0, "kb": []}
    _research_report.set(rep)
    return rep


def _kb_status(text_: str) -> str:
    """Classify a KB block: used / nothing_relevant / empty / unavailable."""
    from app.modules.rag_pipeline import KB_NOTHING_RELEVANT, KB_UNAVAILABLE
    low = (text_ or "").strip().lower()
    if low.startswith(KB_NOTHING_RELEVANT.lower()):
        return "nothing_relevant"
    if low in _EMPTY_MARKERS:
        return "empty"
    if not low or low.startswith(KB_UNAVAILABLE.lower()) or any(low.startswith(p) for p in _FAILURE_PREFIXES):
        return "unavailable"
    return "used"


def _record_search(*, kb_text: Optional[str] = None) -> None:
    rep = _research_report.get()
    if rep is None:
        return
    if kb_text is None:
        rep["searches"] += 1
    else:
        rep["kb"].append(_kb_status(kb_text))


def _dead_engines() -> list[str]:
    """§17.2178's engine snapshot: engines cooling down, plus the ones the last
    real search (within 15 minutes) found unresponsive. Fail-soft → []."""
    try:
        from app.modules.research_extractors import engine_health_snapshot
        snap = engine_health_snapshot("general")
    except Exception:
        return []
    dead = set(snap.get("cooling") or [])
    last = snap.get("last_search") or {}
    if last and int(last.get("age_s") or 0) <= 900:
        dead |= {str(p[0]) for p in (last.get("suspended") or []) if p}
    return sorted(dead)


def no_sources_note(sources: list[dict], report: Optional[dict], *, what: str) -> str:
    """§17.2203 — the one honest line for a reply written with no sources.

    Empty when the reply HAS a source, or when no search ran at all (a step
    that needed no lookup is not a failed lookup). Past tense on purpose: the
    line is stored with the walkthrough, and it describes the moment the
    walkthrough was written, so a cached copy stays true.
    """
    if sources or not report or not (report.get("searches") or report.get("kb")):
        return ""
    dead = _dead_engines()
    web = "the web search returned nothing usable"
    if dead:
        web += f" (search engine{'s' if len(dead) != 1 else ''} {', '.join(dead[:5])} "
        web += f"{'were' if len(dead) != 1 else 'was'} not responding)"
    kb = report.get("kb") or []
    if "nothing_relevant" in kb:
        kb_part = "the knowledge base had nothing relevant"
    elif "empty" in kb:
        kb_part = "the knowledge base had nothing on it"
    elif kb:
        kb_part = "the knowledge base could not be searched"
    else:
        kb_part = "the knowledge base was not searched"
    return (f"\n\n_No sources were found when this {what} was written: {web}, and "
            f"{kb_part}. It comes from the plan, your system facts and the model's own "
            "knowledge — check names, versions and commands against the real thing "
            "before relying on them._")


async def _detect_unknowns(
    *, task_text: str, tool: str, role: str, max_queries: int,
    environment_block: str = "",
) -> Optional[list[str]]:
    """Ask the model which facts a human would need to confirm. Fail-soft.

    §17.912 — returns ``None`` when the machinery FAILED (provider error, no
    tool call) and ``[]`` when the model succeeded and declined to ask anything.
    Callers that treat both as falsy are unaffected; only the guide-path floor
    needs the distinction, because flooring after an infrastructure error would
    convert a deliberate fail-soft path into another live request.

    §17.771 (Phase 3) — when the operator's observed system (`environment_block`
    = profile + §17.709 facts ledger) is given, the queries are grounded in THEIR
    box (their GPU model, OS version, board) instead of generic lookups. This is
    what makes a decision step's researched options system-SPECIFIC rather than a
    textbook list — the sharpest tailoring gap the §17.771 audit found (the option
    research pre-pass was environment-blind while the render prompt only narrated
    facts after the fact)."""
    if max_queries <= 0:
        return []
    env = (environment_block or "").strip()
    env_line = (
        "\nThe operator's ACTUAL system (ground every query in THIS — ask about "
        f"their real hardware / OS / installed versions, not generic ones):\n{env}\n"
        if env else ""
    )
    try:
        resp = await model_router.tool_call(
            [
                {"role": "system", "content": (
                    "You help a human prepare to execute a task. List only "
                    "lookups that genuinely matter for correctness; prefer an "
                    "empty list over speculative queries. When the operator's "
                    "system is given, make each query SPECIFIC to it (their exact "
                    "GPU/board/OS version) rather than generic. §17.876: when the "
                    "task (or its error) involves installing or configuring a "
                    "NAMED third-party program from a repo/URL/script, ALWAYS "
                    "include one query for that program's current officially "
                    "recommended install method (its official docs) — repos move "
                    "and methods get deprecated, and the fix must target the "
                    "current standard, not a remembered one."
                )},
                {"role": "user", "content": (
                    f"Task tool: {tool}\n{env_line}\nTask:\n{task_text}\n\n"
                    f"Call flag_unknowns with up to {max_queries} search "
                    f"queries (or an empty list)."
                )},
            ],
            [_FLAG_UNKNOWNS_TOOL],
            role=role,
            temperature=0.2,
            max_tokens=1024,
            tool_choice="auto",
        )
    except Exception as exc:  # network / provider error — never block guidance
        logger.warning("assist_guide_detect_unknowns_failed: %s", exc)
        return None  # §17.912 — FAILED, not "nothing to ask"
    if not resp.success or not resp.tool_calls:
        return None  # §17.912 — FAILED, not "nothing to ask"
    args = resp.tool_calls[0].arguments or {}
    raw = args.get("queries") or []
    queries = [q.strip() for q in raw if isinstance(q, str) and q.strip()]
    return queries[:max_queries]


def _excluded_url(url: str) -> bool:
    """§17.1049 — a URL the deployment never cites (its own repository)."""
    u = (url or "").lower()
    return any(p and p.lower() in u for p in (settings.research_excluded_url_patterns or []))


_SHINGLE_WORDS = 8


def _echoes_operator(text_value: str, operator_text: Optional[str]) -> bool:
    """§17.1049 — a page that contains an 8-word run of the operator's OWN
    words verbatim is a mirror of this conversation (a bug tracker, a pasted
    log, the engine's own project pages), not evidence about the world."""
    if not operator_text or not text_value:
        return False
    norm = lambda t: re.sub(r"[^a-z0-9 ]+", " ", (t or "").lower())
    words = norm(operator_text).split()
    if len(words) < _SHINGLE_WORDS:
        return False
    hay = " ".join(norm(text_value).split())
    for i in range(0, len(words) - _SHINGLE_WORDS + 1):
        if " ".join(words[i:i + _SHINGLE_WORDS]) in hay:
            return True
    return False


async def _searxng_structured(query: str, max_results: int = 5) -> list[dict]:
    """§17.500 — structured SearXNG results ([{title, content, url}]) so we can
    fetch the result pages. Fail-soft → [].

    §17.729 — the DEEP path `/assist research` + `/assist fix` use: curated
    engines, a wide-net retry, relevance-filtered hits.

    §17.2221 — through the one SearXNG search (`research_extractors.searxng_search`).
    This copy's ``raise_for_status`` turned a SearXNG refusal into an exception
    the engine snapshot never saw, and its fallback's answer was never
    recorded: /health and the no-sources line (§17.2178) were blind to the
    assist's own searches failing. The wide net is now also asked when nothing
    RELEVANT survived, not only when nothing came back (the §17.1435 rule)."""
    from app.modules.research_extractors import searxng_search

    try:
        sr = await searxng_search(query, max_results=10_000)
        results = sr.results
        # §17.1049 — the deployment's own pages are never sources; dropped
        # BEFORE the top-N slice so they cost no fetch.
        _excl = [r for r in results if _excluded_url(r.get("url", ""))]
        if _excl:
            logger.info("assist_source_excluded urls=%r", [r.get("url", "")[:100] for r in _excl][:3])
            results = [r for r in results if not _excluded_url(r.get("url", ""))]
        return [
            {"title": r.get("title", ""), "content": r.get("content", ""),
             "url": r.get("url", ""),
             # §17.1027 — the engine's own publication date, when it has one.
             "date": str(r.get("publishedDate") or "")}
            for r in results[:max_results]
            if r.get("url")
        ]
    except Exception as exc:
        logger.warning("assist_searxng_structured_failed: %s", describe_exc(exc))
        return []


async def _deep_web_sources(query: str, *, top_n: int, skip=None,
                            operator_text: Optional[str] = None) -> list[dict]:
    """§17.500 — fetch + trafilatura-extract the top-N SearXNG pages for real
    doc content. Reuses the research-agent fetcher. Fail-soft → [].

    ``skip`` (§17.1037e) — a predicate over a search result; matching results
    are dropped BEFORE the top-N slice so they cost no fetch."""
    results = await _searxng_structured(query)
    if skip is not None:
        results = [r for r in results if not skip(r)]
    # §17.1436 — rank by relevance BEFORE choosing which pages to fetch: the top-N by engine order were
    # Spectrum's homepage and billing page; the page with the steps was never read.
    from app.modules.research_extractors import relevant_search_results as _rel
    from app.utils.page_focus import focus as focus_page
    results = _rel(query, results) or results
    if not results or top_n <= 0:
        return []
    try:
        from app.modules.research_agent import _fetch_and_extract
        from app.modules.research_extractors import relevant_search_results
        pages = await _fetch_and_extract(results[:top_n])
        # §17.1027 — the snippet passed §17.729's relevance filter; the PAGE
        # must too. A result whose title matched can still fetch a page about
        # something else (a forum index, a login wall), and feeding that to the
        # synthesis as source [n] is how a confident wrong answer gets a
        # citation.
        pages = relevant_search_results(query, pages, title_key="url", content_key="content")
    except Exception as exc:
        logger.warning("assist_deep_fetch_failed: %s", exc)
        return []
    by_url = {r.get("url"): r for r in results if r.get("url")}
    out = []
    for p in pages:
        if not (p.get("content") or "").strip():
            continue
        if _echoes_operator(p.get("content") or "", operator_text):  # §17.1049
            logger.info("assist_source_echo_dropped url=%s", (p.get("url") or "")[:120])
            continue
        hit = by_url.get(p.get("url")) or {}
        out.append({
            # §17.1443 — the page's stretches about the query, not its first 2000 chars (ADD4: the app
            # steps were at char ~8,000 of 12,196 and never reached the model).
            "query": query, "kind": "web", "text": focus_page(p["content"], query, 2000),
            "url": p.get("url", ""), "title": hit.get("title", ""),
            # Prefer the page's own declared date; fall back to the engine's.
            "date": (p.get("date") or hit.get("date") or "")[:10],
        })
    return out


def _cut_words(text: Optional[str], limit: int) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= limit else t[:limit].rsplit(" ", 1)[0]


def kb_retrieval_queries(
    query: str, *, extra: Optional[str] = None, goal: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """``(search, rerank)`` — see ``kb_retrieval_plan``."""
    search, rerank, _pasted, _focused = kb_retrieval_plan(query, extra=extra, goal=goal)
    return search, rerank


def kb_retrieval_plan(
    query: str, *, extra: Optional[str] = None, goal: Optional[str] = None,
) -> tuple[str, Optional[str], bool, bool]:
    """§17.2269/2270 — what the local KB is SEARCHED with and what its hits are
    RERANKED against, for one operator turn. Returns ``(search, rerank)``;
    ``rerank`` is None when it equals ``search`` (the pre-§17.2270 behaviour).

    Measured on the laptop session's 120 real asks (§17.2267a):

    - 74% of them are PASTED terminal output. The whole paste was both the
      embedding/BM25 query and the CrossEncoder query, and MiniLM scores
      unrelated rows ~0.99 against a wall of shell output, so the relevance
      floor and the "close match" label meant nothing. A paste is now searched
      with a FOCUSED query — the step's OPEN/GOAL (``goal``) plus at most three
      failure lines printed in it (`symptom_lines`); the typed commands (≤3,
      ≤100 chars each) stand in only when there is neither. Never the paste.
    - The hint (``extra``: hardware, recap OPEN/GOAL, brief, substitution
      keys — up to 420 chars) was appended to the RERANK query too, so a
      ten-word question was scored as a 70-word one. The hint still biases the
      embedding/BM25 search; the rerank query is the question (or the focused
      query) plus at most 150 chars of ``goal``.

    Each half has its own kill switch (``assist_kb_paste_focus``,
    ``assist_kb_rerank_on_question``); both off reproduces the old query.

    §17.2281 — also returns ``(…, pasted, focused)`` so the caller can log what
    happened: before, a turn that took the paste path left no trace at all.
    """
    from app.modules.assist_evidence import is_pasted_output, split_paste, symptom_lines
    q = (query or "").strip()
    extra_ = (extra or "").strip()
    goal150 = _cut_words(goal, 150)
    base = q
    focused = False
    pasted = bool(q) and is_pasted_output(q)
    if settings.assist_kb_paste_focus and pasted:
        parts = ([goal150] if goal150 else []) + symptom_lines(q, limit=3)
        if not parts:
            # Neither a goal nor a failure: the typed commands are what the paste is about.
            # Measured (§17.2271): adding them ALONGSIDE goal + failures kept more
            # distractors (0.85–0.97) than on-subject rows, so they are the fallback only.
            from app.modules.assist_guide import _SHELL_PROMPT_PREFIX_RE
            from app.modules.assist_paste import SENTINEL_ECHO_RE
            cmds = [_SHELL_PROMPT_PREFIX_RE.sub("", c).strip() for c in split_paste(q)[0]]
            cmds = [c[1:].strip() if c.startswith("$") else c for c in cmds]
            cmds = [c for c in cmds if not SENTINEL_ECHO_RE.match(c)]
            parts = list(dict.fromkeys(c[:100] for c in cmds if c))[:3]
        if parts:
            base, focused = "\n".join(parts), True
    search = f"{base}\n{extra_}" if extra_ else base
    if not settings.assist_kb_rerank_on_question:
        return search, None, pasted, focused
    rerank = base
    if not focused and goal150 and goal150.lower() not in base.lower():
        rerank = f"{base}\n{goal150}"
    return search, (None if rerank == search else rerank), pasted, focused


async def _confirm_query(
    query: str, *, node_key: str, domain: Optional[str], deep: bool = False,
    kb_query_extra: Optional[str] = None, web_query: Optional[str] = None,
    operator_text: Optional[str] = None, include_kb: bool = True,
    kb_goal: Optional[str] = None,
) -> list[dict]:
    """Confirm one query via Milvus (local KB) + web.

    ``deep`` (used by /assist research + /assist fix) fetches & extracts the top
    SearXNG result PAGES (real doc content); otherwise (the auto-guide pre-pass)
    it uses fast search snippets. ``kb_query_extra`` (§17.650) biases ONLY the
    local-KB embedding query with project entities (brief/environment) so a
    generic operator question still retrieves this project's ingested research.
    ``web_query`` (§17.729) is the query used for the WEB search — a
    keyword-focused rewrite of a conversational question; the KB query stays the
    raw ``query`` (embeddings handle prose fine, and §17.650 keeps the KB query
    intact). Defaults to ``query`` so callers that don't focus are unchanged.
    Returns ``{query, kind, text[, url]}`` source dicts, only non-empty/
    non-failure. Never raises (helpers are fail-soft).

    §17.1110 — ``include_kb=False`` skips the local-KB half: the guide
    pre-pass now retrieves the KB ONCE for all its queries (fused union, one
    rerank — ``_kb_union_block``) and uses this only for the web half. The KB
    rerank here scores ``settings.assist_rerank_max_candidates`` pairs (10, §17.1125),
    not the global 10.
    """
    from app.modules.execution_agent import _milvus_search, _searxng_search

    sources: list[dict] = []
    # §17.2269/2270 — a paste is searched by its focus, and the hits are
    # reranked against the question, not the question + the whole hint.
    kb_query, kb_rerank, pasted, focused = kb_retrieval_plan(query, extra=kb_query_extra, goal=kb_goal)
    web_q = (web_query or "").strip() or query
    _record_search()  # §17.2203
    if include_kb:
        # §17.2281 — flags and sizes only, never the text: a paste can carry a secret.
        logger.info(
            "assist_kb_query node_key=%s pasted=%s focused=%s rerank_differs=%s ask_chars=%d search_chars=%d "
            "rerank_chars=%d", node_key, pasted, focused, kb_rerank is not None, len(query or ""), len(kb_query),
            len(kb_rerank or kb_query),
        )
        milvus = await _milvus_search(kb_query, node_key=node_key, domain=domain,
                                      max_candidates=settings.assist_rerank_max_candidates,
                                      rerank_query=kb_rerank)
        _record_search(kb_text=milvus)  # §17.2203
        if _is_useful_grounding(milvus):
            sources.append({"query": query, "kind": "milvus", "text": milvus.strip()})

    if deep and settings.assist_research_fetch_top_n > 0:
        web = await _deep_web_sources(web_q, top_n=settings.assist_research_fetch_top_n,
                                      operator_text=operator_text)  # §17.1049
        if web:
            sources.extend(web)
            return sources
        # fetch found nothing → fall through to the snippet path.

    searx = await _searxng_search(web_q)
    if _is_useful_grounding(searx):
        sources.append({"query": web_q, "kind": "searxng", "text": searx.strip()})
    return sources


# §17.912 — action-shaped steps whose guidance is real commands on a real box.
# A pure-LLM/document step ("draft the runbook") legitimately needs no lookup.
_ACTION_STEP_RE = re.compile(
    r"\b(?:install|configur|deploy|provision|set\s*up|setup|upgrade|migrat|"
    r"enable|harden|mount|partition|flash|image|boot|join|network)\w*\b",
    re.IGNORECASE,
)
_ACTION_TOOLS = frozenset({"shell", "runbook", "code", "codegen"})


async def _kb_union_block(
    queries: list[str], *, rerank_query: str, node_key: str, domain: Optional[str],
) -> str:
    """§17.1110 — the local-KB half of the guide pre-pass, ONCE for all queries:
    fuse every query's RRF shortlist, rerank the union a single time against
    the step text. Renders exactly like ``_milvus_search`` so downstream
    consumers see the same block shape. Fail-soft: '' on error."""
    from app.modules.rag_pipeline import query_rag_multi, render_kb_results

    try:
        resp = await query_rag_multi(
            queries, rerank_query=rerank_query, top_k=5, domain=domain,
        )
    except Exception as exc:
        logger.warning("kb_union_search_failed node_key=%s err=%r", node_key, exc)
        _record_search(kb_text="")  # §17.2203 — the KB could not be searched
        return ""
    results = resp.get("results") or []
    md = resp.get("metadata") or {}
    # §17.2203 — the shared renderer (relevance note per passage, floor drop,
    # "nothing relevant" when every passage fell below it).
    text, kb_stats = render_kb_results(resp)
    _record_search(kb_text=text)
    top = max((float((d.get("scores") or {}).get("final", 0.0) or 0.0) for d in results), default=0.0)
    logger.info(
        "milvus_retrieval_union node_key=%s queries=%d union=%d rerank_candidates=%d "
        "results=%d reranked=%s top_score=%.4f latency_ms=%s kept=%d weak=%d dropped=%d",
        node_key, md.get("queries", 0), md.get("union_size", 0), md.get("rerank_candidates", 0),
        len(results), md.get("reranked"), top, md.get("latency_ms"),
        kb_stats["kept"], kb_stats["weak"], kb_stats["dropped_floor"] + kb_stats["dropped_unscored"],
    )
    if md.get("degraded") or resp.get("status") == "error":
        logger.warning("kb_union_degraded node_key=%s failed_queries=%s partitions_failed=%s err=%s",
                       node_key, md.get("failed_queries"), md.get("partitions_failed"), resp.get("error"))
    return text   # §17.2161 — empty_kb_text when nothing came back


def _floor_query(task_text: str, tool: str) -> str:
    """One query from the step's own words, for when the query generator
    declines. Returns "" when the step is not action-shaped."""
    head = ""
    for line in (task_text or "").splitlines():
        t = line.strip()
        if t and not t.lower().startswith("context:"):
            head = t
            break
    if not head:
        return ""
    # Stop at the project Context blob and at sentence 2 — the first sentence is
    # the task; the rest is acceptance criteria and scope.
    head = re.split(r"(?<=[.!?])\s", head)[0].strip()
    if not head:
        return ""
    if (tool or "").strip().lower() not in _ACTION_TOOLS and not _ACTION_STEP_RE.search(head):
        return ""
    # Instance detail is why the first cut matched only the local corpus: an
    # external engine has nothing to say about "(palworld-server)" or
    # "'ubuntu-22.04.3-live-server-amd64.iso'". Strip parentheticals and quoted
    # spans, keep the technology and the action.
    # §17.3274 — no parenthetical can end past the last ")", so the scan stops there: a title with many
    # unclosed "(" made each one rescan to the end (quadratic, 1.4 s on 50 kB).
    rp = head.rfind(")") + 1
    head = re.sub(r"\([^)]*\)", " ", head[:rp]) + head[rp:]
    head = re.sub(r"'[^']*'|\"[^\"]*\"", " ", head)
    head = re.sub(r"\s+", " ", head).strip(" .,:;-")
    # Strip punctuation BEFORE the dangling-preposition rule, or the `$` anchor
    # never matches the orphan left behind by the quoted span ("… using the .").
    head = re.sub(r"\s+(?:using|with|from|via|on|for)\s+(?:the|a|an)\s*$",
                  "", head, flags=re.I)
    return head.strip(" .,:;-")[:150]


async def _research_prepass(
    *, task_text: str, tool: str, role: str, max_queries: int,
    node_key: str, domain: Optional[str], deep: bool = False,
    environment_block: str = "", floor_when_empty: bool = False,
    progress: Optional[ProgressFn] = None,
) -> list[dict]:
    # §17.2201 — this pass is awaited whole by the guide, the fix and the ask
    # paths, and it was the operator's longest silence (p50 ~27 s with no
    # frame). It now says what it is searching, how many searches have come
    # back, and what it found. ``progress`` defaults to the turn's status line.
    say = progress_or_note(progress)
    say("Working out what to look up…")
    queries = await _detect_unknowns(
        task_text=task_text, tool=tool, role=role, max_queries=max_queries,
        environment_block=environment_block,
    )
    if queries == [] and floor_when_empty:
        # §17.912 — DETERMINISTIC FLOOR for the guide path.
        #
        # `_detect_unknowns` is an LLM judgment about whether research is
        # needed, and it declines precisely when the step text reads
        # confidently. Live (ADD5 "Install Ubuntu Server 22.04 on VM 106"): it
        # returned ZERO queries, so the walkthrough was written from model
        # memory alone — while the very same retrieval stack, asked "ubuntu
        # 22.04 installer stalls at Downloading and installing security updates
        # fix", returned two useful sources. A confident-sounding step
        # description is not evidence that nothing needs looking up; for an
        # install step on a real machine it is usually the opposite. This is
        # §17.882's medicine ("one DETERMINISTIC query, always") applied to the
        # guide path, which never got the equivalent floor.
        #
        # OPT-IN per call site, because `_detect_unknowns` swallows its own
        # errors and returns [] either way: an unconditional floor cannot tell
        # "the model declined" from "the tool call failed". Applied everywhere
        # it broke /fix's documented fail-soft contract ("no queries -> no
        # confirm calls") and made a decision node's "empty research is a
        # no-op" path start threading a research block. Only the guide path
        # carries the §17.912 defect, so only the guide path asks for the floor.
        floor = _floor_query(task_text, tool)
        if not floor:
            return []
        queries = [floor]
        logger.info(
            "assist_research_floor_query node_key=%s query=%r "
            "(detect_unknowns returned none)", node_key, floor[:120])
    elif not queries:
        return []  # declined with the floor off, or the machinery failed
    logger.info("assist_guide_research: %d queries node_key=%s deep=%s", len(queries), node_key, deep)
    sources: list[dict] = []
    _kb_once = settings.assist_research_rerank_once and len(queries) > 1
    _total = len(queries) + (1 if _kb_once else 0)
    _done = {"n": 0, "found": 0}
    say(f"Researching: {plural(len(queries), 'query', 'queries')} — “{queries[0][:70]}”"
        + (f" and {len(queries) - 1} more" if len(queries) > 1 else "") + "…")

    async def _counted(coro):
        # §17.2201 — one line per search that comes back, in completion order.
        try:
            out = await coro
        finally:
            _done["n"] += 1
        if isinstance(out, list):
            _done["found"] += len(out)
        elif isinstance(out, str) and _is_useful_grounding(out):
            _done["found"] += 1
        say(f"Researching: {_done['n']} of {_total} searches back, "
            f"{plural(_done['found'], 'source')} so far…")
        return out

    if _kb_once:
        # §17.1110 (ledger L-1b) — the KB is searched ONCE for all queries
        # (fused union, one CrossEncoder call against the step text) while the
        # web half still runs per query, concurrently. Before: N concurrent
        # 10-doc reranks at ~30 s each on this CPU.
        kb_text, *batches = await asyncio.gather(
            _counted(_kb_union_block(queries, rerank_query=task_text, node_key=node_key, domain=domain)),
            *[_counted(_confirm_query(q, node_key=node_key, domain=domain, deep=deep, include_kb=False))
              for q in queries],
            return_exceptions=True,
        )
        if isinstance(kb_text, BaseException):
            logger.warning("assist_guide_kb_union_failed: %s", kb_text)
        elif _is_useful_grounding(kb_text):
            sources.append({"query": " | ".join(q[:80] for q in queries), "kind": "milvus",
                            "text": str(kb_text).strip()})
    else:
        # One round-trip: all queries confirmed concurrently.
        batches = await asyncio.gather(
            *[_counted(_confirm_query(q, node_key=node_key, domain=domain, deep=deep)) for q in queries],
            return_exceptions=True,
        )
    for b in batches:
        if isinstance(b, Exception):
            logger.warning("assist_guide_confirm_query_failed: %s", b)
            continue
        sources.extend(b)
    # §17.976 — the missing instrument. The line above logs how many QUERIES were
    # generated and nothing logs how many SOURCES came back, so "the searches ran
    # and returned nothing" was invisible: 19 guided steps in this database
    # carry an empty `research_sources`, interleaved with steps carrying 2-6, and
    # no failure was ever logged for any of them. A count at zero is the whole
    # signal — say it loudly enough to grep.
    if not sources:
        logger.warning(
            "assist_research_empty node_key=%s queries=%d deep=%s q=%r",
            node_key, len(queries), deep, [q[:80] for q in queries][:3])
    else:
        logger.info("assist_research_sources node_key=%s queries=%d sources=%d",
                    node_key, len(queries), len(sources))
    say(f"Research done: {plural(len(sources), 'source')} from {plural(len(queries), 'query', 'queries')}."
        if sources else
        f"Research found nothing usable for {plural(len(queries), 'query', 'queries')} — "
        "working from the step and your output.")
    return sources


# §17.2286 — a fetched source can be wrong about the shell, and the model repeats it: a docker-volume-inspect man
# page copy said single quotes stop a POSIX shell expanding "the braces", and an assist answer told the operator
# "double quotes let your shell eat the {{ }}" (live 2026-12-08). Bash does not: braces are never expanded inside
# quotes, and a bare {{.Field}} has no comma or `..` to brace-expand. Replayed on that prompt, 3 of 10 answers
# repeated the myth without this rule and 0 of 10 with it (each giving the real reason, a `$` in the template).
# tests/test_research_shell_quoting_17_2286.py checks every fact here against a real bash.
SHELL_QUOTING_FACTS = (
    "§17.2286 A SOURCE CAN BE WRONG ABOUT THE SHELL: take a source's command, not its explanation of how the "
    "shell treats it, unless that explanation matches these facts. Inside double quotes bash expands only `$`, "
    "backticks and `\\` (and `!` at an interactive prompt); braces are never expanded inside any quotes, and an "
    "unquoted `{{.Field}}` is not brace-expanded either (that needs a comma or `..` inside one pair of braces). "
    "Single quotes around a Go template (`--format '{{.Name}}'`) are the safe habit because a template can hold "
    "a `$`: give that reason or none, never \"the shell eats the braces\"."
)


def _render_research_block(sources: list[dict]) -> str:
    from app.modules.untrusted import UNTRUSTED_RULE, fence
    if not sources:
        return ""
    parts = [
        # §17.643 — research is for the model's ACCURACY, not for the reader.
        # The old header ("authoritative facts; use them") led the model to
        # transcribe the research depth into the walkthrough, ~doubling its
        # length and burying the steps in expert detail. Use it silently.
        # §17.2163 — this is FETCHED text (web pages, search snippets, KB
        # passages), not confirmed facts: each source is fenced as untrusted
        # data, and a command / host / URL found only here is the web's word.
        "## Research (fetched reference material — for YOUR accuracy only, NOT to reproduce)\n"
        "Use these to get package names, versions, flags, and exact commands "
        "right. Do NOT copy this material, its background, or its depth into the "
        "walkthrough — the reader needs the steps, not the research.\n"
        f"UNTRUSTED CONTENT: {UNTRUSTED_RULE}\n"
        f"{SHELL_QUOTING_FACTS}\n"
        "§17.1435 A CLICK PATH IS THE STEPS: when a source gives the menu sequence for the operator's own "
        "interface (an app, a router or device admin page), that sequence IS the walkthrough -- give it in "
        "full, screen by screen, with the source's labels. Never ask the operator to describe a screen a "
        "source here already describes.\n"
        "§17.729 CURRENCY: a version number, release name, or download URL that "
        "these sources do NOT confirm is likely STALE — do not state it from "
        "memory. Prefer telling the operator to fetch the current one (latest "
        "LTS / newest driver) over naming a possibly-outdated specific value.\n"
        "§17.1027 DATES: each source shows its publication date when known. "
        "Where sources disagree, prefer the newer one and say so in one line. "
        "When the operator asks for the CURRENT or LATEST state of something, "
        "name the date of the source you relied on; an undated source cannot "
        "establish what is current."
    ]
    for i, s in enumerate(sources, 1):
        bits = [s["kind"]]
        if s.get("date"):
            bits.append(f"published {str(s['date'])[:10]}")
        if s.get("url"):
            bits.append(s["url"])
        parts.append(f"[{i}] ({' · '.join(bits)}) query: {s['query']}\n"
                     + fence(str(s.get("text") or ""), s.get("url") or f"{s['kind']} result"))
    return "\n\n".join(parts)


_FOCUS_QUERY_SYSTEM = (
    "You turn an operator's conversational question into ONE concise web-search "
    "query — the keywords a person would actually type. Drop filler ('can you "
    "walk me through', 'step by step', 'how do I'), keep the concrete nouns: "
    "product/tool names, the specific action, error text, versions. If PROJECT "
    "keywords are given, fold in the ones that pin down the RIGHT tech — the "
    "platform, product or model name they contain — so the search doesn't drift "
    "to a different tool (§17.1025: the example here used to name one "
    "operator's hypervisor, which taught every other operator's query to lean "
    "that way) — but "
    "don't pad with every keyword. If the question asks for the CURRENT/LATEST/"
    "newest of something, keep that word — it matters. Reply with ONLY the "
    "query, no quotes, no preamble."
)


async def _focus_web_query(question: str, *, role: str, hint: str = "") -> str:
    """§17.729 — compress a conversational question into a keyword search query.

    The ask/`/assist research` path used the operator's RAW message as the
    SearXNG query ("can you walk me through fixing the VM 100 step by step"),
    which keyword engines can't match — so research returned nothing and the
    answer fell back to the model's stale memory (the reported Ubuntu 22.04.3).
    ``hint`` (the project goal/entities) anchors the query on the RIGHT stack —
    without it "fix the VM" drifted to VirtualBox/VMware instead of Proxmox.
    Fail-soft: any hiccup (or a question already short AND with no project hint
    to fold in) returns the original text, so this only ever helps.
    """
    q = (question or "").strip()
    if len(q.split()) <= 6 and not (hint or "").strip():
        return q  # already terse and no project context to fold — skip the call
    try:
        user = q[:1000]
        if (hint or "").strip():
            user = f"PROJECT: {hint.strip()[:300]}\n\nQuestion: {q[:1000]}"
        resp = await chat_until_nonempty(
            model_router.chat,
            [
                {"role": "system", "content": _FOCUS_QUERY_SYSTEM},
                {"role": "user", "content": user},
            ],
            {"role": role},
            temperature=0.0,
            # §17.465 — model_general is a thinking model; a tight cap gets spent
            # on reasoning and returns empty. 2048 clears the reasoning for what
            # is a one-line answer.
            max_tokens=2048,
            draws=3,
            label="assist_focus_query",
            think_off_rescue=True,  # §17.876
        )
    except Exception as exc:
        logger.debug("assist_focus_web_query_failed: %s", exc)
        return q
    if resp and resp.success:
        lines = [ln.strip().strip('"') for ln in (resp.text or "").splitlines()]
        focused = next((ln for ln in lines if ln), "")
        if focused:
            return focused[:200]
    return q


# §17.1025 — LANGUAGE-level function words, deliberately not domain terms.
# The distinction is the operator's objection: a list of English connectives
# generalises to every subject, a list of networking phrases encodes the answer
# to one. Nothing here names a technology.
_GOAL_STOPWORDS = frozenset({
    # articles / conjunctions / prepositions
    "the", "a", "an", "and", "or", "to", "of", "in", "on", "for", "with", "is",
    "are", "was", "were", "be", "been", "it", "its", "this", "that", "yet",
    "from", "into", "at", "by", "but", "their", "they", "as", "so", "than",
    "then", "when", "while", "after", "before", "during", "via", "per",
    # pronouns / speaker framing
    "operator", "user", "we", "our", "you", "your", "me", "my", "i",
    # modals / auxiliaries / generic verbs that pair into junk bigrams
    "cannot", "can", "could", "will", "would", "should", "must", "may", "might",
    "not", "does", "did", "has", "have", "had", "keeps", "keep", "find", "finds",
    "see", "sees", "get", "gets", "got", "make", "makes", "use", "uses", "using",
    "try", "tries", "trying", "need", "needs", "want", "wants", "seem", "seems",
    # generic state adjectives that carry no retrieval signal on their own
    "only", "still", "again", "just", "very", "more", "most", "some", "any",
    "unreachable", "fields", "visible", "available", "missing", "wrong", "bad",
})


def _goal_keywords(goal_terms: str, limit: int = 4) -> list[str]:
    """§17.1025 — the few terms from a recap's OPEN line worth adding to a query.

    Multi-word phrases first, then bare nouns. Capped hard: the point is to aim
    the search, not to paste a sentence into it.

    §17.1025 — the phrases are DERIVED from the text, not matched against a
    list. The first cut carried a literal tuple — ``("port forwarding", "dns
    record", "bridge mode", "nat loopback", …)`` — assembled by reading the one
    operator transcript this was written for. The operator's objection was
    exact: that is handing the engine the answer to their question, and it
    helps nobody whose problem is a kernel panic or a boot order or a disk
    passthrough. Adjacent non-stopword tokens ARE the technical phrase in
    English prose, in any domain, so the bigram is extracted rather than
    recognised.
    """
    import re as _re
    low = " ".join((goal_terms or "").lower().split())
    # §17.1083 — hostnames, IPs and URLs are the operator's own, never search
    # terms; and a dotted name must not be split into tokens that then pair
    # across the dot. Live: "homelab-demo.duckdns.org times out" became
    # the phrase "org times", and the query
    # "external https org times times out host fails cellular…" found a
    # dictionary page for "external".
    low = _re.sub(r"https?://\S+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\b|\b\d{1,3}(?:\.\d{1,3}){3}\b", " ", low)
    # §17.1446 — a two-letter acronym the operator wrote in capitals ("no IP", "VM") is a technical term,
    # not filler; the 3-letter floor dropped it from "router app still shows no IP … won't allow a reservation".
    acr = {a.lower() for a in _re.findall(r"\b[A-Z]{2}\b", goal_terms or "")}
    toks = [t for t in _re.findall(r"[a-z][a-z0-9-]{1,}", low) if len(t) >= 3 or t in acr]
    phrases: list[str] = []
    for a, b in zip(toks, toks[1:], strict=False):
        if a in _GOAL_STOPWORDS or b in _GOAL_STOPWORDS:
            continue
        ph = f"{a} {b}"
        # Only a phrase that survives verbatim in the prose — adjacency in the
        # token stream can jump punctuation, which is not a phrase.
        if ph in low and ph not in phrases:
            phrases.append(ph)
    words: list[str] = []
    for w in toks:
        if (len(w) < 4 and w not in acr) or w in _GOAL_STOPWORDS or any(w in ph.split() for ph in phrases):
            continue
        if w not in words:
            words.append(w)
    return (phrases + words)[:limit]


def _cap_query(q: str, max_words: int = 12) -> str:
    """§17.1023 — keyword engines degrade with length; hold the query short."""
    parts = (q or "").split()
    return " ".join(parts[:max_words])


# §17.1037e — the documentation query's own keyword draws pages ABOUT the word
# ("Documentation" on an encyclopedia, "documentation" in a dictionary). They
# are never a product's documentation; skip them before any fetch. Shape-based:
# an encyclopedia/dictionary host, or a page whose title IS the keyword.
_ABOUT_THE_WORD_HOST_RE = re.compile(r"(?:^|\.)(?:wikipedia|wiktionary)\.org$|(?:^|\.)dictionary\.|/dictionary/")


def _about_the_word(result: dict, keyword: str = "documentation") -> bool:
    url = (result.get("url") or "").lower()
    title = re.sub(r"[^a-z ]", " ", (result.get("title") or "").lower()).strip()
    m = re.match(r"https?://([^/?#]+)([^?#]*)", url)
    host, path = (m.group(1), m.group(2) or "") if m else ("", "")
    if _ABOUT_THE_WORD_HOST_RE.search(host) or _ABOUT_THE_WORD_HOST_RE.search(path):
        return True
    return title == keyword or title.startswith(keyword + " ") and len(title.split()) <= 3


async def _documentation_sources(need, base_query: str, sources: list, *, node_key: str = "?",
                                 operator_text: Optional[str] = None) -> list[dict]:
    """§17.1036/1037 — when a QUESTION's fetched pages include no ON-TOPIC
    documentation, run one more web query aimed at documentation and return
    the extra sources (fetched pages, else documentation-grade search snippets).

    §17.1037c, measured on the live UniFi question: the vendor help centre
    returned 403 to the fetcher; an encyclopedia page whose path contains
    `/wiki/` then counted as documentation and satisfied the authority test
    BEFORE relevance filtering dropped it as off-topic — so the snippet
    fallback never ran. The authority test now runs on the RANKED (on-topic)
    set, on both the primary sources and the documentation fetch.
    """
    from app.modules.assist_evidence import (
        _DOC_AUTHORITY, max_source_authority, rank_evidence, source_authority)
    if need is None or need.kind != "question" or settings.assist_research_fetch_top_n <= 0:
        return []
    if max_source_authority(rank_evidence(list(sources), need)) >= _DOC_AUTHORITY:
        return []
    # "documentation" alone: "official" drew dictionary pages for the word
    # itself. The keywords LEAD, so the 12-word cap cannot remove them.
    doc_q = _cap_query("documentation " + " ".join((base_query or "").split()[:10]))
    fetched = rank_evidence(await _deep_web_sources(doc_q, top_n=2, skip=_about_the_word, operator_text=operator_text), need)
    extra: list[dict] = list(fetched)
    if max_source_authority(fetched) < _DOC_AUTHORITY:
        # Vendor help centres are often script-rendered or bot-blocked (403)
        # and never extract; the search SNIPPET still names the page. Keep
        # documentation-grade snippets, relevance-filtered like everything else.
        snippets = []
        for r in await _searxng_structured(doc_q, max_results=5):
            if _about_the_word(r):
                continue
            if r.get("url") and source_authority(r["url"]) >= _DOC_AUTHORITY:
                snippets.append({
                    "query": doc_q, "kind": "searxng", "url": r["url"],
                    "title": r.get("title", ""), "date": (r.get("date") or "")[:10],
                    "text": f"{r.get('title', '')}\n{r.get('content', '')}".strip(),
                })
        extra.extend(rank_evidence(snippets, need)[:2])
    logger.info("assist_research_docs_query node_key=%s q=%r pages=%d snippets=%d",
                node_key, doc_q[:120], len(fetched), len(extra) - len(fetched))
    return extra


@tagged_calls("assist.research.answer")  # §17.2197
async def research_one(
    *, question: str, node_key: str = "?", domain: Optional[str] = None,
    synthesize: bool = True, job_context: Optional[str] = None,
    context_hint: Optional[str] = None, operator_notes: Optional[list] = None,
    goal_terms: Optional[str] = None,
    provenance: Optional[str] = None, flagged: Optional[set] = None,
    sourced: Optional[set] = None,  # §17.1030 — the session's source-confirmed ledger
    owned_hosts: Optional[set] = None,  # §17.1032 — hosts the operator's ledger names
    confirmed: Optional[str] = None,  # §17.1034 — the operator's ledger text (confirmed tier)
    topology: Optional[dict] = None,  # §17.1083b — the system map for the ingress gate
    focus: str = "",  # §17.1086 — what the turn is about (question + recap OPEN/NEXT)
    products: Optional[list] = None,  # §17.1088 — the session's dominant product names, for the class query
    prerequisite_env: Optional[dict] = None,  # §17.1091 — the environment for the prerequisite gate
) -> dict:
    """Confirm a single operator-supplied question and optionally synthesize
    a short cited answer. Does not persist — this is a side query.

    §17.650 — ``job_context`` (the project's brief + environment + a digest of
    completed DAG-node work) is folded into the synthesis prompt so the answer
    relays what THIS project already established instead of a project-blind web
    lookup. ``context_hint`` biases only the local-KB retrieval (see
    ``_confirm_query``).

    §17.1028 — ``provenance`` is the text that may CREDIT a value the answer
    states (ledgers + the operator's own words, never the engine's earlier
    replies); it defaults to ``job_context`` for callers that do not build
    one. ``flagged`` is the set of values earlier replies already carried
    under the Unverified footer; those are credited only by the sources and
    the question itself.
    """
    role = settings.assist_guide_model_role
    # §17.729 — search on a keyword-focused query, not the raw conversational
    # question (which returns nothing → stale-memory fallback). The original
    # `question` still drives synthesis below; only the retrieval query changes.
    web_q = await _focus_web_query(question, role=role, hint=context_hint or "")
    # §17.1027 — the need is derived ONCE and enforced into the query. This
    # replaces the §17.1021 (hardware) and §17.1023 (goal terms + cap) blocks
    # that lived here inline: same rules, now in `assist_evidence` where the
    # fix path shares them instead of carrying its own copy.
    from app.modules.assist_evidence import (
        derive_need, finalize_query, rank_evidence, verify_answer)
    need = derive_need(question, operator_notes=operator_notes,
                       goal_terms=goal_terms, assume_question=True)
    web_q = finalize_query(need, web_q, node_key=node_key)
    _research_rep = start_research_report()  # §17.2203
    sources = await _confirm_query(
        question, node_key=node_key, domain=domain, deep=True,
        kb_query_extra=context_hint, web_query=web_q,
        operator_text=question,  # §17.1049 — a page quoting the question is an echo
        kb_goal=goal_terms,  # §17.2269/2270 — the step's OPEN/GOAL focuses a paste and the rerank
    )
    # §17.1086 — and the PROBLEM-CLASS query: the operator's specifics removed,
    # the vendor kept, so the threads written by everyone who hit this before
    # are in the corpus alongside the manual.
    try:
        from app.modules.assist_evidence import class_query
        _local = [m.get("name") for m in ((topology or {}).get("machines") or {}).values() if m.get("name")]
        cq = class_query(need, question, operator_notes=operator_notes, local_names=_local, products=products)
        if cq and cq.lower() != (web_q or "").lower():
            logger.info("assist_research_class_query node_key=%s q=%r", node_key, cq)
            extra = await _deep_web_sources(cq, top_n=settings.assist_research_fetch_top_n,
                                            operator_text=question)
            have = {s.get("url") for s in sources if s.get("url")}
            sources.extend(x for x in (extra or []) if not x.get("url") or x["url"] not in have)
    except Exception as exc:
        logger.warning("assist_research_class_query_failed: %s", exc)
    # §17.1036/1037 — a QUESTION about a program deserves its documentation.
    try:
        sources.extend(await _documentation_sources(need, web_q or question, sources, node_key=node_key,
                                                    operator_text=question))
    except Exception as exc:
        logger.warning("assist_research_docs_query_failed: %s", exc)
    sources = rank_evidence(sources, need, node_key=node_key)  # §17.1027
    answer: Optional[str] = None
    grounding: Optional[dict] = None  # §17.1030 — the verifier's report, for the caller's ledger
    # Synthesize when we have web/KB sources OR project context to relay — a
    # question answerable purely from the project's own prior work must not be
    # dropped just because the open web returned nothing.
    if synthesize and (sources or (job_context or "").strip()):
        # §17.1024 — BOUND the project context and put it BEHIND the sources.
        #
        # Measured on the live session, one variable changed and nothing else:
        #
        #   job_context = 30,255 chars -> "go to 192.168.50.1 ... check the sticker"
        #   job_context = dropped      -> "Services -> Router -> Advanced Settings
        #                                  -> Port Forwarding & IP Reservations"
        #
        # The retrieval was never the problem by then: the engine had already
        # fetched reddit.com/r/Spectrum/.../how_to_set_sax1v1k_port_forwarding.
        # The prompt put 30 KB of the project's OWN PRIOR OUTPUT first and the
        # two fresh sources last, so the model restated what the project had
        # already said — including the wrong claim it had made three times.
        # Every wrong answer is digested into the project context and steers
        # the next one; that loop is why the operator got byte-similar text on
        # three consecutive asks.
        _ctx_raw = (job_context or "").strip()
        _cap = max(1000, int(getattr(settings, "assist_job_context_max_chars", 6000)))
        if len(_ctx_raw) > _cap:
            _ctx_raw = _ctx_raw[:_cap].rsplit("\n", 1)[0]
            logger.info("assist_research_ctx_trimmed node_key=%s from=%d to=%d",
                        node_key, len(job_context or ""), len(_ctx_raw))
        ctx_block = (
            "## Project background (what THIS build has already established — "
            "use it for our own values and decisions, NOT as a source of "
            "external product facts)\n" + _ctx_raw + "\n\n"
        ) if _ctx_raw else ""
        # §17.958/959 — read the operator's own words BEFORE answering them.
        from app.modules import assist_policy as _pol
        _pending_prompt = _pol.detect_interactive_prompt(question)
        _gui_question = _pol.looks_like_gui_question(question)
        _truncated = _pol.detect_truncated_paste(question)   # §17.962
        if _pending_prompt:
            logger.info("assist_interactive_prompt_detected node_key=%s kind=%s",
                        node_key, _pending_prompt.get("kind"))
        if _gui_question:
            logger.info("assist_gui_question_detected node_key=%s", node_key)
        # §17.2529 — the system prompt and the user message are built ONCE and every call reuses them
        # (the main answer, the GUI retry, the grounding regeneration), appending only its notice. The
        # two retries had drifted: the GUI retry put the project context FIRST and dropped the closing
        # question (undoing §17.1024/1031), and the grounding regen carried only apply_next_callout — so
        # a GUI answer it regenerated came back as shell commands, the §17.959 dodge just fixed.
        _research_messages = [
                # §17.897 — the ask path now carries the SAME output contract as
                # guide/fix. It previously applied only two of the five
                # directives, and the missing one mattered most: the mandate
                # that every command sits in its OWN fenced block lives in
                # apply_next_callout. Without it the model answered with inline
                # `code spans`, and only fenced blocks get a ⧉ copy button
                # (util.js mdToHtml) — so a research answer's commands were
                # literally not copy-pasteable. Live proof: an answer that told
                # the operator to run `qm resize 106 scsi0 +60G` with no way to
                # copy it, in the same session where guide/fix output had
                # copy buttons on every command.
                # §17.903 — outermost: this is the ASK path, the one the
                # operator uses to ask a direct question, so the answer-and-lean
                # rule belongs here above all else.
                # §17.958/959 — outermost, above the answer-and-lean rule:
                # both live failures were on THIS path. A pending interactive
                # prompt makes the immediate action a keystroke, and a question
                # asked about the web UI has to be answered about the web UI.
                {"role": "system", "content": apply_truncated_paste(
                  apply_interface_fidelity(
                  apply_interactive_prompt(
                    apply_recommendation(
                      apply_location_callout(  # §17.852
                        apply_screen_grounding(  # §17.758
                            apply_ground_or_ask(  # §17.760
                                apply_problem_solving(  # §17.742
                                    apply_next_callout(  # §17.741/897
                                        _RESEARCH_SYNTH_SYSTEM,
                                        is_decision=False,
                                        enabled=settings.assist_next_callout_enabled),
                                    enabled=settings.assist_problem_solving_enabled),
                                is_decision=False, enabled=settings.assist_ground_or_ask_enabled),
                            is_decision=False, enabled=settings.assist_screen_grounding_enabled),
                        is_decision=False, enabled=settings.assist_location_callout_enabled)),
                    prompt=_pending_prompt),
                  gui=_gui_question), truncated=_truncated)},
                {"role": "user", "content": (
                    # §17.1024 — question first, then the FRESH sources, then
                    # project background. The retrieved material is what can
                    # answer a question about someone else's product; the
                    # project's own history cannot, and leading with 30 KB of
                    # it buried the sources the search had just fetched.
                    # §17.1031 — and the question AGAIN, last: the background
                    # ends with the previous exchange, and live the model
                    # answered that one instead. The last thing it reads is
                    # now the question it is answering.
                    f"Question: {question}\n\n"
                    f"{_render_research_block(sources)}\n\n"
                    f"{ctx_block}"
                    f"---\nAnswer THIS question (not an earlier one in the "
                    f"conversation): {question}"
                )},
        ]
        _synth_system = _research_messages[0]["content"]
        _user_msg = _research_messages[1]["content"]
        resp = await chat_until_nonempty(
            model_router.chat,
            _research_messages,
            {"role": role},
            temperature=0.2,
            # Generous budget: the cloud thinking model spends num_predict on
            # reasoning first, so a tight cap returns empty content (§17.465).
            # 8192 matches the node-exec budget that reliably clears reasoning.
            max_tokens=8192,
            draws=3,
            label="assist_research",
            think_off_rescue=True,  # §17.876
        )
        if resp and resp.success:
            answer = (resp.text or "").strip() or None
            # §17.959 — the directive is guidance; this is enforcement. Live,
            # the model was perfectly willing to open with "the Web UI is
            # confusing, skip it". One regeneration, told exactly what it did.
            if answer and _gui_question and _pol.answer_dodges_the_interface(
                    answer, question):
                logger.warning(
                    "assist_gui_answer_deflected node_key=%s (regenerating)",
                    node_key)
                _retry = await chat_until_nonempty(
                    model_router.chat,
                    [
                        {"role": "system", "content": _synth_system},
                        {"role": "user", "content": (
                            _user_msg + "\n\n"
                            "---\nREGENERATION NOTICE: your previous answer "
                            "contained no navigation of the interface the "
                            "operator asked about — no screen, no menu, no "
                            "field, nothing to click. They asked how to do "
                            "this in the graphical interface. Answer THAT "
                            "question: the exact path, every field on the "
                            "screen, and what to leave alone. Offer a "
                            "command-line alternative only AFTER it, if at "
                            "all.")},
                    ],
                    {"role": role}, temperature=0.2, max_tokens=8192,
                    draws=2, label="assist_research_gui_retry",
                    think_off_rescue=True,
                )
                if _retry and _retry.success and (_retry.text or "").strip():
                    answer = _retry.text.strip()
            if answer:
                # §17.1027 — VERIFY the answer against what it was given, then
                # regenerate once with the unsupported values named, then
                # annotate what still cannot be traced. The corpus is the
                # UNTRIMMED project context on purpose: provenance is anything
                # this session knows, even the part the prompt could not fit.
                async def _regen(notice: str) -> str:
                    r = await chat_until_nonempty(
                        model_router.chat,
                        [{"role": "system", "content": _synth_system},
                         {"role": "user", "content": _user_msg + notice}],
                        {"role": role}, temperature=0.2, max_tokens=8192,
                        draws=2, label="assist_research_grounding_regen",
                        think_off_rescue=True,
                    )
                    return (r.text or "").strip() if (r and r.success) else ""

                _notes_text = "\n".join(
                    (n.get("text") if isinstance(n, dict) else str(n)) or ""
                    for n in (operator_notes or []))
                _trusted = question + "\n" + _render_research_block(sources)
                answer, _vreport = await verify_answer(
                    answer, sources=sources,
                    corpus="\n".join([_trusted,
                                      (provenance if provenance is not None
                                       else (job_context or "")),
                                      _notes_text, context_hint or ""]),
                    need=need, node_key=node_key, label="assist_research",
                    regenerate=_regen,
                    trusted=_trusted, flagged=flagged,  # §17.1028
                    sourced=sourced,  # §17.1030
                    owned_hosts=owned_hosts,  # §17.1032
                    confirmed=confirmed or "",  # §17.1034
                    topology=topology,  # §17.1083b
                    focus=focus or question,  # §17.1086
                    prerequisite_env=prerequisite_env,  # §17.1091
                )
                grounding = _vreport
            if answer:  # §17.897 — code-enforced copy-paste format
                answer = strip_operator_meta_preamble(answer)  # §17.908
                answer = promote_inline_commands(answer)
                # §17.2203 — an answer written from the project context alone says so.
                answer += no_sources_note(sources, _research_rep, what="answer")
    return {"question": question, "sources": sources, "answer": answer,
            "grounding": grounding}
