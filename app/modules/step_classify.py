"""§17.1183 — a step is hands-on because of what it DOES, not the tool tag it
was drafted with.

The §17.624 hands-on gate counted tool tags: a `Shell` step with no shell
backend cannot be run autonomously, so a plan that is mostly Shell parks for
/assist instead of fabricating "done". Live (the home-lab job, 2026-09-27): the
assist engine's repairs inserted 93 steps and tagged 78 of them `LLM` — "Install
the NVIDIA driver 580.173.02 on the Proxmox host", "Install and enable QEMU
Guest Agent in VM 106", "Expand VM 106 disk to 100GB" — so the gate saw 37%
Shell on a plan that is nearly all host work, and "▶ Let the engine run it"
would have written 22 runbooks and marked the job complete.

Three structural signals decide instead, none of them one operator's stack:

* a command in the step text whose parsed head is a known MUTATION (the
  §17.1150 read-only classifier's own verb table, applied to structure) —
  a step that tells someone to `tee -a` a file changes a machine;
* a command the step names as how its completion is OBSERVED ("Done when
  `qm agent 106 ping` returns …", "verify with `pct status 111`") — completion
  is read off a machine the executor cannot reach;
* an explicit `user@host` target alongside a command.

Fail-open by construction (§17.1165): a command the AST cannot parse is NOT
evidence of anything. Tools with a real executor (CodeGen in the sandbox,
SearXNG, Milvus) keep their own classification.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

logger = logging.getLogger("scaffold")

_FENCE_RE = re.compile(r"```[a-zA-Z]*[ \t]*\n(.*?)```", re.S)
# `qm agent 106 ping` / 'ip -brief link show veth105i0' — a quoted run of text
# that starts like a command name and has at least one argument or flag.
#: §17.1347 — a BACKTICKED command is read whole: only a backtick ends it, so the
#: single quotes inside `pct exec 103 -- sh -c 'curl -X POST …'` are part of the
#: command, not its end. Live, that span was cut at the first quote, so the write
#: inside `sh -c` was invisible: the step ran as a model task three times, wrote
#: instructions each time, and failed on "produced INSTRUCTIONS, not work".
_INLINE_BACKTICK_RE = re.compile(r"`([a-z][\w.+-]*(?:\s+[^`\n]{1,250})?)`")
#: a single-quoted run still ends at the next single quote
_INLINE_QUOTE_RE = re.compile(r"'([a-z][\w.+-]*(?:\s+[^'\n]{1,150})?)'")
#: both, for the places that only need to BLANK inline code out of prose
_INLINE_RE = re.compile(r"`[^`\n]{2,250}`|'[a-z][\w.+-]*(?:\s+[^'\n]{1,150})?'")
#: §17.1349 — the verb a step's title OPENS with, after an optional `LXC 111:` prefix.
#: The leading verb is what the step DOES: "List the indexers this Prowlarr can add"
#: opens with `List` and changes nothing, so it is not claimed, while "Add Jellyfin
#: libraries …" is. Deliberately absent: document, decide, review, research, list,
#: prove, verify, check — the model's own work, or a read.
_LEADING_CHANGE_RE = re.compile(
    r"^\s*(?:[A-Za-z]+\s+\d{3,5}\s*:\s*|the\s+)?"
    r"(?P<verb>add|set|point|enable|disable|create|write|mount|configure|install|reinstall|restart|stop|"
    r"start|remove|delete|give|move|rename|import|register|connect|wire|apply|update|upgrade|rebuild|"
    r"expand|resize|attach|detach|grow|implement|build|forward|fix|repair|refresh|put|make)\b", re.I)
_OBSERVE_RE = re.compile(r"\b(?:done when|verif(?:y|ied|ies)|confirm(?:s|ed)?|check(?:s|ed)? that|reports?|returns?|prints?|shows?)\b", re.I)
#: §17.1354 — a step whose TITLE opens with an OBSERVATION verb. Live, ADD134
#: ("Prove the whole chain: ask for one title and watch it arrive in Jellyfin")
#: ran as a model task and was failed for producing INSTRUCTIONS: 24 commands
#: written out for machines the engine can reach. A model cannot observe a
#: machine, so a step whose RESULT is an observation of one is hands-on.
_LEADING_OBSERVE_RE = re.compile(
    r"^\s*(?:[A-Za-z]+\s+\d{3,5}\s*:\s*|the\s+)?"
    r"(?P<verb>prove|confirm|verify|check|test|watch|measure|observe)\b", re.I)
#: a criterion only the machine can settle: a done-when, an API, a numbered
#: port, an absolute path, an exit code.
_MACHINE_CRITERION_RE = re.compile(
    r"(?:\bdone when\b|\bapi\b|\bport\s+\d|/[a-z0-9_.-]+/|\bexits?\s+0\b)", re.I)
# An UNQUOTED command in prose — "(pct set 101 --nameserver 192.168.50.1)",
# "via pct set, then reboot", "(iptables -L PVEFW-HOST-IN -n -v | grep 8790)".
# Only a head from the state-check's subcommand table counts, and only when
# its next token is an option or a verb the same tables know — "make sure
# the ip address" and "kill the process" are prose.
_BARE_RE = re.compile(r"(?<![\w/.@-])([a-z][\w.-]*)(?=\s)")
_BARE_REST_RE = re.compile(r"\s+((?:-{1,2}[\w-]+|[a-z][\w-]*)(?:[^,.;()`'\n]{0,150})?)")
_READ_VERBS = frozenset({"status", "config", "list", "show", "exec", "agent", "ps", "logs", "inspect"})
_HOST_RE = re.compile(r"(?<![\w.])[a-z_][\w-]*@[a-z0-9][\w-]*(?:\.[\w-]+)*(?![\w.])", re.I)
_EXECUTABLE_TOOLS = frozenset({"codegen", "searxng", "milvus"})


def command_writes(cmd: str) -> Optional[bool]:
    """True when the command DEFINITELY changes something (a mutation head,
    a redirect to a file, a pipe into an interpreter); False when it parsed
    and is not; None when the AST could not parse it — no evidence."""
    from app.modules.shell_ast import analyze
    from app.modules.assist_state_check import (
        _MUTATION_RE, _SUBCOMMAND_HEADS, container_exec_remainder, privilege_wrapper_remainder,
    )
    c = (cmd or "").strip()
    if not c or c.startswith("#"):
        return None
    facts = analyze(c)
    if facts.parse_error or not facts.commands:
        return None
    if facts.redirect_targets or facts.piped_to_interpreter:
        return True
    for argv, head in zip(facts.commands, facts.heads, strict=True):
        inner = privilege_wrapper_remainder(argv)
        if inner is None:
            inner = container_exec_remainder(argv)
        if inner:
            w = command_writes(inner)
            if w:
                return True
            continue
        probe = head if argv[0] in _SUBCOMMAND_HEADS else argv[0]
        if _MUTATION_RE.search(" " + probe + " "):
            return True
    return False


#: §17.1253 — a sentence that names a command in order to RULE IT OUT.
#:
#: The classifier reads a step's description for commands and takes any write as
#: proof the step does host work. It cannot tell a command being performed from
#: one being forbidden, and a correction written into a description is usually
#: phrased as a prohibition. Live, ADD112 ("point the Spectrum router's DNS at
#: Pi-hole") is work the operator does in an APP — it had been producing prose
#: correctly — until a note was added saying "do NOT run `pct exec 130 --
#: /usr/local/bin/pihole -a enabledhcp`". That one quoted command flipped the
#: step to hands-on, so instead of a walkthrough it was claimed and handed back
#: for approval, and the operator got nothing.
#:
#: Only a sentence counts here, so a FENCED command — the step's actual work —
#: is never excused: `step_commands` gives fenced lines an empty sentence.
_FORBIDDEN = re.compile(
    r"(?i)\bdo\s*not\b|\bdon'?t\b|\bnever\b|\bavoid\b|\bmust\s+not\b"
    # safe once the match has to PRECEDE the command (see `forbidden_for`):
    # these read as prohibitions when they introduce it and as description when
    # they trail it.
    r"|\bcannot\b|\bcan'?t\b|\binstead\s+of\b|\brather\s+than\b"
    r"|\bwas\s+wrong\b|\bgot\s+wrong\b|\bwent\s+wrong\b"
    r"|\bprevious\s+(?:attempt|draft|output)\b|\blast\s+attempt\b"
    # `no longer` and `failed` are deliberately ABSENT: live, "Done when `ip
    # -brief link show veth105i0` reports master vmbr0 (no longer fwbr105i0)" is
    # an expected end state, and reading it as a prohibition turned a real
    # hands-on step into prose.
    r"|\bout\s+of\s+scope\s+for\b")


def forbidden_for(sentence: str, cmd: str) -> bool:
    """§17.1253 — does this sentence name THIS command in order to rule it out?

    The prohibition must come BEFORE the command. "Do NOT run `pct exec …`"
    forbids it; "Done when `ip -brief link show veth105i0` reports master vmbr0
    (no longer fwbr105i0)" describes the expected end state and happens to
    contain a negative afterwards — the first version read that as a prohibition
    and turned a real hands-on step into prose, which is the direction that
    actually loses work.

    Narrow on both axes, then: only words that genuinely frame a prohibition or a
    post-mortem, and only ahead of the command they are about.
    """
    if not sentence or not cmd:
        return False
    at = sentence.find(cmd[:40]) if len(cmd) >= 8 else sentence.find(cmd)
    if at < 0:
        at = len(sentence)
    m = _FORBIDDEN.search(sentence)
    return bool(m) and m.start() < at


def step_commands(text: str) -> list[tuple[str, str]]:
    """``[(command, sentence)]`` — every command literal in the step text
    (fenced lines and inline code / quoted runs that parse as a command) with
    the sentence it sits in."""
    t = text or ""
    out: list[tuple[str, str]] = []
    for block in _FENCE_RE.findall(t):
        for ln in block.splitlines():
            ln = re.sub(r"^\$\s+", "", ln.strip())
            if ln and not ln.startswith("#"):
                out.append((ln, ""))
    prose = _FENCE_RE.sub(" ", t)
    for sentence in re.split(r"(?<=[.!?\n])\s+", prose):
        seen_here: set[str] = set()
        for m in list(_INLINE_BACKTICK_RE.finditer(sentence)) + list(_INLINE_QUOTE_RE.finditer(sentence)):
            cand = m.group(1).strip()
            if cand in seen_here:
                continue
            seen_here.add(cand)
            if cand.startswith("/") or "=" in cand.split(" ", 1)[0]:
                continue                          # a path or an assignment, not a command
            if not _plausible_head(cand):
                continue                          # §17.1288q — a quoted run of prose is not a command
            out.append((cand, sentence))
        bare = _INLINE_RE.sub(" ", sentence)
        for m in _BARE_RE.finditer(bare):           # zero-width after the head: heads may be adjacent
            rest = _BARE_REST_RE.match(bare, m.end())
            if rest and _known_command(m.group(1), rest.group(1)):
                out.append((f"{m.group(1)} {rest.group(1).strip()}", sentence))
    return out


_PROGRAM_HEADS = frozenset({
    "sudo", "bash", "sh", "python3", "python", "tee", "printf", "echo", "apt", "apt-get", "dpkg", "pct", "qm",
    "pvesm", "pveam", "systemctl", "service", "curl", "wget", "git", "docker", "pip", "pip3", "npm", "npx", "node",
    "make", "install", "cp", "mv", "rm", "mkdir", "chmod", "chown", "ln", "ssh", "ssh-copy-id", "scp", "sshpass",
    "nmap", "ip", "useradd", "adduser", "usermod", "passwd", "ufw", "iptables", "nft", "tar", "unzip", "cat",
    "nano", "vi", "vim", "sed", "awk", "grep", "find", "ls", "cd", "export", "source", "env", "nohup", "timeout",
    "lvextend", "lvresize", "resize2fs", "growpart", "mount", "umount", "reboot", "shutdown", "nvidia-smi",
    "ollama", "wg", "wg-quick", "caddy", "pm2", "journalctl", "qemu-img", "pvesh",
})


def _plausible_head(cand: str) -> bool:
    """§17.1288q — the first word of an inline literal must be a PROGRAM. Live,
    ADD100's prose runbook ("the one thing you haven't chosen yet, and it
    determines … how it's what …") was read as commands `t chosen yet, and it
    determines …` and `s what`: `_INLINE_RE` takes a run between two
    apostrophes for a quoted command, and nothing asked whether the head was
    anything that runs. The guest gate then refused the fragments, Run was
    withheld for a reason that was no reason, and the honest outcome -- a draft
    with nothing to run, which has its own redraft -- never happened."""
    from app.modules.assist_state_check import _READ_ONLY_HEADS, _SUBCOMMAND_HEADS
    head = (cand.split(None, 1) or [""])[0]
    if not head or len(head) < 2:
        return False
    base = head.rsplit("/", 1)[-1]
    return ("/" in head) or base in _PROGRAM_HEADS or base in _SUBCOMMAND_HEADS or base in _READ_ONLY_HEADS


def _known_command(head: str, rest: str) -> bool:
    from app.modules.assist_state_check import _MUTATION_RE, _SUBCOMMAND_HEADS
    if head not in _SUBCOMMAND_HEADS:
        return False
    nxt = rest.split(None, 1)[0]
    if nxt.startswith("-") or nxt in _READ_VERBS:
        return True
    m = _MUTATION_RE.search(f" {head} {nxt} ")
    return bool(m) and " " in m.group(0).strip()     # the two-word form (`pct set`), not a bare `kill the …`


def _parses(cmd: str) -> bool:
    from app.modules.shell_ast import analyze
    f = analyze(cmd)
    return not f.parse_error and bool(f.commands)


#: §17.1538/1539 — the guest a develop job deploys to: the one its brief names with a deploy/
#: restart/rebuild/install verb (e.g. "Deploy changes to container 111"). A CodeGen build step
#: names no guest of its own, so this (a) decides it is a develop/deploy step [§17.1539] and (b)
#: gets its target service measured [§17.1538]. Unambiguous only.
_DEPLOY_TARGET_RE = re.compile(
    r"\b(?:deploy|redeploy|restart|rebuild|install)\w*\b[^.]{0,80}?"
    r"\b(?:container|CT|LXC|VM|guest)\s*(\d{3,5})", re.I)


def deploy_target_guest(brief: str) -> str:
    """The guest id a develop brief names as its deploy target, or '' if none/ambiguous.

    §17.1540 — the STRICT MOST-FREQUENT guest among deploy-verb mentions, not "exactly one
    distinct". A brief names its deploy target repeatedly ("Deploy changes to container 111",
    "deploy via the runner to container 111", "code deployed to container 111") while a container it
    merely SURFACES is mentioned once and can still fall inside a deploy verb's window ("Newly
    deployed containers: FlareSolverr (container 107…"). Counting distinct guests called that
    ambiguous and resolved nothing; the clear winner is the right answer. A genuine tie (two guests
    at the same top count) stays '' — the engine must not guess which one a build node deploys to."""
    from collections import Counter
    hits = Counter(m.group(1) for m in _DEPLOY_TARGET_RE.finditer(str(brief or "")))
    if not hits:
        return ""
    top, n = hits.most_common(1)[0]
    return top if sum(1 for c in hits.values() if c == n) == 1 else ""


def step_is_hands_on(node: dict, *, shell_backend: bool | None = None, mcp_enabled: bool | None = None,
                     develops_codegen: bool = False, deploy_job: bool = False) -> tuple[bool, str]:
    """``(hands_on, reason)`` for one DAG node row (``tool``, ``node_type``,
    ``title``, ``description``, ``prompt_template`` — any may be missing).

    §17.1539 — ``develops_codegen``: the job this node belongs to deploys to a measured service on
    a machine (its brief names a deploy target). A ``CodeGen`` node is normally run by the sandbox
    code executor, which verifies code but never writes it to that machine; for a deploy job the
    build steps must go through the DEVELOP flow instead (read the live files, propose whole files,
    DELIVER them to the host). So a CodeGen node in a deploy job is hands-on — it is routed to the
    develop path, where `develop.host_for` (§17.1537) resolves the target and the files are written
    out. Off by default, so a self-contained CodeGen artifact (no deploy target) still runs in the
    sandbox exactly as before."""
    from app.config import settings
    tool = str((node or {}).get("tool") or "LLM").strip().lower()
    if shell_backend is None:
        shell_backend = bool(settings.shell_tool_enabled)
    if mcp_enabled is None:
        mcp_enabled = bool(settings.mcp_tool_enabled)
    # the §17.624 tag rules, unchanged
    if tool in ("human", "human_review"):
        return True, f"tool:{tool}"
    if tool == "shell" and not shell_backend:
        # §17.4130 — unless it runs the job's own program in the engine's sandbox: the engine carries that out itself
        from app.modules.sandbox_step import wants_sandbox
        return (False, "") if wants_sandbox(node or {}) else (True, "tool:shell")
    if tool == "mcp" and not mcp_enabled:
        return True, "tool:mcp"
    # §17.1539 — a CodeGen node in a deploy job develops (and deploys) rather than running in the
    # sandbox; this is checked BEFORE the executable-tools short-circuit that otherwise returns it.
    if tool == "codegen" and develops_codegen:
        return True, "develop:codegen"
    if tool in _EXECUTABLE_TOOLS or (tool == "shell" and shell_backend) or tool == "mcp":
        return False, ""
    # what the step DOES
    text = "\n".join(str((node or {}).get(k) or "") for k in ("title", "description", "prompt_template"))
    # §17.1293 — a step the engine owns a template for is hands-on by construction,
    # fenced command or not: ADD119 ran as an LLM task and wrote instructions.
    try:
        from app.modules.runbook_templates import intent_of
        _intent = intent_of(node or {})
    except Exception:
        _intent = None
    # §17.1349 — the answer when NO command in the text says so: a step whose own
    # TITLE names a service the engine knows and opens with a verb that changes
    # something is hands-on by construction. Live, "Add Jellyfin libraries for
    # /media/movies and /media/tv" carries only paths in its backticks, so nothing
    # said "work": it would have run as a model task and written instructions, the
    # way ADD131 burned three attempts (§17.1347). It is a FALLBACK, so a command
    # that writes still gives the more precise reason.
    def _by_its_own_words() -> tuple[bool, str]:
        try:
            from app.modules.service_truth import _NAME_RE
            title = str((node or {}).get("title") or "")
            svc, lead = _NAME_RE.search(title), _LEADING_CHANGE_RE.match(title)
            if svc and lead:
                return True, f"verb:{lead.group('verb').lower()} service:{svc.group(1).lower()}"
            # §17.1354 — and a step whose own title asks for an OBSERVATION of a
            # service the engine knows, against a criterion only the machine can
            # settle, is hands-on for the same reason: nothing a model writes can
            # satisfy it. Measured over all 169 steps of the live plan, this flags
            # exactly two -- ADD134 and ADD98, the same end-to-end proof twice --
            # and no step with an observation verb in its title is left out.
            obs = _LEADING_OBSERVE_RE.match(title)
            if svc and obs and _MACHINE_CRITERION_RE.search(text):
                return True, f"observe:{obs.group('verb').lower()} service:{svc.group(1).lower()}"
            # §17.1545 — in a DEPLOY job (the brief names a machine deploy target), a step whose title
            # OPENS with an observation verb is a check of the DEPLOYED state on that machine, even when
            # its terse title names no service the engine knows ("Verify media-request", "Verify
            # components are still imported/rendered/wired"). As an LLM task it cannot reach the
            # container: it writes the `pct exec …` commands as prose and is failed "INSTRUCTIONS, not
            # work" (live ae721781, T17-T18v2, each after 3 retries). Hands-on → Shell, where the runbook
            # executor GENERATES and RUNS the check, exactly as the planner's own Shell verify nodes do
            # (T22-T24 in the same job). Gated on deploy_job so a reasoning verify in a non-deploy job
            # (e.g. "Verify the summary is coherent") still runs as the model task it is.
            if obs and deploy_job:
                return True, f"observe:{obs.group('verb').lower()} deploy-verify"
            # §17.1474 — and a check of the WHOLE build names no one service. Live, T37 "Validate entire build"
            # (tool LLM, a checkpoint) was hands-on only while a single-guest template wrongly fit it; once
            # §17.1473 made it host-side it ran as a model task, answered from the upstream outputs, ran nothing,
            # and was failed as "INSTRUCTIONS, not work".
            from app.modules.runbook_templates import _WHOLE_SYSTEM_RE
            if _WHOLE_SYSTEM_RE.search(title) or _WHOLE_SYSTEM_RE.search(text):
                return True, "observe:whole-build"
        except Exception as exc:
            # §17.3290 — the step then runs as a model task (the outcome §17.1293/1349 exist to prevent): said.
            from app.utils.best_effort import note_swallowed
            note_swallowed("step_classify_own_words_failed", exc, level=logging.WARNING, log=logger,
                           node_key=str((node or {}).get("node_key") or "?"))
        return False, ""

    _fallback = (True, f"template:{_intent}") if _intent else _by_its_own_words()
    cmds = step_commands(text)
    if not cmds:
        return _fallback
    for cmd, sentence in cmds:
        if forbidden_for(sentence, cmd):
            continue                              # §17.1253 — quoted to be avoided
        if command_writes(cmd):
            return True, f"writes:{cmd[:60]}"
    for cmd, sentence in cmds:
        if forbidden_for(sentence, cmd):
            continue
        # §17.3850 — the observation is said in the prose, not in a command's own words. Live (job 62bcf026 T13,
        # 2026-12-27): a text-only step's review said the operator ran (`python3 harness.py`, ... then `python3 cli.py
        # report`); the only "observation" was the `report` subcommand, and the step was sent to the runner.
        if sentence and _OBSERVE_RE.search(_INLINE_RE.sub(" ", sentence)) and _parses(cmd):
            return True, f"observed:{cmd[:60]}"
    host = _HOST_RE.search(text)
    if host and any(_parses(c) for c, _ in cmds):
        return True, f"target:{host.group(0)}"
    return _fallback
