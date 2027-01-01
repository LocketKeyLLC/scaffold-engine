"""Verifier for execution_agent — checks node output meets task requirements.

Fail-closed: every error path (LLM exception, parse failure, missing schema
key, timeout, no tool call returned) returns ('fail', reason, 0.0). Used by
``execute_next_node`` between node execution and node-status persistence.

Sprint W.6: migrated from chat() + parse_json_object to native tool calling
via model_router.tool_call(). On a provider that supports native tools, the
verdict comes back as resp.tool_calls[0].arguments. On non-tool providers,
the wrapper coaxes JSON via system prompt and synthesizes the same shape,
so the read path is identical.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Literal

from app import model_router
from app.config import get_model, settings
from app.providers.base import Tool
from app.utils.llm_response_cache import get_verifier_cache
from app.modules.execution_codegen_gate import PYTHON_LANGS, extract_code_blocks

logger = logging.getLogger(__name__)


VERIFY_SYSTEM = """You are a Requirements Satisfaction Checker. Your ONLY job is to confirm that the required functionality is present and correct.

You MUST report your verdict by calling the ``record_verification`` tool. Do NOT respond with prose; the verdict must come from the tool call.

RULES:
- PASS if the output contains what the task requested, even partially.
- A complete implementation that includes the required feature is a PASS.
- Additional content beyond the requirement is acceptable and expected.
- FAIL only if the required functionality is completely missing or fundamentally incorrect.
- confidence: 0.0 to 1.0

Example 1 — PASS (exact match):
TASK: "List 3 sorting algorithms"
OUTPUT: "Bubble sort, merge sort, quicksort"
record_verification(pass=true, reason="Three sorting algorithms listed as requested", confidence=0.95)

Example 2 — PASS (exceeds scope, still correct):
TASK: "Define a function signature for merging two sorted lists"
OUTPUT: "def merge_sorted(a, b): ..."
record_verification(pass=true, reason="Function signature present with full implementation — extra detail is acceptable", confidence=0.93)

Example 3 — FAIL (genuinely missing):
TASK: "List 3 sorting algorithms"
OUTPUT: "Bubble sort is a comparison-based algorithm..."
record_verification(pass=false, reason="Only one algorithm mentioned, task requires three", confidence=0.90)"""


VERIFY_TOOL = Tool(
    name="record_verification",
    description="Record the verifier's verdict on whether the output meets the task's requirements.",
    input_schema={
        "type": "object",
        "properties": {
            "pass": {
                "type": "boolean",
                "description": "True if required functionality is present (even partially); false only if missing or fundamentally incorrect.",
            },
            "reason": {
                "type": "string",
                "description": "One-sentence justification for the verdict.",
            },
            "confidence": {
                "type": "number",
                "description": "Confidence in the verdict, 0.0 to 1.0.",
            },
        },
        "required": ["pass", "reason", "confidence"],
    },
)


#: §17.2025 — the code reviewer's tool: the defects it found, as a list the engine reads, not prose in the reason. Live
#: (5b4880c0 T6, 2026-10-26): PASS at 0.62, "residual risk is only the undocumented 'equity' context key" -- a key the
#: data module never returns, so in production the step proposed nothing. Of the 23 code passes in the 14 days' traces
#: (2026-11-26), one named a real defect in the reason ("only a cosmetic flaw exists (… never set, printing
#: 'undefined')"); four more carried a "caveat"/"residual risk" that was an assumption it could not confirm.
CODEGEN_VERIFY_TOOL = Tool(
    name="record_verification",
    description=VERIFY_TOOL.description,
    input_schema={
        "type": "object",
        "properties": {
            **VERIFY_TOOL.input_schema["properties"],
            "defects": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "what": {"type": "string", "description": "The defect, specifically: the line or rule, and what goes wrong."},
                        "changes_output": {
                            "type": "boolean",
                            "description": "true when, on the inputs and data this job actually gives the code (the "
                                           "upstream work above), it produces a wrong result, a wrong count or label, "
                                           "wrong printed text, or raises. false ONLY when it cannot change any result "
                                           "or output on that data (an unused constant, a check broader or narrower "
                                           "than the design that never misfires on this data, an input this job never "
                                           "gives it)."},
                        "belongs_to": {
                            "type": "string",
                            "description": "\"this step\" when the fix is in this step's code; the upstream step's key "
                                           "(e.g. \"T5\") when the cause is in that step's work -- a field its data never "
                                           "provides, a value it states wrongly -- and no code in this step can fix it."},
                    },
                    "required": ["what", "changes_output", "belongs_to"],
                },
                "description": "Every defect you found, however small, each with whether it changes the output on this "
                               "job's data and whose it is. [] when there is none. Not a defect: an assumption you "
                               "cannot check from what you were shown.",
            },
        },
        "required": ["pass", "reason", "confidence", "defects"],
    },
)


#: §17.4000 — a text step that reads files from the operator's own run (§17.3960) is checked against them: the presence
#: check above saw only the step title and the output, so a statement the files contradict passed. Live (job 62bcf026
#: T13/T14, 2026-12-28): both said the τ = 0 cut-off "left a single survivor without any rule firing" / "no rule was
#: involved" on Q2–Q4, while the attached benchmark_comparison.json lists R8 and R7 removing Q2's B and C, R7 Q3's D and
#: R6 Q4's C; both passed.
FILE_CHECK_RULES = """

FILES FROM THE OPERATOR'S OWN RUN are attached below the output. They are the record of what happened. Besides the
rules above, check the output against them claim by claim, in `claims`: every sentence that says what the run showed
-- a count or figure, which item or option, what removed, decided or caused what, and above all every NEGATIVE
statement ("no rule fired", "nothing was removed", "never", "without", "none", "only") -- each with what the files
show for exactly that claim, quoted or named field by field, and whether the two agree. For a negative statement, name
in `denied` the event it says did not happen and list in `counter_entries` every file entry where that event did happen. A negative statement agrees
only when every entry the files hold for it agrees: one entry that shows the thing happening contradicts it. A claim
the files contradict fails the output however complete it is. Not a contradiction: a statement the files do not cover,
wording that differs while the fact agrees, or -- where two files hold different values for the same thing (a re-check
on another machine beside the run itself) -- a statement that agrees with one of them."""

FILE_VERIFY_TOOL = Tool(
    name="record_verification",
    description=VERIFY_TOOL.description,
    input_schema={
        "type": "object",
        "properties": {
            **VERIFY_TOOL.input_schema["properties"],
            "claims": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "quote": {"type": "string", "description": "The output's sentence, quoted."},
                        "files_show": {"type": "string",
                                       "description": "What the files hold for exactly this claim: the entries, "
                                                      "fields and values, quoted."},
                        "agrees": {"type": "boolean",
                                   "description": "false when the files contradict the claim."},
                        "denied": {"type": "string",
                                   "description": "What this sentence says did NOT happen, or happened only one "
                                                  "way, as a plain event (e.g. \"a rule removed a candidate on Q2\"); "
                                                  "\"\" when it denies nothing."},
                        "counter_entries": {"type": "array", "items": {"type": "string"},
                                            "description": "The entries in the files that show `denied` happening, "
                                                           "quoted; [] when no entry does."},
                    },
                    "required": ["quote", "files_show", "agrees", "denied", "counter_entries"],
                },
                "description": "Every statement in the output about what the run showed, each checked against "
                               "the files.",
            },
        },
        "required": ["pass", "reason", "confidence", "claims"],
    },
)


#: §17.4000 — the words that make a sentence a negative or exclusive claim about the run
_ABSOLUTE_RE = re.compile(r"\b(?:no|never|without|nothing|none|not|only|alone|neither|nor)\b", re.I)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z(*])")
_LIST_ROW_RE = re.compile(r"^-\s*Q\d+\s")


def absolute_sentences(output: str, cap: int = 60) -> list[str]:
    """§17.4000 — the output's sentences that say something did NOT happen, or happened ONLY one way ("no rule fired",
    "the cut-off alone"), outside headings, tables, code and per-item data rows. Listed for the file check by name: in
    the live replays (62bcf026 T13, 2026-12-28) the reviewer, told to check every claim, checked every figure and never
    once listed the sentence "left a single survivor without any rule firing"."""
    out: list[str] = []
    fenced = False
    for line in (output or "").split("\n"):
        p = line.strip()
        if p.startswith("```"):
            fenced = not fenced
            continue
        if fenced or not p or p.startswith(("#", "|")):
            continue
        for sent in _SENTENCE_RE.split(p):
            if _ABSOLUTE_RE.search(sent) and not _LIST_ROW_RE.match(sent):
                out.append(sent.strip()[:400])
    return list(dict.fromkeys(out))[:cap]


_CLAUSE_END_RE = re.compile(r"[;,:.!?—–()]|\s-\s")


def denials(sentence: str) -> list[str]:
    """§17.4000 — each negative or exclusive clause in the sentence, from its cue word to the clause's end: 'left a
    single survivor without any rule firing.' -> ['without any rule firing']. In the replays the model, left to find
    the clause itself, filled `denied` with the sentence's first one ('never to remove anything') and checked only that."""
    out, pos = [], 0
    for m in _ABSOLUTE_RE.finditer(sentence):
        if m.start() < pos:
            continue
        end_m = _CLAUSE_END_RE.search(sentence, m.end())
        clause = sentence[m.start():end_m.start() if end_m else len(sentence)].rstrip()
        out.append(clause)
        pos = m.start() + len(clause)
    return out


def _absolute_block(output: str, cap: int = 60) -> str:
    rows = [(d, sent) for sent in absolute_sentences(output) for d in denials(sent)][:cap]
    if not rows:
        return ""
    return ("\n\nDENIALS TO CHECK ONE BY ONE -- each line is a clause of the output that says something did not happen "
            "or happened only one way, and the sentence it is in. Give every line its own entry in `claims`: `quote` "
            "the sentence, `denied` the clause as a plain event, `counter_entries` every file entry where that event "
            "did happen:\n" + "\n".join(f"- DENIES \"{d}\" IN: {sent}" for d, sent in rows))


def contradicted_claims(args: dict) -> list[str]:
    """§17.4000 — the claims a file-check verdict marks as contradicted by the operator's files, each as
    'quoted sentence -- the files show …'."""
    raw = args.get("claims")
    if not isinstance(raw, list):
        return []
    out = []
    for c in raw:
        if not isinstance(c, dict) or not str(c.get("quote") or "").strip():
            continue
        # the engine judges a denial, not the model: an entry that shows the denied event happening contradicts it,
        # whatever `agrees` says (live replay, T13: it quoted R8/R7/R6 removing options and called "without any rule
        # firing" agreeing)
        counter = [str(x).strip() for x in (c.get("counter_entries") or []) if str(x).strip()] \
            if str(c.get("denied") or "").strip() and isinstance(c.get("counter_entries"), list) else []
        if c.get("agrees") is False or counter:
            shown = "; ".join(counter)[:300] if counter else str(c.get("files_show") or "").strip()[:300]
            out.append(f"\"{str(c['quote']).strip()[:300]}\" -- the files show: {shown}")
    return list(dict.fromkeys(out))[:10]


def sorted_defects(args: dict) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    """§17.3790 — the defects a verdict lists, sorted: (this step's that change the output, this step's that change
    nothing on the job's data, [(upstream key, defect)] whose cause is an earlier step's work). A plain-string item
    (the §17.2025 shape) is this step's and changes the output.

    Live (job 62bcf026 T7, 2026-12-26 21:31–21:35): four attempts, each passed by the reviewer and failed by §17.2025
    on what it listed beside the pass -- "acceptable on this task set, slightly narrower than the design's R2
    sentence", `MAX_DECISIONS` declared but unused, and "T5's Q8 givens list shows only closed_system" (a field T5's
    data never gives, which no engine code can supply). Each retry fixed what it was shown and was refused for the
    next thing; the two real defects (R7 firing before R8, R9 without seconds) rode along with them."""
    raw = args.get("defects")
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list):
        return [], [], []
    breaking: list[str] = []
    harmless: list[str] = []
    upstream: list[tuple[str, str]] = []
    for x in raw:
        what = str((x.get("what") if isinstance(x, dict) else x) or "").strip()[:300]
        if not what or what.lower() in ("none", "n/a", "[]"):
            continue
        owner = str(x.get("belongs_to") or "this step").strip() if isinstance(x, dict) else "this step"
        if isinstance(x, dict) and _UPSTREAM_KEY_RE.fullmatch(owner):
            upstream.append((owner.upper(), what))
        elif isinstance(x, dict) and x.get("changes_output") is False:
            harmless.append(what)
        else:
            breaking.append(what)
    return (list(dict.fromkeys(breaking))[:10], list(dict.fromkeys(harmless))[:10],
            list(dict.fromkeys(upstream))[:10])


_UPSTREAM_KEY_RE = re.compile(r"[Tt]\d+[A-Za-z0-9]*")


def named_defects(args: dict) -> list[str]:
    """§17.2025 — the defects a verdict lists (`defects`) that fail it, each once: this step's, changing the output."""
    return sorted_defects(args)[0]


async def _run_verification(
    messages: list[dict],
    *,
    role: str = "model_verifier",
    overrides: dict | None = None,
    tool: Tool = VERIFY_TOOL,
) -> tuple[Literal["pass", "fail"], str, float]:
    """Shared verifier dispatch: cache → tool_call → parse, fail-closed.

    §17.429 — extracted from ``_verify_output`` so both the generic verifier
    and ``_verify_codegen_output`` build their own ``messages`` and route
    through one place, keeping dispatch, caching, and fail-closed semantics
    byte-identical. Any error/parse/timeout => ('fail', ...).

    §17.89 Pattern 3 — dispatch via ``role=`` so the configured
    ``MODEL_VERIFIER_PROVIDER`` is honored.
    """
    status, reason, confidence = await _verify_once(messages, role=role, overrides=overrides, tool=tool)
    # §17.1844 — a verifier that returns no verdict has not judged the output: one other model is asked before
    # the step is failed on it. Live (5b4880c0 T6U8, 2026-10-27): the attempt passed every engine check and the
    # sandbox; glm-5.3-flash spent its whole 12,288-token budget deliberating in six draws and the step failed on
    # "verifier produced no tool call" -- its last attempt, so the fix step failed (7 of 526 failures in 7 days).
    # §17.3830 — so is a fail with no reason and no defect (62bcf026 T9, 2026-12-27: glm-5.3-flash returned
    # pass=false, reason "x", no defects, confidence 0, and the step lost an attempt to it).
    fallback = settings.verifier_fallback_role
    if reason in _NO_VERDICT and fallback and fallback != role:
        logger.warning("verifier_fallback role=%s -> %s reason=%s", role, fallback, reason)
        try:
            status, reason, confidence = await _verify_once(messages, role=fallback, overrides=None, tool=tool)
        except Exception as exc:                        # noqa: BLE001 — a bad fallback role leaves the verdict as is
            logger.warning("verifier_fallback_failed role=%s err=%r", fallback, exc)
            return status, reason, confidence
        if reason in _NO_VERDICT:
            reason = f"{reason} (and from the fallback verifier, {get_model(fallback, None)})"
    return status, reason, confidence


#: the verdicts that are no verdict: the model never judged the output
_EMPTY_FAIL = "verifier failed it with no reason and no defect"
_NO_VERDICT = frozenset({"verifier produced no tool call", "verifier arguments not an object",
                         "verifier response missing 'pass' key", _EMPTY_FAIL})
#: §17.3830 — a reason with no word in it ("x", "", "-")
_HAS_WORD_RE = re.compile(r"[^\W\d_]{2,}")


async def _verify_once(
    messages: list[dict],
    *,
    role: str,
    overrides: dict | None,
    tool: Tool = VERIFY_TOOL,
) -> tuple[Literal["pass", "fail"], str, float]:
    # Cache lookup key needs a concrete model tag, not a role — the same role
    # can resolve to different tags via overrides. Resolution is cheap (dict
    # lookup) and the result is stable for the call.
    resolved_model = get_model(role, overrides)
    cache = get_verifier_cache()
    cache_args = (messages, tool.input_schema, resolved_model, 0.0)

    async def _body() -> tuple[Literal["pass", "fail"], str, float]:
        cached = await cache.get(*cache_args)
        if cached is not None:
            return cached
        try:
            resp = await model_router.tool_call(
                messages=messages, tools=[tool],
                role=role, overrides=overrides,
                temperature=0.0,
                max_tokens=settings.verifier_max_tokens,   # §17.1751 — room for the verdict
            )
        except Exception as e:
            logger.warning("verify_tool_call_failed: %s", e)
            return "fail", f"verifier call failed: {e}", 0.0

        if not resp.success:
            logger.warning("verify_response_unsuccessful: %s", resp.error)
            return "fail", f"verifier response error: {resp.error}", 0.0

        if not resp.tool_calls:
            # Model declined to call the tool (or coaxing parse failed).
            logger.warning(
                "verify_no_tool_call | text: %s", (resp.text or "")[:300],
            )
            return "fail", "verifier produced no tool call", 0.0

        args = resp.tool_calls[0].arguments
        if not isinstance(args, dict):
            logger.warning("verify_arguments_not_object: %s", str(args)[:200])
            return "fail", "verifier arguments not an object", 0.0
        if "pass" not in args:
            logger.warning("verify_schema_missing_pass: %s", str(args)[:200])
            return "fail", "verifier response missing 'pass' key", 0.0
        try:
            confidence = float(args.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        status: Literal["pass", "fail"] = (
            "pass" if bool(args.get("pass", False)) else "fail"
        )
        reason = str(args.get("reason", ""))
        # §17.2025 — a defect the reviewer names is a FAIL, however its verdict reads
        named, harmless, upstream = (sorted_defects(args) if "defects" in tool.input_schema["properties"]
                                     else (contradicted_claims(args), [], []) if tool is FILE_VERIFY_TOOL
                                     else ([], [], []))
        # §17.3830 — a fail that says nothing and names nothing has not judged the output: no verdict, never cached
        if status == "fail" and not (named or harmless or upstream) and not _HAS_WORD_RE.search(reason):
            logger.warning("verify_empty_fail reason=%r confidence=%s", reason[:40], confidence)
            return "fail", _EMPTY_FAIL, 0.0
        for key, what in upstream:                    # §17.3790 — the operator's to send back, not this step's to fix
            logger.warning("verifier_upstream_defect upstream=%s what=%r", key, what[:300])
        if status == "fail" and named and tool is FILE_VERIFY_TOOL:      # §17.4000 — the retry is told which claims
            reason += " | Contradicted by the operator's files: " + "; ".join(named)
        if status == "pass" and named:
            logger.warning("verifier_named_defects_on_pass n=%d first=%r", len(named), named[0][:200])
            where = ("statement(s) the operator's files contradict" if tool is FILE_VERIFY_TOOL   # §17.4000
                     else "defect(s) in the code")
            status, reason = "fail", (f"The reviewer passed it but named {where}: "
                                      + "; ".join(named) + f" (its verdict: {reason})")
        if harmless:
            reason += " | Noted, changes nothing on this job's data: " + "; ".join(harmless)
        if upstream:                                  # §17.3800 — one line each, read back by upstream_defects
            from app.modules import upstream_defects
            reason += upstream_defects.render(upstream)
        await cache.put(*cache_args, status, reason, confidence)
        return status, reason, confidence

    try:
        return await asyncio.wait_for(_body(), timeout=settings.verify_timeout_seconds)
    except asyncio.TimeoutError:
        logger.warning("verify_timeout after %ss", settings.verify_timeout_seconds)
        return "fail", f"verifier timeout ({settings.verify_timeout_seconds}s)", 0.0
    except Exception as e:
        logger.exception("verify_unexpected_error")
        return "fail", f"verifier unexpected error: {e}", 0.0


async def _verify_output(
    task_title: str,
    output: str,
    *,
    role: str = "model_verifier",
    overrides: dict | None = None,
    files: list | None = None,
    changed: str = "",
) -> tuple[Literal["pass", "fail"], str, float]:
    """Generic verifier — the lenient presence-checker for all node types.

    §17.4000 — with ``files`` (the step's files from the operator's own run) it also checks the output's statements
    about that run against them, and a contradiction it lists fails the output (`FILE_VERIFY_TOOL`).

    Unchanged across §17.429: builds the same messages and routes through
    ``_run_verification`` so behavior (and the cache key) is byte-identical
    to the pre-refactor implementation. CodeGen nodes route through
    ``_verify_codegen_output`` instead when ``codegen_verifier_strict``.

    §17.4120 — ``changed``: what of the step's text is new since its previous version (`review_changed_check`),
    appended only when there is some, so every other message stays byte-identical.
    """
    if files:
        from app.modules.operator_files import render
        messages = [
            {"role": "system", "content": VERIFY_SYSTEM + FILE_CHECK_RULES},
            {"role": "user", "content": f"TASK: {task_title}{changed}\n\nOUTPUT:\n{output}{render(files)}{_absolute_block(output)}"},
        ]
        return await _run_verification(messages, role=settings.operator_file_check_role or role, overrides=overrides,
                                       tool=FILE_VERIFY_TOOL)
    messages = [
        {"role": "system", "content": VERIFY_SYSTEM},
        {"role": "user", "content": f"TASK: {task_title}{changed}\n\nOUTPUT:\n{output}"},
    ]
    return await _run_verification(messages, role=role, overrides=overrides)


# ---------------------------------------------------------------------------
# §17.429 — stricter CodeGen verifier (semantics + completeness +
# upstream-signature consistency + brief-spec coverage)
# ---------------------------------------------------------------------------

CODEGEN_VERIFY_SYSTEM = """You are a senior code reviewer. Decide whether the generated code correctly and completely implements the task. Report your verdict ONLY by calling the ``record_verification`` tool — no prose.

The code has already passed a syntax check; judge SEMANTICS, COMPLETENESS, and CONSISTENCY.

PASS only when ALL hold:
- It implements what the task asked for (the requested function/class/module/behavior is present and does the right thing).
- It is complete: no leftover TODO/FIXME and no placeholder bodies (`pass`, `...`, "implement me") UNLESS the task explicitly asked only for a signature, interface, or stub.
- It is consistent with the upstream code it builds on: any function/class/constant it imports or calls from an UPSTREAM block is used with a signature that matches that upstream's actual definition (same name, compatible parameters). Do NOT accept an invented or drifted signature.
- If the brief enumerates specific required items (flags, fields, mappings, formats, supported values), they are all implemented — or explicitly marked out of scope. Silently implementing only a subset is a FAIL.
- When OTHER STEPS OF THE PLAN are listed, the brief is split across them: judge only what THIS step's task asks for. An item another step owns (its title names it) is not missing here — never fail this step for it.

FAIL when:
- The requested functionality is missing, stubbed where real code was required, or fundamentally incorrect.
- It calls an upstream symbol with a signature that does not match the upstream definition (signature drift → it would raise at runtime).
- It silently drops enumerated requirements from the brief.
- It embeds or copies something the UPSTREAM WORK states -- a record, a question, an answer key, a constant, a rule, a number -- and its copy differs from what that upstream says, or it adds or invents items the upstream does not have (§17.3760).
- You found a defect in the code that changes its output on this job's data -- a key or value it reads that nothing provides, a value never set, a wrong result, a wrong label or count, wrong printed text, a call that would raise. List it in `defects` with changes_output=true, belongs_to="this step", and set pass=false. Never PASS with a "residual risk", a "caveat" or a "minor flaw" that changes the output.

List every other defect too, however small, and say what it is (§17.3790):
- One that cannot change any result or output on the data this job gives the code (an unused constant, a check broader or narrower than the design that never misfires on this data): changes_output=false. It does not fail the step by itself.
- One whose cause is an earlier step's work -- its data never provides a field the design needs, it states a value wrongly -- so no code in this step can fix it: belongs_to=that step's key (e.g. "T5"). It goes to the operator; it does not fail this step.
What you cannot check from what you are shown (an upstream you see truncated, a page you do not have) is not a defect: leave it out of `defects`.

Be precise in `reason`: name the specific gap (the missing item, the mismatched signature, the leftover stub) so the next attempt can fix exactly that. confidence: 0.0 to 1.0.

Example — FAIL (signature drift):
UPSTREAM defines `def render_table(rows): ...`; OUTPUT calls `render_table(rows, headers=hdr)`.
record_verification(pass=false, reason="Calls upstream render_table(rows, headers=...) but the upstream signature is render_table(rows) — the extra 'headers' arg raises TypeError at runtime", confidence=0.9, defects=[{"what": "render_table(rows, headers=hdr): upstream takes no 'headers' (TypeError)", "changes_output": true, "belongs_to": "this step"}])

Example — FAIL (a defect named, the rest complete):
UPSTREAM `load_context()` returns {"signals", "positions"}; OUTPUT sizes every order from `context["equity"]`.
record_verification(pass=false, reason="Everything else is implemented, but it reads context['equity'], which load_context never returns, so every quantity is 0", confidence=0.85, defects=[{"what": "reads context['equity']; load_context returns no 'equity' key", "changes_output": true, "belongs_to": "this step"}])

Example — PASS (two defects listed, neither this step's to fix on this data):
UPSTREAM step T3's customer records have no "timezone" field; OUTPUT schedules by a stated timezone, falls back to UTC, and declares RETRY_LIMIT without using it; every result on T3's records is what the task asks.
record_verification(pass=true, reason="Schedules every record as the task says", confidence=0.85, defects=[{"what": "RETRY_LIMIT is declared and never used", "changes_output": false, "belongs_to": "this step"}, {"what": "the records carry no timezone, so every send is scheduled in UTC", "changes_output": true, "belongs_to": "T3"}])

Example — PASS:
TASK "implement parse_line splitting 'key=value'"; OUTPUT defines parse_line that partitions on '=' and strips whitespace.
record_verification(pass=true, reason="parse_line implemented per spec: partitions on '=', strips whitespace, returns (key, value)", confidence=0.92, defects=[])"""


def extract_brief_goal(brief: dict | None) -> str:
    """One-line goal/description from the refined brief.

    Mirrors ``execution_agent._build_prompt``'s extraction so the verifier
    sees the same goal the executor was given.
    """
    if not brief:
        return ""
    goal = brief.get("description", "") or ""
    if not goal:
        goals = brief.get("goals") or []
        goal = goals[0] if goals else ""
    return str(goal).strip()


# Per-upstream code cap fed to the CodeGen verifier — enough to read a
# module's public signatures without blowing the verifier's context budget.
_UPSTREAM_CODE_CHAR_CAP = 2000


def collect_upstream_code(
    upstream_outputs: dict | None,
    *,
    per_block_cap: int = _UPSTREAM_CODE_CHAR_CAP,
) -> list[tuple[str, str]]:
    """From ``{node_key: output_text}`` keep only the upstreams that carry a
    Python fenced block — the siblings whose signatures this node must match —
    returning ``[(node_key, code_text)]`` with each code truncated to
    ``per_block_cap``.

    Reuses §17.428's ``extract_code_blocks`` so "has Python code" means the
    same thing the syntax gate uses.
    """
    if not upstream_outputs:
        return []
    out: list[tuple[str, str]] = []
    for key, val in upstream_outputs.items():
        # §17.514 — `_fetch_upstream_outputs` returns (output_text, confidence)
        # tuples since §17.477; unpack the text (mirrors _format_upstream_block).
        # Pre-fix this passed the whole tuple to extract_code_blocks →
        # `TypeError: expected string or bytes-like object, got 'tuple'`, which
        # crashed EVERY CodeGen node with upstream deps under the strict verifier.
        text = val[0] if isinstance(val, tuple) else val
        if not text:
            continue
        py = "\n\n".join(
            code for lang, code in extract_code_blocks(text) if lang in PYTHON_LANGS
        )
        if not py.strip():
            continue
        if len(py) > per_block_cap:
            py = _interface_of(py) or py[:per_block_cap] + "\n# … (truncated)"
        out.append((str(key), py))
    return out


#: §17.3780 — an upstream module too long to show whole is shown as its interface, up to this many chars
_UPSTREAM_INTERFACE_CAP = 8000


def _interface_of(py: str) -> str:
    """§17.3780 — the module's interface (every name, signature, what each function reads, returns and writes), as
    the step that wrote the code was given it (§17.1758); "" when it has none.

    Live (job 62bcf026 T10, 2026-12-26 21:32): the reviewer of the reporter was shown harness.py's first 2,000 chars
    -- the embedded task set -- and "# … (truncated)"; `emit_report` and the shape of the file it writes never reached
    it, so it passed a reporter that joins the harness's mismatch dicts as strings and crashes on the real file. The
    step itself had been given the interface, `mismatches[…]{letter, rule, expected}` included."""
    from app.modules.code_interface import python_interface
    iface = python_interface(f"```python\n{py}\n```")
    if not iface:
        return ""
    body = "\n".join(ln for ln in iface.splitlines() if not ln.startswith("```"))
    body = f"# [interface only: names and signatures exact; {len(py)} chars of code, bodies omitted (§17.3780)]\n" + body
    if len(body) >= len(py):                       # nothing to omit (a module of constants): cut as before
        return ""
    return body if len(body) <= _UPSTREAM_INTERFACE_CAP else body[:_UPSTREAM_INTERFACE_CAP] + "\n# … (truncated)"


def collect_upstream_work(upstream_outputs: dict | None, budget: int | None = None) -> list[tuple[str, str]]:
    """§17.3760 — the upstream outputs that are NOT code: the design, the data and the decisions the step builds on,
    fitted into ``budget`` (the step's own upstream budget) the executor's way (max-min fair shares, middle cut).

    Live (job 62bcf026 T9, 2026-12-26): the harness embedded twelve questions the approved task set (T5) never wrote,
    with a key letter pointing at a wrong answer, and the reviewer passed it -- it was shown only the upstream CODE
    (`collect_upstream_code`), so the task set it was meant to copy never reached it."""
    from app.modules.prompt_assembly import fair_shares, truncate_output
    items: dict[str, str] = {}
    for key, val in (upstream_outputs or {}).items():
        text_value = str((val[0] if isinstance(val, tuple) else val) or "")
        if text_value.strip() and not any(lang in PYTHON_LANGS for lang, _c in extract_code_blocks(text_value)):
            items[str(key)] = text_value
    cap = int(budget or settings.max_upstream_chars)
    if sum(len(v) for v in items.values()) > cap:
        shares = fair_shares({k: len(v) for k, v in items.items()}, cap)
        items = {k: truncate_output(v, shares[k]) for k, v in items.items()}
    return list(items.items())


#: §17.3840 — the step's text the reviewer reads; longer keeps its head (the task) and tail (the newest reviews)
_STEP_TASK_KEEP = 16_000
#: §17.3840 — the newest refusals of this step the reviewer checks, each cut to this many characters
_REFUSED_SHOWN, _REFUSED_KEEP = 3, 1_500


def step_task(step_text: str) -> str:
    """§17.3840 — the step's whole text for the reviewer. Live (job 62bcf026 T9, 2026-12-27): it was cut at 3,000
    characters; T9's ran to 7,315, the operator's reviews are appended at its end, and no review that day saw the two
    newest -- the second passed a harness that recorded a dead Ollama as "no preference", against the review it never
    read ("failed requests keep today's handling ... then raises"). A text past the keep keeps head and tail."""
    if len(step_text) <= _STEP_TASK_KEEP:
        return step_text
    tail = _STEP_TASK_KEEP // 2
    head = _STEP_TASK_KEEP - tail
    return (f"{step_text[:head]}\n… [{len(step_text) - head - tail} chars of the step's text cut] …\n"
            f"{step_text[-tail:]}")


def refused_block(refused: list[str]) -> str:
    """§17.3840 — the reasons this step's newest attempts were refused (`prior_refusals`, oldest first), for the
    reviewer to check. Live (job 62bcf026 T9, 2026-12-27 12:28/12:29): attempt 1 was refused for "a failed Ollama
    connection is presented as a measured 'no preference' run"; attempt 2's reviewer, never told, passed the same code."""
    shown = [" ".join(r.split())[:_REFUSED_KEEP] for r in refused[-_REFUSED_SHOWN:] if (r or "").strip()]
    return ("\nEARLIER ATTEMPTS OF THIS STEP WERE REFUSED FOR (oldest first) -- check this output against each: a "
            "defect named there that is still in this output is a defect of this step; one this output fixed, or a "
            "refusal that was mistaken, is not:\n" + "\n".join(f"- {r}" for r in shown))


async def _verify_codegen_output(
    task_title: str,
    output: str,
    *,
    brief_goal: str = "",
    upstream_code: list[tuple[str, str]] | None = None,
    role: str = "model_verifier",
    overrides: dict | None = None,
    step_text: str = "",
    other_steps: list[str] | None = None,
    job_modules: list[str] | None = None,
    ran: Any = "",
    upstream_work: list[tuple[str, str]] | None = None,
    refused: list[str] | None = None,
    changed: str = "",
) -> tuple[Literal["pass", "fail"], str, float]:
    """Stricter verifier for CodeGen nodes (§17.429).

    Same dispatch/cache/fail-closed path as ``_verify_output`` (via
    ``_run_verification``) but with a code-reviewer system prompt plus the
    brief goal and upstream sibling code, so it can check signature
    consistency (§17.367) and brief-spec completeness (§17.365).
    """
    parts = [f"TASK: {task_title}"]
    # §17.1790 — the step's own task, and the steps that deliver the rest of the brief. Live (job f00ea97f T19 "P&L
    # calculator"): refused for "sharpe_ratio and turnover are hardcoded None … SPY benchmark never computed" -- the
    # metrics step's (T22) work; the verifier saw only the title and the whole brief.
    if step_text:
        parts.append(f"\nTHIS STEP'S TASK:\n{step_task(step_text)}")
    if brief_goal:
        parts.append(f"\nPROJECT GOAL / BRIEF:\n{brief_goal}")
    if other_steps:
        parts.append("\nOTHER STEPS OF THE PLAN (they deliver the rest of the brief -- not this step's to do):\n"
                     + "\n".join(f"- {t}" for t in other_steps[:60]))
    # §17.1914 — the modules that already exist for this job (its own finished steps and the job it builds on), with
    # their public names. Live (5b4880c0 T9, 2026-11-04 23:28 UTC): the sandbox ran its tests and they passed, and
    # the verifier refused it for importing "`app.modules.paper_fill_tracker.track_fills`, a module/symbol that no
    # upstream block or plan step defines" -- written by the earlier job (f00ea97f T18), which the verifier never saw
    if job_modules:
        parts.append("\nMODULES THAT ALREADY EXIST (this job's finished steps and the job it builds on -- an import of "
                     "one of these, by these names, is real):\n" + "\n".join(f"- {m}" for m in job_modules[:80]))
    # §17.3710 — what running it showed. Live (job 62bcf026 T9, 2026-12-26 14:12): the sandbox ran the harness with
    # the job's files beside it ("module executed cleanly") and the reviewer refused it because its imports "would
    # raise at import time".
    printed = str(getattr(ran, "output", "") or "")
    if getattr(ran, "verdict", ran) == "pass":
        parts.append("\nRUN IN THE SANDBOX: this output was executed (`python solution.py`, the job's other code files "
                     "beside it) and ran to the end without an error. Its imports resolve and it does not crash at "
                     "import or at run time -- do not refuse it for that; judge what it does against the task.")
        # §17.3810 — and what it printed: a program that ends cleanly can still say it did not do its work. Live (job
        # 62bcf026 T9, 2026-12-26 23:57): the harness printed "BENCHMARK REFUSED TO RUN … Q5: key eliminated by R2"
        # and returned 0; the reviewer was told only that it "ran to the end without an error".
        if printed.strip():
            parts.append("What it printed (its last lines) -- if it says it refused, skipped or could not do its "
                         "work, it has not done it:\n```\n" + printed + "\n```")
    if refused:                                           # §17.3840 — what the last attempts were refused for
        parts.append(refused_block(refused))
    if changed:                                           # §17.4120 — what of the step's text is new
        parts.append(changed)
    if upstream_work:                                     # §17.3760 — the design and data it must follow
        parts.append("\nUPSTREAM WORK THIS STEP BUILDS ON (the design, data and decisions earlier steps produced -- "
                     "what the code copies from it must match it exactly, and it adds nothing it does not have):\n"
                     + "\n\n".join(f"### upstream {key}\n{body}" for key, body in upstream_work))
    if upstream_code:
        blocks = "\n\n".join(
            f"### upstream {key}\n```python\n{code}\n```"
            for key, code in upstream_code
        )
        parts.append(
            "\nUPSTREAM CODE (siblings this node builds on — any call/import "
            "of these symbols must match their signatures):\n" + blocks
        )
    parts.append(f"\nOUTPUT TO REVIEW:\n{output}")
    messages = [
        {"role": "system", "content": CODEGEN_VERIFY_SYSTEM},
        {"role": "user", "content": "\n".join(parts)},
    ]
    return await _run_verification(messages, role=role, overrides=overrides, tool=CODEGEN_VERIFY_TOOL)   # §17.2025


# ---------------------------------------------------------------------------
# §17.376 — validation-citation guard
# ---------------------------------------------------------------------------

_CITATION_TOKEN_RE = __import__("re").compile(r"\bT([0-9]+)\b")
#: §17.1913 — a step key as written: `T7`, `T6U7`, `T1F2`, `T25E3`
_STEP_KEY_RE = __import__("re").compile(r"\b(T[0-9]+[A-Z0-9]*)\b")


def _is_validation_llm_node(node_type: str | None, tool: str | None, title: str | None) -> bool:
    """Detect a `type=validation` LLM node.

    §17.376 — the citation guard only applies to validation-shaped LLM
    nodes. Two triggers: dag_nodes.node_type='checkpoint' (the DAG
    generator's mapping for task_type='validation') OR the title
    contains a validation keyword (Validate / Verify / Check / Audit).
    The keyword fallback covers hand-edited rows whose node_type wasn't
    set to checkpoint but whose intent is clearly validation.

    All three args are accepted as Optional so the caller can pass raw
    DB row values without defensive .get() calls.
    """
    if (tool or "").lower() != "llm":
        return False
    if (node_type or "").lower() == "checkpoint":
        return True
    title_lower = (title or "").lower()
    return any(kw in title_lower for kw in ("validate", "verify", "check", "audit"))


def check_validation_citations(
    output: str,
    expected_codegen_keys: list[str],
) -> list[str]:
    """§17.376 substring-presence check. Kept for backward compat with
    `tests/test_validation_citation_guard.py`; the integration call site
    in `execute_next_node` uses the §17.377 per-claim tightening below.

    Returns the code-bearing upstream node_keys that the validation
    output does NOT cite anywhere. Empty list = clean.
    """
    if not expected_codegen_keys:
        return []
    cited_numeric = {m.group(1) for m in _CITATION_TOKEN_RE.finditer(output or "")}
    expected_numeric = {k.lstrip("T") for k in expected_codegen_keys if k.startswith("T")}
    missing_numeric = expected_numeric - cited_numeric
    return sorted(f"T{n}" for n in missing_numeric)


# §17.377 — tighter check. The substring-presence version of §17.376
# was gamed by the fifth mdsplit retry: T7's output contained "decision
# node (T2 or T3)" as a passing aside, satisfying the regex while the
# actual MET claims still cited only T4/T5/T6 as evidence. The tighter
# check requires each expected upstream to appear in at least one
# CLAIM LINE (a line containing MET / NOT MET / UNKNOWN), not just
# anywhere in the prose.
_CLAIM_MARKERS = (": MET", "MET.", "MET ", "NOT MET", "UNKNOWN", "UNVERIFIED")   # §17.1928 UNVERIFIED


def _is_claim_line(line: str) -> bool:
    """A 'claim line' is a validation report line that contains a
    MET / NOT MET / UNKNOWN verdict — typically a bullet point of the
    form `- <requirement>: MET. <evidence>`.
    """
    s = line.strip()
    if not s:
        return False
    return any(marker in s for marker in _CLAIM_MARKERS)


def upstream_codegen_keys(node_key: str, rows: list[dict]) -> list[str]:
    """§17.1755 — the finished CodeGen steps a validation step CHECKS: those in its transitive upstream.

    The §17.376/377 guard asked a validator to cite every done CodeGen node in the JOB. In the mdsplit job it was
    built on, the validator depended on all of them, so job-wide and upstream were the same set. Live (job 2772acae
    T27 "Validate secrets handling", depends on T9/T10/T15): told to cite T10–T19 -- the backtester, the metrics --
    in MET/NOT MET claims about secrets, it failed every attempt. A validator with no edges at all keeps the
    job-wide set (nothing says which steps it checks). ``rows``: ``{node_key, depends_on, tool, status}`` in
    execution order."""
    by_key = {r["node_key"]: r for r in rows}
    me = by_key.get(node_key)
    deps = list((me or {}).get("depends_on") or [])
    if not deps:
        return [r["node_key"] for r in rows if r.get("tool") == "CodeGen" and r.get("status") == "done"]
    # the NEAREST code upstream: a CodeGen step ends the walk (what it builds on is its own concern -- T27 checks the
    # order executor's handling of secrets, not the risk controls the executor imports); anything else is walked
    # through (a decision or a pending step between the validator and the code it checks)
    seen: set[str] = set()
    hit: set[str] = set()
    stack = list(deps)
    while stack:
        k = stack.pop()
        if k in seen or k not in by_key:
            continue
        seen.add(k)
        if by_key[k].get("tool") == "CodeGen":
            hit.add(k)
            continue
        stack.extend(by_key[k].get("depends_on") or [])
    return [r["node_key"] for r in rows if r["node_key"] in hit and r.get("status") == "done"]


async def cited_code_block(db, job_id: str, node: dict) -> str:
    """§17.4050 — a validation step is told, before it writes, which code steps the §17.377 guard will hold it to: the
    same `upstream_codegen_keys` set, named with their titles ('' for any other step, or when nothing is required).
    Live (job 62bcf026 T15 "Validate deliverables coherence", 2026-12-28, every rerun): the first attempt cited T11 only
    in passing -- its prompt said "cite every relevant upstream" and never which -- and was refused "missing=['T11']";
    the retry, told, cited it. A retry spent every run on a fact the engine held before the first draw."""
    n = node or {}
    if not _is_validation_llm_node(n.get("node_type"), n.get("tool"), n.get("title")):
        return ""
    from sqlalchemy import text as _text
    rows = [dict(r) for r in (await db.execute(_text(
        "SELECT node_key, title, depends_on, tool, status FROM dag_nodes WHERE job_id = :j ORDER BY execution_order"),
        {"j": job_id})).mappings().all()]
    keys = upstream_codegen_keys(str(n.get("node_key") or ""), rows)
    if not keys:
        return ""
    titles = {r["node_key"]: r.get("title") or "" for r in rows}
    # §17.4051 — said as a citation duty, never as the check's scope. Live (62bcf026 T15, 2026-12-29, first run with
    # "THE CODE THIS CHECK READS -- cite each …"): it checked 5 requirements, all about T11, where every run before had
    # walked 17; replayed on that prompt, this wording walked them all (9,083 / 11,514 chars) and cited T11 7 times
    return ("\n\nCODE STEPS THIS CHECK MUST CITE -- this list is not the scope of the check: walk every requirement of "
            "the brief across all the steps above, exactly as you would without it; and among those lines, cite each "
            "of these code steps by its key on at least one MET / NOT MET / UNKNOWN line, with the evidence from its "
            "code (a passing mention elsewhere does not count): "
            + "; ".join(f"{k} ({titles.get(k, '')})" for k in keys) + ".")


def check_validation_citation_coverage(
    output: str,
    expected_codegen_keys: list[str],
) -> list[str]:
    """§17.377 per-claim citation coverage check.

    Stricter version of `check_validation_citations`. Returns the
    code-bearing upstream node_keys that do NOT appear in at least
    one MET/NOT MET/UNKNOWN claim line. A passing reference like
    "decision node (T2 or T3)" outside any claim line does NOT count.

    Rationale: §17.376's substring check was satisfied by the fifth
    mdsplit retry's T7 even though T7's 4 MET claims all cited
    T4/T5/T6 as canonical evidence; T2 and T3 appeared only in one
    factually-wrong aside ("decision node (T2 or T3)" — T1 is the
    decision node). §17.377 closes the gaming by requiring per-claim
    attribution rather than substring presence.

    Inputs:
        output: validation node's output_text.
        expected_codegen_keys: list of upstream node_keys whose tool
            was CodeGen and status='done' at the time the validation
            ran.

    Returns:
        Sorted list of missing keys — upstreams that did not appear
        in any claim line. Empty if every expected key appears in at
        least one MET / NOT MET / UNKNOWN line.
    """
    if not expected_codegen_keys:
        return []
    if not output:
        expected_numeric = {k.lstrip("T") for k in expected_codegen_keys if k.startswith("T")}
        return sorted(f"T{n}" for n in expected_numeric)

    # §17.1913 — a whole step key, not its digits: `T6U7`, `T1F2`, `T5U4` (fix steps) are cited as themselves. Live
    # (5b4880c0 API_REDDIT_AUDIT a1-a3, API_ALPACA_AUDIT, API_SEC_EDGAR_AUDIT, …): eight NOT MET lines each reading
    # "`paper_reddit_ingestion` (T6U7)" and every attempt refused "MISSING: ['T6U7']" -- `\bT([0-9]+)\b` never
    # matches inside `T6U7`, and the expected key was compared as `6U7`
    cited_in_claims: set[str] = set()
    for line in output.split("\n"):
        if not _is_claim_line(line):
            continue
        cited_in_claims.update(m.group(1) for m in _STEP_KEY_RE.finditer(line))

    expected = {k for k in expected_codegen_keys if k.startswith("T")}
    return sorted(expected - cited_in_claims)
