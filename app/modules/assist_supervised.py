"""§17.1185 — the supervised write channel: the engine runs a step's commands
on the operator's machine, one approved block at a time.

The founding rule stands — the engine has no way to touch the operator's
machine — with ONE fenced exception that the operator opens on purpose, per
machine, at install time. The local runner (`scripts/local_runner_mcp.py`)
installed with ``--write-allow "apt-get install" "pct set" …`` exposes
``run_supervised``; this module is the engine's half:

* **the operator approves the block** — ``POST /assist/{sid}/run`` is the
  approval: an authenticated call naming the exact block text; nothing runs
  from a model reply on its own;
* **the engine gates first** — the same catastrophic denylist and allow-list
  match the runner applies (byte-equal helpers, pinned by
  tests/test_local_runner.py), so a refusal is known BEFORE anything is sent
  and shown as a refusal, never filed as output;
* **every command is signed** — an approval ``{id, nonce, exp, sig}`` over the
  exact bytes, keyed by a derivation of the shared token (no second secret to
  distribute), short-lived, single-use on the runner;
* **the record is the transcript** — the output lands as an operator turn
  marked ``[local-runner]`` exactly as a paste would, so the verifier, the
  ledger and the fix loop see it unchanged, and re-enters the turn loop.

Auto mode (§17.1183's hands-on steps) is NOT wired here yet: this is the
channel and its first consumer, the walkthrough.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import shlex
import secrets
import time
from typing import Any, Optional

from app.modules.redaction import redact_secrets as _redact_secrets

logger = logging.getLogger("scaffold")


#: §17.1244 — how long the runner may spend on ONE approved command. The
#: engine's own ceiling (`settings.mcp_call_timeout`) must be at least this,
#: or it abandons a write it is still allowing the runner to perform.
RUN_COMMAND_TIMEOUT_S = 180

MARK = "[local-runner]"
WRITE_TOOL = "run_supervised"
POLICY_TOOL = "write_policy"
APPROVAL_TTL = 600
MAX_BLOCK_COMMANDS = 24

# ---------------------------------------------------------------------------
# Byte-equal with scripts/local_runner_mcp.py (tests/test_local_runner.py).
# ---------------------------------------------------------------------------

_SUDO_RE = re.compile(r"^\s*sudo\s+(?:-[A-Za-z]+\s+)*")

_CATASTROPHIC = (
    (re.compile(r"(?:^|\s)rm\s+(?:-[a-qs-zA-QS-Z]*[rR][a-zA-Z]*\s+)+(?:--no-preserve-root\s+)?(?:/|/\*|/(?:etc|boot|usr|bin|sbin|lib|lib64|var|home|root|dev|proc|sys|opt|srv)(?:/\*)?)(?:\s|$)"), "recursive delete of a system directory"),
    (re.compile(r"(?:^|\s)(?:mkfs(?:\.\w+)?|wipefs|blkdiscard|sgdisk|sfdisk|parted|fdisk)\s"), "disk or filesystem destroyer"),
    (re.compile(r"(?:^|\s)dd\s.*\bof=/dev/(?!null|zero)"), "dd onto a device"),
    (re.compile(r">\s*/dev/(?:sd|nvme|vd|hd|mapper|md)"), "redirect onto a device"),
    (re.compile(r":\(\)\s*\{"), "fork bomb"),
    # §17.1189 — "host power" must not swallow GUEST power. `pct reboot 111` /
    # `qm reboot 106` cycle one container or VM and are ordinary build steps,
    # while `qm start`/`pct start`/`qm stop` were never on this list at all —
    # so the denylist refused the middle of a lifecycle it otherwise allows.
    # Measured on the real plan: 1 of 21 pending hands-on steps lost this way.
    # The power words still bite as a command HEAD (bare, or through sudo).
    (re.compile(r"(?:^|[;&|]\s*)(?:sudo\s+(?:-[A-Za-z]+\s+)*)?(?:shutdown|poweroff|halt|reboot|init\s+[06]|systemctl\s+(?:poweroff|halt|reboot|kexec))(?:\s|$)"), "host power — do that by hand"),
    (re.compile(r"(?:^|\s)(?:iptables|ip6tables|nft)\s+(?:-F|--flush|flush\s+ruleset)"), "firewall flush"),
    (re.compile(r"(?:^|\s)(?:systemctl\s+(?:stop|disable|mask)\s+local-runner-mcp|userdel\s+(?:-r\s+)?scaffold-runner|rm\s.*scaffold-runner)"), "the runner's own service"),
    (re.compile(r"(?:^|\s)(?:chmod|chown)\s+-[a-zA-Z]*R[a-zA-Z]*\s+\S+\s+/(?:\s|$)"), "recursive mode/owner change of /"),
)


#: §17.2330 — the same floor judged per command on its argv: `rm -rf /;`, `bash -c 'rm -rf /'`, `rm -rf /etc/`,
#: `sudo rm -r -f /var/*`, `rm -rf "/"` and `echo y|mkfs.ext4 /dev/sdb` all slipped the flat-line regexes above.
_CATASTROPHIC_DIRS = frozenset({"/", "/etc", "/boot", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/var", "/home",
                                "/root", "/dev", "/proc", "/sys", "/opt", "/srv"})
_DISK_DESTROYERS = frozenset({"wipefs", "blkdiscard", "sgdisk", "sfdisk", "parted", "fdisk"})
_CATASTROPHIC_PEEL = {"sudo": "ugpCDhRTU", "doas": "uC", "env": "uCS", "nohup": "", "nice": "n", "ionice": "cnp",
                      "stdbuf": "ioe", "timeout": "sk", "setsid": "", "command": "", "exec": "a", "time": "fo",
                      "xargs": "ILndaEsP"}


def _catastrophic_argv(argv: list, depth: int = 0) -> str:
    """The floor's reason for ONE simple command (wrappers peeled, `sh -c` scripts recursed), or ''."""
    import posixpath
    while argv:
        head = argv[0].rsplit("/", 1)[-1]
        if head not in _CATASTROPHIC_PEEL:
            break
        valued, i = _CATASTROPHIC_PEEL[head], 1
        while i < len(argv) and (argv[i].startswith("-") or (head == "env" and "=" in argv[i])):
            i += 2 if (argv[i].startswith("-") and len(argv[i]) == 2 and argv[i][1] in valued) else 1
        if head == "timeout" and i < len(argv):
            i += 1
        argv = argv[i:]
    if not argv:
        return ""
    head = argv[0].rsplit("/", 1)[-1]
    args = argv[1:]
    if head in ("sh", "bash", "dash", "zsh", "ksh", "ash") and depth < 3:
        for k, a in enumerate(args):
            if re.match(r"^-[A-Za-z]*c$", a) and k + 1 < len(args):
                return catastrophic(args[k + 1], _depth=depth + 1)
        return ""
    flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
    longs = [a for a in args if a.startswith("--")]
    operands = [a for a in args if not a.startswith("-")]

    def system_dir(p: str) -> bool:
        if not p.startswith("/"):
            return False
        while p.endswith(("/*", "/.")):
            p = p[:-2]
        return posixpath.normpath(p or "/") in _CATASTROPHIC_DIRS

    if head == "rm" and ("r" in flags.lower() or "--recursive" in longs) and any(system_dir(o) for o in operands):
        return "recursive delete of a system directory"
    if head.startswith("mkfs") or head in _DISK_DESTROYERS:
        return "disk or filesystem destroyer"
    if head == "dd" and any(re.match(r"^of=/dev/(?!null$|zero$)", a) for a in args):
        return "dd onto a device"
    if head in ("shutdown", "poweroff", "halt", "reboot") or (head == "init" and operands[:1] in (["0"], ["6"])) or (
            head == "systemctl" and operands[:1] and operands[0] in ("poweroff", "halt", "reboot", "kexec")):
        return "host power — do that by hand"
    if head in ("iptables", "ip6tables") and ("F" in flags or "--flush" in longs):
        return "firewall flush"
    if head == "nft" and operands[:2] == ["flush", "ruleset"]:
        return "firewall flush"
    if (head == "systemctl" and operands[:1] and operands[0] in ("stop", "disable", "mask")
            and any(o.startswith("local-runner-mcp") for o in operands[1:])) or (
            head == "userdel" and "scaffold-runner" in operands) or (
            head == "rm" and any("scaffold-runner" in o for o in operands)):
        return "the runner's own service"
    if head in ("chmod", "chown") and ("R" in flags or "--recursive" in longs) and any(
            posixpath.normpath(o) == "/" for o in operands if o.startswith("/")):
        return "recursive mode/owner change of /"
    return ""


def catastrophic(cmd: str, _depth: int = 0) -> str:
    """The reason this command is refused even with an approval, or ''.

    §17.2330 — the flat-line patterns run first (fork bomb, a redirect onto a device), then every command of the
    line is judged on its own argv (`_catastrophic_argv`). A segment that cannot be split is judged flat only."""
    flat = " ".join((cmd or "").split())
    for rx, why in _CATASTROPHIC:
        if rx.search(flat):
            return why
    for seg in split_segments(cmd or ""):
        try:
            argv = shlex.split(seg)
        except ValueError:
            continue
        why = _catastrophic_argv(argv, _depth)
        if why:
            return why
    return ""


#: §17.1199 — the operator's alternative to enumerating commands. With this on
#: the list, any command that is not on the catastrophic denylist may run —
#: still only inside a block the operator approved, still signed per command,
#: still single-use. The trust boundary becomes the MACHINE and the APPROVAL,
#: which is how Ansible (`become`), Jenkins agents and self-hosted runners all
#: work, instead of a whitelist that can only be discovered by failing.
ANY = "ANY"


def write_allowed(cmd: str, allow: list[str], judge_read=None) -> tuple[bool, str]:
    """``(ok, why)`` for the supervised channel. Every segment is either
    read-only (per the read gate) or, once a leading ``sudo`` is stripped,
    a whole-token prefix match of one ``--write-allow`` entry (an entry ending
    in ``/`` matches any path under it). Redirects and substitutions are
    refused here (write files with ``tee``); an empty allow-list refuses
    everything.

    §17.1199 — the single entry ``ANY`` means the operator has said this
    machine trusts what they approve: everything but the catastrophic denylist
    passes, shape rules included. The shape rules exist to make PREFIX MATCHING
    sound — a `$(…)` can hide a command from a prefix — and there is no prefix
    to match here; the operator reads the literal text and presses the button,
    which is the same thing they were doing by hand.
    """
    judge_read = judge_read or read_only
    prefixes = [p.strip() for p in (allow or []) if p and p.strip()]
    if not prefixes:
        return False, "no --write-allow list on this runner"
    if not (cmd or "").strip():
        return False, "empty"
    if ANY in prefixes:
        return True, ""
    if "<<" in cmd or "$(" in cmd or "`" in cmd:
        return False, "substitution/heredoc"
    masked = mask_quoted(cmd)
    if re.search(r"(?<![<>])>(?!\s*/dev/null|&\d)", masked) or ">>" in masked:
        return False, "redirect — write the file with tee"
    for segment in split_segments(cmd):
        seg = segment.strip()
        if not seg:
            continue
        if judge_read(seg)[0]:
            continue
        bare = _SUDO_RE.sub("", seg, count=1).strip()
        if not any(bare == p or bare.startswith(p + " ") or (p.endswith("/") and bare.startswith(p)) for p in prefixes):
            return False, f"not on the write-allow list: {bare[:60]}"
    return True, ""


def approval_key(token: str) -> bytes:
    """The signing key for approvals: derived from the shared token, so the
    channel needs no second secret. Same derivation in the engine."""
    import hashlib
    return hmac.new((token or "").encode(), b"scaffold-runner supervised writes v1", hashlib.sha256).digest()


def approval_message(approval_id: str, nonce: str, exp: int, command: str) -> bytes:
    return f"{approval_id}\n{nonce}\n{exp}\n{command}".encode()


#: §17.1271 — the MCP tool that puts a FILE on the machine, and the name of the
#: verb inside the signed message. Byte-equal to the runner's copy (a parity test
#: compares the sources), because both ends must derive the same bytes or every
#: write is refused.
WRITE_FILE_TOOL = "write_file"
WRITE_FILE_VERB = "write_file"


def write_file_message(path: str, content: str) -> str:
    """The one-line canonical form of "write exactly these bytes to this path"."""
    import hashlib
    digest = hashlib.sha256((content or "").encode()).hexdigest()
    return f"{WRITE_FILE_VERB} {path} sha256:{digest}"



# ---------------------------------------------------------------------------
# Engine-side adapters onto the state-check gate (the runner has its own copies).
# ---------------------------------------------------------------------------

def read_only(cmd: str) -> tuple[bool, str]:
    from app.modules.assist_state_check import read_only_command
    ok = bool(read_only_command(cmd))
    return ok, "" if ok else "not read-only"


def split_segments(cmd: str) -> list[str]:
    """§17.1151 — split on `||`, `&&`, `;`, `|` OUTSIDE quotes. The naive split
    broke `grep -E 'net0|hostpci'` into an unbalanced quote → "unparsable"
    (live, three refusals in a row on the operator's step).

    §17.2314 — and on EVERY other list operator the shell honours: a lone `&` (background, then the next command)
    and an unquoted newline. `cat /etc/hosts & rm -rf /x` and `cat x<LF>touch y` were judged as ONE `cat` here and
    then run by /bin/sh as two commands. `>&2`, `2>&1`, `&>/dev/null` and `|&` are redirections, not operators."""
    out: list[str] = []
    buf: list[str] = []
    q: str | None = None
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if q:
            buf.append(ch)
            if ch == "\\" and q == '"' and i + 1 < len(cmd):
                buf.append(cmd[i + 1]); i += 2; continue
            if ch == q:
                q = None
        elif ch in ("'", '"'):
            q = ch; buf.append(ch)
        elif ch == "\\" and i + 1 < len(cmd):
            buf.append(ch); buf.append(cmd[i + 1]); i += 2; continue
        elif cmd.startswith(("||", "&&"), i):
            out.append("".join(buf)); buf = []; i += 2; continue
        elif ch in (";", "|", "\n") or (ch == "&" and cmd[i - 1:i] not in (">", "<") and cmd[i + 1:i + 2] != ">"):
            out.append("".join(buf)); buf = []
        else:
            buf.append(ch)
        i += 1
    out.append("".join(buf))
    return [o for o in out if o.strip()]


def guarded_write(cmd: str) -> str:
    """§17.1629 — the read-only guard of a `<read> && <write>` line (one top-level `&&`, no other
    operator after it), or ''. Its non-zero exit means "not needed", not "failed"."""
    masked = mask_quoted(cmd or "")
    at = masked.find("&&")
    if at < 0 or "&&" in masked[at + 2:] or re.search(r"\|\||;", masked[at + 2:]) or len(masked) != len(cmd):
        return ""
    guard, write = cmd[:at].strip(), cmd[at + 2:].strip()
    if not guard or not write or not read_only(guard)[0] or read_only(write)[0]:
        return ""
    return guard


def mask_quoted(cmd: str) -> str:
    """The command with the INSIDE of quoted strings blanked — so a `>` in a
    quoted regex (`grep -o "<Name>[^<]*</Name>"`, live: refused as 'redirect')
    or a `|` in a quoted pattern is not read as shell syntax."""
    out: list[str] = []
    q: str | None = None
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if q:
            if ch == "\\" and q == '"' and i + 1 < len(cmd):
                out.append("  "); i += 2; continue
            if ch == q:
                q = None; out.append(ch)
            else:
                out.append(" ")
        elif ch in ("'", '"'):
            q = ch; out.append(ch)
        elif ch == "\\" and i + 1 < len(cmd):
            out.append("  "); i += 2; continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


# ---------------------------------------------------------------------------
# The channel.
# ---------------------------------------------------------------------------

_APPROVAL_SALT = b"scaffold-runner-approvals-v2"


def _approval_signing_key(token: str):
    """§17.2324 — the engine's Ed25519 key for ONE runner: HKDF of the engine's own secret (SCAFFOLD_SECRET_KEY, else
    the API key) with the runner token as context. Deterministic, so nothing new is stored; the runner receives only
    the PUBLIC half (`--approval-pubkey`), so the transport token — which a read could once print — mints nothing.
    None when the engine has no secret to derive from."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from app.utils.secrets import _derivation_secret
    secret = _derivation_secret()
    if not secret or not token:
        return None
    seed = HKDF(algorithm=hashes.SHA256(), length=32, salt=_APPROVAL_SALT,
                info=token.encode()).derive(secret.encode())
    return Ed25519PrivateKey.from_private_bytes(seed)


def approval_public_key(token: str) -> str:
    """The hex public key a runner installed for ``token`` verifies approvals with ('' when none can be derived)."""
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    key = _approval_signing_key(token)
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex() if key else ""


def mint_approval(command: str, token: str, *, ttl: int = APPROVAL_TTL, now: Optional[int] = None) -> dict:
    """A single-use, short-lived approval of these exact bytes.

    §17.2324 — carries BOTH signatures: ``sig2`` (Ed25519, what a runner installed with ``--approval-pubkey``
    verifies) and the legacy token HMAC ``sig`` (what a runner installed before helper v27 verifies)."""
    now = int(time.time()) if now is None else now
    aid, nonce, exp = secrets.token_hex(6), secrets.token_hex(12), now + int(ttl)
    message = approval_message(aid, nonce, exp, command)
    sig = hmac.new(approval_key(token), message, hashlib.sha256).hexdigest()
    out = {"id": aid, "nonce": nonce, "exp": exp, "sig": sig}
    key = _approval_signing_key(token)
    if key is not None:
        out["sig2"] = key.sign(message).hex()
    return out


def runner_token(spec) -> str:
    headers = getattr(spec, "headers", None) or {}
    return str(headers.get("X-Runner-Token") or "") if isinstance(headers, dict) else ""


_POLICY_TTL = 300.0
_policy_cache: dict[str, tuple[float, Optional[dict]]] = {}
#: §17.1204 — everything the runner reports about its OWN setup, kept apart from
#: `_policy_cache`. That one holds the write-channel verdict, whose None means
#: "no writes allowed"; this one's None means "the runner could not be asked".
#: Rebuilding an install line needs those two apart — see `runner_setup`.
_setup_cache: dict[str, tuple[float, Optional[dict]]] = {}
#: §17.2014 — why the newest probe of a runner FAILED, kept apart from `_policy_cache`, whose None cannot say whether
#: the runner answered "no writes" or never answered at all. Cleared by the next probe that is answered.
_policy_error: dict[str, str] = {}
#: §17.2015 — when `supervised_runs.channel_state` last found a runner down after waiting for it (monotonic seconds).
#: Cleared, like `_policy_error`, by the next probe that is answered.
_down_at: dict[str, float] = {}
#: §17.2015 — for this long after `channel_state` found a runner down after waiting, it is probed fresh ONCE without
#: waiting again: every held step used to ask, and 11s of patience per step, while the host is off, adds up to minutes.
DOWN_WINDOW = 120.0
#: §17.2016/2017 — inside that window `write_policy` first tries the runner's port, bounded by this, before any MCP
#: session: a host that drops packets instead of refusing them otherwise holds the caller for the 10s connect timeout.
DOWN_CONNECT_SECONDS = 2.0


def clear_policy_cache(name: Optional[str] = None) -> None:
    if name is None:
        _policy_cache.clear()
        _setup_cache.clear()
        _policy_error.clear()
        _down_at.clear()
        _refreshing.clear()
    else:
        _policy_cache.pop(name, None)
        _setup_cache.pop(name, None)
        _policy_error.pop(name, None)
        _down_at.pop(name, None)
        _refreshing.pop(name, None)


def policy_failure(spec) -> Optional[str]:
    """§17.2014 — what the newest probe of this runner failed with, or None when it was answered."""
    return _policy_error.get(getattr(spec, "name", "") or "")


def mark_down(spec) -> None:
    """§17.2015 — the runner was probed fresh, waited for, and still did not answer."""
    _down_at[getattr(spec, "name", "") or ""] = time.monotonic()


async def port_answers(spec, seconds: float) -> Optional[bool]:
    """§17.2016 — whether the runner's HTTP endpoint accepts a TCP connection within ``seconds``. None when there is
    no such port to try (a stdio runner, an endpoint without a host): the caller then probes the usual way."""
    import asyncio
    from urllib.parse import urlsplit
    if getattr(spec, "transport", "streamable_http") == "stdio":
        return None
    try:
        u = urlsplit(str(getattr(spec, "endpoint", "") or ""))
        host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return None
    if not host:
        return None
    try:
        _r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=seconds)
    except (OSError, asyncio.TimeoutError):
        return False
    w.close()
    try:
        await w.wait_closed()
    except OSError:
        pass
    return True


#: §17.2018 — the background refresh per runner, so concurrent callers start one probe, not one each.
_refreshing: dict[str, Any] = {}


def _refresh_in_background(spec) -> None:
    import asyncio
    name = getattr(spec, "name", "") or ""
    task = _refreshing.get(name)
    if task is not None and not task.done():
        return

    async def _run() -> None:
        try:
            await write_policy(spec, use_cache=False)
        except Exception as exc:                             # write_policy swallows its own; this is the backstop
            logger.warning("supervised_policy_refresh_failed runner=%s err=%r", name, exc)
        finally:
            _refreshing.pop(name, None)
    _refreshing[name] = asyncio.get_running_loop().create_task(_run())


def down_within(spec, seconds: float) -> bool:
    """§17.2015 — whether the runner was found down after waiting, within the last ``seconds``, and has not answered
    a probe since."""
    at = _down_at.get(getattr(spec, "name", "") or "")
    return at is not None and time.monotonic() - at < seconds


def cached_policy(spec) -> tuple[bool, Optional[dict]]:
    """``(known, policy)`` from the cache alone — never calls out. Recipe
    detection reads this (detectors must not touch the operator's machines)."""
    hit = _policy_cache.get(getattr(spec, "name", "") or "")
    if hit and hit[0] > time.monotonic():
        return True, hit[1]
    return False, None


def cached_setup(spec) -> tuple[bool, Optional[dict]]:
    """§17.1204 — ``(known, setup)`` from the cache alone, never calling out.
    The connection page builds install lines and is documented as cheap, but
    those lines REPLACE the service: it needs what the runner holds without
    paying for a round trip to find out."""
    hit = _setup_cache.get(getattr(spec, "name", "") or "")
    if hit and hit[0] > time.monotonic():
        return True, hit[1]
    return False, None


_SECRET_REF_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


async def write_policy(spec, *, use_cache: bool = True, port_first: bool = False) -> Optional[dict]:
    """``{allow, sudo, helper, secrets}`` when the runner exposes the supervised
    channel with a non-empty allow-list; None when it does not (an older
    helper, or one installed without ``--write-allow``). Cached per runner
    for a few minutes: the assist view asks on every mount."""
    from app.modules import mcp_client
    name = getattr(spec, "name", "") or ""
    if use_cache:
        known, pol = cached_policy(spec)
        if known:
            return pol
        # §17.2018 — a runner found down whose cached failure expired: the caller (a held step's `channel()`, a page)
        # gets that failure at once and ONE background probe refreshes it; a runner that is back is read open as soon
        # as that probe answers, and no step waits on a host that is off.
        if down_within(spec, DOWN_WINDOW) and name in _policy_error:
            _refresh_in_background(spec)
            return None
    # §17.2017 — a runner `channel_state` found down: its port is tried, bounded, before an MCP session (whose connect
    # waits 10s on a host that drops packets) -- every caller that misses the cache, not only `channel_state`.
    # §17.2019 — and a first outage too when the caller asks (`port_first`): the start of a job no longer waits.
    if (port_first or down_within(spec, DOWN_WINDOW)) and await port_answers(spec, DOWN_CONNECT_SECONDS) is False:
        _policy_cache[name] = (time.monotonic() + 60.0, None)
        _policy_error.setdefault(name, f"its port did not accept a connection within {DOWN_CONNECT_SECONDS:g}s")
        mark_down(spec)                    # §17.2018 — still down: held steps no longer renew it via `channel_state`
        return None
    try:
        names = {t.get("name") for t in await mcp_client.list_tools(spec, use_cache=use_cache)}
        _policy_error.pop(name, None)
        _down_at.pop(name, None)
        if WRITE_TOOL not in names or POLICY_TOOL not in names:
            return None
        # §17.1271 — whether this runner can be handed a FILE. An older helper
        # cannot, and the drafter must not then be told to use a notation the
        # machine will refuse, so the capability travels with the policy rather
        # than being assumed from the write channel being on.
        can_write_files = WRITE_FILE_TOOL in names
        res = await mcp_client.call_tool(spec, POLICY_TOOL, {})
        raw = res.text or ""
        st = getattr(res, "structured", None)
        if isinstance(st, dict) and isinstance(st.get("result"), str):
            raw = st["result"]
        pol = json.loads(raw)
        if not isinstance(pol, dict):
            # §17.1496 — a reply that parses but is not an object (a list, a string,
            # null) used to raise TypeError OUTSIDE this try at `pol[...] = ...`:
            # uncached, so every mount of the policy 500'd until the runner changed.
            raise ValueError(f"policy reply is {type(pol).__name__}, not an object")
    except Exception as exc:
        logger.warning("supervised_policy_unavailable runner=%s err=%r", getattr(spec, "name", "?"), exc)
        _policy_error[name] = str(exc)[:200] or type(exc).__name__
        if down_within(spec, DOWN_WINDOW):
            mark_down(spec)                # §17.2018 — a failure while known down keeps it known down
        _policy_cache[name] = (time.monotonic() + 60.0, None)
        _setup_cache[name] = (time.monotonic() + 60.0, None)
        return None
    pol["can_write_files"] = can_write_files
    allow = [str(a) for a in (pol.get("allow") or []) if str(a).strip()]
    # §17.1191 — the NAMES the runner can resolve (`$NAME` in a command), never
    # their values. An older helper does not report the field; [] then means
    # "this runner holds no secrets", which is the safe reading.
    secrets = sorted({str(n) for n in (pol.get("secrets") or []) if _SECRET_REF_NAME.match(str(n))})
    # §17.1204 — the whole of what `--install` would REPLACE, recorded before the
    # write-channel view narrows it. The two fields below are exactly the grants
    # the repair line used to drop: they were parsed nowhere, so helper v17
    # reporting them bought nothing. `None` (not `[]`) for a helper that does not
    # report the field at all — "it did not say" is not "it has none".
    _setup_cache[name] = (time.monotonic() + _POLICY_TTL, {
        "allow": allow, "sudo": bool(pol.get("sudo")), "helper": str(pol.get("helper") or ""),
        "secrets": secrets,
        "sudo_allow": ([str(a) for a in pol["sudo_allow"] if str(a).strip()]
                       if isinstance(pol.get("sudo_allow"), list) else None),
        "secrets_file": (str(pol["secrets_file"]) if pol.get("secrets_file") else None),
        "can_write_files": can_write_files,          # §17.1273
    })
    # §17.1273 — `can_write_files` is set on `pol` above and this dict is what
    # CALLERS get, so leaving it out killed the whole §17.1271 path silently:
    # `draft_runbook` never added the file notation to the prompt and `frame_run`
    # never parsed a file section, on a runner that had the tool. The same defect
    # as §17.1266 — a value declared in one place and never carried to the
    # surface that reads it — and the test for it asserted the ASSIGNMENT rather
    # than the returned dict, which is no test at all.
    out = ({"allow": allow, "sudo": bool(pol.get("sudo")), "helper": str(pol.get("helper") or ""),
            "secrets": secrets, "can_write_files": can_write_files} if allow else None)
    _policy_cache[name] = (time.monotonic() + _POLICY_TTL, out)
    return out


async def runner_setup(spec, *, use_cache: bool = True) -> Optional[dict]:
    """§17.1204 — every grant ``--install`` would REPLACE, as the runner reports
    it: ``{allow, sudo, helper, secrets, sudo_allow, secrets_file}``. ``None``
    when the runner could not be asked at all; ``sudo_allow``/``secrets_file``
    are ``None`` when the helper is too old to report them.

    Deliberately separate from `write_policy`. That function's ``None`` is a
    verdict about one thing — "no supervised write channel" — and it answers
    ``None`` both for a runner that holds nothing and for one that never
    replied. Rebuilding an install line needs those apart: read "holds nothing"
    as "unknown" and the fallback grants prefixes the operator never approved.
    """
    name = getattr(spec, "name", "") or ""
    if use_cache:
        hit = _setup_cache.get(name)
        if hit and hit[0] > time.monotonic():
            return hit[1]
    await write_policy(spec, use_cache=False)   # one call out; it fills both caches
    hit = _setup_cache.get(name)
    return hit[1] if hit else None


_SENTINEL_RE = re.compile(r'^\s*echo\s+"== S:[^"]+ =="\s*$')


def block_commands(block: str) -> list[str]:
    """The commands of a pasted/approved block, in order: fence markers,
    blank lines and comments dropped, a leading ``$ `` prompt stripped. The
    step sentinel echo is kept (it is read-only and proves the block ran to
    its end, §17.1159)."""
    out: list[str] = []
    for raw in (block or "").splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("#") or ln.startswith("```"):
            continue
        ln = re.sub(r"^\$\s+", "", ln)
        out.append(ln)
    return out[:MAX_BLOCK_COMMANDS]


def gate_block(commands: list[str], allow: list[str]) -> tuple[list[str], list[dict]]:
    """``(runnable, refused)`` — the engine's own verdict before anything is
    sent; ``refused`` carries ``{command, why}`` for the operator."""
    runnable, refused = [], []
    for c in commands:
        why = catastrophic(c)
        if not why:
            ok, why = write_allowed(c, allow)
            why = "" if ok else why
        if why:
            refused.append({"command": c, "why": why})
        else:
            runnable.append(c)
    return runnable, refused


def _exit_of(text_out: str) -> tuple[Optional[int], str]:
    m = re.match(r"\[exit (\d+|timeout)\]\n?", text_out or "")
    if not m:
        return None, text_out or ""
    code = None if m.group(1) == "timeout" else int(m.group(1))
    return code, (text_out or "")[m.end():]


async def write_files_on(spec, files: list[dict]) -> list[dict]:
    """§17.1271 — put each file on the machine, with its own signed approval.

    THE UNDERLYING ISSUE behind a run of near-identical defects. The channel
    forbids a heredoc and a redirect for good reasons, and then the only way left
    to put a 90-line script on the machine was
    ``printf '%s\n' 'line' 'line' … | tee /path`` -- where the shell's quoting
    and the script's own quoting collide. Three of four drafts for ADD115 died
    exactly there, on the same mistake, with the rule and a worked example in the
    prompt both times. §17.1270 repairs one shape of it; this removes the need
    to quote at all.

    The content crosses as an MCP parameter. No shell sees it, so nothing in it
    needs escaping, and the approval covers the path and a digest of the exact
    bytes -- neither can be swapped after the operator approved the block.

    Returns one record per file in order, stopping at the first failure, in the
    same shape ``run_block`` returns so the step's report reads as one sequence.
    """
    from app.modules import mcp_client
    token = runner_token(spec)
    done: list[dict] = []
    for f in files or []:
        path, body = str((f or {}).get("path") or ""), str((f or {}).get("content") or "")
        ap = mint_approval(write_file_message(path, body), token)
        try:
            res = await mcp_client.call_tool(
                spec, WRITE_FILE_TOOL, {"path": path, "content": body, "approval": ap})
            raw = res.text or ""
            st = getattr(res, "structured", None)
            if isinstance(st, dict) and isinstance(st.get("result"), str):
                raw = st["result"]
            unreachable = False
        except Exception as exc:
            # §17.1201 — a transport error is not a result: nobody knows whether
            # the file landed, and that is reported as such rather than as a
            # failure to write.
            raw = f"(runner error: {exc})"
            unreachable = True
        failed = unreachable or raw.strip().startswith("(")
        # The same record shape `run_block` returns, so a step's report and its
        # success computation read one sequence and need no special case.
        done.append({"command": f"write {path} ({len(body.encode())} bytes)",
                     "output": raw, "exit": (None if unreachable else (1 if failed else 0)),
                     "ok": (not failed), "approval_id": ap["id"], "refused": False,
                     "unreachable": unreachable, "informational": False})
        if failed:
            logger.warning("write_file_failed runner=%s path=%s out=%r",
                           getattr(spec, "name", "?"), path, raw[:160])
            break
        logger.info("write_file_ok runner=%s path=%s bytes=%d",
                    getattr(spec, "name", "?"), path, len(body.encode()))
    return done


#: §17.1429 — `NAME="$NAME" cmd`: a leading self-assignment of a secret. The runner elevates with
#: `sudo -n --preserve-env=NAME …`, and sudo LOGS every `NAME=value` it is handed on the command line:
#: live, 2026-10-08, the host's journal recorded `ENV=PANEL_PASSWORD=<the value>` for ADD127's delivery.
#: The value reaches the root shell out of band (helper 24 writes it to the shell's stdin, §17.1720: sudo logs what
#: `--preserve-env` keeps, too); the prefix only added the log line.
_SELF_PREFIX_RE = re.compile(r"""^\s*([A-Z][A-Z0-9_]{0,63})=(["']?)\$\{?\1\}?\2\s+""")


def secret_prefixes_as_references(cmd: str) -> str:
    """`A="$A" B="$B" bash x.sh` -> `bash x.sh # $A $B`: the runner still sees the names in the text
    (so it injects them, out of band) and sudo never sees a `NAME=value` to log."""
    names: list[str] = []
    rest = cmd or ""
    while True:
        m = _SELF_PREFIX_RE.match(rest)
        if not m:
            break
        names.append(m.group(1))
        rest = rest[m.end():]
    if not names:
        return cmd
    return rest.rstrip() + " # " + " ".join(f"${n}" for n in names)


def wrap_for_secrets(cmd: str) -> str:
    """§17.1430 — `bash -c '<cmd>'`, so `$NAME` is expanded by the elevated shell, after sudo has logged."""
    if re.match(r"^\s*(?:/usr/bin/|/bin/)?bash\s+-c\s", cmd or ""):
        return cmd
    return "bash -c " + shlex.quote(cmd)


#: §17.2100 — a phase of the engine's in-guest templates (`bash /tmp/in_vm_N.sh wait`, `…/in_vm_N_agent.sh last`,
#: `…/in_ct_N.sh boot`), also inside the `bash -c '…'` the secret wrap puts around it. Group 1 is the script: the
#: phases of ONE step share it.
_GUEST_PHASE_RE = re.compile(r"\bbash\s+(/tmp/in_(?:vm|ct)_\d+(?:_agent)?\.sh)\s+(boot|start|wait|last)\b")
#: the line the template's start/wait/last phase prints when the detached unit finished clean
_UNIT_FINISHED_RE = re.compile(r"^(scaffold-\S+) finished \(exit 0\)\s*$", re.M)
#: the line the ssh template's boot phase prints when the guest answers
_BOOT_ANSWERED_RE = re.compile(r"^VM \d+ answers ssh at \S+\s*$", re.M)


def phase_done_skip(cmd: str, finished: dict[str, str], booted: dict[str, str]) -> str:
    """§17.2100 — why this in-guest phase need not run, or ''.

    Live (job 0fb4ea7f RD95–RD97, 2026-12-01): the redeploy's unit finished on an early phase, and every later `wait`
    still ran -- ~4 guest calls each -- to print "(the log was printed by the phase that saw scaffold-RD97 finish)" and
    "scaffold-RD97 finished (exit 0)", twenty times in the record; the three `boot` phases each printed "VM 110 answers
    ssh at …" again. A wait or last phase after the unit finished, and a boot phase after the guest answered, has
    nothing left to wait for."""
    m = _GUEST_PHASE_RE.search(cmd or "")
    if not m:
        return ""
    script, phase = m.group(1), m.group(2)
    if phase in ("wait", "last") and script in finished:
        return f"{finished[script]} already ended clean on an earlier phase"
    if phase == "boot" and script in booted:
        return "the guest already answered ssh on an earlier boot phase"
    return ""


def note_phase_outcome(cmd: str, out: str, ok: bool, finished: dict[str, str], booted: dict[str, str]) -> None:
    """§17.2100 — remember a phase that saw the unit finish clean, or the guest answer. A FAILED or STILL RUNNING /
    STILL BOOTING phase records nothing: a failure already stops the block, and a running unit keeps being waited on."""
    m = _GUEST_PHASE_RE.search(cmd or "")
    if not m or not ok:
        return
    script, phase = m.group(1), m.group(2)
    if phase in ("start", "wait", "last"):
        f = _UNIT_FINISHED_RE.search(out or "")
        if f:
            finished[script] = f.group(1)
    elif phase == "boot" and _BOOT_ANSWERED_RE.search(out or ""):
        booted[script] = "yes"


def shown_records(executed: list[dict]) -> list[tuple[str, Any]]:
    """§17.2100 — the records as a report shows them: each run of SKIPPED phases is one line, not one per phase."""
    out: list[tuple[str, Any]] = []
    i = 0
    while i < len(executed):
        e = executed[i]
        if not e.get("skipped"):
            out.append(("ran", e))
            i += 1
            continue
        j = i
        while j < len(executed) and executed[j].get("skipped") and executed[j].get("skip_why") == e.get("skip_why"):
            j += 1
        n = j - i
        m = _GUEST_PHASE_RE.search(str(e.get("command") or ""))
        what = f"`{m.group(1)}`" if m else "this step"
        out.append(("note", f"(skipped {n} later phase{'s' if n != 1 else ''} of {what}: {e.get('skip_why')})"))
        i = j
    return out


async def run_block(spec, commands: list[str], *, on_progress=None,
                    env: dict[str, str] | None = None) -> list[dict]:
    """Run the approved commands in order through the runner; stop at the
    first failure (a write block is a sequence — what follows assumed the
    previous step worked). ``[{command, output, exit, ok, approval_id}]``.

    §17.1193 — ``env`` carries the values for the ``$NAME`` references in these
    commands, OUT OF BAND: the command string (and the approval signed over it)
    keeps ``$NAME``, so nothing here puts a secret in the bytes, the log line,
    or the target's process table. Only the names a command actually references
    are sent, and the runner refuses any it did not ask for.
    """
    from app.modules import mcp_client
    token = runner_token(spec)
    done: list[dict] = []
    finished: dict[str, str] = {}                       # §17.2100 — script -> the unit that finished clean
    booted: dict[str, str] = {}                         # §17.2100 — script -> the guest answered ssh
    for i, cmd in enumerate(commands, 1):
        cmd = secret_prefixes_as_references(cmd)        # §17.1429 — before the approval is signed over it
        skip = phase_done_skip(cmd, finished, booted)
        if skip:
            # §17.2100 — nothing is sent: the record keeps one entry per command (the block's accounting), marked
            # skipped, and the report folds a run of them into one line.
            done.append({"command": cmd, "output": "", "skip_why": skip, "exit": 0, "ok": True, "approval_id": "",
                         "refused": False, "unreachable": False, "informational": False, "skipped": True})
            logger.info("supervised_run_phase_skipped runner=%s why=%r cmd=%r", getattr(spec, "name", "?"), skip, cmd[:120])
            if on_progress is not None:
                from app.utils.best_effort import best_effort
                with best_effort("supervised_run_progress_failed", log=logger):   # §17.3290 — a status line only
                    await on_progress(i, len(commands))
            continue
        needed = {n: v for n, v in (env or {}).items() if f"${n}" in cmd or "${" + n + "}" in cmd}
        # §17.1430 — a secret is expanded INSIDE the root shell, never before sudo. The runner elevates a line
        # with no shell operator as `sudo -n … <line>`, so the calling shell expands `$NAME` first and sudo
        # LOGS the expanded command: live, ADD127's check `curl -u panel:"$PANEL_PASSWORD"` put the password
        # in the host's journal twice. Handed to `bash -c`, sudo logs only the literal `$NAME`.
        if needed:
            cmd = wrap_for_secrets(cmd)
        ap = mint_approval(cmd, token)
        payload = {"command": cmd, "approval": ap, "timeout_s": RUN_COMMAND_TIMEOUT_S}
        if needed:
            payload["env"] = needed
        try:
            res = await mcp_client.call_tool(spec, WRITE_TOOL, payload)
            raw = res.text or ""
            st = getattr(res, "structured", None)
            if isinstance(st, dict) and isinstance(st.get("result"), str):
                raw = st["result"]
            unreachable = False
        except Exception as exc:
            # §17.1201 — a transport error is NOT a command result. "SSE stream
            # ended without a response" means the call did not come back; it
            # says nothing about whether the command ran. Reporting that as
            # `exited None` invites a retry of a write whose outcome nobody
            # knows. Live on ADD65: `sleep 10 && qm agent 106 ping`.
            raw = f"(runner error: {exc})"
            unreachable = True
        code, out = _exit_of(raw)
        refused = raw.startswith("(refused by the local runner")
        # §17.1201 — a READ-ONLY command's non-zero exit is an ANSWER, not a
        # failure of the block. `qm config 106 | grep scsi0` exits 1 when the
        # disk is gone — which is the check PASSING — and that aborted the run
        # on ADD81 after the write it was verifying had already succeeded. The
        # writes are the sequence; a read in the middle is information.
        informational = (not refused and not unreachable and code not in (0, None)
                         and read_only(cmd)[0])
        # §17.1629 — `qm status 110 | grep -q running && qm stop 110` exits 1 when the VM is already
        # stopped: the guard said "nothing to do", and that aborted GPU0 before its `qm set`. Asked
        # alone, a guard that still says no and prints what the line printed means the write never ran.
        guard_said_no = False
        if not refused and not unreachable and code not in (0, None) and not informational:
            guard = guarded_write(cmd)
            if guard:
                gap = mint_approval(guard, token)
                try:
                    gres = await mcp_client.call_tool(spec, WRITE_TOOL, {"command": guard, "approval": gap,
                                                                         "timeout_s": RUN_COMMAND_TIMEOUT_S})
                    graw = gres.text or ""
                    gst = getattr(gres, "structured", None)
                    if isinstance(gst, dict) and isinstance(gst.get("result"), str):
                        graw = gst["result"]
                    gcode, gout = _exit_of(graw)
                    guard_said_no = gcode not in (0, None) and gout.strip() == out.strip()
                except Exception as exc:
                    logger.warning("guard_recheck_failed cmd=%r err=%r", guard[:120], exc)
                informational = guard_said_no
        ok = (code == 0) and not refused
        note_phase_outcome(cmd, out, ok, finished, booted)
        done.append({"command": cmd, "output": out.rstrip(), "exit": code, "ok": ok, "approval_id": ap["id"],
                     "refused": refused, "unreachable": unreachable, "informational": informational})
        # §17.2061 — a command that ran clean (or a read / guard whose non-zero exit is an answer) is routine:
        # INFO. Only a refused, unreachable or failed command is a WARNING.
        logger.log(logging.INFO if (ok or informational) else logging.WARNING,
                   "supervised_run runner=%s approval=%s exit=%s refused=%s informational=%s cmd=%s",
                   getattr(spec, "name", "?"), ap["id"], code, refused, informational,
                   _redact_secrets(repr(cmd[:120]))[0])   # §17.3310 — a command may carry a typed-in password
        if on_progress is not None:
            from app.utils.best_effort import best_effort
            with best_effort("supervised_run_progress_failed", log=logger):   # §17.3290 — a status line only
                await on_progress(i, len(commands))
        if not ok and not informational:
            break
    return done


def record_text(spec_name: str, executed: list[dict], *, approved_by: str = "you") -> str:
    """The operator turn the run becomes — a paste's shape (``$ cmd`` then
    output, ``rc=N`` for a failure), marked so the transcript shows the engine
    ran it and that the operator approved it."""
    n = len(executed)
    head = (f"{MARK} ran this step's block through your local runner ({spec_name}) with {approved_by}r approval — "
            f"{n} command{'s' if n != 1 else ''} ran ON THE TARGET MACHINE itself, as the runner's account"
            + ("; it stopped at the first failure" if executed and not executed[-1]["ok"] else "") + ":")
    parts = [head]
    for kind, e in shown_records(executed):           # §17.2100 — a run of skipped phases is one line
        if kind == "note":
            parts.append(e)
            continue
        body = e["output"] if e["output"] else "(no output)"
        rc = f"\nrc={e['exit']}" if e["exit"] not in (None, 0) else ""
        parts.append(f"$ {e['command']}\n{body}{rc}")
    return "\n".join(parts)


def render_note(spec_name: str, executed: list[dict], refused: list[dict]) -> str:
    """The bubble the operator sees while it happens."""
    body = "\n".join(e if kind == "note" else
                     f"$ {e['command']}\n{e['output'] or '(no output)'}" + (f"\nrc={e['exit']}" if e["exit"] not in (None, 0) else "")
                     for kind, e in shown_records(executed))
    body = body if len(body) <= 6000 else body[:6000] + "\n… (truncated here; the full output is in the transcript)"
    tail = ""
    if executed and not executed[-1]["ok"]:
        last = executed[-1]
        tail = ("\n\n⚠️ Stopped at `" + last["command"][:80] + "` — "
                + ("the runner refused it: " + last["output"][:200] if last.get("refused") else f"it exited {last['exit']}")
                + ". Nothing after it ran.")
    if refused:
        tail += "\n\nNot sent (refused by the engine's gate before anything ran): " + "; ".join(
            f"`{r['command'][:60]}` — {r['why']}" for r in refused)
    return (f"⚡ You approved this block, so I ran it through {spec_name} ({len(executed)} command"
            f"{'s' if len(executed) != 1 else ''}):\n\n```\n{body}\n```" + tail)
