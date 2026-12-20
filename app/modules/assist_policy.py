"""Deterministic assist-routing policy — the SERVER-side source of truth.

§17.855 (audit item: "unified /decide vs the deterministic gate cascade").
The high-precision phrase gates that decide *pivot vs help vs shell-result vs
step-completion* used to live ONLY in the pipeline (`_assist_handlers.py`) and
ran as a client-side cascade — but only on the /decide FALL-THROUGH path. When
`decide_turn` returned a confident decision, the pipeline dispatched it directly
and the deterministic vetoes never got a vote, so a confident-but-wrong LLM call
could override a high-precision deterministic signal (the §17.679 principle —
"deterministic gate over the LLM" — was silently skipped on the fast path).

This module makes the deterministic policy authoritative on the SERVER: after the
LLM produces its decision, `apply_deterministic_overrides` re-applies the same
high-precision gates as a post-filter, so both the confident path and the
fall-through path route consistently. The pipeline keeps its copy purely as the
/decide-unavailable fallback (it runs in a different container and cannot import
`app.*`); this is now the one place the *authoritative* path defines the policy.

The regexes are ported VERBATIM from `_assist_handlers.py` to avoid drift — the
parity test (`tests/test_assist_policy.py`) pins them against the pipeline copy.
"""

from __future__ import annotations

import re

from app.modules.assist_paste import heredoc_left_open

# §17.692 — fold smart punctuation (curly quotes / dashes / ellipsis / nbsp) to
# ASCII first so every gate below (which matches straight apostrophes only) sees
# a normal apostrophe. Verbatim from `_assist_handlers._SMART_PUNCT`.
_SMART_PUNCT = str.maketrans({
    "’": "'", "‘": "'",   # curly single quotes
    "“": '"', "”": '"',   # curly double quotes
    "–": "-", "—": "-",   # en / em dash
    "…": "...",                # ellipsis
    " ": " ",                  # non-breaking space
})


def normalize_punct(s: str) -> str:
    return s.translate(_SMART_PUNCT) if s else s


# ── Shell-paste signals (moved from assist_decide, §17.1057) ─────────────────
_SHELL_PROMPT_LINE_RE = re.compile(r"(?m)^\s*[A-Za-z_][\w.-]*@[\w.-]+:[^\n#$]*[#$]")
_SHELL_ERROR_RE = re.compile(
    r"command not found|no such file or directory|permission denied"
    r"|operation not permitted|traceback \(most recent call last\)"
    # §17.1174 — these two alternations existed ONLY in the pipeline copy. The
    # parity test pinned 6 of the 8 shared regexes and this was one of the two
    # it did not, so the two routing paths disagreed on `error:`/`fatal:`/
    # `panic:` for as long as both have existed. On THIS side that meant
    # shell_error=False, which `_override` gate 1 routes to **submit** — a
    # failed `git push` or a Go panic COMMITTED the step (the §17.748/749
    # failure the gate exists to prevent).
    r"|^[^\S\n]*(?:error|fatal|panic|e)[:!]"
    r"|^[^\S\n]*error\b"
    r"|cannot (?:open|access|stat|create|remove|find|execute|connect|locate)"
    r"|could not (?:open|find|resolve|connect|create|load)|unable to |failed to "
    r"|\bnot recognized\b|unknown (?:option|command|argument|flag)"
    r"|invalid (?:option|argument|parameter|value|name)"
    r"|connection (?:refused|timed out|reset)|does(?:n't| not) exist|no space left",
    re.I | re.M,
)


# §17.1447 — what a fix reply looks like. The two markers below are the OWUI pipeline's (render_fix's
# `## 🔧 Troubleshooting` banner, the NL fix banner); the native engine's fix replies carry neither — they are
# `## 👉 Do this next … ## Diagnosis … ## Fix` — so on the native surface `last_assistant_was_fix` was False
# for all 104 clean shell pastes that followed a fix (measured 2026-10-10 over every session's turns).
_FIX_REPLY_SHAPE_RE = re.compile(r"(?m)^##\s+Diagnosis\b")


def is_fix_reply(content: str, kind: str | None = None) -> bool:
    c = content or ""
    return (kind == "fix" or "🔧 Troubleshooting" in c or "something went wrong — let me help" in c
            or bool(_FIX_REPLY_SHAPE_RE.search(c)))


def _compute_signals(message: str, history: list[dict] | None) -> dict:
    """The deterministic features the decision reasons with (§17.705/748/749)."""
    msg = message or ""
    is_shell_paste = bool(_SHELL_PROMPT_LINE_RE.search(msg))
    last_was_fix = False
    proposed_step = False
    seen_assistant = 0
    for m in reversed(history or []):
        if not isinstance(m, dict) or (m.get("role") or "") != "assistant":
            continue
        c = m.get("content") or ""
        if seen_assistant == 0:
            last_was_fix = is_fix_reply(c, m.get("kind"))
        # §17.1053 — did the engine JUST propose a step ("## Needs its own
        # step")? A short "add them" / "insert it" is then an add-step reply,
        # not chat. The nudge frames that can follow a fix (↩︎ "reply confirm")
        # are separate assistant messages, so look back a few, not just one.
        if "needs its own step" in c.lower():
            proposed_step = True
        seen_assistant += 1
        if seen_assistant >= 3:
            break
    return {
        "shell_paste": is_shell_paste,
        "shell_error": bool(_SHELL_ERROR_RE.search(msg)),
        "last_assistant_was_fix": last_was_fix,
        "last_assistant_proposed_step": proposed_step,
    }



# ── Pivot detection (§17.679/§17.691) ────────────────────────────────────────
_PIVOT_RE = re.compile(
    r"(^\s*actually\b)"                                        # opens with "actually"
    r"|\b(on second thought|scratch that|never ?mind|"
    r"changed? my mind|change of plan|different (direction|approach)|"
    r"start over|do it differently)\b"
    r"|\b(forget|drop|ditch|ignore|scrap) (the|that|this|all|everything|about|my)\b"
    r"|\b(switch|change|pivot|redo)\s+(it|this|them|the\s+\w+|everything|to|over to)\b"
    r"|\bmake (it|this|them|the whole \w+)\b.{0,60}\binstead\b"
    r"|\b(rather than|instead of)\s+\w+"
    r"|\b\w+\s+instead\b"                                      # "... do X instead"
    r"|\bno longer\b",
    re.IGNORECASE,
)
# A change phrased as applying to the WHOLE deliverable is a plan-reshaping pivot.
_GLOBAL_CHANGE_RE = re.compile(
    r"\b(throughout|everywhere|across (all|the board)|"
    r"all (the )?(steps|emails|sections|parts|pages)|"
    r"every (step|email|section|part|page)|globally|"
    r"the (whole|entire) (thing|sequence|plan|project|document)|overall)\b",
    re.IGNORECASE,
)
# §17.691 — QUESTION-FRAMED pivots ("can't I just wipe it?", "why not just …?").
_QUESTION_PIVOT_RE = re.compile(
    r"\b(?:can'?t|cant|could'?nt|couldn'?t|couldnt)\s+(?:i|we|you)\s+just\b"
    r"|\bwhy\s+(?:not|don'?t|dont|do\s+not|can'?t|cant|wouldn'?t|shouldn'?t)\s+"
    r"(?:i\s+|we\s+|you\s+)?just\b"
    r"|\bwhy\s+not\s+just\b"
    r"|\b(?:isn'?t|wouldn'?t|won'?t)\s+it\s+(?:be\s+)?"
    r"(?:easier|simpler|better|faster|quicker|cleaner|nicer|safer|more\s+\w+)\b"
    r"|\bdo\s+(?:i|we)\s+(?:(?:really|even|actually)\s+need\b|need\s+to\b)"
    r"|\bis\s+there\s+(?:any\s+)?(?:need|reason|point)\s+(?:to|in)\b",
    re.IGNORECASE,
)


def looks_like_pivot(msg: str) -> bool:
    """§17.679/§17.691 — True when `msg` changes direction / reshapes the plan
    (vs asking about or refining the current step). Deterministic (no LLM)."""
    if not msg:
        return False
    msg = normalize_punct(msg)
    return (bool(_PIVOT_RE.search(msg))
            or bool(_GLOBAL_CHANGE_RE.search(msg))
            or bool(_QUESTION_PIVOT_RE.search(msg)))


def pivot_kind(msg: str) -> str:
    """A whole-deliverable change is a `preference` (fan out to all steps); a
    directional change is a `decision`. Both are plan-affecting → §17.677 runs."""
    return "preference" if _GLOBAL_CHANGE_RE.search(normalize_punct(msg or "")) else "decision"


# ── Help / how-to detection (§17.733/§17.763/§17.768) ─────────────────────────
_HOWTO_QUESTION_RE = re.compile(
    r"\b(?:"
    r"how\s+(?:do|can|would|should|to)\b|"
    r"am\s+i\s+(?:supposed|meant)\s+to\b|are\s+we\s+(?:supposed|meant)\s+to\b|"
    r"should\s+i\b|should\s+we\b|do\s+i\s+(?:need|have)\s+to\b|"
    r"which\s+(?:one|option|selection|.{0,200}\bshould)\b|"
    r"what\s+(?:do|should)\s+(?:i|we)\b|what'?s\s+the\s+best\s+way\b|"
    r"best\s+way\s+to\b|is\s+it\s+better\s+to\b|is\s+there\s+a\s+way\b|"
    r"why\s+(?:is|does|won'?t|can'?t|isn'?t)\b"
    r")",
    re.I,
)


# ── §17.903 — blocked-on-a-prerequisite detection ────────────────────────────
#
# The live failure: the operator reported "i hit the reboot now and its still
# hung up" while the plan pointer sat on "Install PalWorld server". The engine
# had no representation of "this operator cannot reach the current step at all",
# so the next walkthrough opened with `sudo apt update` on a VM whose own
# Prerequisites section said it must be "fully installed and reachable via
# shell" — the exact thing they had just said was broken.
#
# Deliberately deterministic: a blocker report is a plain, recognisable shape,
# and putting an LLM in front of it would add a call per turn to decide
# something a regex settles. Precision-first — a bare error paste is NOT a
# blocker (that is the §17.874 fix path); a blocker is the operator saying the
# work is not progressing, usually after a prior attempt.
_BLOCKED_RE = re.compile(
    # "it's still hung", "still not working", "still stuck", "still failing"
    r"\bstill\s+(?:hung|hanging|stuck|frozen|freezing|not\s+working|"
    r"broken|failing|fails|failed|down|the\s+same)\b"
    # "it's hung up", "it hangs", "frozen at", "stuck on/at"
    r"|\b(?:is\s+|it'?s\s+|its\s+|has\s+)?hung(?:\s+up)?\b"
    r"|\b(?:stuck|frozen|hanging)\s+(?:on|at|in)\b"
    r"|\bwon'?t\s+(?:boot|start|load|come\s+up|finish|complete)\b"
    r"|\bkeeps?\s+(?:hanging|freezing|failing|crashing|restarting|looping)\b"
    r"|\bnot\s+(?:responding|responsive)\b"
    r"|\bcan'?t\s+(?:get\s+(?:in|past)|proceed|continue|move\s+(?:on|forward))\b"
    r"|\bnothing\s+(?:happens|is\s+happening)\b",
    re.IGNORECASE,
)

# Work that is progressing is not a blocker, however slow. Without this,
# "still downloading" and "still installing" read as stuck.
_BLOCKED_IN_PROGRESS_RE = re.compile(
    r"\bstill\s+(?:going|running|downloading|installing|copying|building|"
    r"working|processing)\b",
    re.IGNORECASE,
)


def looks_like_blocked(msg: str) -> bool:
    """§17.903 — True when the operator reports being STUCK, not merely erroring.

    The distinction that matters: an error paste means "this command failed,
    diagnose it" (§17.874 fix). A blocker means "I cannot get to where your
    step assumes I already am" — which invalidates the step's premise, so
    continuing to guide the step at all is wrong.
    """
    if not msg:
        return False
    m = normalize_punct(msg).strip()
    if _BLOCKED_IN_PROGRESS_RE.search(m):
        return False
    return bool(_BLOCKED_RE.search(m))


# §17.903 — a question that wants a DECISION from the engine ("should I…?",
# "do we…?", "…or…?"). These are the ones the operator most needs a lean on,
# and the ones a pivot override was silently swallowing.
_DECISION_QUESTION_RE = re.compile(
    r"^\s*(?:should|shall|do|does|did|can|could|would|will|is|are|was|were|"
    r"ought)\b.*\?\s*$"
    r"|\bshould\s+(?:i|we|you)\b"
    r"|\bdo\s+(?:i|we)\s+(?:need|have)\s+to\b"
    r"|\bor\s+should\s+(?:i|we)\b"
    r"|\bwhich\s+(?:one|option|way)\b"
    r"|\bwhat\s+do\s+you\s+(?:think|recommend|suggest)\b"
    # §17.903 — IMPERATIVE-framed proposals. The live message was "…perhaps we
    # should start over. Delete this VM and start over?" — a yes/no question
    # with no interrogative opener, which the patterns above all miss. These are
    # exactly the questions that most need a lean, because the operator is
    # proposing to throw work away and wants to know if they should.
    r"|\b(?:perhaps|maybe|should)\s+(?:i|we)\b"
    r"|^\s*(?:delete|remove|destroy|rebuild|reinstall|restart|reset|wipe|"
    r"start\s+over|scrap|redo|revert|roll\s*back|switch|try)\b[^?]*\?\s*$",
    re.IGNORECASE | re.DOTALL,
)


def wants_a_recommendation(msg: str) -> bool:
    """§17.903 — True when the operator asked something that deserves a LEAN,
    not a menu. "Delete this VM and start over?" is answerable; laying out
    options without a recommendation is what left them stuck.

    §17.1180 — a dead guard was removed: `if "?" not in m and not RE.search(m):
    return False` preceded this return and could never change the result (when
    the regex matches, the guard falls through to a True; when it does not, both
    paths are False). It read as a conjunction — "a question mark OR a decision
    shape" — which is not what it did."""
    if not msg:
        return False
    m = normalize_punct(msg).strip()
    return bool(_DECISION_QUESTION_RE.search(m))


def looks_like_howto_question(msg: str) -> bool:
    """§17.733 — True when `msg` is a help-seeking how-to/which/should-I question
    that deserves a researched answer, not a re-render of the current step."""
    if not msg:
        return False
    return bool(_HOWTO_QUESTION_RE.search(normalize_punct(msg)))


_HELP_REQUEST_RE = re.compile(
    r"\b(?:"
    r"help\s+me\b|help\s+(?:with|out|addressing)\b|"
    r"(?:can|could|would|will)\s+(?:you|u)\s+help\b|"
    r"i\s+need\s+(?:some\s+|your\s+)?help\b|(?:i\s+)?need\s+(?:a\s+)?hand\b|"
    r"give\s+me\s+a\s+hand\b|lend\s+me\s+a\s+hand\b|"
    r"walk\s+me\s+through\b|guide\s+me\b|show\s+me\s+how\b|"
    r"i'?m\s+stuck\b|i\s+am\s+stuck\b|(?:i'?m\s+)?stuck\s+(?:on|with|at)\b|"
    r"having\s+(?:trouble|issues|a\s+hard\s+time|difficulty)\b|trouble\s+with\b|"
    r"struggling\s+(?:with|to)\b|i\s+(?:don'?t|do\s+not)\s+know\s+how\b|"
    r"not\s+sure\s+how\b|can'?t\s+(?:figure|work)\s+(?:this\s+|it\s+)?out\b|"
    r"assist\s+me\b|need\s+(?:some\s+|your\s+)?assistance\b|"
    r"(?:can|could)\s+you\s+(?:assist|walk)\b"
    r")",
    re.I,
)


def looks_like_help_request(msg: str) -> bool:
    """§17.763 — True when `msg` is an explicit request for hands-on help with the
    current task (not a plan change). Deliberately narrow so a genuine pivot —
    caught upstream by `looks_like_pivot` — still wins."""
    if not msg:
        return False
    return bool(_HELP_REQUEST_RE.search(normalize_punct(msg)))


# ── Completion-claim detection (§17.890) ─────────────────────────────────────
# The live failure this exists for: the operator told the engine — repeatedly —
# that they had completed the step ("I did that already", "it's installed"),
# decide routed to submit, and the §17.731 success verifier judged the bare
# claim AS IF it were pasted evidence: a claim shows no deliverable, so the
# verdict came back 'incomplete', the blocking valve refused the commit, and
# the §17.884 continuation walked the operator into a fix flow for a step they
# had already finished. The verifier exists to judge EVIDENCE, not to overrule
# the human: a bare completion claim (short, no shell paste, no error signal,
# no negation) is the operator's explicit word and must commit.
#
# Precision-first like every gate in this file: a long message or anything
# paste-shaped stays on the evidence path, questions are never claims, and any
# negation/failure wording disqualifies. Recall has backstops (the decide
# prompt, and a conservative verifier returning 'unclear' → unblocked).
_CLAIM_SHELL_PROMPT_RE = re.compile(  # same shape as _assist_handlers'
    r"(?m)^\s*[A-Za-z_][\w.-]*@[\w.-]+:[^\n#$]*[#$]")  # _SHELL_PROMPT_LINE_RE
_CLAIM_DISQUALIFY_RE = re.compile(
    r"\b(?:not|never|haven'?t|hasn'?t|isn'?t|wasn'?t|aren'?t|didn'?t|don'?t|"
    r"doesn'?t|can'?t|cannot|couldn'?t|won'?t|wouldn'?t|unable|"
    r"fail(?:ed|s|ing)?|error(?:s|ed)?|broke(?:n)?|stuck|trouble|"
    # §17.1180 — `issue` and `problem` were bare alternatives, so the NOUN
    # disqualified a genuine completion claim: measured on the live gate,
    # "i've set up the issue tracker" and "i installed the issue templates"
    # were both rejected. They only mean trouble in the PREDICATE sense —
    # standing alone, or followed by a preposition/copula ("a problem with
    # the install", "the issue is the port"). Followed by another word they
    # are an attributive modifier naming a thing the operator built
    # ("issue tracker", "problem-reporting page"), which is a claim, not a
    # complaint.
    r"(?:issue|problem)s?\b(?=\s*(?:$|[.,;!?)]|\b(?:with|in|on|during|about|"
    r"when|is|was|were|here|there|remain(?:s|ed)?|persist(?:s|ed)?)\b))|"
    r"no\s+luck|except|but\s+(?:it|the|when|now)|"
    # §17.891b — partial/none wording means the work is NOT complete.
    r"nothing|none|partial(?:ly)?|partly|half(?:way)?|almost|nearly|mostly)\b",
    re.IGNORECASE,
)
_CLAIM_PHRASE_RE = re.compile(
    r"(?:^\s*(?:done|finished|complete[d]?|all\s+done)[.!\s]*$)"
    r"|\bi(?:'?ve|\s+have|\s+just)?\s+(?:already\s+|just\s+)?"
    r"(?:did|done|completed|finished|installed|configured|ran|handled|"
    r"took\s+care\s+of|set(?:\s+\w+)?\s+up)\b"
    r"|\b(?:it|that|this|step|task|everything)(?:'?s|\s+is|\s+was|\s+has\s+been)?"
    r"\s+(?:all\s+|already\s+|now\s+)?"
    r"(?:done|complete[d]?|finished|installed|configured|working|running|"
    r"up\s+and\s+running|set\s+up|in\s+place|taken\s+care\s+of|handled)\b"
    r"|\balready\s+(?:did|done|completed|finished|installed|handled)\b"
    r"|\b(?:it|that)\s+worked\b"
    r"|\bwork(?:s|ed|ing)\s+(?:now|fine|great|perfectly)\b"
    r"|\ball\s+set\b|\bgood\s+to\s+go\b|\bwe(?:'re|\s+are)\s+good\b"
    # §17.891b — CI caught real claim phrasings the noun-list missed ("that
    # whole install is done", "done with this one"). Generic-subject completion
    # states — deliberately WITHOUT working/running here (a download that "is
    # running" is in progress, not complete; those stay it/that/this-only above).
    r"|\b(?:is|are|was|were|has\s+been|have\s+been)\s+(?:all\s+|already\s+|now\s+)?"
    r"(?:done|complete[d]?|finished|installed|configured|set\s+up|in\s+place|"
    r"taken\s+care\s+of)\b"
    # §17.950 — the construction listed only "done"; "finished with that" and
    # "complete with this" are the same claim in the same shape.
    r"|\b(?:done|finished|complete[d]?)\s+with\s+(?:this|that|it|everything|the)\b"
    r"|\b(?:on\s+to|onto)\s+the\s+next\b"
    # §17.971 — the HEDGED assertion. Live (T35, 18:50): "it appears to be
    # done" scored False, because the connector list ran `it (is|was|has been)
    # done` and had no room for "appears to be". Hedging is how people assert
    # something they cannot fully verify — §17.890's own founding example was
    # "i believe it is complete but am unsure", which only matched because
    # "it is complete" happened to be inside it. The disqualifier still guards
    # the far more common inverse ("it appears to be broken", "seems to have
    # failed"), so this adds the connector, not a new kind of claim.
    r"|\b(?:it|that|this|everything|the\s+\w+)\s+"
    r"(?:appears|seems|looks)\s+(?:to\s+be\s+|to\s+have\s+been\s+|like\s+it(?:'?s|\s+is)\s+)?"
    r"(?:all\s+|already\s+|now\s+)?"
    r"(?:done|complete[d]?|finished|installed|configured|set\s+up|in\s+place)\b",
    re.IGNORECASE,
)


# §17.1014 — an explicit DISCLAIMER of certainty, which is not a hedge.
#
# §17.971 widened the claim matcher to accept hedged assertions ("it appears to
# be done"), on the sound reasoning that hedging is how people assert something
# they cannot fully verify. But there is a line between softening an assertion
# and declining to make one, and the widened matcher crossed it. Live (ADD3,
# 2026-09-11 02:03): the operator wrote
#
#     "i believe it is done but am unsure."
#
# which scored as a completion claim, exempted the submit from the §17.731
# incomplete-block, and COMMITTED a Caddyfile-rewrite step on which no work had
# been done — desynchronising the plan from the machine for every step after.
# §17.890's exemption is premised on the operator's explicit word outranking a
# verifier that cannot see their machine. "I am unsure" is not that word: there
# is no assertion for it to outrank.
#
# Precision-first, like its neighbours: this matches STATED uncertainty about
# the work, not ordinary hedging.
_UNCERTAIN_RE = re.compile(
    r"\b(?:un(?:sure|certain)|not\s+(?:sure|certain|positive)|"
    r"no\s+idea|dunno|don'?t\s+know|do\s+not\s+know|"
    r"can'?t\s+tell|cannot\s+tell|hard\s+to\s+tell|"
    r"i\s+guess|i\s+think\s+so|hopefully|maybe|might\s+be|"
    r"assume\s+(?:so|it)|should\s+(?:be|have)\s+(?:done|worked|installed))\b",
    re.IGNORECASE,
)


def expresses_uncertainty(msg: str) -> bool:
    """§17.1014 — True when the operator states they do not know whether the
    work is done. The cue to CHECK, never the cue to advance."""
    if not msg:
        return False
    return bool(_UNCERTAIN_RE.search(normalize_punct(msg)))


def _completion_shape(msg: str) -> bool:
    """§17.1017 — everything §17.890 requires of a completion report EXCEPT
    whether the operator is sure of it: short, not a question, not paste-shaped,
    not help-seeking, not a failure report, and carrying completion wording.

    Split out so the confident and the hedged readings cannot drift apart —
    they are the same message shape with opposite certainty, and they must be
    judged by the same guards."""
    if not msg:
        return False
    m = normalize_punct(msg).strip()
    if len(m) > 280:            # long messages are evidence/reports, not claims
        return False
    if "?" in m:                # a question is never a completion claim
        return False
    if re.match(  # question-shaped without the "?" ("is it done", "did you…")
            r"^\s*(?:is|are|was|were|does|do|did|has|have|had|will|would|"
            r"should|shall|can|could|why|how|what|when|where|who|which)\b",
            m, re.IGNORECASE):
        return False
    if _CLAIM_SHELL_PROMPT_RE.search(m):   # paste-shaped → the evidence path
        return False
    if re.match(r"^\s*(?:when|once|after|until|if)\b", m, re.IGNORECASE):
        return False            # "once it's done…" is a plan, not a claim
    if looks_like_howto_question(m) or looks_like_help_request(m):
        return False            # "how do I know it's done" is help-seeking
    # §17.1017 — the negation guard exists for FAILURE wording ("it did not
    # work"), but it matches on bare `not`, so "i am not sure" was being read
    # as a failure report and the message fell out of the shape entirely —
    # neither a claim nor a hedged report, so nothing routed it. Judge the
    # negation on the text with the uncertainty phrasing removed: "it did not
    # work and i am not sure why" still disqualifies on "did not work".
    if _CLAIM_DISQUALIFY_RE.search(_UNCERTAIN_RE.sub(" ", m)):
        return False
    return bool(_CLAIM_PHRASE_RE.search(m))


def looks_like_completion_claim(msg: str) -> bool:
    """§17.890 — True when `msg` is the operator's bare ASSERTION that the
    current step is complete (vs pasted evidence, a question, or an error
    report). Deterministic, precision-first: used to (a) route such messages to
    submit and (b) exempt them from the §17.731 incomplete/failed hard-block —
    the operator's explicit word outranks a verifier that, by construction,
    cannot see their machine.

    §17.1014 — stated uncertainty is not an assertion, so there is nothing for
    that exemption to honour. Such a message is a `hedged_completion_report`.
    """
    return _completion_shape(msg) and not expresses_uncertainty(msg)


def hedged_completion_report(msg: str) -> bool:
    """§17.1017 — the operator reporting this step is PROBABLY done, and saying
    they cannot vouch for it ("i believe it is done but am unsure").

    The same message shape as a completion claim, opposite certainty — so it
    routes the same way (to submit, which RECORDS and verifies) but carries no
    exemption from the hard-block. Live: driving `/assist/{id}/message` with
    that sentence twice routed it to `action: "fix"`, because a hedge reads as
    "something may be wrong". There is nothing to fix — the operator does not
    know whether there is anything to fix, which is a question the verifier and
    the step's own `## Verify` section can answer and a troubleshooting
    diagnosis cannot.
    """
    return _completion_shape(msg) and expresses_uncertainty(msg)


# ── Position report (§17.1439) ──────────────────────────────────────────────
# Live (ADD4, 2026-10-09 21:21): "yes i am logged in and have gotten to the router page of the app." was routed
# to submit — the /decide model's own rationale read "a partial result on the current step, not yet the
# completed port-forward rules" — because nothing routed WHERE THE OPERATOR IS. The submit was judged
# incomplete ("has not yet described what they see") and answered "If it IS done, reply confirm". A report of
# the screen they reached is the cue for the next instruction from there: `fix`, the path that works the step
# from the operator's current state (as a no-error paste does). Precision-first: short, not a question, and
# never a completion claim ("I'm on the rules page and both are saved" stays a submit).
_POSITION_RE = re.compile(
    r"\b(?:(?:i'?ve|i\s+have|we'?ve|we\s+have)\s+(?:now\s+)?(?:gotten|got|made\s+it|navigated|gone|come)\s+"
    r"(?:to|into|in\s+to|as\s+far\s+as|through\s+to)\b"
    r"|(?:i'?m|i\s+am|we'?re|we\s+are)\s+(?:now\s+)?(?:on|at|in|into|looking\s+at|viewing)\s+(?:the\s+|a\s+|my\s+)?"
    r"(?:[\w&'-]+\s+){0,4}(?:page|screen|tab|menu|section|settings|dashboard|window|dialog|app)\b"
    r"|\b(?:got|made\s+it|navigated)\s+(?:to|into)\s+the\b"
    r"|\breached\s+the\b"
    r"|\b(?:i'?m|i\s+am|we'?re)\s+(?:now\s+)?(?:logged|signed)\s+in\b"
    r"|^\s*(?:(?:yes|yeah|yep|ok(?:ay)?)[,!.\s]+)?(?:now\s+)?(?:logged|signed)\s+in\b)",
    re.IGNORECASE,
)


# A position report that also states a RESULT ("… and both rules are saved") is the step's outcome → submit.
_POSITION_RESULT_RE = re.compile(
    r"\b(?:saved|created|added|applied|configured|enabled|installed|done|finished|complete[d]?|"
    r"works|worked|working|succeeded|success(?:ful(?:ly)?)?)\b",
    re.IGNORECASE,
)


def looks_like_position_report(msg: str) -> bool:
    """§17.1439 — the operator saying which screen/page they are on now, mid-step."""
    if not msg:
        return False
    m = normalize_punct(msg).strip()
    if len(m) > 300 or "?" in m or _CLAIM_SHELL_PROMPT_RE.search(m):
        return False
    if _completion_shape(m) or expresses_uncertainty(m) or _POSITION_RESULT_RE.search(m):
        return False
    if looks_like_howto_question(m) or looks_like_help_request(m):
        return False
    return bool(_POSITION_RE.search(m))


# ── Advancement signal (§17.891) ─────────────────────────────────────────────
# The mirror image of §17.890. Live incident (2026-08-31 02:40): the §17.754
# tracker — confidence above threshold, current_step_done=true — retired
# "Create PalWorld VM" off the message "I want to build a markdown linter".
# The tracker's LLM verdict alone must never retire a step: a retire needs a
# deterministic ADVANCEMENT SIGNAL in the operator's own words.
_ADVANCE_INTENT_RE = re.compile(
    r"^\s*(?:next(?:\s+step)?|continue|move\s+on|proceed|"
    r"skip(?:\s+(?:it|this|that|(?:this\s+)?step))?)[.!\s]*$",
    re.IGNORECASE,
)

# §17.950 — an explicit REQUEST to move on, anywhere in the message.
#
# `_ADVANCE_INTENT_RE` is anchored `^…$`, so it only fires on a message that is
# NOTHING but "next"/"continue". And `looks_like_completion_claim` bails on any
# "?" — correctly, a question is not a claim. Between them, the single most
# natural way an operator says "I finished, move me on" signalled NOTHING:
#
#     "i am connected via SSH! whats next?"      (live, 2026-09-06 01:16:59)
#
# It claims completion AND asks to advance, and scored False on both gates, so
# §17.891 vetoed the tracker's verdict and the operator stayed on the step.
#
# This is deliberately a SEPARATE signal class from a completion claim: it is
# INTENT, and questions are exactly how intent gets phrased. Safe to read
# loosely because `has_advancement_signal` is a VETO, not a decision — the
# tracker must still independently judge `current_step_done` with confidence
# above threshold before anything retires. Restoring the tracker's vote is all
# this does.
#
# "what's the NEXT COMMAND" stays out by construction: the request forms below
# require `next` to follow `what/what's` directly, so an intervening noun
# ("the next command", "the next file") does not match.
_NEXT_REQUEST_RE = re.compile(
    # `next` must END the clause — "whats next?" yes, "what next COMMAND" no.
    # The first cut assumed an article ("the next command") and let the
    # article-less form through, which turned "it failed, what next command
    # should i try" into an advancement signal.
    r"\bwhat(?:'?s|\s+is)?\s+next\b(?!\s+\w)"
    r"|\bwhat\s+now\b"
    r"|\bon\s+to\s+the\s+next\b"
    r"|\bmove\s+on\b"
    r"|\bnext\s+step\b"
    r"|\bwhere\s+to\s+next\b",
    re.IGNORECASE,
)


def has_advancement_signal(msg: str) -> bool:
    """§17.891 — True when `msg` deterministically supports RETIRING the
    current step: an explicit completion claim (§17.890), an explicit
    next/skip/continue intent, or a clean (error-free) shell paste. Everything
    else — questions, new-project asks, notes, noise — must never close a step,
    no matter how confident the tracker's verdict is."""
    if not msg:
        return False
    m = normalize_punct(msg).strip()
    if _ADVANCE_INTENT_RE.match(m):
        return True
    # §17.950 — an operator reporting a FAILURE is not asking to move on, however
    # they phrase the rest of the sentence. The disqualifier that already guards
    # completion claims guards this signal class too.
    if _NEXT_REQUEST_RE.search(m) and not _CLAIM_DISQUALIFY_RE.search(m):
        return True
    if looks_like_completion_claim(m):
        return True
    sig = _compute_signals(m, None)
    return bool(sig["shell_paste"] and not sig["shell_error"])


# ── Completion EVIDENCE (§17.915) ────────────────────────────────────────────
# §17.891's `has_advancement_signal` decides whether the pointer may MOVE. It
# accepts three things, and one of them must never close a step: a bare
# next/continue/skip intent means "move on", not "this is done". The tracker
# retire path treated all three alike, marked the node `done` with a fabricated
# note ("Completed by the operator in assist mode"), and wrote NO evidence at
# all — `assist_steps.evidence_kind` stayed NULL.
#
# Live (session 613dd1df, 2026-09-03 20:06:16): ADD5 "Install Ubuntu Server
# 22.04 on VM 106" — the step inserted BECAUSE the operator could not get the OS
# installed — was closed with zero evidence while the OS was not installed. The
# same shape that put T23 wrongly `done` (§17.911 repaired the consequence;
# nothing stopped the close).
#
# `_retire_step_mirrored`'s own docstring already draws the line: "The ⏩ Skip
# verb (deliberate skip, work NOT done) still writes 'skipped' via the submit
# path — the two are semantically different and now recorded differently."
# Retiring on a bare advance intent erases that distinction.
def is_completion_evidence(msg: str) -> bool:
    """§17.915 — True when `msg` can justify marking a step DONE.

    Strictly narrower than `has_advancement_signal`: an explicit completion
    claim (§17.890 — the operator's own word, which outranks a verifier that
    cannot see their machine) or a clean, error-free shell paste. A bare
    next/continue/skip intent is deliberately EXCLUDED — it moves the pointer,
    it does not evidence the work.
    """
    if not msg or not msg.strip():
        return False
    m = normalize_punct(msg).strip()
    if looks_like_completion_claim(m):
        return True
    sig = _compute_signals(m, None)
    return bool(sig["shell_paste"] and not sig["shell_error"])


# ── Completion DENIAL (§17.899) ───────────────────────────────────────────────
# The missing half of §17.890. That change let the operator's word outrank the
# verifier — correctly, since the verifier cannot see their machine. But it gave
# a claim about the WRONG THING the same power, and nothing could take it back.
#
# Live incident (2026-08-31 23:13, HomeLab session): the operator wrote "It
# worked Ubuntu Server is now downloading!" — a genuine completion claim, about
# the OS ISO. It landed on step T23 "Install PalWorld server" and closed it.
# 62 seconds later: "But we have ONLY installed the ubuntu server and have not
# installed anything else." The correction was correctly NOT read as a claim —
# and then nothing listened for it. T23 stayed `done` with the bogus output
# "It worked Ubuntu Server is now downloading!", the plan's PalWorld install
# work silently migrated into T24 "Configure PalWorld service", and T24 could
# never satisfy its own goal. It churned for 22 hours.
#
# So: a denial is not merely "not a claim" — it is an active signal that must
# REOPEN the step the operator is talking about. Precision-first, same guards as
# §17.890: an error report about the CURRENT step is a `fix`, not a denial, and
# the caller additionally bounds this to the step just committed.
_DENIAL_PHRASE_RE = re.compile(
    # "we have not installed anything else", "I haven't done that yet"
    r"\b(?:i|we|you)?\s*(?:(?:have|has|had)\s*)?(?:not|n'?t)\s+"
    r"(?:yet\s+)?(?:actually\s+)?"
    r"(?:done|did|finished|completed|installed|configured|created|"
    r"set\s+(?:it\s+)?up|run|ran|started)\b"
    r"|\b(?:haven'?t|hasn'?t|didn'?t|did\s+not)\s+(?:yet\s+)?(?:actually\s+)?"
    r"(?:done|do|finished|finish|completed|complete|installed|install|"
    r"configured|configure|created|create|set\s+up|run|ran|start(?:ed)?)\b"
    # "that isn't done", "this step was not finished", "it's not complete".
    # \s* (not \s+) before the negation: in "isn't" the contraction hangs
    # directly off the verb with no space, and that is the commonest phrasing.
    r"|\b(?:that|this|it|the\s+step|that\s+step|this\s+step)"
    r"(?:'?s|\s+is|\s+was|\s+are|\s+were|\s+has\s+been)?\s*(?:still\s+)?(?:not|n'?t)\s+"
    r"(?:yet\s+)?(?:done|complete[d]?|finished|installed|configured|set\s+up)\b"
    # "nothing was installed", "nothing else has been done"
    r"|\bnothing\s+(?:else\s+)?(?:was|is|has\s+been|got)\s+"
    r"(?:done|installed|configured|created|set\s+up)\b"
    # "we ONLY installed the ubuntu server" — the live phrasing: an assertion
    # that the work done was LESS than what the step claimed.
    r"|\bonly\s+(?:done|did|installed|configured|created|finished|"
    r"set\s+up|got)\b"
    # "not done yet" / "still not done" — FULLY ANCHORED, unlike the branches
    # above which carry their own subject. Unanchored it fired on "the download
    # is not finished yet, still going", which is a progress report about the
    # CURRENT step, not a denial that a closed one happened.
    r"|^\s*(?:still\s+)?not\s+(?:done|complete[d]?|finished)(?:\s*yet)?[.!\s]*$",
    re.IGNORECASE,
)

# Work still in flight is a progress report, not a denial — the step the
# operator is describing is the one they are ON, not one the engine closed.
_DENIAL_IN_PROGRESS_RE = re.compile(
    r"\b(?:still\s+(?:going|running|downloading|installing|working)|"
    r"in\s+progress|currently\s+(?:downloading|installing|running))\b",
    re.IGNORECASE,
)

# A denial is about work NOT happening. These say the work DID happen and
# something then went wrong — that is the §17.874 fix path, not a reopen.
_DENIAL_DISQUALIFY_RE = re.compile(
    r"\b(?:error|traceback|exception|failed\s+to\s+start|command\s+not\s+found|"
    r"permission\s+denied|no\s+such\s+file)\b",
    re.IGNORECASE,
)


def looks_like_completion_denial(msg: str) -> bool:
    """§17.899 — True when `msg` is the operator asserting that work the engine
    believes is DONE was not actually done. The mirror of
    ``looks_like_completion_claim``; the caller decides WHICH step it reopens.
    """
    if not msg:
        return False
    m = normalize_punct(msg).strip()
    if len(m) > 400:            # long messages are evidence/reports
        return False
    if "?" in m:                # "did we install that?" is a question, not a denial
        return False
    if _CLAIM_SHELL_PROMPT_RE.search(m):   # paste-shaped → the evidence path
        return False
    if _DENIAL_DISQUALIFY_RE.search(m):    # an error report → the fix path
        return False
    if _DENIAL_IN_PROGRESS_RE.search(m):   # work in flight → a progress report
        return False
    if looks_like_howto_question(m) or looks_like_help_request(m):
        return False
    return bool(_DENIAL_PHRASE_RE.search(m))


# ── The post-filter ───────────────────────────────────────────────────────────
# `_TEXT_FILL_FIELDS` are filled from the message ONLY when the LLM left them
# blank (it may have extracted a cleaner value); routing fields are always set.
_TEXT_FILL_FIELDS = ("evidence", "error_text", "query", "note_text")


# §17.867 — pure orientation asks ("whats next??", "what now", "where are we").
# Live incident: the /decide model routed "whats next??" to NOTE — the question
# was recorded into the notes ledger and nothing moved. The phrasing is
# unambiguous and fully anchored (a longer question like "what's next after I
# configure X" does NOT match), so it overrides ANY model action except the
# shell-evidence gate above it. Maps to `status` — orient, never close a step
# (advance would commit work the operator hasn't reported).
_WHATS_NEXT_RE = re.compile(
    # §17.2200 — the rule: the WHOLE message is an orientation ask. Leading fillers that carry no result
    # ("ok", "so", "alright", "and", "hmm") and trailing courtesy/punctuation ("now", "please", "??") are
    # allowed; any other content fails the anchor and goes to the decision as before — a result ("i am
    # connected via SSH! whats next?", "done, what's next" — those report the step, so they must reach
    # submit), a specific question ("what's next after the reboot, do I run X?"). Widened to the spellings
    # a phone keyboard produces (whats/wats/wht/whta/waht, nxt), "what's the next step", "what comes
    # next", "where to now", "and now?".
    r"^\s*(?:(?:so|ok(?:ay)?|k|alright|all\s+right|and|then|hm+)[,!.\s]+)*"
    r"(?:(?:wh?at|wht|whta|waht)(?:'?s|\s+is)?\s+(?:the\s+)?(?:next|nxt)(?:\s+(?:step|one|thing|move))?"
    r"|(?:wh?at|wht|whta|waht)(?:'?s|\s+is)?\s+up\s+next"
    r"|(?:wh?at|wht|whta|waht)\s+comes\s+next"
    r"|(?:wh?at|wht|whta|waht)\s+(?:do|should|shall|can)\s+(?:i|we)\s+do(?:\s+(?:now|next))?"
    r"|(?:wh?at|wht|whta|waht)\s+now|now\s+what"
    r"|where\s+(?:are\s+we|am\s+i|were\s+we)(?:\s+at)?"
    r"|where\s+(?:to|do\s+(?:i|we)\s+go)\s+(?:now|next|from\s+here)"
    r"|(?:and\s+)?now\s*\?"
    r"|next\s+steps?)"
    r"(?:\s+(?:now|then|please|pls|plz))?"
    r"[?!.\s]*$",
    re.IGNORECASE,
)


def looks_like_whats_next(message: str) -> bool:
    # §17.1174 — every sibling gate normalizes first; this one did not, so
    # `what's next?` matched and `what’s next?` (U+2019 — what a phone
    # keyboard, macOS and OWUI's own input produce) did NOT. The §17.867
    # orientation override therefore missed a large share of real messages and
    # the turn fell through to whatever /decide said — which is the routing
    # §17.867 exists because it got wrong.
    return bool(_WHATS_NEXT_RE.match(normalize_punct(message or "")))


# ── §17.1053 — "add a step for this" (the §17.736 route) ─────────────────────
# Verbatim from `_assist_handlers._ADD_STEP_RE` (parity-pinned). The pipeline
# intercepts this phrase BEFORE its classifier; the server had no equivalent, so
# whenever /decide fell back — live 2026-09-13 20:24, three 768-token draws of
# the decide model all spent on reasoning, `tool_call_empty_redraw` ×3 — the
# operator's reply to the engine's OWN instruction ("reply 'add a step for
# this'") was routed as a question and answered as chat. The phrase is the
# engine's contract with the operator; it must route deterministically.
_ADD_STEP_RE = re.compile(
    r"\b(?:"
    r"add\s+(?:a\s+|another\s+)?step|make\s+(?:it|this|that)\s+(?:its\s+own|a\s+separate)\s+step|"
    r"(?:its|it)\s+own\s+step|(?:a\s+)?separate\s+step|create\s+(?:a\s+)?step|"
    r"needs?\s+(?:its\s+own\s+|a\s+)?step|we\s+need\s+a\s+step|(?:a\s+)?step\s+for\s+(?:this|that|it)"
    r")\b",
    re.I,
)
# A short affirmative reply to a step the engine JUST proposed ("add them",
# "yes, add the steps", "add both", "insert it"). Server-only, and consulted
# only when the previous assistant turn carried a `## Needs its own step`
# section — that scoping is what makes "add it" safe to read this way.
_ADD_STEP_REPLY_RE = re.compile(
    r"^\s*(?:(?:yes|yeah|yep|ok(?:ay)?|sure|please|go\s+ahead)[,!.\s]+)*"
    r"(?:add|insert|create|make)\s+"
    r"(?:it|them|both|all(?:\s+\w+)?|the\s+steps?|those|these|that|this|each(?:\s+one)?)\b"
    r"[\s\w,]{0,24}$",
    re.I,
)
# What the operator's add-step reply is ABOUT, once the request framing is
# stripped. A reply that names nothing ("add a step for this", "add them",
# "yes add a step for each one") is BARE: the step it refers to lives in the
# engine's previous answer, and `add_step` must resolve it from the transcript
# — never draft from the phrase itself. Live: ADD6 (2026-09-11) was inserted
# with title AND description "add a step for this"; the operator then had to
# spend a plan update asking for the placeholder to be removed.
_ADD_STEP_STRIP_RE = re.compile(
    r"\b(?:please|yes|yeah|yep|ok(?:ay)?|sure|go\s+ahead|do\s+(?:it|that)|"
    r"add|make|create|insert|another|a|an|the|it|this|that|these|those|them|"
    r"each|all|both|three|two|of|as|its|own|separate|new|proper|steps?|for|one|"
    r"at\s+a\s+time|and|too|also|now|thanks?|thank\s+you)\b",
    re.I,
)


def looks_like_add_step_request(message: str) -> bool:
    """§17.736/§17.1053 — the operator explicitly asks to turn something into a
    proper plan step (insert + guide it, not band-aid it as a one-off)."""
    if not message:
        return False
    return bool(_ADD_STEP_RE.search(normalize_punct(message)))


def looks_like_add_step_reply(message: str) -> bool:
    """§17.1053 — a short affirmative reply accepting a step the engine just
    proposed. Only meaningful while the previous answer proposed one."""
    if not message:
        return False
    return bool(_ADD_STEP_REPLY_RE.match(normalize_punct(message).strip()))


def is_bare_add_step_request(message: str) -> bool:
    """§17.1053 — True when an add-step message names NO task of its own, so
    the step must be resolved from the engine's previous `## Needs its own
    step` proposal (and must never be drafted from the phrase itself)."""
    m = normalize_punct(message or "").strip()
    if not m:
        return False
    if not (_ADD_STEP_RE.search(m) or _ADD_STEP_REPLY_RE.match(m)):
        return False
    rest = _ADD_STEP_STRIP_RE.sub(" ", m)
    rest = re.sub(r"[^A-Za-z0-9]+", "", rest)
    return len(rest) < 4


# §17.2200 — the reply the engine itself offers when a step's fixes go round in circles. Anchored: the whole
# message is the request ("different approach", "ok, try a different approach please"); a sentence that
# merely contains the words is the decision's to read.
_DIFFERENT_APPROACH_RE = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|yes|yeah|yep|sure|please|let'?s)[,!.\s]+)*(?:(?:try|use|take|give\s+me)\s+)?"
    r"(?:a\s+)?(?:different|another|new)\s+(?:approach|route|method|way)(?:\s+please)?\s*(?:[.!]+\s*)?$",
    re.IGNORECASE,
)


def looks_like_different_approach(message: str) -> bool:
    return bool(_DIFFERENT_APPROACH_RE.match(normalize_punct(message or "")))


def _override(action: str, message: str, signals: dict) -> tuple[str, str | None, dict]:
    """Return (new_action, reason|None, patch). Precedence mirrors the pipeline
    cascade: shell-result (fix > submit) → pivot → help/how-to. A `None` reason
    means the LLM's decision stands unchanged."""
    msg = message or ""
    # 1. A pasted shell prompt line IS the operator reporting this step's result.
    #    An error paste is a diagnostic reply → fix (do NOT advance past a broken
    #    command, §17.748/§17.749); a clean paste → submit (§17.705).
    #    §17.1447 — a CLEAN paste after a fix is no longer forced to fix. The marker that rule keyed on was
    #    dead on the native surface, and the 60 such pastes that reached submit anyway split 17 correct
    #    advances (the output proved the step done) / 25 "not done" — so the verifier judges, and a "not done"
    #    continues the fix without offering "reply confirm" (assist_turn, the operator claimed nothing).
    if signals.get("shell_paste"):
        if signals.get("shell_error"):
            if action != "fix":
                return "fix", "shell_error", {"error_text": msg.strip()}
            return action, None, {}
        if action not in ("submit", "fix"):
            return "submit", "shell_result", {"evidence": msg.strip()}
        return action, None, {}
    # 1b. §17.1053 — an explicit add-step request routes to add_step no matter
    #     what the model said (it is the engine's own instruction to the
    #     operator, so it must survive a starved /decide draw). Terminal routes
    #     the operator chose with a verb (submit/skip/pause/finalize) and an
    #     already-right add_step are left alone. A short affirmative ("add
    #     them", "insert it") counts only while the previous assistant turn
    #     proposed a step — that scoping is what makes the reply unambiguous.
    # 1b′. §17.2196 — "park this" is the operator taking the engine's offer to set the step aside. It rides
    #      the skip route (no new action in the model's vocabulary) with `park` set, whatever the model said.
    from app.modules.assist_park import is_park_request
    if is_park_request(msg):
        return "skip", "park_request", {"park": True}
    # 1b″. §17.2200 — "different approach" is the engine's own offered reply (the integrity banner, the
    #      stalled-step footer, the going-round-in-circles choice). It asks for another fix by another
    #      route, whatever the model said.
    if looks_like_different_approach(msg):
        return "fix", "different_approach", {"error_text": msg.strip()}
    if action in ("question", "ask", "note", "status", "advance", "fix") and (
        looks_like_add_step_request(msg)
        or (signals.get("last_assistant_proposed_step") and looks_like_add_step_reply(msg))
    ):
        return "add_step", "add_step_request", {}
    # 2. §17.867 — a pure orientation ask maps to `status` no matter what the
    #    model said (live: "whats next??" was confidently routed to NOTE and
    #    recorded as ledger junk). Never `advance` — orientation must not close
    #    a step the operator hasn't reported on.
    if looks_like_whats_next(msg):
        if action != "status":
            return "status", "whats_next", {}
        return action, None, {}
    # 2b. §17.1439 — where the operator IS mid-step ("I'm logged in and on the router page") is not a
    #     result: the next instruction from that screen is (`fix`). Overrides the model's submit too — its
    #     own rationale called that message "a partial result … not yet the completed rules".
    if action in ("submit", "advance", "question", "note", "status") and looks_like_position_report(msg):
        return "fix", "position_report", {"error_text": msg.strip()}
    # 3. §17.890 — an explicit completion CLAIM is a submit, no matter what the
    #    model said (live: "I did that already" was routed to question/ask →
    #    tracker "isn't sure" → dead end, while the operator repeated themselves).
    #    Terminal-ish routes are left alone: submit is already right, fix can't
    #    co-occur (the error guard disqualifies the claim), skip/pause/finalize
    #    are the operator's explicit verbs the model chose for a reason.
    if action in ("question", "ask", "note", "status", "advance") \
            and looks_like_completion_claim(msg):
        return "submit", "completion_claim", {"evidence": msg.strip()}
    # 3b. §17.1017 — the same shape, hedged. "i believe it is done but am
    #     unsure" is a report about THIS step's completion, so it belongs on the
    #     submit path: that records what they did and lets the verifier judge,
    #     and when the verdict comes back 'unclear' §17.1016 holds the step open
    #     and §17.1014 hands them the step's own `## Verify` checks.
    #
    #     `fix` IS overridable here, unlike gate 3 above. That exclusion exists
    #     because an error guard disqualifies a confident claim, so a claim and
    #     a fix cannot co-occur. A hedge is different: there is no error at all,
    #     only an operator who cannot tell — and live, /message routed this
    #     exact sentence to `fix` twice, answering "I don't know if it worked"
    #     with a troubleshooting diagnosis for a problem nobody had reported.
    #     A REAL error still reaches fix through gate 1, which returns first on
    #     `shell_paste` + `shell_error`.
    if action in ("question", "ask", "note", "status", "advance", "fix") \
            and hedged_completion_report(msg):
        return "submit", "hedged_completion", {"evidence": msg.strip()}
    # 4. A declarative or question-framed pivot reshapes the plan → note (§17.679/
    #    §17.691). Fires on skip/question/ask: the live A/B (§17.855) showed the
    #    /decide model routes QUESTION-FRAMED pivots ("can't we just … instead?")
    #    to `ask` more often than the old client classifier did, so gating on
    #    skip/question alone (as the cascade does) let real pivots escape to
    #    research. `_QUESTION_PIVOT_RE` is anchored on pivot framing ("can't I
    #    just", "why not just", "isn't it easier", "do I even need"), distinct
    #    from a plain how-to, so widening to `ask` stays precise. A confident
    #    submit is still left alone (a completion is not a pivot).
    if action in ("skip", "question", "ask") and looks_like_pivot(msg):
        # §17.903 — the note is still recorded, but a pivot framed as a QUESTION
        # must also be ANSWERED. Live failure: "i hit the reboot now and its
        # still hung up, perhaps we should start over. Delete this VM and start
        # over?" was classified `ask` by the model, overridden to `note` here,
        # filed, and the turn ended SILENTLY — the operator's direct question got
        # no answer at all, and the next walkthrough then guided them into a step
        # whose prerequisites they had just reported broken.
        #
        # `answer_query` tells the turn loop to continue into the answer flow
        # after recording. Recording and answering were never in conflict; the
        # override just happened to be written as a replacement.
        params = {
            "note_text": msg.strip(),
            "note_kind": pivot_kind(msg),
            "plan_impact": "surface",
        }
        if "?" in msg or wants_a_recommendation(msg) or looks_like_blocked(msg):
            params["answer_query"] = msg.strip()
        return "note", "pivot", params
    # 5. An explicit help / how-to question is help-seeking, not a step-completion
    #    or a plan change → ask (research, §17.733/§17.763/§17.768). Pivot already
    #    won above, so a help request that also states a pivot still re-plans.
    if action == "question" and (looks_like_howto_question(msg)
                                 or looks_like_help_request(msg)):
        return "ask", "help_howto", {"query": msg.strip()}
    return action, None, {}


def apply_deterministic_overrides(decision: dict, message: str) -> dict:
    """Post-filter a `decide_turn` Decision with the deterministic gates. Returns
    the decision unchanged when no gate fires; otherwise returns a new dict with
    the overridden `action` (+ filled params), `confidence='high'` so the caller
    dispatches it, and an `override` reason stamped for observability."""
    signals = decision.get("signals") or {}
    action = decision.get("action")
    new_action, reason, patch = _override(action, message or "", signals)
    if reason is None:
        return _normalize_add_step_impact(decision)
    out = dict(decision)
    for k, v in patch.items():
        if k in _TEXT_FILL_FIELDS:
            if not (out.get(k) or "").strip():
                out[k] = v
        else:
            out[k] = v
    out["action"] = new_action
    out["confidence"] = "high"
    out["override"] = reason
    out["rationale"] = f"[deterministic:{reason}] " + (out.get("rationale") or "")
    return _normalize_add_step_impact(out)


def deterministic_route(message: str, signals: dict, actions) -> str | None:
    """§17.2200 — the route `apply_deterministic_overrides` would produce WHATEVER the model decided, or None.

    The overrides used to run only AFTER `decide_turn`'s model call (p50 2.4 s, p90 11.8 s), although some of
    them make the model's answer irrelevant: a shell paste carrying an error ends in `fix` from every model
    action, "park this" in skip+park, a pure "what's next" in `status`. Rather than keep a second list of
    those shapes (which would drift from `_override`), this asks `_override` itself: the outcome is fixed by
    construction exactly when every action in the model's vocabulary (`actions`) lands on the same route
    with the same reason and patch. Gates that defer to some model actions (add-step leaves a model's
    `submit` alone; a completion claim leaves `fix` alone) are therefore never pre-routed — the model still
    gets its vote there.

    Returns the route; the caller builds the decision through `apply_deterministic_overrides` so the two
    paths share one code path (see `assist_decide.decide_turn`)."""
    msg = message or ""
    sig = signals or {}
    routes: set[str] = set()
    stamps: set[tuple] = set()
    for a in actions:
        new_action, reason, patch = _override(a, msg, sig)
        routes.add(new_action)
        if reason is not None:
            stamps.add((reason, tuple(sorted((k, str(v)) for k, v in patch.items()))))
        if len(routes) > 1 or len(stamps) > 1:
            return None
    if len(routes) != 1 or len(stamps) != 1:
        return None   # no gate fired at all (stamps empty): the model decides
    return next(iter(routes))


def _normalize_add_step_impact(decision: dict) -> dict:
    """§17.1053b — an `add_step` IS the plan change. Live (2026-09-13 21:59,
    the first reply after §17.1053 shipped): the model routed "add a step for
    this" to add_step correctly AND tagged it plan_impact=reshape; both
    dispatchers send any reshape to the note path before looking at the
    action, so the phrase was filed as a note and nothing was added. The
    dispatchers now also exempt add_step, but the decision itself must not
    carry a contradiction: reshape on add_step becomes none."""
    if decision.get("action") == "add_step" and (decision.get("plan_impact") or "none") == "reshape":
        out = dict(decision)
        out["plan_impact"] = "none"
        out["impact_normalized"] = "add_step_is_the_plan_change"
        return out
    return decision


# ── Completion confirmation (§17.951) ────────────────────────────────────────
# §17.890 already commits on a BARE claim ("it's installed") — the operator's
# word outranks a verifier that cannot see their machine. But that gate is
# deliberately narrow: it rejects paste-shaped input (that is the evidence
# path), anything with a "?", and anything over 280 chars. So the common real
# shape — evidence PLUS an assertion, or a long report ending "all of that was
# downloaded" — took the evidence path, came back `incomplete`, and the
# operator was handed another fix instead of being asked.
#
# The fix is not a looser claim detector; widening §17.890 would let genuine
# not-done reports commit steps. It is to ASK. When a submit is blocked, the
# engine offers the operator the commit on their word, and a plain affirmative
# takes it.
#
# This detector is loose ON PURPOSE and safe only because it is SCOPED: it is
# consulted exclusively when a confirmation is already pending on the session
# (`metadata.pending_completion_confirm`). "yes" means confirm only when the
# engine has just asked something.
_CONFIRM_RE = re.compile(
    r"^\s*(?:"
    r"confirm(?:ed|ing)?|"
    r"yes|yeah|yep|yup|correct|right|affirmative|"
    r"(?:that'?s|thats|that\s+is|it\s+is)\s+(?:right|correct|it|done)|"
    r"i\s+confirm|"
    r"it\s+(?:is|was)\s+(?:done|complete[d]?|finished|installed)|"
    r"(?:all\s+)?(?:done|complete[d]?|finished|installed)|"
    r"mark\s+it\s+(?:done|complete[d]?)|"
    r"commit\s+it"
    r")\b[.! ]*$",
    re.IGNORECASE,
)
_DECLINE_RE = re.compile(
    r"^\s*(?:no|nope|not\s+(?:yet|done|quite)|cancel|wait|hold\s+on|"
    r"(?:that'?s|thats)\s+(?:wrong|not\s+right))\b",
    re.IGNORECASE,
)


def looks_like_confirmation(msg: str) -> bool:
    """§17.951 — the operator answering YES to a pending completion offer.

    Only ever consulted while a confirmation is staged on the session, which is
    what makes a bare "yes" safe to read this way.
    """
    if not msg:
        return False
    return bool(_CONFIRM_RE.match(normalize_punct(msg).strip()))


def looks_like_decline(msg: str) -> bool:
    """§17.951 — the operator answering NO. Clears the offer without committing;
    the step stays open and the conversation continues normally."""
    if not msg:
        return False
    return bool(_DECLINE_RE.match(normalize_punct(msg).strip()))


# ── §17.958 — the operator is sitting AT an interactive prompt ─────────────
#
# Live, session 613dd1df/T32 (2026-09-06 14:47): *"its asking whick linter to
# use"*. The reply told them to re-run the whole `npm create vite` command AND,
# in the same breath, *"simply type `eslint` and press Enter"*. Their own paste
# one turn later shows what was actually on screen — a clack SELECT menu:
#
#     o  Which linter to use?
#     |  ESLint
#
# You do not type into that; you arrow to the entry and press Enter. So the
# instruction was wrong for the widget in front of them, and the engine had
# already been shown that widget. It models a command as something that runs to
# completion, and has no notion of one that stops and waits.
#
# Two things follow deterministically and neither needs a model: while a prompt
# is pending the command must NOT be re-issued (they are already inside it), and
# the keystroke advice depends on the prompt KIND.

_PROMPT_CONFIRM_RE = re.compile(
    r"\[y/n\]|\(y/n\)|\[y/n,(?:[^\][]|\[(?!y/n,))*\]|\bok to proceed\?|\(yes/no\)|\[yes/no\]",
    re.IGNORECASE,
)
# Arrow-key pickers: inquirer/prompts (`❯`), clack (box-drawing rail, flattened
# to `|`/`o` by many terminals on copy), and the explicit hint some emit.
_PROMPT_SELECT_RE = re.compile(
    r"use arrow keys|❯|›\s*$|◆|◇|^\s*[|│]\s{2}\S|^\s*[o○]\s{2}\S.*\?\s*$"
    r"|press <enter> to select|\(use arrow",
    re.IGNORECASE | re.MULTILINE,
)
_PROMPT_TEXT_RE = re.compile(r"^\s*\?\s+\S[^\n]{2,80}[:›]\s*$", re.MULTILINE)
# The operator SAYING they are stuck at one. "asking" is the load-bearing word.
_PROMPT_SPOKEN_RE = re.compile(
    r"\b(?:it'?s?|its|it is)\s+asking\b|\bis\s+asking\s+me\b"
    r"|\basking\s+(?:me\s+)?(?:which|what|for|if|whether)\b"
    r"|\bstuck\s+(?:at|on)\s+(?:a\s*)?prompt\b|\bwaiting\s+for\s+(?:my\s+)?input\b",
    re.IGNORECASE,
)


def detect_interactive_prompt(text: str) -> dict | None:
    """Is the operator parked at an interactive prompt right now?

    Returns ``{"kind": "select"|"confirm"|"text"|"unknown", "how": <advice>}``
    or None. `kind` decides the keystroke advice, which is the half the engine
    got wrong live — telling someone to TYPE an option at an arrow-key menu.
    """
    if not (text or "").strip():
        return None
    kind = None
    if _PROMPT_SELECT_RE.search(text):
        kind = "select"
    elif _PROMPT_CONFIRM_RE.search(text):
        kind = "confirm"
    elif _PROMPT_TEXT_RE.search(text):
        kind = "text"
    elif _PROMPT_SPOKEN_RE.search(text):
        kind = "unknown"
    if not kind:
        return None
    return {"kind": kind, "how": _PROMPT_ADVICE[kind]}


_PROMPT_ADVICE = {
    "select": ("an arrow-key menu — move with ↑/↓ to the entry you want and "
               "press Enter. Do NOT type the option's name."),
    "confirm": "a yes/no prompt — press `y` (or `n`) then Enter.",
    "text": "a free-text prompt — type the value, then press Enter.",
    "unknown": ("a prompt of some kind — ask the operator to paste the exact "
                "lines on screen before guessing which keys to press."),
}


# ── §17.959 — answer the question in the interface it was asked about ─────
#
# Live, session 613dd1df/T31 (2026-09-06 14:03), the operator's own words:
#
#     "I need a better explanation on implementing the firewall in the web
#      browser. There are far more options then what you are telling me to add
#      with not enough context."
#
# The reply opened *"Since the Web UI is confusing and the `pct` command doesn't
# support security groups, skip the security groups for now"* and handed over
# `pct start 111`. A direct request for GUI guidance, answered by declining to
# give it. The CLI may well be the better route — but that is an argument to
# make AFTER answering, not a reason to leave the question standing.

_GUI_SCOPE_RE = re.compile(
    r"\bweb\s?(?:browser|ui|interface|gui|console)\b|\bwebui\b|\bgui\b"
    r"|\bin the browser\b|\bwhich button\b|\bwhat button\b|\bwhich (?:menu|tab|field|box)\b"
    r"|\bwhere do i click\b|\bon the (?:screen|dashboard|page)\b|\bproxmox (?:ui|web)\b",
    re.IGNORECASE,
)
_ASK_SHAPE_RE = re.compile(
    r"\?|\bi need\b|\bexplain\b|\bhow do i\b|\bhow to\b|\bwalk me\b|\bshow me\b"
    r"|\bnot enough context\b|\bbetter explanation\b",
    re.IGNORECASE,
)
# Navigation language — what a real GUI answer necessarily contains.
_GUI_NAV_RE = re.compile(
    r"\bclick\b|\bselect\b|\bnavigate\b|\bexpand\b|\btick\b|\buncheck\b|\bcheckbox\b"
    r"|\bdrop-?down\b|\bbutton\b|\btab\b|\bpanel\b|\bsidebar\b|\bdialog\b|→|➜"
    r"|\bunder\s+[A-Z]\w+\b|\bthe\s+\w+\s+field\b",
    re.IGNORECASE,
)


def looks_like_gui_question(msg: str) -> bool:
    """A question explicitly scoped to a graphical interface."""
    if not (msg or "").strip():
        return False
    return bool(_GUI_SCOPE_RE.search(msg) and _ASK_SHAPE_RE.search(msg))


def answer_dodges_the_interface(answer: str, question: str) -> bool:
    """True when a GUI question came back with no GUI in the answer.

    Deliberately generous to the answer: ANY navigation language anywhere
    clears it. This fires only on the shape that actually happened — a GUI
    question answered purely in shell commands.
    """
    if not looks_like_gui_question(question) or not (answer or "").strip():
        return False
    return not _GUI_NAV_RE.search(answer)


# ── §17.962 — the paste never made it into the shell intact ───────────────
#
# Live, session 613dd1df, T34 at 17:56 and again at 19:20 — byte-identical
# corruption both times, at the tail of a ~3.6 KB heredoc:
#
#     ...>Loading Lab StaEOFort default App;>ton onClick={() => handlePower(
#
# Three fragments spliced together: line 48 cut at "Loading Lab Sta", then the
# terminator `EOF`, then the tail of "export default App;", then part of a
# `<button onClick=` line. The engine's own output was CLEAN — verified, lines
# 48 and 77 intact — so this happened in the operator's terminal on the way in.
# Both pastes also open with `^C`: they had to interrupt a hung shell.
#
# The consequence is worse than a failed command, because nothing reports an
# error: `App.jsx` was written CORRUPT, the page came up blank, and the engine
# spent the next turns debugging React against a source file that was garbage.
#
# A mangled paste also means the command never ran as written — so under
# §17.916's rule ("already TRIED must mean the OPERATOR RAN IT") the attempt
# cannot count as tried, and re-issuing the same write is the correct fix
# rather than a repeat.

_TRUNCATED_PASTE_RE = re.compile(
    r"[A-Za-z0-9_)}\]'\"]\s?"
    r"(?:EOF|EOT|XEOF|PYEOF|INNER_EOF|HEREDOC|SCRIPT)"
    r"\s?[A-Za-z0-9_({\[<]"
)
_ABORTED_PASTE_RE = re.compile(r"(?:^\s*|\n[^\S\n]*)\^C")


# The operator's description of the symptom: "the one command left the user in
# what appeared to be a program requiring the ^C." That is the SECOND half of
# the same failure and worth detecting on its own. When the paste is clipped,
# the terminator never arrives on a line of its own, so bash stays inside the
# heredoc at its `>` continuation prompt — no error, no exit, just a shell that
# looks hung. Ctrl-C is the only way out, and it leaves the file half-written.
# §17.2515: read by the shared heredoc tracker (assist_paste.heredoc_left_open).


def detect_truncated_paste(text: str) -> dict | None:
    """Did the operator's terminal mangle the paste on the way in?

    Requires a heredoc somewhere in the text before firing — every signature
    here is only meaningful when a delimiter was in play. Any ONE of three is
    enough, because they are the same event seen from different angles:

    * the delimiter glued INTO a word (`StatuEOFort`) — the clip itself;
    * a `^C` — the operator breaking out of the shell it left hanging;
    * a run of `>` continuation prompts — the hang, still in progress.

    Returns ``{"evidence", "aborted", "hung"}`` or None.
    """
    if not (text or "").strip() or "<<" not in text:
        return None
    spliced = _TRUNCATED_PASTE_RE.search(text)
    aborted = bool(_ABORTED_PASTE_RE.search(text))
    # §17.2515 — hung only when the shared paste tracker says the paste ENDS inside a heredoc
    # whose terminator never arrived (and no prompt came back). Counting `>` lines flagged
    # every COMPLETED heredoc: bash echoes each body line and the terminator with its PS2 `> `.
    hung = heredoc_left_open(text)
    if not (spliced or aborted or hung):
        return None
    if spliced:
        evidence = text[max(0, spliced.start() - 40):spliced.end() + 40]
    elif aborted:
        evidence = "the paste was interrupted with Ctrl-C"
    else:
        evidence = "the shell was left at its `>` heredoc continuation prompt"
    return {
        "evidence": evidence.replace("\n", " ").strip(),
        "aborted": aborted,
        "hung": hung or aborted,
    }


# ── §17.970 — the operator's words, not the terminal output stapled to them ──
#
# Operator: *"The engine still is having issues CONFIRMing with what the user
# pasted back that the task was completed."*
#
# Live, T35, 2026-09-07 18:01, answering a staged completion offer:
#
#     "based on the previous commands i believe it is done, as well as the
#      following:
#      root@pve:~# pct exec 120 -- sh -c "cat /etc/caddy/Caddyfile"
#      …"
#
# Measured on that exact message: `looks_like_confirmation` False (it is
# anchored at the start, so a prefixed claim cannot match), and
# `looks_like_completion_claim` False (§17.890 rejects paste-shaped input and
# anything over 280 chars, deliberately). So the offer fell through to "anything
# else supersedes" and was CLEARED — then re-staged one turn later, three times
# running. The operator was answering the question every time.
#
# The tempting fix is `has_advancement_signal`, which IS True here. Measuring it
# across all 83 operator messages in the session says no: it fires on 34 of
# them, including bare pastes like `lspci -nn | grep -i nvidia`. It is loose on
# purpose — §17.950 layers it as a VETO over the tracker's own verdict, where it
# can never advance anything by itself. Wired into offer resolution it would
# confirm the step on any paste at all.
#
# What separates the real answers is where the words are. A completion claim
# lives in the PROSE the operator typed; the terminal output pasted underneath
# is evidence, not assertion. Splitting there and re-asking §17.890's own
# narrow question of the prose alone matched 3 of 83 messages — precisely the
# three genuine claims, with the failure report "It is still a blank page, here
# is the commands sent:" correctly among the 80 that did not.

_PASTE_START_RE = re.compile(
    r"^\s*(?:\S[^\s@]*@\S[^\s:]*:[^\n]*?[#$]\s"      # user@host:~$  /  root@pve:~#
    r"|[#$]\s"                            # a bare prompt
    r"|```"                               # a fenced block
    r"|[-a-z]+@[-a-z0-9]+:~)",            # prompt with no trailing marker
    re.IGNORECASE,
)


def prose_prefix(msg: str) -> str:
    """What the operator TYPED, before the terminal output they pasted under it.

    Empty when the message is a bare paste — which is the point: there is no
    assertion in it to honour.
    """
    out: list[str] = []
    for line in (msg or "").splitlines():
        if _PASTE_START_RE.match(line):
            break
        out.append(line)
    return "\n".join(out).strip()


def claims_completion_in_prose(msg: str) -> bool:
    """§17.970 — a completion claim in the operator's own words, with evidence
    attached underneath.

    Consulted ONLY while a completion offer is staged (§17.951), which is what
    makes it safe: the engine has just asked "is this done?", so a claim in that
    window is an answer to that question. Outside it, §17.890's narrow bare
    claim still governs, because widening THAT is the §17.891 incident.
    """
    prose = prose_prefix(msg)
    if not prose:
        return False
    return looks_like_completion_claim(prose)


# ── §17.2200 — when the "reply `confirm`" offer is worth its line ─────────────
# Measured on the live corpus (session 613dd1df): the offer was on 156 of 788 assistant turns (20%), 45 of
# them byte-identical, and it was taken ONCE in 144 offers. It was staged on EVERY blocked submit that was
# not the engine's own look-up, so an operator mid-work, who had claimed nothing, read "If it IS done, reply
# confirm" under almost every verdict. It is a question; it is asked when there is something to ask:
#
#   * the operator SAID the step is done (in their own words, evidence or not) — the question is theirs; or
#   * the verifier has now said "incomplete" twice running on this step — the second time is when "maybe
#     it is done and I cannot see it" becomes a real possibility — and only once per step.
#
# Otherwise the blocked-submit reply closes with what is still missing (the goal ledger's "Still to show"),
# which tells the operator what the engine needs rather than asking them to overrule it.

#: one verdict entry on a step's friction trail (assist_notes.record_friction, written by the submit endpoint)
_VERDICT_ENTRY_RE = re.compile(
    r"^\d{4}-\d\d-\d\d \d\d:\d\d (?:"
    r"verify-blocked \((?P<blocked>\w+)\)"
    r"|recipe-verify blocked \((?P<recipe>\w+)\)"
    r"|verify said (?P<affirmed>\w+) but the operator explicitly affirmed"
    r")", re.M)


def trailing_incomplete_verdicts(friction_note: str) -> int:
    """How many of the step's MOST RECENT verdicts, in a row, were 'incomplete'. Other friction entries
    ("hit error: …", parks) are not verdicts and do not break the run; a 'failed' verdict or an affirmed
    commit does."""
    run = 0
    for m in _VERDICT_ENTRY_RE.finditer(friction_note or ""):
        outcome = m.group("blocked") or m.group("recipe")
        run = run + 1 if outcome == "incomplete" else 0
    return run


def should_offer_completion_confirm(*, claimed: bool, incomplete_run: int, offered_on_step: bool) -> bool:
    """§17.2200 — see above. ``incomplete_run`` counts THIS verdict (the endpoint records it before the turn
    loop decides). A claim is always answered; the unprompted offer is made once per step."""
    if claimed:
        return True
    return incomplete_run >= 2 and not offered_on_step
