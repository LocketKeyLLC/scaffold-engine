"""§17.1458 — in Auto mode, the operator's part of the plan is a walkthrough the run waits on, then checks.

Live (2026-10-10, the home-lab Auto run): ADD150 advertised the Tailscale subnet from the host, and the
route then needed approving in the operator's own Tailscale admin console. Nothing walked them through it:
the engine's half ran, its check read 0, the step was recorded FAILED, and the operator was told what to click
in chat. Tailscale had been installed on the host and never set up anywhere else — one device in the tailnet.
And a step the plan tags for a human (`tool: human`) was worse: Auto mode recorded it done, "Skipped: human
review not required in auto mode". ADD152 (the router port-forward, in the operator's phone app) would have
gone the same way.

So a step whose remaining work is the operator's — wholly (tagged human, or it names an operator part and
gives the engine no command to run), or the rest of one the engine has done its half of — parks the run as
``kind: "yours"``: a walkthrough of THEIR part, written from research, and the step's own read-only checks.
"I've done it — check" runs those checks on the machine; the step is done only when they confirm it, and
otherwise stays parked with what the machine answered. Skip skips it.
"""
from __future__ import annotations

import json
import logging
import re
import shlex
from collections import Counter
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("scaffold")

KIND = "yours"
CHOICES = ("done", "skip")
ENGINE_HALF_DONE = "engine_half_done"

# Sentences that hand work to the operator: "…is the operator's", "in their own account", an app or
# console only they can open.
_OPERATORS_RE = re.compile(
    # §17.1487 — "own" only for a place the operator works ("the operator's own phone"), not their possessions: live,
    # ADD159 ("stop qBittorrent") was handed to the operator for "sends its traffic on the operator's own connection"
    r"\b(?:is|are)\s+the\s+operator'?s\b|\bthe\s+operator'?s\s*(?:,|\(|own\s+(?:screen|phone|device|account|"
    r"browser|computer|laptop|hands|login)\b|part\b|to\s+do\b|action\b)|"
    r"\bin\s+their\s+own\s+account\b|\bin\s+(?:the\s+)?my\s+spectrum\s+app\b|\badmin\s+console\b|"
    # §17.1493 — not "reports": what the operator SAID is not a task for them ("The operator reports the torrents look
    # halted WITH several peers" handed ADD169 — reading qBittorrent's API — to the operator)
    r"\bthe\s+operator\s+(?:then\s+)?(?:approves|adds|reserves|logs\s+in|signs\s+in|installs|opens)\b|"
    # §17.1742 — the planner's own phrasings for work only the operator's hands can do. Live (job f9ca3ee1, the laptops
    # with no OS yet): "Ask operator to report each laptop's make/model…", "Operator performs physical install; engine
    # provides instructions only", "Walkthrough: connect each laptop to LAN…" -- every one ran as an LLM text and would
    # have been recorded done with nothing installed. "Ask … operator" only as an instruction opening a sentence (the
    # stored corpus says "never ask the operator for …" four times). Measured over 797 stored steps: those 5, no other.
    r"(?:^\s*|[.;:!?]\s+)ask\s+(?:the\s+)?operator\s+(?:to|for|how|what|which|whether|about)\b|\boperator\s+(?:performs|executes|physically)\b|"
    r"\bengine\s+provides\s+instructions\s+only\b|\bwalkthrough\s*(?::|for\s+(?:the\s+)?operator\b)|"
    # §17.1809 — "Walk/Guide operator through/to …" and a physical act opening a sentence ("Plug laptop into wired
    # Ethernet"). Live (job 700dd9c0 T3 "Walk operator through downloading the chosen OS ISO to a machine with a USB
    # writer"): framed as a run on the Proxmox host as root, with `dd if=… of=<USB_DEVICE>` -- the hypervisor, whose
    # own disks a wrong device path would overwrite; the engine's own runbook said the writer is "a separate machine
    # from the Proxmox host; the operator picks it". Measured over 990 stored steps: these phrasings hit ADD4, T3, T4
    # and T5, T6 -- every one the operator's hands -- and nothing else.
    r"\b(?:walk|guide|talk|lead|take)\s+(?:the\s+)?(?:operator|user|owner)\s+(?:through|to|in)\b|"
    r"(?:^\s*|[.;:!?]\s+)(?:plug|unplug|insert|boot)\s+(?:the\s+)?(?:laptop|usb|cable|stick|machine|it)\b",
    re.I)
# §17.1468 — a sentence ends at punctuation followed by a space or the end; the dots inside `192.168.50.44`,
# `homelab-demo.duckdns.org` or `106.fw` do not end it. Live (ADD152): the operator's part was cut to
# "… Port Forwarding & IP Reservations): reserve 192." in the card's record.
# §17.2291 — the same sentences in linear time. A sentence's characters are judged one by one (each by itself and the
# next character), so when a run cannot end as a sentence no later start inside it can either; the old pattern still
# tried every one, quadratic in the run: 2 s on an 8 KB unpunctuated run followed by more text, 1–14 s per
# `relevant_facts` call on job 0fb4ea7f's long steps, synchronously in prompt assembly. A match now starts only where a
# run starts (the two look-arounds) and the run is atomic; on the 3166 stored step and turn texts the matches are
# identical (old 85 s total, new 0.23 s).
_SENTENCE_RE = re.compile(r"(?<![^.!?\n])(?!(?<=[.!?])[^\s.!?])(?>(?:[^.!?\n]|[.!?](?=[^\s.!?]))+)(?:[.!?]+(?=\s|$)|$)")
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_DONE_WHEN_RE = re.compile(r"\bDone when\b", re.I)


def _as_dict_md(v) -> dict:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except (ValueError, TypeError):
            return {}
    return dict(v) if isinstance(v, dict) else {}


def _text(node: Optional[dict]) -> str:
    return str((node or {}).get("description") or (node or {}).get("prompt_template") or "")


#: §17.3590 — where an operator review starts (`decision_pause.with_review`, head `decision_pause.REVIEW_HEAD`); reviews
#: sit after the step's own text, before its "Done when" or at the end
_REVIEW_START_RE = re.compile(r"\n[ \t]*\n(?=Operator review \d{4}-\d{2}-\d{2} of )")
_PARAGRAPH_DONE_WHEN_RE = re.compile(r"\n[ \t]*\n(?=Done when\b)")


def own_text(body: str) -> str:
    """§17.3590 — the step's own text, without the operator reviews added to it.

    A review is what the operator said ABOUT the work, not who does it. Live (job 62bcf026 T2, 2026-12-25): a send-back
    note said "the 'seconds' condition is the operator's 5-second budget"; "is the operator's" read as the operator's
    part, and the design step the engine writes was parked as "Your turn" with a walkthrough for the operator."""
    m = _REVIEW_START_RE.search(body or "")
    if not m:
        return body or ""
    end = _PARAGRAPH_DONE_WHEN_RE.search(body, m.end())
    return body[:m.start()] + (body[end.start():] if end else "")


def operators_part(node: Optional[dict]) -> str:
    """The operator's part of a step, in the step's own words ('' when it has none)."""
    tool = str((node or {}).get("tool") or "").lower()
    body = _text(node)
    if tool == "human":   # §17.1461 — `human_review` is an optional review Auto mode may skip
        return body.strip()
    # §17.2007 — a step the engine inserted to edit one of the job's modules (`tool_config.fixes_module`) is the
    # engine's own work, whatever its brief says about the operator. Live (69fe61c4 NOKEY2, 2026-11-24): §17.2006's
    # "the page the operator opens is that template" read as "the operator opens", and the code fix was parked as
    # "Your turn" with nothing written.
    if _as_dict_md((node or {}).get("tool_config")).get("fixes_module"):
        return ""
    work = _DONE_WHEN_RE.split(own_text(body), 1)[0]
    hits = [s.strip() for s in _SENTENCE_RE.findall(work) if _OPERATORS_RE.search(s)]
    return " ".join(dict.fromkeys(hits)).strip()


def is_wholly_operators(node: Optional[dict]) -> bool:
    """Tagged for a human, or it names an operator part and gives the engine no command before 'Done when'."""
    tool = str((node or {}).get("tool") or "").lower()
    if tool == "human":   # §17.1461 — `human_review` is an optional review Auto mode may skip
        return True
    if not operators_part(node):
        return False
    work = _DONE_WHEN_RE.split(own_text(_text(node)), 1)[0]
    from app.modules.assist_state_check import read_only_command
    engine_cmds = [c for c in _BACKTICK_RE.findall(work) if _looks_like_command(c) and not read_only_command(c)]
    return not engine_cmds


def _looks_like_command(c: str) -> bool:
    return bool(re.match(r"\s*[a-z][\w.-]*(?:\s|$)", c)) and " " in c.strip()


def done_when_clause(body: str) -> str:
    """§17.1636 — the text of the step's "Done when", up to the end of its paragraph (or '').

    Live (job 0fb4ea7f PLF1): the operator's redraft note is appended to the step text AFTER the "Done when"; its
    "show `diff` against the original" was read as a Done-when print, and the run that did the work was recorded
    failed. A blank line ends the clause; blank lines right after "Done when" (a list below it) do not."""
    parts = _DONE_WHEN_RE.split(body or "", 1)
    if len(parts) < 2:
        return ""
    rest = re.sub(r"^[\s:]+", "", parts[1])
    return re.split(r"\n\s*\n", rest, maxsplit=1)[0]


#: §17.1976 — the step's own "Check: `a` and `b`." line, the commands its "Done when" is read from
_CHECK_LINE_RE = re.compile(r"(?:^|(?<=[.!?:])\s)(?:Check|Verify)(?:\s+(?:with|by))?\s*:\s*([^\n]*`[^\n]*)", re.I | re.M)


def checks(node: Optional[dict]) -> list[str]:
    """The step's own read-only checks: backticked commands after 'Done when'.

    §17.1625 — read from the description AND the prompt: `_text` takes the description when there is one, and a
    short one ("From D9.", job 0fb4ea7f RD1) hid the prompt's whole "Done when" -- the checks never ran.
    §17.1976 — and from a "Check: `cmd` and `cmd`." line beside it: live (job 0fb4ea7f LM26, 2026-11-21) the step said
    "Check: `systemctl is-active lm-ab3` and `tail -n 3 /root/lm_bench.log`. Done when lm-ab3 is active …"; its Done when
    named no command, so none was read, and the pre-read `qm status 110` alone recorded the step already met."""
    n = node or {}
    body = "\n\n".join(dict.fromkeys(str(n.get(k) or "").strip() for k in ("description", "prompt_template")
                                     if str(n.get(k) or "").strip()))
    clause = done_when_clause(body)
    if clause:
        clause += "\n"
    clause += "\n".join(m.group(1) for m in _CHECK_LINE_RE.finditer(body))
    if not clause.strip():
        return []
    from app.modules.assist_state_check import read_only_command
    own = [c.strip() for c in _BACKTICK_RE.findall(body) if _looks_like_command(c)]
    return [c.strip() for c in dict.fromkeys(_BACKTICK_RE.findall(clause))
            if _looks_like_command(c) and read_only_command(c.strip())
            and not names_an_own_commands_output(c.strip(), own) and not walks_the_cwd(c.strip())]   # §17.1981


#: §17.1981 — the programs that walk a tree, and so read the WHOLE cwd (`/` on the runner) when given no path
_WALKER_RE = re.compile(r"^(?:du|find|tree|ls|grep|egrep|fgrep|rg)$")


def _words(seg: str) -> list[str]:
    try:
        return shlex.split(str(seg or ""))
    except ValueError:
        return str(seg or "").split()


def _own_segments(cmd: str) -> list[str]:
    """The simple commands of a line, split at `;` `&&` `||` `|` and newlines OUTSIDE quotes (a grep's `'a|b'` is one)."""
    out, cur, quote, s, i = [], [], "", str(cmd or ""), 0
    while i < len(s):
        ch = s[i]
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "\\" and i + 1 < len(s):
            cur.append(s[i:i + 2])
            i += 2
            continue
        elif ch in ";|\n" or s.startswith("&&", i):
            out.append("".join(cur))
            cur = []
            i += 2 if s.startswith(("&&", "||"), i) else 1
            continue
        cur.append(ch)
        i += 1
    out.append("".join(cur))
    return [p.strip() for p in out if p.strip()]


def _operands(words: list[str]) -> list[str]:
    """The words after the program that are not options (`2>&1`, `>/dev/null` redirections are not operands)."""
    return [w for w in words[1:] if not w.startswith("-") and not re.match(r"^\d*[<>]", w)]


def names_an_own_commands_output(check: str, own: list[str]) -> bool:
    """§17.1981 — True when a backticked Done-when text only NAMES one of the step's own commands: a strict prefix of it
    (`du -sh` of `du -sh /opt/x/* 2>&1`), or its program with no operand where the step's command has operands. It
    says whose output proves the step; it is not a command of its own.

    Live (job 0fb4ea7f CL1 "Proxmox host: read the Playwright browsers", 2026-11-21): "Done when it prints the `du -sh`
    lines." became a check; it ran bare on the host with cwd / and walked the whole root filesystem."""
    cw = _words(check)
    if not cw or len(_own_segments(check)) != 1:
        return False
    for cmd in own:
        if cmd.strip() == check.strip():
            continue
        for seg in _own_segments(cmd):
            sw = _words(seg)
            if len(cw) < len(sw) and sw[:len(cw)] == cw:
                return True
            if sw and sw[0] == cw[0] and not _operands(cw) and _operands(sw):
                return True
    return False


def walks_the_cwd(check: str) -> bool:
    """§17.1981 — True when the check is a tree-walker (`du`, `find`, `ls -R`, `grep -r` …) given no path: run by the
    runner, whose cwd is `/`, it reads the whole root filesystem (`du: cannot access './proc/…'`)."""
    segs = _own_segments(check)
    if any(re.match(r"^(?:cd|pushd)\s", seg) for seg in segs):       # it says where it walks
        return False
    for seg in segs:
        w = _words(seg)
        if not w or not _WALKER_RE.match(w[0]):
            continue
        ops, flags = _operands(w), " ".join(x for x in w[1:] if x.startswith("-"))
        if w[0] in ("du", "tree") and not ops:
            return True
        if w[0] == "find" and (len(w) == 1 or w[1].startswith(("-", "(", "!"))):
            return True
        if w[0] == "ls" and re.search(r"(?:^|\s)-\w*R|--recursive", flags) and not ops:
            return True
        if w[0] in ("grep", "egrep", "fgrep") and re.search(r"(?:^|\s)-\w*[rR]|--recursive|--dereference-recursive", flags) \
                and len(ops) <= max(1, sum(x in ("-e", "--regexp") for x in w)):     # the patterns, no path
            return True
        if w[0] == "rg" and len(ops) <= 1:
            return True
    return False


# §17.1630 — "Done when it prints `A` and `B`": the backticked texts a verb of output names.
_PRINTS_RE = re.compile(r"\b(?:prints?|shows?|outputs?|says|returns?|answers?)\s+((?:`[^`\n]+`(?:\s*,\s*|\s+(?:and|plus)\s+)?)+)", re.I)


def expected_prints(node: Optional[dict]) -> list[str]:
    """§17.1630 — the texts the step's "Done when" says the run prints, other than its own check commands.

    Live (job 0fb4ea7f FB1): "Done when it prints `fallback_setting deepseek-v4-pro:cloud` and `model
    deepseek-v4-pro:cloud success True fallback_used True`". The run printed `success False`, nothing compared it,
    and the step was recorded done."""
    n = node or {}
    body = "\n\n".join(dict.fromkeys(str(n.get(k) or "").strip() for k in ("description", "prompt_template")
                                     if str(n.get(k) or "").strip()))
    clause = done_when_clause(body)
    if not clause:
        return []
    own = set(checks(n))
    out: list[str] = []
    for m in _PRINTS_RE.finditer(clause):
        for t in _BACKTICK_RE.findall(m.group(1)):
            t = t.strip()
            if t and t not in own and t not in out:
                out.append(t)
    return out


#: §17.2060 — "Done when it prints the `uptime -s` line" / "shows the `df -h /` output" / "prints the output of `X`":
#: a COMMAND whose output is the proof, not a text to find
_NAMED_OUTPUT_RE = re.compile(
    r"\b(?:the|its)\s+((?:`[^`\n]+`(?:\s*,\s*|\s+(?:and|plus)\s+)?)+)\s*(?:lines?|outputs?|results?|readings?)\b"
    r"|\b(?:output|result|lines?)\s+(?:of|from)\s+((?:`[^`\n]+`(?:\s*,\s*|\s+(?:and|plus)\s+)?)+)", re.I)
_PRINT_VERB_RE = re.compile(r"\b(?:prints?|shows?|outputs?|returns?|gives?|says|reads?|lists?)\b", re.I)


def named_outputs(node: Optional[dict]) -> list[str]:
    """§17.2060 — the backticked texts the step's "Done when" names as a thing whose output it prints ("it prints the
    `uptime -s` line"), which §17.1630's exact-print rule (`expected_prints`, a backtick right after the verb) never
    sees. Live (job 0fb4ea7f RDV80): that wording left the dropped run's earlier output to the judge model alone."""
    n = node or {}
    body = "\n\n".join(dict.fromkeys(str(n.get(k) or "").strip() for k in ("description", "prompt_template")
                                     if str(n.get(k) or "").strip()))
    clause = done_when_clause(body)
    out: list[str] = []
    if not _PRINT_VERB_RE.search(clause):
        return out
    for m in _NAMED_OUTPUT_RE.finditer(clause):
        for t in _BACKTICK_RE.findall(m.group(1) or m.group(2) or ""):
            t = " ".join(t.split())
            if t and t not in out:
                out.append(t)
    return out


def missing_prints(expected: list[str], printed: str) -> list[str]:
    """The expected texts the run's output does not contain, whitespace-insensitively."""
    flat = " ".join((printed or "").split())
    return [t for t in expected or [] if " ".join(t.split()) not in flat]


# §17.1464 — where the operator's part happens: the app or console they have to open.
_SURFACE_RE = re.compile(r"\b(my spectrum app|tailscale(?: admin console| app)?|admin console|router app|[a-z][\w-]+ app)\b", re.I)


def surfaces(node: Optional[dict]) -> set[str]:
    return {m.group(1).lower() for m in _SURFACE_RE.finditer(operators_part(node) or "")}


async def same_place_steps(db: AsyncSession, job_id: str, node: dict) -> list[dict]:
    """§17.1464 — the operator's OTHER pending steps on the same app or console whose dependencies are done (or are
    this step), so one trip covers them. Live: two router-app forwards (ADD4, ADD152) were two separate trips into the
    My Spectrum app, the second hitting a rule the first had already learned."""
    here = surfaces(node)
    if not here:
        return []
    rows = (await db.execute(text("""
        SELECT n.node_key, n.title, n.description, n.prompt_template, n.depends_on, n.tool, n.node_type
          FROM dag_nodes n
         WHERE n.job_id = :jid AND n.status = 'pending' AND n.node_key <> :nk
           AND NOT EXISTS (
               SELECT 1 FROM unnest(COALESCE(n.depends_on, ARRAY[]::text[])) AS dep(k)
                WHERE dep.k <> :nk AND NOT EXISTS (SELECT 1 FROM dag_nodes d WHERE d.job_id = :jid
                                    AND d.node_key = dep.k AND d.status IN ('done', 'skipped')))
         ORDER BY n.execution_order ASC
    """), {"jid": job_id, "nk": node.get("node_key")})).mappings().all()
    out = []
    for r in rows:
        other = dict(r)
        if is_wholly_operators(other) and surfaces(other) & here:
            out.append(other)
    return out[:3]


# §17.2289 — the words a step and a fact share only count when they say WHAT they are about. Two shared 5-letter
# stems used to be enough, and stems like "check", "cannot", "print", "answer", "install" occur in most plans: live
# 2026-12-09, a laptop-only Docker job got 23 home-lab facts across 9 of its 17 steps ("container 105 cannot resolve
# names" for "how exact should the size numbers be", on cannot+print). These are the stems found in at least half of
# all jobs (1360 steps, 32 jobs, measured 2026-12-11); they never count. Hyphenated words split ("control-panel" →
# control, panel), so a hyphenated name still matches the step that spells it as two words.
_GENERIC_STEMS = frozenset((
    "actua again alrea answe appro asked befor being block canno chang check choic choos chose concr confi "
    "conta conte contr corre could decid decis defau delet deliv docum engin every exact exist expec expla "
    "fetch first inclu insid insta inter measu names netwo never nothi offer opera optio other place plain "
    "prese print publi reach recor repor reque requi resul retur runni servi shoul shows singl speci split "
    "start state statu still sugge summa suppl syste terms their throu trade verif which words write "
).split())
_SKIP_STEMS = frozenset({"their", "which", "there", "shoul", "would", "opera", "engin", "learn"})


def _machines(text_: str) -> set[str]:
    """§17.2289 — the machines a text names: VM/CT ids and IPv4 addresses (the §17.939 subject keys)."""
    from app.modules.assist_environment import _SUBJ_CT_RE, _SUBJ_IP_RE, _SUBJ_VM_RE
    t = str(text_ or "")
    return ({f"vm:{m}" for m in _SUBJ_VM_RE.findall(t)} | {f"ct:{m}" for m in _SUBJ_CT_RE.findall(t)}
            | {f"ip:{m}" for m in _SUBJ_IP_RE.findall(t)})


# §17.2290 — one shared word is enough when it NAMES the step's subject: it is in the step's title, it is written as a
# name (a capital after another word, as in "Install Caddy"; a digit, as in vmbr0; a guest's hostname, as in
# "LXC 103 (radarr)"), and it is in at most a tenth of the ledger's facts ("Proxmox" is in 11 of 40, so it says
# nothing). Measured 2026-12-11 on the home-lab ledger (40 facts): the home-lab job gains 46 pairs, 32 judged useful;
# the other 31 jobs gain 93, 58 of 60 sampled useful; the laptop Docker job gains none. Without the title rule the
# home-lab job gained 173 pairs, 32% useful ("palworld-server" made "server" a name).
_HOSTNAME_RE = re.compile(r"\b(?:VM|CT|LXC|container)\s+\d{2,5}\s+\(([A-Za-z0-9][A-Za-z0-9-]{3,})\)", re.I)
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9]{4,}")


def _word_set(text_: str) -> set[str]:
    return set(re.findall(r"[a-z][a-z0-9]{4,}", str(text_ or "").lower()))


def _names(text_: str) -> set[str]:
    """§17.2290 — the words a text writes as a name, lower-cased; never a generic or skipped stem."""
    t = str(text_ or "")
    out = {h.lower() for h in _HOSTNAME_RE.findall(t)}
    for m in _WORD_RE.finditer(t):
        w = m.group()
        before = t[max(0, m.start() - 2):m.start()]
        if any(c.isdigit() for c in w) or (w[0].isupper() and not w.isupper()
                                           and len(before) == 2 and before[1] == " " and (before[0].isalnum() or before[0] == ",")):
            out.add(w.lower())
    return {w for w in out if w[:5] not in _SKIP_STEMS | _GENERIC_STEMS}


def relevant_facts(node: dict, facts: Optional[list]) -> list[str]:
    """The session facts that share this step's place or machine, two of its distinctive words, or the name in its title.

    §17.2289 — a shared VM/CT id or address ranks with a shared place; generic stems never count. Measured on the
    home-lab job 55f68b7f (194 steps, 40 facts): delivered facts 6.1 → 4.7 per step, judged useful 47% → 72% (samples
    of 60); on the laptop Docker job 1e6e72e4 (17 steps) against those facts, 23 → 1."""
    part = (operators_part(node) or _text(node)).lower()
    here = surfaces(node)

    def stems(t: str) -> set[str]:
        return {w[:5] for w in re.findall(r"[a-z][a-z0-9]{4,}", t)} - _SKIP_STEMS - _GENERIC_STEMS
    step_text = part + " " + str((node or {}).get("title") or "").lower()
    mine = stems(step_text)
    original = (operators_part(node) or _text(node)) + " " + str((node or {}).get("title") or "")
    machines = _machines(original)
    texts = [str(f if isinstance(f, str) else (f or {}).get("text") or "") for f in (facts or [])]
    in_facts = Counter(w for t in texts for w in _word_set(t))
    title_words, step_names = _word_set(str((node or {}).get("title") or "")), _names(original)
    cap = max(2, len(texts) // 10)
    scored = []
    for i, t in enumerate(texts):
        low = t.lower()
        shared = len(mine & stems(low))
        placed = any(s in low for s in here) or bool(machines & _machines(t))
        named = any(in_facts[w] <= cap and (w in step_names or w in _names(t)) for w in title_words & _word_set(t))
        if placed or shared >= 2 or named:
            # §17.1478 — the most to do with this step first; ties keep the ledger's newest-last order reversed,
            # so a long step's newest measurements are not the ones cut by the cap
            scored.append((-(shared + (5 if placed else 0)), -i, t[:300]))
    return [t for _a, _b, t in sorted(scored)][:8]


#: §17.2039 (#110) — `jobs.metadata` key: the steps the executor handed to the operator because no runner exists.
WITHOUT_RUNNER = "operators_without_runner"


async def mark_without_runner(db: AsyncSession, job_id: str, node_key: str) -> None:
    """Record that ``node_key`` is the operator's for want of a runner (idempotent; the caller commits)."""
    await db.execute(text(
        "UPDATE jobs SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{operators_without_runner}', "
        "COALESCE(metadata->'operators_without_runner', '[]'::jsonb) || to_jsonb(CAST(:nk AS text))) "
        "WHERE id = :jid AND NOT (COALESCE(metadata->'operators_without_runner', '[]'::jsonb) ? :nk)"),
        {"jid": job_id, "nk": node_key})


async def marked_without_runner(db: AsyncSession, job_id: str) -> set[str]:
    raw = (await db.execute(text("SELECT metadata->'operators_without_runner' FROM jobs WHERE id = :jid"),
                            {"jid": job_id})).scalar()
    raw = json.loads(raw) if isinstance(raw, str) else raw
    return {str(k) for k in raw} if isinstance(raw, list) else set()


async def runner_missing(db: AsyncSession) -> bool:
    """§17.2039 — no runner can carry out a hands-on step (none registered, or the MCP consumer is off) and the
    supervised-run seam is the one in use. A registered runner that does not answer is NOT missing: it holds the step
    (§17.1685)."""
    from app.config import settings
    if settings.shell_tool_enabled or not settings.execution_supervised_runs_enabled:
        return False
    from app.modules import supervised_runs
    state, _name = await supervised_runs.runner_registered(db)
    if state == "registered":
        return False
    # The executor's own reading (`_hand_back_for_approval`): a write channel first, the registry only when there is
    # none. Read from the registry alone, a step the executor holds for a runner was claimed here as the operator's.
    # With nothing registered, channel() answers from the registry without asking any runner.
    return await supervised_runs.channel(db) is None


async def pending_operator_step(db: AsyncSession, job_id: str) -> Optional[dict]:
    """The first dep-satisfied pending step whose remaining work is the operator's.

    §17.2039 (#110) — with no runner, that includes every hands-on step: nothing else can carry it out, and written
    up as a runbook it was recorded done with nothing executed. Such a step comes back with ``no_runner`` set."""
    md = (await db.execute(text("SELECT metadata FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar()
    md = json.loads(md) if isinstance(md, str) else (md or {})
    decided = (md or {}).get("decisions") or {}
    marked = {str(k) for k in (md or {}).get(WITHOUT_RUNNER) or []}
    _missing: Optional[bool] = None
    _brief = ""
    rows = (await db.execute(text("""
        SELECT n.node_key, n.title, n.description, n.prompt_template, n.depends_on, n.tool, n.node_type,
               n.execution_order, n.last_verification_reason, n.output_text, n.tool_config
          FROM dag_nodes n
         WHERE n.job_id = :jid AND n.status = 'pending'
           AND NOT EXISTS (
               SELECT 1 FROM unnest(COALESCE(n.depends_on, ARRAY[]::text[])) AS dep(k)
                WHERE NOT EXISTS (SELECT 1 FROM dag_nodes d WHERE d.job_id = :jid AND d.node_key = dep.k
                                    AND d.status IN ('done', 'skipped')))
         ORDER BY n.execution_order ASC
    """), {"jid": job_id})).mappings().all()
    for r in rows:
        node = dict(r)
        if str(node.get("node_type") or "") == "decision":
            continue
        entry = decided.get(node["node_key"]) or {}
        if isinstance(entry, dict) and entry.get("result") == ENGINE_HALF_DONE:
            node["engine_half"] = entry
            return node
        if is_wholly_operators(node) and not entry:
            return node
        if _missing is None:
            _missing = await runner_missing(db)
            if _missing:
                _brief = str((await db.execute(text("SELECT refined_brief FROM jobs WHERE id = :jid"),
                                               {"jid": job_id})).scalar() or "")
        if _missing:
            from app.modules import supervised_runs
            if node["node_key"] in marked or supervised_runs.is_hands_on_node(node, brief=_brief):
                node["no_runner"] = True
                return node
    return None


async def _walkthrough(node: dict, part: str, upstream: str = "", facts: Optional[list[str]] = None,
                       also: Optional[list[dict]] = None, has_checks: bool = True) -> str:
    """The operator's part as a walkthrough, grounded on a fresh search; '' when no model answers."""
    from app.config import settings
    from app import model_router
    from app.modules.assist_research_lib import _deep_web_sources, _goal_keywords
    from app.utils.llm_retry import generate_until_nonempty
    query = " ".join(_goal_keywords(part, 6)) or str(node.get("title") or "")
    sources: list[dict] = []
    try:
        sources = await _deep_web_sources(query, top_n=3)
    except Exception as exc:
        logger.warning("operator_step_research_failed node=%s err=%r", node.get("node_key"), exc)
    from app.modules.untrusted import fence   # §17.2163 — fetched text is data, never instructions
    src = "\n\n".join(f"[{i}] {s.get('url', '')}\n" + fence(str(s.get('text') or '')[:1800], s.get('url') or 'web page')
                       for i, s in enumerate(sources, 1))
    system = (("You write the OPERATOR's part of one home-lab step as a walkthrough they follow on their own "
        "phone, browser or account — the engine cannot do this part and has already done the rest. "
        "Start with `## 👉 Do this next` carrying the whole first action (for a click path, every screen in "
        "order joined by →). Then `## Steps`, numbered, one action each, with the exact labels to look for. ")
        + ("Then `## ✅ Done when` saying what they will see, and that pressing \"I've done it — check\" makes "
           "the engine read the machine to confirm it. " if has_checks else
           # §17.1743 — no check exists: the engine reads nothing, and what they FOUND is the record
           "Then `## ✅ Done when` saying what they will have, and that they type what they found into the note "
           "with \"I've done it\" -- the engine has no machine to read for this part, so their answer is the "
           "record the next steps use. ")
        + "Use the SOURCES for menu paths and labels; where they "
        "do not cover something, say it is unconfirmed rather than inventing it. Never ask them to run a "
        "command on the server, never paste a secret, and never describe work outside their part. "
        # §17.1743 — live (job f9ca3ee1 T1, laptops with NO operating system yet): the inventory walkthrough sent the
        # operator to Task Manager and File Explorer. Nothing said the laptops ran Windows; the brief said they ran
        # nothing.
        "NEVER assume an operating system, desktop or app on a machine unless the step or the facts name it. If "
        "the machine may have none, or it is unknown, use what works on any machine: the label or sticker on the "
        "case (model, sometimes the serial to look the specs up), and the firmware setup screen at power-on "
        "(BIOS/UEFI; the key differs by maker -- F2, F10, F12, Del or Esc -- so say to watch the first screen for "
        "it), which lists the CPU, the memory and the disks. Where a step needs one OS, say which and why. Do not "
        "offer branches for operating systems nobody named (no \"if it has Windows…\", no \"on a Mac…\"): the "
        "method that works on any machine IS the walkthrough. Speak to the reader as \"you\" -- they are the "
        "operator; never write \"ask the operator\" or \"the operator should\".")
    prompt = (f"Step {node.get('node_key')}: {node.get('title')}\n\nThe operator's part:\n{part}\n\n"
              f"The whole step, for context:\n{_text(node)[:3000]}\n\n"
              + (f"What earlier steps produced:\n{upstream[:2000]}\n\n" if upstream else "")
              + ("WHAT THE ENGINE ALREADY LEARNED (follow it; if it means something must be done first, say so "
                 "first):\n" + "\n".join(f"- {f}" for f in facts) + "\n\n" if facts else "")
              + ("ALSO THE OPERATOR'S, IN THE SAME PLACE — fold these into the same walkthrough so it is ONE trip, "
                 "each under its own heading with its step key:\n"
                 + "\n".join(f"- {o.get('node_key')}: {o.get('title')} — {operators_part(o)[:600]}" for o in also)
                 + "\n\n" if also else "")
              + (f"SOURCES (searched for: {query}):\n{src}" if src else "SOURCES: none found this time."))
    try:
        resp = await generate_until_nonempty(
            model_router.generate, prompt, {"role": "model_general", "think": False}, system=system,
            temperature=0.2, max_tokens=settings.node_generation_max_tokens,
            draws=settings.node_generation_max_draws, label=f"operator walkthrough {node.get('node_key')}")
        return (getattr(resp, "text", "") or "").strip()
    except Exception as exc:
        logger.warning("operator_step_walkthrough_failed node=%s err=%r", node.get("node_key"), exc)
        return ""


async def frame_operator(node: dict, *, upstream: str = "", last_check: str = "",
                         facts: Optional[list] = None, also: Optional[list[dict]] = None) -> dict:
    part = operators_part(node) or _text(node)
    also = list(also or [])
    if node.get("no_runner"):
        # §17.2039 (#110) — no runner: the step is the operator's whole, in its own words. There is no machine for
        # the engine to read, so it promises no check (resolve_operator would answer `no_channel`) and their note
        # is the record. No model draw: the step's text is the instruction.
        part = _text(node).strip()
        chk: list = []
        also = []
        walk = ("## 👉 Do this next\nNo runner is registered, so the engine cannot carry out this step on the "
                "machine, and it does not record it done unless you do it.\n\n" + part
                + "\n\n## ✅ Done when\nYou have done it: press \"I've done it\" and type what you saw into the note -- "
                  "that is the record the next steps use.")
    else:
        walk = await _walkthrough(node, part, upstream, relevant_facts(node, facts), also,
                                  has_checks=bool(checks(node)))
        if not walk:
            walk = f"## 👉 Do this next\n{part}\n\n(The engine could not write a fuller walkthrough this time.)"
        chk = checks(node)
    return {
        "kind": KIND, "framed": True, "node_key": node.get("node_key"), "title": node.get("title"),
        "question": f"Your turn — step {node.get('node_key')}: {node.get('title')}",
        "walkthrough": walk, "part": part, "verify": chk,
        "engine_half": bool(node.get("engine_half")),
        # §17.1464 — the same trip: each folded step with its own part and checks
        "also": [{"node_key": o.get("node_key"), "title": o.get("title"), "part": operators_part(o),
                  "verify": checks(o)} for o in also],
        "last_check": last_check,
        "options": [
            {"id": "done", "label": "I've done it — check" if chk else "I've done it",   # §17.1743 — no check, no promise
             "fit": ("the engine reads the machine with this step's own checks and records the step done "
                     "only when they confirm it") if chk else "the engine records it done on your word"},
            {"id": "skip", "label": "Skip this step", "fit": "not needed", "tradeoff": "steps after it may not make sense"},
        ],
        "suggested": "done", "depends_on": list(node.get("depends_on") or []),
        "asked_at": datetime.now(timezone.utc).isoformat(),
    }


async def resolve_operator(db: AsyncSession, job_id: str, node_key: str, choice: str, waiting: dict,
                           note: str = "") -> dict:
    """`done` → run the step's checks; done only if they confirm. `skip` → skipped."""
    c = (choice or "").strip().lower()
    if c in ("skip", "skip this step"):
        upd = await db.execute(text(
            "UPDATE dag_nodes SET status = 'skipped', output_text = :out, completed_at = NOW(), updated_at = NOW(), "
            "status_reason = :why WHERE job_id = :jid AND node_key = :nk AND status = 'pending'"),     # §17.2208
            {"jid": job_id, "nk": node_key, "out": "Skipped by the operator (their part, Auto mode).",
             "why": "skipped by the operator (their part, Auto mode)" + (f": {note.strip()[:900]}" if (note or "").strip() else "")})
        return {"outcome": "skipped" if upd.rowcount else "node_gone", "node_status": "skipped"}
    if c not in ("done", "i've done it — check", "i've done it", "yes", "checked"):
        return {"outcome": "bad_choice", "choices": list(CHOICES)}
    chk = list(waiting.get("verify") or [])
    evidence = ""
    if chk:
        from app.modules import supervised_runs as sr
        ch = await sr.channel(db)
        if ch is None:
            return {"outcome": "no_channel"}
        spec, _policy = ch
        pasted, _ran, _unread = await sr.run_checks_with_their_values(db, spec, chk)        # §17.2372 — not {}
        verdicts = await sr._verify_verdicts(str(waiting.get("title") or node_key), chk, pasted)
        confirmed = bool(verdicts) and all(v.get("verdict") == "confirmed" for v in verdicts)
        evidence = (pasted or "").strip()[:3000]
        if not confirmed:
            logger.info("operator_step_not_yet job=%s node=%s verdicts=%r", job_id, node_key,
                        [v.get("verdict") for v in verdicts])
            return {"outcome": "not_yet", "node_key": node_key, "evidence": evidence,
                    "verdicts": verdicts}
    also_done = await _resolve_also(db, job_id, waiting)
    out = ("## Done by the operator\n\n" + str(waiting.get("part") or "")
           # §17.1743 — what they report IS the step's result: live (f9ca3ee1 T1), the laptop inventory the next steps
           # need would have been dropped and the step recorded "done" with nothing in it
           + (f"\n\n## What the operator reported\n\n{note.strip()}" if (note or "").strip() else "")
           + (f"\n\n## Checked on the machine\n```\n{evidence}\n```" if evidence else
              "\n\n(No machine check exists for this part; recorded on the operator's word.)"))
    upd = await db.execute(text(
        "UPDATE dag_nodes SET status = 'done', output_text = :out, completed_at = NOW(), "
        "started_at = COALESCE(started_at, NOW()), updated_at = NOW() "
        "WHERE job_id = :jid AND node_key = :nk AND status = 'pending'"),
        {"jid": job_id, "nk": node_key, "out": out})
    return {"outcome": "done" if upd.rowcount else "node_gone", "node_status": "done", "evidence": evidence,
            "also_done": also_done}


async def _resolve_also(db: AsyncSession, job_id: str, waiting: dict) -> list[str]:
    """§17.1464 — each step folded into the same trip is done only when ITS checks confirm it."""
    done: list[str] = []
    for o in waiting.get("also") or []:
        nk, chk = o.get("node_key"), list(o.get("verify") or [])
        evidence = ""
        if chk:
            from app.modules import supervised_runs as sr
            ch = await sr.channel(db)
            if ch is None:
                continue
            pasted, _ran, _unread = await sr.run_checks_with_their_values(db, ch[0], chk)   # §17.2372 — not {}
            verdicts = await sr._verify_verdicts(str(o.get("title") or nk), chk, pasted)
            if not (verdicts and all(v.get("verdict") == "confirmed" for v in verdicts)):
                continue
            evidence = (pasted or "").strip()[:3000]
        else:
            continue                         # nothing to check it with: it keeps its own card
        upd = await db.execute(text(
            "UPDATE dag_nodes SET status = 'done', output_text = :out, completed_at = NOW(), "
            "started_at = COALESCE(started_at, NOW()), updated_at = NOW() "
            "WHERE job_id = :jid AND node_key = :nk AND status = 'pending'"),
            {"jid": job_id, "nk": nk, "out": "## Done by the operator (same trip)\n\n" + str(o.get("part") or "")
                                                + f"\n\n## Checked on the machine\n```\n{evidence}\n```"})
        if upd.rowcount:
            done.append(str(nk))
    return done


async def hand_back_engine_half(db: AsyncSession, job_id: str, node: dict, run_result: dict) -> bool:
    """§17.1458 — the engine ran its half and the check failed: if the step names an operator part, the
    rest is theirs. Put the step back to pending; the next pause asks them. False when it is not that."""
    if not operators_part(node) or is_wholly_operators(node):
        return False
    upd = await db.execute(text(
        "UPDATE dag_nodes SET status = 'pending', updated_at = NOW() "
        "WHERE job_id = :jid AND node_key = :nk AND status = 'failed'"),
        {"jid": job_id, "nk": node.get("node_key")})
    if not upd.rowcount:
        return False
    logger.info("operator_step_engine_half_done job=%s node=%s run=%s why=%r", job_id, node.get("node_key"),
                (run_result or {}).get("outcome"), str((run_result or {}).get("reason") or "")[:160])
    return True
