"""§17.1077 — the opt-in local runner: the state check runs its own probes.

The engine's founding rule is that it never touches the operator's machine:
every probe is a paste round-trip, and a 48-probe state check is that rule's
cost made visible. This module is the ONE crossing, and it is fenced:

- OFF unless ``assist_local_runner_server`` names a registered MCP server
  (`mcp_servers`) that the operator runs on their own machine
  (`scripts/local_runner_mcp.py`, read-only by construction) — a decision
  the operator makes per deployment, not a default.
- Every command is checked by the engine's own read-only gate
  (`read_only_command`, AST-based) BEFORE it is sent, and the runner
  refuses anything but the same read-only shapes on its side too.
- Every executed command and its output is recorded in the transcript as an
  operator turn marked ``[local-runner]`` — the same durable record a paste
  would have left, so nothing runs that the transcript does not show.
- It only ever runs STATE-CHECK PROBES. Walkthrough commands stay the
  operator's hands.
"""
from __future__ import annotations

import re

import json

import logging
from typing import Any

logger = logging.getLogger("scaffold")

MARKER = "[local-runner]"


async def runner_spec(db, *, include_disabled: bool = False):
    """The configured runner's registry spec, or None when the feature is off.

    §17.1205 — `include_disabled` is for the ONE caller that needs a paused
    runner: the thing that un-pauses it. Everything else must keep seeing None
    for a disabled row, because that is what "the engine sends this machine
    nothing" means. A second resolver would have drifted from this one, so it is
    a flag on the single rule instead.
    """
    from app.config import settings
    name = (settings.assist_local_runner_server or "").strip()
    if not name:
        # §17.1146 — a runner the ASSIST registered (from the in-plan recipe)
        # is tagged on its registry row; no .env edit or restart needed.
        try:
            from app.modules.engine_setup import LOCAL_RUNNER_MARK
            from app.modules.mcp_registry import list_servers
            for spec in await list_servers(db, include_disabled=include_disabled):
                if (spec.enabled or include_disabled) and (spec.description or "").startswith(LOCAL_RUNNER_MARK):
                    return spec
        except Exception as exc:
            logger.warning("local_runner_tagged_lookup_failed err=%r", exc)
        return None
    from app.modules.mcp_registry import get_server
    spec = await get_server(db, name)
    if spec is None or not (spec.enabled or include_disabled):
        logger.warning("local_runner_not_available name=%s (unregistered or disabled)", name)
        return None
    return spec


#: §17.1204 — what a runner says when it did NOT run the command. None of these
#: is output about the operator's system, and the state-check judge reads a
#: section body as exactly that. The privilege note says so in its own words:
#: "a permission refusal, not a statement about your system" — live (§17.1202),
#: an unprivileged runner on a Proxmox host answered every `qm`/`pct` check with
#: `Unable to load access control list`, and that is what the judge was ruling on.
_NOT_EVIDENCE = (
    ("(refused by the local runner", "the runner refused it"),
    ("(runner error:", "the call to the runner did not come back"),
    ("(timed out after", "it timed out on the machine"),
    ("(the runner is UNPRIVILEGED", "the runner is not allowed to read this"),
)
#: §17.4250 — the reason a read-only read was refused for privilege (the runner's own words, mapped above)
PRIVILEGE_REFUSED = "the runner is not allowed to read this"


def not_evidence(text_out: str, is_error: bool = False, *, command: str) -> str:
    """Why this probe says nothing about the system, or ``''`` when it ran. An in-guest read that never reached
    the guest (§17.2057, `guest_did_not_answer`) says nothing about the guest either.

    §17.2518 — ``command`` is REQUIRED (keyword, no default): seven callers omitted it, so their in-guest reads
    skipped the guest check and `No QEMU guest agent configured` became a state-check answer. A caller with no
    command passes ``command=""`` explicitly."""
    head = (text_out or "").lstrip()
    for prefix, why in _NOT_EVIDENCE:
        if head.startswith(prefix):
            return why
    if command:
        _why = guest_did_not_answer(command, text_out)
        if _why:
            return _why
    # §17.1806 — the shell could not parse the check: it never ran, so it says nothing about the system. Live (job
    # 0fb4ea7f RB1): two verify loops answered `/bin/sh: 1: Syntax error: "do" unexpected` and the step was `done`.
    if _SHELL_PARSE_ERROR_RE.match(head):
        return "the shell could not parse the check, so it never ran"
    return "the runner reported an error" if is_error else ""


_SHELL_PARSE_ERROR_RE = re.compile(
    r"(?:/bin/|/usr/bin/)?(?:sh|bash|dash):\s*(?:line\s+)?\d*:?\s*(?:Syntax error|syntax error near unexpected token)")


async def run_probes(spec, probes: list[dict], *, on_progress=None) -> tuple[str, list[dict]]:
    """Execute the probes through the runner and return ``(pasted, executed)``
    where ``pasted`` is exactly the marker-attributed text a human paste
    would have produced (so `resolve_state_check` needs no new path)."""
    from app.modules.assist_state_check import read_only_command
    from app.modules.mcp_client import call_tool
    from app.modules.supervised_runs import scrub_run_output

    chunks: list[str] = []
    executed: list[dict] = []
    seen: dict[str, tuple[str, str]] = {}   # identical commands run once
    for i, p in enumerate(probes, 1):
        cmd = p["command"]
        if not read_only_command(cmd):  # belt and braces — plan_probes already gated
            logger.warning("local_runner_refused id=%s cmd=%r", p["id"], cmd[:80])
            continue
        if cmd in seen:
            out, why = seen[cmd]
        else:
            try:
                res = await call_tool(spec, "run_readonly", {"command": cmd, "timeout_s": 20})
                raw = _plain_output(res)
                # §17.2518 — judged on the RAW answer: the guest check reads `qm guest exec`'s JSON envelope,
                # which unwrap_guest_exec has already turned into the guest's text.
                why = not_evidence(raw, bool(res.is_error), command=cmd)
                out = unwrap_guest_exec(cmd, raw)
            except Exception as exc:
                out, why = f"(runner error: {exc})", "the call to the runner did not come back"
            # §17.2115 — what a probe printed reaches the state-check judge (a
            # model, possibly a cloud one), the look-up turn and the record: a
            # `cat` of a config file printed its key in clear. Masked here, once,
            # for every caller — the sibling `checks_confirm_met` already did (§17.2059).
            out = scrub_run_output(out, None)
            seen[cmd] = (out, why)
        # §17.1204 — ONLY real output becomes a section. `judge_outputs` reads a
        # section body as the command's answer, and a present-but-empty one as
        # "it printed nothing" — which is itself evidence. A refusal is neither:
        # writing it under the marker asks the judge to rule on a claim from a
        # sentence about the runner. An absent marker is the one shape that
        # means "unknown", which is the truth here.
        if not why:
            chunks.append(f'== {p["id"]} ==\n{out.rstrip()}\n')
        else:
            logger.warning("local_runner_no_evidence id=%s why=%s cmd=%r", p["id"], why, cmd[:80])
        executed.append({"id": p["id"], "command": cmd, "ok": not why, "ran": not why,
                         "why": why, "output": out.rstrip(), "chars": len(out)})
        if on_progress is not None:
            from app.utils.best_effort import best_effort
            with best_effort("local_runner_progress_failed", log=logger):   # §17.3290 — a status line only
                await on_progress(i, len(probes))
    return "".join(chunks), executed


_GUEST_EXEC_RE = re.compile(r"(?<![\w./-])qm\s+guest\s+exec\s+\d+\b")


#: §17.2057 — what `qm guest exec` / `pct exec` print THEMSELVES when the command never reached the guest. Live
#: (RD82, 2026-11-27): VM 110 has no guest agent, `qm guest exec 110 -- getent hosts …` printed "No QEMU guest agent
#: configured", and the machine truth logged `resolves: True` (the text was non-empty) and `units: '0 units'`.
_GUEST_CHANNEL_DOWN_RE = re.compile(
    r"\s*(?:No QEMU guest agent configured|QEMU guest agent is not running|Agent error\b|VM \d+ (?:is )?not running"
    r"|CT \d+ not running|container ['\"]?\d+['\"]? (?:is )?not running"
    r"|Configuration file '[^'\n]*/(?:qemu-server|lxc)/\d+\.conf' does not exist)", re.I)
#: a command that is ONE `qm guest exec` and nothing after it, so its whole answer is the agent's JSON envelope
_LONE_GUEST_EXEC_RE = re.compile(r"\s*qm\s+guest\s+exec\s+\d+\s+--\s[^|;&]*", re.S)


def _mask_quoted(s: str) -> str:
    r"""§17.3272 — every quoted span of ``s`` as ``''``: what ``re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", "''", s)``
    returned, in one pass. The regex restarted at every ``"`` and rescanned to the end each time a
    double-quoted span never closed (``"\"\"\"…``: quadratic, 10 s on 50 kB). A ``"`` that a failed scan
    stepped over as an escape fails the same way, so the scan's stop point bounds the next try."""
    out: list[str] = []
    i, n, dead = 0, len(s), 0
    while i < n:
        c = s[i]
        if c == "'":
            j = s.find("'", i + 1)
            if j >= 0:
                out.append("''")
                i = j + 1
                continue
        elif c == '"' and i >= dead:
            j = i + 1
            while j < n and s[j] != '"':
                if s[j] == "\\":
                    if j + 1 == n or s[j + 1] == "\n":   # `\\.` does not step over a newline
                        break
                    j += 1
                j += 1
            if j < n and s[j] == '"':
                out.append("''")
                i = j + 1
                continue
            dead = j
        out.append(c)
        i += 1
    return "".join(out)


def guest_did_not_answer(command: str, out: str) -> str:
    """§17.2057 — why an in-guest read never reached the guest, or ``''`` when the guest answered.

    `qm guest exec` answers with a JSON envelope (`{"exitcode", "out-data", …}`) whenever the agent ran the command;
    any other text from a lone `qm guest exec` is `qm` speaking, not the guest. `pct exec`'s own refusals (a stopped
    or absent container) are matched by their words at the head of the output. Quoted arguments are masked first so
    a `sh -c '… | …'` inside the guest is still a lone exec."""
    text = str(out or "")
    m = _GUEST_CHANNEL_DOWN_RE.match(text)
    if m and re.search(r"(?<![\w./-])(?:qm\s+guest\s+exec|pct\s+exec)\s+\d+", command or ""):
        return "the guest did not answer: " + text.strip().split("\n", 1)[0][:120]
    masked = _mask_quoted(str(command or ""))
    if _LONE_GUEST_EXEC_RE.fullmatch(masked):
        try:
            d = json.loads(text)
        except (ValueError, TypeError):
            d = None
        if not (isinstance(d, dict) and ("out-data" in d or "exitcode" in d or "exited" in d)):
            return "the guest agent did not answer: " + (text.strip().split("\n", 1)[0][:120] or "(no output)")
    return ""


def unwrap_guest_exec(command: str, out: str) -> str:
    """§17.1304 — `qm guest exec` answers JSON (`{"exitcode", "exited", "out-data",
    "err-data"}`); the judge, the operator and the already-met read want the
    GUEST's text. Live, the §17.1302 judge read `{"exitcode" : 0, … "out-data" :
    "NAME SIZE…"}` for an `lsblk` and said unknown. Anything that is not that
    envelope comes back untouched; a non-zero guest exit code is kept visible."""
    if not _GUEST_EXEC_RE.search(command or ""):
        return out
    try:
        d = json.loads(out or "")
    except (ValueError, TypeError):
        return out
    if not isinstance(d, dict) or ("out-data" not in d and "exitcode" not in d):
        return out
    text = str(d.get("out-data") or "")
    err = str(d.get("err-data") or "")
    if err:
        text = (text.rstrip("\n") + "\n" + err) if text else err
    code = d.get("exitcode")
    if code not in (None, 0):
        text = text.rstrip("\n") + f"\n(guest exit code {code})"
    return text


def _plain_output(res) -> str:
    """The runner returns one string; the MCP client prefers the structured
    envelope (``{"result": "…"}``) when the server emits one. The paste must
    be the shell output itself, not a JSON wrapper around it."""
    st = getattr(res, "structured", None)
    if isinstance(st, dict) and isinstance(st.get("result"), str):
        return st["result"]
    return res.text or ""


def transcript_record(executed: list[dict], pasted: str) -> str:
    """What goes into the transcript as the operator turn: the marker, the
    commands, and the output — the same thing a paste would have been."""
    ran = [e for e in executed if e.get("ran", True)]
    head = f"{MARKER} the state check ran {len(ran)} read-only probe(s) through your local runner:\n"
    cmds = "\n".join(f"  {e['id']}: {e['command']}" for e in ran)
    # §17.1204 — a probe that produced no evidence is left out of the output
    # above on purpose, so it is judged "unknown" rather than ruled on from a
    # refusal. Left out silently it would look like it had simply passed, so it
    # is named here with the reason and the runner's own words.
    blocked = [e for e in executed if not e.get("ran", True)]
    tail = ""
    if blocked:
        # The TAIL of the output, not the head: the privilege note is ~250
        # characters of fixed boilerplate and the line that says what actually
        # happened (`Unable to load access control list`) comes after it.
        tail = ("\n\nThese could not be checked through the runner, so they stay unknown:\n"
                + "\n".join(f"  {e['id']}: {e['command']} — {e.get('why') or 'it did not run'}"
                            f"{chr(10) + '    ' + (e.get('output') or '')[-200:] if e.get('output') else ''}"
                            for e in blocked))
    return head + cmds + "\n\n" + pasted + tail
