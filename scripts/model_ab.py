#!/usr/bin/env python3
"""§17.495 / §17.557 — model A/B harness for per-role candidate comparison.

Runs goldens through each candidate Ollama model and scores the output with the
SAME deterministic gates the runtime uses, then emits a side-by-side table +
a JSONL record per (model, golden, repeat). Pluggable by ``--task``:

  • ``codegen`` (§17.495)   — generate() → structural goldens (ast.parse /
    must_define / must_not_contain) + sandbox exec-smoke. Decide whether a
    coding-specialized model beats the generalist ``model_coder`` on CodeGen.
  • ``extraction`` (§17.557) — tool_call(DISTILL_*) → did the model emit a
    parseable ``entries`` tool-call, and how many. This is the objective form
    of the §17.556 manual spike (coaxed qwen3.5 5/5 vs native kimi 1/5 on the
    distill prompt) — native-vs-coax reliability is per-prompt, so MEASURE it
    before any role/model switch.
  • ``verifier`` (§17.567) — tool_call(record_verification) on (task, output)
    goldens with a KNOWN-correct verdict → does the model's pass/fail match
    (verdict-match)? Mirrors execution_verify._verify_output (VERIFY_SYSTEM +
    VERIFY_TOOL, temp 0.0). Decides whether a candidate beats model_verifier.

The objective-scoring counterpart to ad-hoc A/Bs flipped from code comments
(§17.344/§17.346/§17.548). Runs INSIDE the orchestrator container (needs app
imports + Ollama + the sandbox):

    docker exec scaffold-orchestrator python scripts/model_ab.py --dry-run
    docker exec scaffold-orchestrator python scripts/model_ab.py \
        --task extraction --models qwen3.5:397b-cloud kimi-k2.7-code:cloud --repeat 5

Exit codes: 0 = ran, 1 = CLI/usage error, 2 = no model produced any output.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger("scaffold.model_ab")

_FIXTURES = Path(__file__).resolve().parent.parent / "tests/fixtures"
_DEFAULT_GOLDENS = _FIXTURES / "codegen_goldens.json"


def _private_tmp(prefix: str, suffix: str) -> str:
    """§17.3334 — a new temporary file only this user can read (mkstemp: O_EXCL, 0600), instead of a fixed /tmp name
    another local user could pre-create or symlink; the caller writes it and prints where."""
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    os.close(fd)
    return path


def _load_goldens(path: Path) -> list[dict]:
    data = json.loads(path.read_text())
    goldens = data.get("goldens") if isinstance(data, dict) else data
    if not goldens:
        sys.exit(f"ERROR: no goldens in {path}")
    return goldens


# ---------------------------------------------------------------------------
# codegen task (§17.495) — generate + structural goldens + sandbox exec
# ---------------------------------------------------------------------------

def score_codegen(golden: dict, output: str, exec_verdict: str) -> dict:
    """Pure scoring: structural goldens + sandbox exec verdict → a verdict dict.

    ``passed`` = structural assertions all hold AND the sandbox did not return a
    definite runtime failure (``skip`` — e.g. an unresolved sibling import — is
    NOT counted against the model; it just means "couldn't run standalone").
    Kept import-light (caller supplies ``exec_verdict``) so it's unit-testable.
    """
    from app.modules.codegen_golden_checks import check_golden

    structural = check_golden(golden, output) if output else ["empty output"]
    passed = (not structural) and exec_verdict != "fail"
    return {
        "passed": passed,
        "structural_failures": structural,
        "exec_verdict": exec_verdict,
    }


async def _dispatch_codegen(model: str, golden: dict, *, temperature: float,
                            max_tokens: int) -> Any:
    from app import model_router
    from app.modules.prompt_assembly import EXECUTION_SYSTEM_CODEGEN
    return await model_router.generate(
        golden["brief"], model=model, system=EXECUTION_SYSTEM_CODEGEN,
        temperature=temperature, max_tokens=max_tokens,
    )


async def _score_codegen(golden: dict, resp: Any) -> dict:
    from app.sandbox.codegen_check import codegen_exec_smoke
    text = (resp.text or "")
    exec_res = await codegen_exec_smoke(text)
    s = score_codegen(golden, text, exec_res.verdict)
    return {"passed": s["passed"], "structural_failures": s["structural_failures"],
            "exec_verdict": exec_res.verdict, "metric": "exec", "metric_value": exec_res.verdict}


# ---------------------------------------------------------------------------
# extraction task (§17.557) — tool_call(DISTILL_*) + entries-produced
# ---------------------------------------------------------------------------

def score_extraction(args: dict | None, expect: str = "entries") -> dict:
    """Pure scoring: a parsed tool-args dict → verdict. Import-light for
    unit-testability.

    ``expect="entries"`` (default, and every pre-§17.992 golden): passed iff the
    model emitted a non-empty ``entries`` list of objects — reliability, native
    OR coaxed, the read_tool_args wrapper hides which.

    ``expect="empty"`` (§17.992): passed iff it emitted NOTHING. Added because
    the reliability-only gate could not express the failure that mattered most.
    §17.990 measured a corpus where the search engine returned the Greek titan,
    the 2012 Ridley Scott film and IMDb for `prometheus histogram buckets`;
    gemma4 correctly refused it, while another model produced four accurate but
    entirely off-topic entries ("Prometheus is a monitoring toolkit"). Under the
    old scoring the padding model PASSED and the correct one FAILED — exactly
    backwards, because padding makes a plan look grounded while containing
    nothing that addresses the topic.
    """
    entries = []
    if args and isinstance(args.get("entries"), list):
        entries = [e for e in args["entries"] if isinstance(e, dict)]
    passed = (not entries) if expect == "empty" else bool(entries)
    return {"passed": passed, "entries": len(entries), "expect": expect,
            "metric": "entries", "metric_value": len(entries)}


async def _dispatch_extraction(model: str, golden: dict, *, temperature: float,
                               max_tokens: int) -> Any:
    from app import model_router
    from app.modules.gt_extractor import (
        DISTILL_SYSTEM, DISTILL_PROMPT, RECORD_DISTILLED_ENTRIES_TOOL,
    )
    results_text = "\n\n".join(
        f"Title: {r.get('title', '')}\nURL: {r.get('url', '')}\n"
        f"Snippet: {r.get('content', '')}"
        for r in golden["results"]
    )
    return await model_router.tool_call(
        messages=[
            {"role": "system", "content": DISTILL_SYSTEM},
            {"role": "user",
             "content": DISTILL_PROMPT.format(topic=golden["topic"], results=results_text)},
        ],
        tools=[RECORD_DISTILLED_ENTRIES_TOOL],
        model=model, temperature=temperature, max_tokens=max_tokens,
    )


async def _score_extraction(golden: dict, resp: Any) -> dict:
    from app.utils.tool_call_args import read_tool_args
    # §17.992 — goldens without `expect` keep the original reliability meaning.
    return score_extraction(read_tool_args(resp), golden.get("expect", "entries"))


# ---------------------------------------------------------------------------
# verifier task (§17.567) — record_verification verdict-match
# ---------------------------------------------------------------------------

def score_verifier(args: dict | None, expected: str) -> dict:
    """Pure scoring: a parsed record_verification tool-args dict + the golden's
    known-correct verdict → ``passed`` iff the model's verdict matches. A model
    that emits no parseable tool call (native miss / coax-fail) scores
    ``passed=False`` with verdict ``none`` — exactly how the production verifier
    fail-closes (execution_verify._run_verification). Import-light for tests."""
    if not args or "pass" not in args:
        return {"passed": False, "verdict": "none", "expected": expected,
                "metric": "verdict_match", "metric_value": "none"}
    verdict = "pass" if bool(args.get("pass")) else "fail"
    return {"passed": verdict == expected, "verdict": verdict,
            "expected": expected, "metric": "verdict_match",
            "metric_value": verdict}


async def _dispatch_verifier(model: str, golden: dict, *, temperature: float,
                             max_tokens: int) -> Any:
    # Mirror execution_verify._verify_output: same VERIFY_SYSTEM + VERIFY_TOOL,
    # same TASK/OUTPUT message shape, temperature 0.0 (prod verifier is
    # deterministic). The harness temperature arg is ignored on purpose so the
    # A/B reflects the real verifier call.
    from app import model_router
    from app.modules.execution_verify import VERIFY_SYSTEM, VERIFY_TOOL
    return await model_router.tool_call(
        messages=[
            {"role": "system", "content": VERIFY_SYSTEM},
            {"role": "user",
             "content": f"TASK: {golden['task']}\n\nOUTPUT:\n{golden['output']}"},
        ],
        tools=[VERIFY_TOOL],
        model=model, temperature=0.0, max_tokens=max_tokens,
    )


async def _score_verifier(golden: dict, resp: Any) -> dict:
    from app.utils.tool_call_args import read_tool_args
    return score_verifier(read_tool_args(resp), golden["expected"])


# ---------------------------------------------------------------------------
# routing task (§17.805) — route_command intent classification, verdict-match.
# Scores model_router / model_general (and the fallback capability proxy). Same
# tool + system prompt the LIVE top-level router uses (command_guide), so the
# A/B reflects real classification behavior.
# ---------------------------------------------------------------------------

def score_routing(args: dict | None, expected: str) -> dict:
    """Pure scoring: a parsed route_command tool-args dict + the golden's
    known-correct intent → ``passed`` iff the model's intent matches. A model
    that emits no parseable tool call (native miss / coax-fail) scores
    ``passed=False`` with verdict ``none`` — exactly how command_guide.
    classify_command fail-softs to ``intent='none'``. Import-light for tests."""
    if not args or not args.get("intent"):
        return {"passed": False, "verdict": "none", "expected": expected,
                "metric": "intent_match", "metric_value": "none"}
    intent = args["intent"]
    return {"passed": intent == expected, "verdict": intent,
            "expected": expected, "metric": "intent_match",
            "metric_value": intent}


async def _dispatch_routing(model: str, golden: dict, *, temperature: float,
                            max_tokens: int) -> Any:
    # Mirror command_guide.classify_command: same _ROUTE_SYSTEM + _ROUTE_TOOL,
    # same "Operator's message:\n…\n\nCall route_command." user shape, temp 0.0
    # (the prod router is deterministic). The harness temperature arg is ignored
    # on purpose so the A/B reflects the real routing call.
    from app import model_router
    from app.modules.command_guide import _ROUTE_SYSTEM, _ROUTE_TOOL
    user = (
        "Operator's message:\n"
        f"{golden['message'][:2000]}\n\n"
        "Call route_command."
    )
    return await model_router.tool_call(
        messages=[
            {"role": "system", "content": _ROUTE_SYSTEM},
            {"role": "user", "content": user},
        ],
        tools=[_ROUTE_TOOL],
        model=model, temperature=0.0, max_tokens=max_tokens,
        tool_choice="auto",
    )


async def _score_routing(golden: dict, resp: Any) -> dict:
    from app.utils.tool_call_args import read_tool_args
    return score_routing(read_tool_args(resp), golden["expected_intent"])


# ---------------------------------------------------------------------------
# task registry
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# research_extract task (§17.993) — the prompt `model_research_extract` ACTUALLY runs
# ---------------------------------------------------------------------------

def _allowed_source_types() -> set[str]:
    """The enum, read from RECORD_ENTRIES_TOOL itself — never transcribed.

    §17.993 — the first cut of this gate hardcoded the set from a hand-read of
    EXTRACT_SYSTEM_V1 that had been truncated mid-word ("official_docs|curated"
    → "official_doc"). Every model then failed the gate for emitting the
    CORRECT value, and it read like a finding about the models. Deriving it
    from the schema the model is actually shown makes that class of error
    impossible: if the prompt's enum changes, the gate changes with it.
    """
    from app.modules.research_agent import RECORD_ENTRIES_TOOL
    desc = (RECORD_ENTRIES_TOOL.input_schema["properties"]["entries"]["items"]
            ["properties"]["source_type"].get("description") or "")
    return {t.strip() for t in desc.split("|") if t.strip()}


def score_research_extract(args: dict | None, batch_urls: set[str], *,
                           expect_graded_confidence: bool = False,
                           forbidden_sources: set[str] | None = None) -> dict:
    """Score the REAL research-extract contract, not a simpler stand-in.

    §17.993 — `--task extraction` dispatches gt_extractor's DISTILL prompt and
    4-field `record_distilled_entries`. But `model_research_extract` runs
    `research_agent._extract_entries`, which uses EXTRACT_SYSTEM_V1 and the
    7-field `record_entries` — and asks for two judgments the distill prompt
    never requests: a calibrated `confidence_score` (1.0 verified / 0.7
    secondary / 0.4 opinion) and a `source_type` from a fixed enum. So the gate
    that chose this role's model (§17.631, glm-5.1 at 30/30) never exercised the
    hard half of the role's job, and `model_role_learning` mapped the role to
    that same task, which would repeat the error on every future auto-A/B.

    Scored here, in production's own terms:
      * emitted a non-empty `entries` list at all
      * every `source_type` inside the allowed enum
      * every `confidence_score` a number in [0, 1]
      * every `source` a URL actually present in the batch — §17.854 found
        fetched-page content can talk a model into attributing a fact to a
        high-trust URL that was never in the batch, which then earns a domain
        confidence boost it has not earned
      * `confidence_score` not constant across entries — a model that stamps
        0.9 on everything has not made the judgment the prompt asked for, and
        that is invisible to a pass/fail-on-non-empty gate
    """
    entries = []
    if args and isinstance(args.get("entries"), list):
        entries = [e for e in args["entries"] if isinstance(e, dict)]
    if not entries:
        return {"passed": False, "entries": 0, "reason": "no_entries",
                "metric": "valid_entries", "metric_value": 0}

    allowed = _allowed_source_types()
    bad_type = [e.get("source_type") for e in entries
                if allowed and e.get("source_type") not in allowed]
    confs = [e.get("confidence_score") for e in entries]
    bad_conf = [c for c in confs
                if not isinstance(c, (int, float)) or not (0.0 <= float(c) <= 1.0)]
    spoofed = [e.get("source") for e in entries
               if batch_urls and e.get("source") not in batch_urls]
    numeric = [float(c) for c in confs if isinstance(c, (int, float))]
    # §17.993 — a CONSTANT confidence is only evidence of miscalibration when
    # the corpus itself has mixed authority. The first cut applied it to every
    # golden and failed models for the correct answer: `official-docs-only` is
    # three sqlite.org pages, where 1.0 across the board is right, and on
    # `noise-heavy-marketing` glm-5.1 kept only the three AWS-doc facts and
    # discarded the marketing — exactly what EXTRACT_SYSTEM_V1 asks for — and
    # was failed for it. Opt-in per golden.
    graded = True
    if expect_graded_confidence and len(numeric) > 1:
        graded = len(set(numeric)) > 1
    # §17.993 — the direct test of "discard noise, opinions, marketing
    # language": a page carrying no fact must not appear as a source at all.
    # Schema checks alone cannot see this — a dutifully-recorded marketing
    # slogan is perfectly well-formed.
    noise = [e.get("source") for e in entries
             if forbidden_sources and e.get("source") in forbidden_sources]

    reasons = []
    if bad_type:
        reasons.append(f"source_type×{len(bad_type)}")
    if bad_conf:
        reasons.append(f"confidence×{len(bad_conf)}")
    if spoofed:
        reasons.append(f"source_not_in_batch×{len(spoofed)}")
    if not graded:
        reasons.append("confidence_constant")
    if noise:
        reasons.append(f"recorded_marketing×{len(noise)}")
    passed = not reasons
    return {"passed": passed, "entries": len(entries),
            "reason": ",".join(reasons) or "ok",
            "metric": "valid_entries", "metric_value": len(entries) if passed else 0}


async def _dispatch_research_extract(model: str, golden: dict, *,
                                     temperature: float, max_tokens: int) -> Any:
    from app import model_router
    from app.modules.research_agent import (
        EXTRACT_SYSTEM_V1, EXTRACT_PROMPT_V1, RECORD_ENTRIES_TOOL, _sys,
    )
    results_text = "\n\n".join(
        f"Title: {r.get('title', '')}\nURL: {r.get('url', '')}\n"
        f"Snippet: {r.get('content', '')}"
        for r in golden["results"]
    )
    return await model_router.tool_call(
        messages=[
            {"role": "system", "content": _sys(EXTRACT_SYSTEM_V1)},
            {"role": "user",
             "content": EXTRACT_PROMPT_V1.format(topic=golden["topic"],
                                                 results=results_text)},
        ],
        tools=[RECORD_ENTRIES_TOOL],
        model=model, temperature=temperature, max_tokens=max_tokens,
    )


async def _score_research_extract(golden: dict, resp: Any) -> dict:
    from app.utils.tool_call_args import read_tool_args
    urls = {r.get("url", "") for r in golden["results"] if r.get("url")}
    return score_research_extract(
        read_tool_args(resp), urls,
        expect_graded_confidence=bool(golden.get("expect_graded_confidence")),
        forbidden_sources=set(golden.get("forbidden_sources") or ()),
    )


# ---------------------------------------------------------------------------
# triage task (§17.997) — the two prompts `model_triage` ACTUALLY runs
# ---------------------------------------------------------------------------

# The 4-section contract TRIAGE_SYSTEM_PROMPT demands of EVERY response, in
# order. `Components` is the one optional extra, allowed only right after Scope.
_TRIAGE_HEADERS = ("Scope so far", "Options", "Gaps", "My pick")


def score_triage(text: str, golden: dict) -> dict:
    """Score the contract model_triage is actually held to.

    §17.997 — this role was graded on `routing`, a structured tool-call gate,
    while it runs TRIAGE_SYSTEM_PROMPT (free text, streamed, temperature 0.7)
    and SYNTHESIS_SYSTEM_PROMPT. That is the §17.994 mismatch in a third place,
    and it mattered: gemma4 is 4x faster on the routing gate, which licensed
    nothing because the gate was not measuring triage's job.

    Both prompts do have deterministic contracts:

      mode="triage"    — every response carries ALL FOUR headers in order, and
                         "My pick" is never dropped. `Components` is optional
                         and only legal directly after `Scope so far`.
      mode="synthesis" — §17.694: the conversation is a TIMELINE. When a later
                         user message corrects an earlier one, the later wins;
                         a problem the user later reports RESOLVED must not be
                         carried, nor escalated into a from-scratch rebuild.
                         Scored as `forbidden` substrings that must be absent
                         and `required` ones that must be present.
    """
    t = (text or "").strip()
    if not t:
        return {"passed": False, "reason": "empty", "metric": "sections",
                "metric_value": 0}
    low = t.lower()

    if golden.get("mode") == "synthesis":
        missing = [s for s in golden.get("required", []) if s.lower() not in low]
        carried = [s for s in golden.get("forbidden", []) if s.lower() in low]
        reasons = []
        if missing:
            reasons.append(f"dropped×{len(missing)}:{missing[:2]}")
        if carried:
            reasons.append(f"carried_superseded×{len(carried)}:{carried[:2]}")
        return {"passed": not reasons, "reason": ",".join(reasons) or "ok",
                "metric": "sections", "metric_value": 0 if reasons else 1}

    # triage mode — headers present, in order, none dropped
    positions = []
    for h in _TRIAGE_HEADERS:
        i = low.find(h.lower())
        if i < 0:
            return {"passed": False, "reason": f"missing_header:{h}",
                    "metric": "sections", "metric_value": len(positions)}
        positions.append(i)
    if positions != sorted(positions):
        return {"passed": False, "reason": "headers_out_of_order",
                "metric": "sections", "metric_value": len(positions)}
    # `Components` is legal ONLY between Scope and Options, and only when the
    # golden says the build genuinely splits into parts.
    ci = low.find("components")
    if ci >= 0:
        if not golden.get("expect_components"):
            return {"passed": False, "reason": "components_on_single_focus_build",
                    "metric": "sections", "metric_value": len(positions)}
        if not (positions[0] < ci < positions[1]):
            return {"passed": False, "reason": "components_misplaced",
                    "metric": "sections", "metric_value": len(positions)}
    elif golden.get("expect_components"):
        return {"passed": False, "reason": "components_missing_on_multipart",
                "metric": "sections", "metric_value": len(positions)}
    return {"passed": True, "reason": "ok", "metric": "sections",
            "metric_value": len(_TRIAGE_HEADERS)}


async def _dispatch_triage(model: str, golden: dict, *, temperature: float,
                           max_tokens: int) -> Any:
    from app import model_router
    from app.native_chat.triage import (
        TRIAGE_SYSTEM_PROMPT, SYNTHESIS_SYSTEM_PROMPT,
    )
    if golden.get("mode") == "synthesis":
        transcript = "\n".join(
            f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content']}"
            for m in golden["messages"])
        msgs = [{"role": "system", "content": SYNTHESIS_SYSTEM_PROMPT},
                {"role": "user", "content":
                 "Here is the planning conversation. Extract the final "
                 f"agreed-upon plan:\n\n{transcript}"}]
        temp = 0.3   # production uses 0.3 for synthesis, 0.7 for triage
    else:
        msgs = [{"role": "system", "content": TRIAGE_SYSTEM_PROMPT}] + golden["messages"]
        temp = temperature
    return await model_router.chat(msgs, model=model, temperature=temp,
                                   max_tokens=max_tokens)


async def _score_triage(golden: dict, resp: Any) -> dict:
    from app.native_chat.triage import _strip_think
    text = _strip_think(resp.text) if getattr(resp, "success", False) else ""
    return score_triage(text, golden)


@dataclass
class Task:
    name: str
    default_goldens: Path
    dispatch: Callable[..., Awaitable[Any]]
    score: Callable[[dict, Any], Awaitable[dict]]
    # §17.1954 — the output cap production gives this call. A trial must run under the same cap, or it
    # measures a call production never makes: routing ran at 8192 against the router's 512, and on CPU
    # one qwen3:4b draw generated for over two hours.
    prod_max_tokens: Callable[[], int]


def _routing_cap() -> int:
    from app.modules.command_guide import _ROUTE_MAX_TOKENS
    return _ROUTE_MAX_TOKENS


def _triage_cap() -> int:
    from app.native_chat.triage import _TRIAGE_MAX_TOKENS
    return _TRIAGE_MAX_TOKENS


def _verifier_cap() -> int:
    from app.config import settings
    return settings.verifier_max_tokens


def _extraction_cap() -> int:
    from app.modules.gt_extractor import DISTILL_MAX_TOKENS
    return DISTILL_MAX_TOKENS


def _research_extract_cap() -> int:
    from app.modules.research_agent import EXTRACT_MAX_TOKENS
    return EXTRACT_MAX_TOKENS


def _codegen_cap() -> int:
    from app.config import settings
    return settings.node_generation_max_tokens


TASKS: dict[str, Task] = {
    "codegen": Task("codegen", _FIXTURES / "codegen_goldens.json",
                    _dispatch_codegen, _score_codegen, _codegen_cap),
    "extraction": Task("extraction", _FIXTURES / "extraction_goldens.json",
                       _dispatch_extraction, _score_extraction, _extraction_cap),
    "verifier": Task("verifier", _FIXTURES / "verifier_goldens.json",
                     _dispatch_verifier, _score_verifier, _verifier_cap),
    "routing": Task("routing", _FIXTURES / "routing_goldens.json",
                    _dispatch_routing, _score_routing, _routing_cap),
    # §17.993 — the prompt `model_research_extract` actually runs.
    "research_extract": Task("research_extract",
                             _FIXTURES / "research_extract_goldens.json",
                             _dispatch_research_extract, _score_research_extract,
                             _research_extract_cap),
    # §17.997 — the prompts `model_triage` actually runs.
    "triage": Task("triage", _FIXTURES / "triage_goldens.json",
                   _dispatch_triage, _score_triage, _triage_cap),
}


async def _is_available(model: str, base_url: str) -> bool:
    """§17.496 — pre-flight: is `model` pulled/registered (Ollama /api/show)?

    Only a definite 404 means unavailable; a 200 or any transient error returns
    True so we never false-skip a usable model. This avoids the 30-60s wasted
    fallback generation a not-pulled candidate would otherwise burn (the
    generate() smart-fallback masks 404s, §17.495)."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(f"{base_url.rstrip('/')}/api/show", json={"name": model})
        return r.status_code != 404
    except Exception:
        return True


async def _run_one(task: Task, model: str, golden: dict, *, temperature: float,
                   max_tokens: int) -> dict:
    """One (task, model, golden) trial: dispatch, reject fallback, score, time it."""
    from app.utils import cost_tracking

    t0 = time.monotonic()
    try:
        with cost_tracking.call_kind("model_ab"):
            resp = await task.dispatch(model, golden, temperature=temperature,
                                       max_tokens=max_tokens)
    except Exception as exc:  # unreachable model / pull needed / provider error
        return {"task": task.name, "model": model, "golden": golden["id"],
                "ok": False, "error": str(exc)[:300], "passed": False}
    wall_s = round(time.monotonic() - t0, 2)

    # §17.495 — CRITICAL: the dispatch always computes a smart-fallback, so an
    # unavailable candidate silently runs on the fallback model. An A/B that
    # counted that would compare the fallback while labelling it the candidate.
    # Reject any fallback / model mismatch so it's reported, never scored.
    resolved = resp.model or ""
    fell_back = getattr(resp, "fallback_used", False) or (
        resolved and resolved != model and model not in resolved)
    if fell_back:
        return {"task": task.name, "model": model, "golden": golden["id"],
                "ok": False, "error": f"unavailable — fell back to {resolved or '?'}",
                "passed": False, "wall_s": wall_s, "resolved_model": resolved}

    if not resp.success:
        return {"task": task.name, "model": model, "golden": golden["id"],
                "ok": False, "error": (resp.error or "no response")[:300],
                "passed": False, "wall_s": wall_s}

    verdict = await task.score(golden, resp)
    return {
        "task": task.name, "model": model, "golden": golden["id"], "ok": True,
        "passed": verdict["passed"],
        "metric": verdict.get("metric"), "metric_value": verdict.get("metric_value"),
        "structural_failures": verdict.get("structural_failures"),
        "exec_verdict": verdict.get("exec_verdict"),
        "entries": verdict.get("entries"),
        "wall_s": wall_s,
        "ttft_ms": resp.ttft_ms,
        "total_duration_ms": resp.total_duration_ms,
        "tokens_completion": resp.tokens_completion,
        "tokens_per_sec": resp.tokens_per_sec,
        "resolved_model": resp.model,
    }


def _summarize(rows: list[dict]) -> dict[str, dict]:
    """Aggregate trial rows into per-model summary."""
    out: dict[str, dict] = {}
    for r in rows:
        m = out.setdefault(r["model"], {
            "trials": 0, "passed": 0, "errors": 0,
            "wall_s": [], "tps": [], "ttft_ms": []})
        m["trials"] += 1
        if not r.get("ok"):
            m["errors"] += 1
            continue
        m["passed"] += 1 if r["passed"] else 0
        if r.get("wall_s") is not None:
            m["wall_s"].append(r["wall_s"])
        if r.get("tokens_per_sec"):
            m["tps"].append(r["tokens_per_sec"])
        if r.get("ttft_ms"):
            m["ttft_ms"].append(r["ttft_ms"])
    return out


def _avg(xs: list) -> float:
    return round(sum(xs) / len(xs), 2) if xs else 0.0


def _print_table(summary: dict[str, dict], task_name: str = "codegen") -> None:
    print(f"\n=== Model A/B — {task_name} goldens ===")
    print(f"{'model':<34} {'pass':>10} {'err':>4} {'avg_wall_s':>11} "
          f"{'avg_tps':>8} {'avg_ttft_ms':>12}")
    print("-" * 84)
    for model, m in summary.items():
        scored = m["trials"] - m["errors"]
        rate = f"{m['passed']}/{scored}" if scored else "0/0"
        print(f"{model:<34} {rate:>10} {m['errors']:>4} "
              f"{_avg(m['wall_s']):>11} {_avg(m['tps']):>8} "
              f"{_avg(m['ttft_ms']):>12}")
    print()


async def run_model_ab_task(
    task_name: str,
    models: list[str],
    *,
    repeat: int = 1,
    temperature: float = 0.2,
    max_tokens: int | None = None,
    limit: int = 0,
) -> dict:
    """§17.578 — library API for the model A/B harness (used by the scheduled
    re-A/B governance job). Runs every (model, golden, repeat) trial for
    ``task_name`` and returns ``{"task", "models", "summary": <per-model dict>,
    "rows": <trial rows>}``. Shares _load_goldens/_is_available/_run_one/
    _summarize with the CLI ``main()``; caller is responsible for init_clients()."""
    from app.config import settings
    if task_name not in TASKS:
        raise ValueError(f"unknown task: {task_name!r} (have {sorted(TASKS)})")
    task = TASKS[task_name]
    max_tokens = max_tokens or task.prod_max_tokens()
    goldens = _load_goldens(task.default_goldens)
    if limit > 0:
        goldens = goldens[:limit]

    available = {m: await _is_available(m, settings.ollama_base_url) for m in models}
    rows: list[dict] = []
    for model in models:
        if not available[model]:
            rows.append({"task": task.name, "model": model, "golden": "(preflight)",
                         "ok": False, "passed": False, "error": "not pulled"})
            continue
        for golden in goldens:
            for i in range(repeat):
                r = await _run_one(task, model, golden,
                                   temperature=temperature, max_tokens=max_tokens)
                r["repeat"] = i
                rows.append(r)
    return {"task": task.name, "models": models,
            "summary": _summarize(rows), "rows": rows}


async def main() -> int:
    from app.config import settings

    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--task", choices=sorted(TASKS), default="codegen",
                    help="Which role/task to A/B (default: codegen).")
    ap.add_argument("--models", nargs="+", default=None,
                    help="Candidate model tags (default: current model_coder).")
    ap.add_argument("--goldens", type=Path, default=None,
                    help="Override the task's default goldens fixture.")
    ap.add_argument("--repeat", type=int, default=1,
                    help="Trials per (model, golden) — average over stochasticity.")
    ap.add_argument("--limit", type=int, default=0,
                    help="Run only the first N goldens (0 = all) — for quick probes.")
    ap.add_argument("--temperature", type=float, default=0.2)
    ap.add_argument("--max-tokens", type=int, default=None,
                    help="Output cap per trial (default: the cap production gives this call).")
    ap.add_argument("--outfile", type=Path, default=None,
                    help="per-trial JSONL (default: a new private temporary file, printed at the end)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Print the planned matrix and exit (no model calls).")
    args = ap.parse_args()

    task = TASKS[args.task]
    models = args.models or [settings.model_coder]
    goldens = _load_goldens(args.goldens or task.default_goldens)
    if args.limit > 0:
        goldens = goldens[:args.limit]

    max_tokens = args.max_tokens or task.prod_max_tokens()
    n = len(models) * len(goldens) * args.repeat
    print(f"Task:    {task.name}  (max_tokens {max_tokens})")
    print(f"Models:  {models}")
    print(f"Goldens: {len(goldens)} ({', '.join(g['id'] for g in goldens)})")
    print(f"Repeat:  {args.repeat}  →  {n} trials total")
    if args.dry_run:
        print("(dry-run — no calls made)")
        return 0

    from app.utils.http_clients import init_clients
    init_clients()

    # §17.496 — pre-flight availability: skip not-pulled models instantly.
    available: dict[str, bool] = {}
    for model in models:
        available[model] = await _is_available(model, settings.ollama_base_url)
        if not available[model]:
            print(f"  ⚠ {model}: not pulled — skipping (run: ollama pull {model})")

    # §17.1954 — each trial is appended as it lands, so a crash or a reboot loses only the trial in flight
    rows: list[dict] = []
    if args.outfile is None:
        args.outfile = Path(_private_tmp("model_ab_results_", ".jsonl"))
    out = args.outfile.open("w")

    def keep(row: dict) -> None:
        rows.append(row)
        out.write(json.dumps(row) + "\n")
        out.flush()

    for model in models:
        if not available[model]:
            keep({"task": task.name, "model": model, "golden": "(preflight)",
                  "ok": False, "passed": False,
                  "error": "not pulled — ollama pull required"})
            continue
        for golden in goldens:
            for i in range(args.repeat):
                r = await _run_one(task, model, golden, temperature=args.temperature,
                                   max_tokens=max_tokens)
                r["repeat"] = i
                keep(r)
                tag = "ok" if r.get("ok") else f"ERR:{r.get('error','')[:60]}"
                mark = "✓" if r.get("passed") else "✗"
                metric = f"{r.get('metric','')}={r.get('metric_value','-')}" if r.get("ok") else ""
                print(f"  {model:<30} {golden['id']:<22} {mark} "
                      f"({tag}, {r.get('wall_s','?')}s, {metric})", flush=True)

    out.close()
    summary = _summarize(rows)
    _print_table(summary, task.name)
    print(f"Per-trial JSONL → {args.outfile}")

    if all(m["errors"] == m["trials"] for m in summary.values()):
        print("ERROR: no model produced any output (all trials errored).")
        return 2
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(asyncio.run(main()))
