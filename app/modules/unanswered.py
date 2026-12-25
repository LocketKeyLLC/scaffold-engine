"""§17.1218 — "unsure" is not an answer, and the engine must not plan as if it were.

Refinement lists the idea's `ambiguities` and asks the operator each one. The
answers come back as a `user_feedback` blob that is handed to the planner as
context. Nothing reads it. So an ambiguity answered "unsure" is indistinguishable
from one answered with a specification, and the planner builds on a guess it
never tells anyone it made.

Live, on the operator's homelab job — three of eight ambiguities:

    Q: Preferred tech stack and hosting for the custom UI control panel
    A: unsure
    Q: Model/type of the additional graphics card already in the server
    A: I am unsure
    Q: Proxmox VE version and current storage/network configuration
    A: Unsure

The plan then emitted "Build control panel backend" and "Build control panel
frontend" — a component whose entire shape was the thing the operator had just
said they did not know — and never asked again. Their words, after living with
the result:

    "no questions or assistance in making the control panel for the whole home
     lab to work as the user wants but was never asked and never able to edit."

They were asked once, said "unsure", and the engine treated that as consent to
decide for them silently.

So: a non-answer leaves its ambiguity OPEN. It is carried into the brief as an
open question and — per §17.662/663, which already turns research options into
an explicit DAG `decision` node — it becomes a decision the operator makes from
options, instead of a guess baked into a build step.

Deterministic, and deliberately conservative: only a recognised non-answer
counts. "all", "yes we can do that", "modem to Wifi Router to server" are
answers, however short. A false positive re-asks something the operator already
settled, which is its own kind of not listening.
"""
from __future__ import annotations

import re
from typing import Optional

#: Phrases that mean "I do not know", as operators actually type them. Anchored
#: so a sentence CONTAINING the word ("I am unsure of the model, use the 1080")
#: is judged by the whole answer, not by the word alone — see `is_non_answer`.
_NON_ANSWER_RE = re.compile(
    r"^(?:"
    # "i am unsure", "i'm not sure", "im not sure" — the apostrophe form has no
    # space after the i, which the first version required and so missed.
    r"i\s*(?:'m|am|m)?\s*(?:really\s+|quite\s+|honestly\s+)?"
    r"(?:un\s?sure|not\s+sure|don'?t\s+know|do\s+not\s+know|have\s+no\s+idea|no\s+idea)"
    r"|un\s?sure|not\s+sure|no\s+idea(?:\s+yet)?|dunno|idk|don'?t\s+know|do\s+not\s+know"
    # §17.2371 — "none", "nothing", "n/a" are ANSWERS ("which VPN?" -- "none") and are no longer listed; a
    # delegation ("up to you") is not "I don't know" either: see _DELEGATED_RE.
    r"|tbd|to\s+be\s+decided"
    r"|\?+"
    r")"
    r"[\s.!,]*$",
    re.I,
)

#: §17.2371 — the operator handing the choice to the engine. Settled, not open: never re-asked as a decision step;
#: the engine picks, and says what it picked (`Assumed: … (you left this to the engine)`) where it can be overruled.
_DELEGATED_RE = re.compile(
    r"^(?:(?:it'?s\s+)?up\s+to\s+you|you\s+(?:pick|choose|decide)|your\s+call|whatever(?:\s+you\s+think)?"
    r"|anything|any(?:\s+is\s+fine)?|no\s+preference|don'?t\s+care|dealer'?s\s+choice|surprise\s+me)"
    r"[\s.!,]*$",
    re.I,
)
DELEGATED_NOTE = ("(left to the engine: take the most conservative option and state it as "
                  "`Assumed: <choice> (you left this to the engine)` so the operator can overrule it)")


def is_delegated(answer: str) -> bool:
    """§17.2371 — did the operator hand this choice to the engine ("up to you", "you decide", "no preference")?"""
    return bool(_DELEGATED_RE.match((answer or "").strip()))


def is_non_answer(answer: str) -> bool:
    """True when the operator said they do not know.

    Judged on the WHOLE answer: "unsure" is a non-answer, "unsure of the model
    but it is a P40" is an answer that happens to start with the word.
    """
    a = (answer or "").strip()
    if not a:
        return True
    # No length heuristic. "all" is this operator's real answer to "which AI
    # workloads", and "P40" answers "which graphics card" — a short answer is
    # still an answer, and re-asking it is its own kind of not listening.
    return bool(_NON_ANSWER_RE.match(a))


#: §17.1605 — "3. agreed" / "3) agreed": an answer numbered after the brief's own question
_NUMBERED_ANSWER_RE = re.compile(r"^\s*(\d{1,2})\s*[.):-]\s*(.*)$")


def parse_numbered(blob: str, ambiguities: list) -> list[dict]:
    """§17.1605 — answers numbered after the brief's ambiguities, as an operator types them.

    Live (job 0fb4ea7f, 2026-10-15): the operator answered the brief's eight questions as "1. run both for now …
    8. …". Only `Q:`/`A:` pairs (what the chat pipeline writes) were understood, so all eight read as unanswered:
    two came back as "Decide with the operator" steps for questions already answered, and the planner never saw
    "stick to 2 TB" beside the question it answered. A number maps to the ambiguity in that position; a number with
    no such ambiguity, or a blob with no numbered lines, yields nothing."""
    amb = [str(a) for a in ambiguities or []]
    # §17.3560 — the reading that answers MORE questions wins. Line-start first used to win whenever it found anything:
    # "1. faster … 2. science … 8. a design document first." on one line starts with "1.", so the whole blob read as
    # answer 1 and the inline reading was never tried (live, job 16dc38cf: five of eight answers re-asked).
    lines = _numbered_lines(blob or "", amb)
    inline = _numbered_lines(_inline_numbers_to_lines(blob or "", len(amb)), amb)   # §17.1984
    pairs = inline if len(inline) > len(lines) else lines
    # §17.1984 — a numbering that is the operator's own, not the brief's: fewer answers than questions AND one of
    # them plainly restates a DIFFERENT question (live, job 6c401b85: seven answers to eight questions, "(4) the
    # operator approves each order individually" answering the brief's 6th). Pairing by number would put that
    # answer beside "which instruments"; pair those answers by what they say instead.
    if pairs and len(pairs) != len(amb) and any(_restates_another(p, amb) for p in pairs):
        return parse_restated("\n".join(p["answer"] for p in pairs), amb)
    return pairs


#: §17.1984 — "(1) … (2) …" written on one line; never inside a word or a parenthesis ("f(2)", "((2))")
_INLINE_NUMBER_RE = re.compile(r"(?<![\w(])\((\d{1,2})\)(?=\s)")
#: §17.3560 — "1. … 2. …" / "1) … 2) …" on one line: the marker starts the text or follows whitespace, and is followed
#: by whitespace, so "3.5", "v2.", "f(2)" and "e.g. 2.0" are never markers
_INLINE_DOT_RE = re.compile(r"(?<!\S)(\d{1,2})[.)](?=\s)")


def _inline_numbers_to_lines(blob: str, n: int) -> str:
    """§17.1984 — each "(k)" marker, k rising and within the brief's question count, starts its own line as "k)".

    Live (job 69fe61c4, 2026-11-21): "Operator answers: (1) Access: the lab's existing API key … (2) Chart span:
    buttons … (5) Proposals: a one-line summary …" — all five answered on one line, and only a number at the START of
    a line was read, so all five came back as "Decide with the operator" steps. Rising only: an aside "(2)" after
    "(4)" is prose, not an answer. Skipped numbers stay skipped ("(1) … (3) …" answers two, the rest stay open)."""
    paren = _inline_to_lines(blob, n, _INLINE_NUMBER_RE, first_must_be_one=False)
    # §17.3560 — the bare "k." / "k)" form is far commoner in prose ("costs 2. Then …"), so its run must start at 1
    dot = _inline_to_lines(blob, n, _INLINE_DOT_RE, first_must_be_one=True)
    return dot if dot.count("\n") > paren.count("\n") else paren


def _inline_to_lines(blob: str, n: int, marker: re.Pattern, *, first_must_be_one: bool) -> str:
    out, last, prev = [], 0, 0
    for m in marker.finditer(blob):
        k = int(m.group(1))
        if not prev < k <= n or (first_must_be_one and prev == 0 and k != 1):
            continue
        out += [blob[last:m.start()], f"\n{k}) "]
        last, prev = m.end(), k
    return "".join(out + [blob[last:]]) if prev else ""


def _numbered_lines(blob: str, amb: list[str]) -> list[dict]:
    """The §17.1605 line reader: a number at the start of a line answers the ambiguity in that position."""
    out: dict[int, list[str]] = {}
    cur: Optional[int] = None
    for raw in (blob or "").splitlines():
        m = _NUMBERED_ANSWER_RE.match(raw)
        if m and 1 <= int(m.group(1)) <= len(amb):
            cur = int(m.group(1))
            out.setdefault(cur, []).append(m.group(2).strip())
        elif m:
            cur = None                                   # a number the brief has no question for: not an answer
        elif cur is not None and raw.strip():
            out[cur].append(raw.strip())
    return [{"question": amb[n - 1], "answer": " ".join(parts).strip(),
             "answered": not is_non_answer(" ".join(parts))} for n, parts in sorted(out.items())]


def answers(brief: dict) -> list[dict]:
    """§17.1605 — every answer the operator gave to the brief: `Q:`/`A:` pairs, else numbered, else (§17.1984) restated."""
    blob = str((brief or {}).get("user_feedback") or "")
    amb = (brief or {}).get("ambiguities") or []
    pairs = parse_feedback(blob) or parse_numbered(blob, amb) or parse_restated(blob, amb)
    # §17.2371 — a delegated answer is settled (never re-asked) and carries the instruction to state the choice, so
    # every reader of the answers (the planner's brief, each step's prompt) shows it as the engine's to make
    for p in pairs:
        if is_delegated(p.get("answer", "")):
            p["delegated"] = True
            p["answered"] = True
            p["answer"] = f"{p['answer']} {DELEGATED_NOTE}"
    return pairs


#: §17.1984 — words that say nothing about WHICH question a sentence answers
_RESTATE_STOP = frozenset({
    "should", "would", "could", "there", "their", "them", "they", "only", "also", "just", "more", "most",
    "less", "each", "much", "some", "none", "every", "than", "then", "page", "show", "want", "need", "like",
    "keep", "make", "use", "using", "used", "will", "operator", "answer", "answers", "question",
})


def _subject_words(text: str) -> set[str]:
    """`_keywords` with a plural folded ("routes" ~ "route", "updates" ~ "update"), so a restatement meets its question."""
    out = set()
    for w in _keywords(text):
        w = re.sub(r"ies$", "y", w)
        w = re.sub(r"(?<!s)s$", "", w)
        if w not in _RESTATE_STOP:
            out.add(w)
    return out


def _best_match(text: str, words: list[set[str]]) -> tuple[int, int, int]:
    """(best score, its index, runner-up score) of ``text`` against each ambiguity's subject words."""
    mine = _subject_words(text)
    scores = sorted(((len(mine & w), i) for i, w in enumerate(words)), reverse=True)
    return scores[0][0], scores[0][1], (scores[1][0] if len(scores) > 1 else 0)


def _restates_another(pair: dict, amb: list[str]) -> bool:
    """§17.1984 — this numbered answer clearly restates a question other than the one its number names."""
    words = [_subject_words(a) for a in amb]
    best, idx, _ = _best_match(pair["answer"], words)
    own = len(_subject_words(pair["answer"]) & words[amb.index(pair["question"])])
    return amb[idx] != pair["question"] and best >= 3 and best - own >= 2


def parse_restated(blob: str, ambiguities: list) -> list[dict]:
    """§17.1984 — unnumbered answers that restate the question or quote the option they choose.

    Each sentence of the feedback is scored against every ambiguity (question AND its options) by shared subject
    words; it answers the one it shares at least three with, and only when no other ambiguity comes within two —
    a sentence that could belong to two questions answers neither, and feedback about something else answers
    nothing (re-asking is cheaper than building on a guessed pairing). Deterministic; no model call."""
    amb = [str(a) for a in ambiguities or []]
    if not amb:
        return []
    words = [_subject_words(a) for a in amb]
    got: dict[int, list[str]] = {}
    for seg in re.split(r"(?<=[.!?])\s+|\n+", blob or ""):
        seg = seg.strip()
        if not seg:
            continue
        best, idx, runner = _best_match(seg, words)
        if best >= 3 and best - runner >= 2:
            got.setdefault(idx, []).append(seg)
    return [{"question": amb[i], "answer": " ".join(parts), "answered": not is_non_answer(" ".join(parts))}
            for i, parts in sorted(got.items())]


def parse_feedback(blob: str) -> list[dict]:
    """The ``Q: …\\nA: …`` pairs refinement writes into ``user_feedback``.

    Returns ``[{question, answer, answered}]`` in order. A blob in any other
    shape yields nothing rather than a guess (§17.1605: `answers` adds the numbered shape).
    """
    out: list[dict] = []
    q: Optional[str] = None
    buf: list[str] = []

    def flush() -> None:
        if q is None:
            return
        ans = " ".join(buf).strip()
        out.append({"question": q, "answer": ans, "answered": not is_non_answer(ans)})

    for raw in (blob or "").splitlines():
        ln = raw.strip()
        if ln.lower().startswith("q:"):
            flush()
            q, buf = ln[2:].strip(), []
        elif ln.lower().startswith("a:") and q is not None:
            buf = [ln[2:].strip()]
        elif q is not None and buf:
            buf.append(ln)
    flush()
    return out


def unresolved(brief: dict) -> list[str]:
    """The ambiguities still open after the operator answered.

    An ambiguity with no Q/A pair at all is open too — it was never put to them.
    """
    pairs = answers(brief)                  # §17.1605 — numbered answers count
    by_q = {p["question"].strip().lower(): p for p in pairs}
    out: list[str] = []
    for amb in (brief or {}).get("ambiguities") or []:
        hit = by_q.get(str(amb).strip().lower())
        if hit is None or not hit["answered"]:
            out.append(str(amb))
    return out


def decision_brief(open_items: list[str]) -> str:
    """What the planner is told about the things nobody has decided.

    Named as decisions to PUT TO the operator, not as freedom to choose: the
    failure this fixes is a planner reading silence as consent.
    """
    if not open_items:
        return ""
    lines = "\n".join(f"  - {q}" for q in open_items)
    return (
        "\n\nSTILL UNDECIDED — the operator was asked these and could not answer "
        "yet:\n" + lines + "\n\nDo NOT choose for them and do NOT build as though "
        "a choice had been made. For each one emit a `decision` node that puts "
        "the real options to the operator, with the trade-off of each, BEFORE any "
        "step that depends on the answer. A step that builds on an undecided "
        "question produces something they did not ask for and cannot correct."
    )


# ---------------------------------------------------------------------------
# §17.1220 — enforcement, not advice.
#
# §17.1218 told the planner to emit a decision node for anything still
# undecided. That is a prompt instruction, and prompt instructions get ignored:
# §17.686 has told planners to emit a configure step for every install since
# long before this operator's media stack was installed and never configured.
#
# So the engine does it itself. For every ambiguity the operator could not
# answer, a `decision` node is INSERTED if the planner did not write one, and
# every step whose subject is that same undecided thing is made to DEPEND on it.
# A build step for the control panel then cannot run until the control panel has
# actually been decided — which is the whole of "unsure must not become a build".
# ---------------------------------------------------------------------------

_KEY_STOP = frozenset({
    "the", "and", "for", "with", "what", "which", "whether", "should", "would",
    "look", "like", "type", "model", "preferred", "existing", "current", "your",
    "its", "how", "much", "many", "specific", "already", "additional", "custom",
    "etc", "and/or", "from", "that", "this", "any", "all", "are", "was", "has",
    "run", "runs", "where", "when", "who", "why", "into", "onto", "per", "via",
})


def _keywords(text: str) -> set[str]:
    """The words that make an ambiguity about a THING, so the steps about that
    same thing can be found."""
    return {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]{3,}", text or "")
            if w.lower() not in _KEY_STOP}


def _covers(node: dict, keys: set[str]) -> bool:
    """Does this node already put that question to the operator?"""
    if (node.get("node_type") or "") != "decision":
        return False
    return len(_keywords(node.get("title", "")) & keys) >= 2


def dependent_steps(nodes: list[dict], keys: set[str]) -> list[str]:
    """Steps whose subject IS the undecided thing — the ones that must wait.

    Two shared keywords, so "Build control panel backend" waits on the control
    panel decision while "Configure Proxmox firewall rules" does not.
    """
    out = []
    for n in nodes:
        if (n.get("node_type") or "") == "decision":
            continue
        if len(_keywords(n.get("title", "")) & keys) >= 2:
            out.append(n.get("node_key"))
    return out


def ensure_decisions(nodes: list[dict], brief: dict, *, key_prefix: str = "ASK") -> list[dict]:
    """A decision node for each unresolved ambiguity NO step covers.

    §17.1221 — when a step does touch the question, that step asks it on arrival
    and nothing is inserted; this is only the backstop for something the
    operator could not answer that no step would ever raise, which would
    otherwise be decided by silence.

    Never raises and never reorders: it only adds nodes and widens `depends_on`.
    """
    open_items = unresolved(brief)
    if not open_items:
        return []
    added: list[dict] = []
    used = {str(n.get("node_key")) for n in nodes}
    for i, q in enumerate(open_items, 1):
        keys = _keywords(q)
        if not keys or any(_covers(n, keys) for n in nodes):
            continue                                  # the planner did write one
        waiters = dependent_steps(nodes, keys)
        if waiters:
            # §17.1221 — a step already touches this, so the step asks it when
            # the operator arrives there. Adding a node as well would put the
            # question in the plan twice and make the plan about interrogation
            # rather than work, which is exactly what the operator objected to.
            continue
        key = f"{key_prefix}{i}"
        while key in used:
            i += 1
            key = f"{key_prefix}{i}"
        used.add(key)
        added.append({
            "node_key": key,
            "node_type": "decision",
            "title": f"Decide with the operator: {q[:90]}",
            "description": (
                f"DECISION — the operator was asked this and could not answer:\n\n  {q}\n\n"
                "They are not expected to know the technology (§17.1219). Do NOT ask them to "
                "supply a specification and do NOT pick for them.\n\n"
                "Explain in plain words what is actually being chosen and why it matters to "
                "them, offer 2-4 concrete options with the trade-off of each in everyday "
                "terms, and record what they pick. If they still cannot choose, narrow it: "
                "ask what they want to be able to DO, and turn that into the choice.\n\n"
                + (f"These steps are waiting on this answer: {', '.join(waiters[:12])}.\n"
                   if waiters else "")
                + "Done when the operator has made a choice in their own words."),
            "tool": "LLM",
            "depends_on": [],
            "_waiters": waiters,
        })
    return added


def decisions_for_tasks(tasks: list[dict], brief: dict, *, key_prefix: str = "ASK") -> list[dict]:
    """§17.1498 — `ensure_decisions` for the PLANNER's task vocabulary.

    The planner carries a draw as ``{"id", "name", "type", …}`` until it is
    persisted; `ensure_decisions` reads and writes the ``dag_nodes`` row shape
    (``node_key`` / ``title`` / ``node_type``). The generator called the latter
    on the former since §17.1220, so the step-matching read nothing (no
    ``title`` → no waiters, no ``node_type`` → no planner decision ever counted
    as covering) and the row-shaped node it inserted crashed the edge build on
    ``t["id"]`` — the first live brief with an open question no step touched
    (job c75d77fa, 2026-10-12) stranded in `planning` on every resume.

    This is the ONE translation. It never raises for the same reason
    `ensure_decisions` never does: an adapter that throws would hide the
    question all over again.
    """
    rows = []
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        rows.append({
            "node_key": str(t.get("id") or ""),
            "title": str(t.get("name") or ""),
            "node_type": "decision" if str(t.get("type") or "").lower() == "decision" else "task",
        })
    out: list[dict] = []
    for a in ensure_decisions(rows, brief, key_prefix=key_prefix):
        out.append({
            "id": a["node_key"],
            "name": a["title"],
            "type": "decision",
            "inputs": [],
            "outputs": ["the operator's choice, in their own words"],
            "depends_on": [],
            "tool": "LLM",
            "notes": a["description"],
            "_waiters": list(a.get("_waiters") or []),
        })
    return out


def combine_decisions(asks: list[dict]) -> list[dict]:
    """§17.2310 — a small job's open questions in ONE decision step (planner vocabulary in and out).

    Live, 2026-12-11: a one-file bash script carried seven "Decide with the operator" steps (what laptop,
    what "10 GB" means, which volumes, how to show it, …) before one line of work. Each question is kept
    word for word — the operator still answers every one, nothing is picked for them — but in one sitting.
    """
    if len(asks or []) <= 1:
        return list(asks or [])
    questions = [str(a.get("name") or "").removeprefix("Decide with the operator: ") for a in asks]
    waiters: list[str] = []
    for a in asks:
        for w in a.get("_waiters") or []:
            if w not in waiters:
                waiters.append(w)
    first = dict(asks[0])
    first["name"] = f"Decide with the operator: {len(questions)} quick questions about this job"
    first["notes"] = (
        "DECISION — the operator was asked these and could not answer. Ask them TOGETHER, in plain words, one "
        "short block each with 2-3 concrete options and a one-line trade-off; they are not expected to know the "
        "technology (§17.1219). Do NOT pick for them and do NOT ask for a specification.\n\n"
        + "\n".join(f"  {i}. {q}" for i, q in enumerate(questions, 1))
        + "\n\nDone when the operator has answered each one in their own words.")
    first["_waiters"] = waiters
    return [first]


# ---------------------------------------------------------------------------
# §17.1221 — ask at the NODE, not in the plan.
#
# The operator's design, and it is better than §17.1220's:
#
#     "Can't the engine present the questions when the user arrives to the node.
#      This way the large plan itself does not need to focus on it but the
#      smaller nodes will."
#
# It is the pattern the engine already uses for VALUES: a run pause asks for the
# `<PLACEHOLDER>`s it needs at the moment it needs them (§17.1187), with the
# commands filling in as they are typed. Nobody is asked during planning what
# `<DISK_NAME>` will be.
#
# Design decisions should work the same way. "What should the control panel do?"
# is nearly unanswerable in the abstract during refinement and obvious when you
# are standing in front of the step that builds it. So the plan stays about the
# work, and the step carries its own unanswered question — asked, in plain
# words, with options, at the moment it actually blocks something.
# ---------------------------------------------------------------------------


def questions_for_step(title: str, brief: dict, *, description: str = "") -> list[str]:
    """The unresolved ambiguities this particular step cannot be done without.

    Matched on shared subject words, the same rule `dependent_steps` uses — so
    the control-panel question reaches the control-panel step and nothing else.
    """
    open_items = unresolved(brief or {})
    if not open_items:
        return []
    # §17.1251 — at least one shared word must come from the TITLE.
    #
    # The description was weighted the same as the title, so a passing mention in
    # a long one attached a question to a step it had nothing to do with. Live,
    # ADD112 ("Point the Spectrum router's DNS at Pi-hole"): the title shares ZERO
    # words with "Proxmox VE version and current storage/network configuration",
    # and the three that matched — proxmox, network, configuration — all came
    # from a description sentence saying that anything needing the Proxmox host
    # belongs in a different step. The step then opened by asking it, and said so
    # itself: "The task instruction requires me to open with this question, even
    # though it appears unrelated to the router-configuration step."
    #
    # The title is the step's subject. A question belongs to a step when it is
    # about that subject; the description can corroborate but cannot carry it
    # alone.
    want = _keywords(title)
    mine = want | _keywords(description)
    return [q for q in open_items
            if len(_keywords(q) & mine) >= 2 and (_keywords(q) & want)]


def decide_and_state_block(questions: list[str]) -> str:
    """§17.1564 — the AUTONOMOUS counterpart of ``ask_first_block``.

    Live (job 263e920a, T8 "Produce missing metadata report"): the brief's unanswered ambiguity ("if
    some items still lack a title… (a) list them (b) second refresh (c) leave them") matched the
    report step, the step opened with that question as §17.1221 told it to — and nobody answers
    inside an autonomous run. The verifier refused the question as "no report", the retry re-drew
    the same question, three times, four rounds, and the job blocked on a step whose inputs were
    all in hand. A guide talks to a person; an executor talks to a verifier. So in a run the step
    takes the most conservative option, delivers, and names the assumption for the operator to
    overrule afterwards."""
    if not questions:
        return ""
    lines = "\n".join(f"  - {q}" for q in questions)
    return (
        "\n\nDECIDE AND STATE — this step depends on something the operator has not decided:\n" + lines
        + "\n\nNobody answers inside an autonomous run, so do NOT ask and do NOT offer options: a question "
        "instead of the deliverable is a failed step. Take the most CONSERVATIVE reading — the one that "
        "changes nothing beyond this step's own output (report it, list it, leave it as it is) — produce "
        "the deliverable in full, and end with one line `Assumed: <the reading you took>` so the operator "
        "can overrule it later."
    )


def ask_first_block(questions: list[str]) -> str:
    """What the step's own prompt carries so the walkthrough opens by asking.

    Phrased for a guide that is about to talk to someone who does not know the
    technology (§17.1219) — the engine's standing instruction.
    """
    if not questions:
        return ""
    lines = "\n".join(f"  - {q}" for q in questions)
    return (
        "\n\nASK BEFORE YOU BUILD — this step depends on something the operator has "
        "not decided:\n" + lines + "\n\nOpen with the question, not the work. They are "
        "NOT expected to know the technology: do not ask for a specification, do not "
        "use a term of art without explaining it, and do not pick for them. Say in "
        "plain words what is being chosen and why it matters to them, offer 2-4 "
        "concrete options with the everyday trade-off of each, and wait for their "
        "answer. If they cannot choose, narrow it — ask what they want to be able to "
        "DO, and turn that into the options. Build only what they then chose; a step "
        "that guesses produces something they did not ask for and cannot correct."
    )
