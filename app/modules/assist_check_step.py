"""§17.2194 — a CHECK step reports what is broken; the repair is its own step.

Measured (session 613dd1df, T37 "Validate entire build", 2026-09-11..17): once
the checks failed, the fix prompt's root-cause rule (§17.734 — "THAT is the
problem to solve, not the nominal step") turned the check into the repair site
for everything it found. The operator rewrote the Caddyfile about six times and
restarted containers 111/120 three times inside T37, and the verifier then
refused that very work as "config edits, which the step explicitly forbids".
One engine, two rules, pointing opposite ways.

Both ends now agree:

  * the FIX for a check step diagnoses with read-only commands and puts each
    repair under `## Needs its own step`, so "add a step for this" inserts the
    repairs BEFORE the check (the existing §17.736/§17.911 path, which reopens
    the check to run again afterwards, with its proven goals kept — §17.2193);
  * a fix draft that still tells the operator to change the system is caught
    here deterministically (`writes_outside_proposal`) and regenerated once;
  * the VERIFIER judges a check step on the checks shown, and never refuses a
    paste because the operator also changed something.

A check step is one whose TITLE opens with a checking verb. Measured on the
1,293 live step titles: 252 match, none with a change verb joined on ("verify
and fix …" is excluded). §17.1474's whole-system pattern is NOT reused: its
"every guest" clause matches "Proxmox firewall: enforce the security groups on
every guest", which is a change.
"""
from __future__ import annotations

import re

_CHECK_TITLE_RE = re.compile(
    r"^\s*(?:[A-Za-z]+\s+\d{2,5}\s*:\s*|the\s+)?(?:re-?)?"
    r"(?:validate|verify|check|test|confirm|prove|audit|smoke-test)\b", re.I)
#: a change verb JOINED on to the check ("Verify X and fix Y") makes it a repair step too
_JOINED_CHANGE_RE = re.compile(
    r"(?:\band\b|\bthen\b|&|,|;|\+|/)\s*(?:re-?)?(?:add|set|point|enable|disable|create|write|mount|configure|"
    r"install|reinstall|restart|stop|start|remove|delete|give|move|rename|import|register|connect|wire|apply|"
    r"update|upgrade|rebuild|expand|resize|attach|detach|grow|implement|build|forward|fix|repair|refresh|put|"
    r"make|correct|deploy|enroll|reserve|open)\b", re.I)

FIX_RULE = """Check-step rule (§17.2194) — THIS STEP IS A CHECK. It reports what works and what is broken; it does not repair. This rule REPLACES the root-cause rule above for this step:
- Diagnose with commands that only READ (status, list, show, cat, curl, ss, getent, journalctl …). Never give a command that changes the system here — no edits, restarts, starts, installs or rewrites, not even a "quick" one.
- For each broken thing the check found, add a `## Needs its own step` section naming the repair as a proper step, one line each (e.g. "Get the Caddy container a TLS certificate"), and tell the operator to reply **"add a step for this"**: the engine puts the repairs BEFORE this check, walks them through, and then comes back here to re-run only the checks that have not passed yet.
- If what failed is outside the operator's control (an ISP router, a provider's app), say so plainly in ## Diagnosis and name it as a repair step too; do not loop on it here."""

VERIFY_RULE = (
    "This step is a CHECK (§17.2194): judge only whether the checks it asks for are SHOWN passing in the "
    "paste. Changes the operator also made are neither a reason to refuse the paste nor proof on their own — "
    "never answer 'config edits are not allowed'; judge the checks that are shown.")

REGEN_DIRECTIVE = (
    "THIS STEP IS A CHECK and your previous draft told the operator to change the system here:\n{cmds}\n"
    "Rewrite it: keep only commands that READ, and move every repair into a `## Needs its own step` section "
    "(one line per repair) with the instruction to reply \"add a step for this\".")


def is_check_step(title: str) -> bool:
    t = (title or "").strip()
    return bool(_CHECK_TITLE_RE.match(t)) and not _JOINED_CHANGE_RE.search(t)


def _without_proposal(text: str) -> str:
    """The draft minus its `## Needs its own step` section: commands written THERE describe the repair
    step the operator is invited to add, which is exactly where they belong."""
    return re.sub(r"(?ims)^#+\s*needs its own step\b.*?(?=^#+\s|\Z)", "", text or "")


#: `<ID>`, `<service>` — a placeholder the operator fills in, which the shell AST reads as a redirect
_PLACEHOLDER_RE = re.compile(r"<[A-Za-z][A-Za-z0-9 _.:/-]{0,40}>")
#: output thrown away or merged, which changes nothing on disk
_DISCARD_RE = re.compile(r"\s*(?:\d|&)?>>?\s*(?:/dev/null|/dev/stderr|/dev/stdout|&\d)\b")


#: `wget` that prints to stdout or only probes saves nothing — it reads, like curl
_WGET_READ_RE = re.compile(r"\bwget\b(?=[^|;&\n]*(?:\s-q?O\s?-(?=\s|$)|--spider\b|--output-document=-(?=\s|$)))")


def _for_ast(cmd: str) -> str:
    c = _PLACEHOLDER_RE.sub("PLACEHOLDER", cmd or "")
    return _WGET_READ_RE.sub("curl", _DISCARD_RE.sub(" ", c))


#: what the shared write classifier does not list but a check must not do: a program told to start/stop/
#: restart/reload/enable/disable (`pve-firewall stop`, `service caddy restart`), and starting or killing a
#: process (`systemd-run … node server.js`, `nohup …`). Measured on T37: two of its read-only-looking
#: fixes were exactly these.
_PROCESS_CHANGE_RE = re.compile(
    r"(?:^|[;&|(]\s*|--\s+|\bsudo\s+)(?:"
    r"(?!(?:grep|egrep|echo|printf|man|journalctl|cat|less|head|tail|awk|sed)\b)[\w.-]+\s+(?:start|stop|restart|reload|enable|disable)\b"
    r"|(?:systemd-run|nohup|kill|pkill|killall|reboot|shutdown|poweroff)\b)")


def writes_outside_proposal(text: str) -> list[str]:
    """The fenced commands in a fix draft that DEFINITELY change something (``command_writes`` is True),
    outside the proposal section. A command the AST cannot parse is no evidence (§17.1165)."""
    from app.modules.step_classify import command_writes, forbidden_for, step_commands
    out: list[str] = []
    for cmd, sentence in step_commands(_without_proposal(text)):
        if sentence and forbidden_for(sentence, cmd):
            continue
        try:
            w = command_writes(_for_ast(cmd))
        except Exception:
            w = None
        if not w and _PROCESS_CHANGE_RE.search(_PLACEHOLDER_RE.sub("PLACEHOLDER", cmd)):
            w = True
        if w and cmd not in out:
            out.append(cmd)
    return out
