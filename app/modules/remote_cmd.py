"""§17.2354 — one way to build a command that runs on ANOTHER machine: argv in, quoted shell text out.

Every `pct exec N -- sh -c '…'`, `qm guest exec N -- …` and `ssh … '…'` the engine builds from a value it did not
write itself (a guest's systemd `WorkingDirectory=`, an `ExecStart --data=` path, a `User=`, a file name `ls`
printed, a step title) used to be an f-string with the value pasted inside the single-quoted payload. Live
(review 2026-12-12, scripts-1): a unit whose `WorkingDirectory=/opt/x'&id&'` closed the payload's quote, and the
Proxmox host's own `/bin/sh` ran `id` -- a guest's root became the host runner. The runner's gate and the engine's
read gate both judge the TEXT; the text was already wrong.

So the value is never pasted. A caller hands words (argv) and this module quotes each with `shlex.quote` at every
splice -- once for the inner shell, once more when that script becomes the `sh -c` word of the outer one. A value
that is all safe characters comes out byte-identical to the old f-string, so the commands the operator and the
gates already know do not change shape; a value with a quote in it comes out as one inert word.

`safe_path`/`safe_name` are the allow-lists for guest-derived tokens: a value outside them is DROPPED (the caller
reads nothing for it), because a path with a quote or a `$` in it is not a path the engine should be reading at all.

`rules/ast-grep/no-splice-into-sh-c.yml` refuses an f-string/`.format` splice into `sh -c` text in the modules
that build these commands, so a new site cannot drift back.
"""
from __future__ import annotations

import re
import secrets
import shlex
from typing import Iterable, Optional

__all__ = [
    "Raw", "q", "words", "script", "glob", "safe_path", "safe_name", "guest_prefix", "in_guest", "in_guest_sh",
    "sh_c", "ssh", "heredoc_delimiter", "REMOTE_HEREDOC_RE",
]

#: an absolute path made only of characters no shell gives a meaning to
_SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9._@+/-]{0,254}$")
#: a unit / user / process / group name
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._@:+-]{1,64}$")
#: a guest id
_GID_RE = re.compile(r"^\d{1,9}$")
#: the glob part a caller may leave unquoted: `/*.ini`, `/*/Saved/Config/*/*.ini`
_GLOB_SUFFIX_RE = re.compile(r"^[A-Za-z0-9._/*-]*$")
#: an ssh target: `host`, `user@host`, `user@10.0.0.5`
_SSH_TARGET_RE = re.compile(r"^(?:[A-Za-z0-9._-]{1,64}@)?[A-Za-z0-9._:\[\]-]{1,255}$")


class Raw(str):
    """Shell text the ENGINE wrote (an operator like `2>/dev/null`, `;`, `|`), passed through `script()` unquoted.

    Never wrap a value that came from a guest, a model or an operator in Raw: that is the splice this module
    exists to remove."""


def q(word) -> str:
    """One shell word, quoted only when it needs to be (`shlex.quote`)."""
    return shlex.quote(str(word))


def words(*argv) -> str:
    """argv as shell text: every element its own quoted word."""
    return " ".join(q(a) for a in argv)


def script(*parts) -> str:
    """Shell text from parts: a ``Raw`` part is engine-written syntax and kept as is, anything else is one quoted
    word. ``script("ls", "-1d", path, Raw("2>/dev/null"))``."""
    out = ""
    for p in parts:
        w = str(p) if isinstance(p, Raw) else q(p)
        # a separator reads as it is written: `umask 077; mkdir …`, not `umask 077 ; mkdir …`
        out = (out + w) if (out and isinstance(p, Raw) and w.startswith(";")) else (f"{out} {w}" if out else w)
    return out


def glob(base: str, suffix: str) -> Raw:
    """``base`` quoted, then an engine-written glob ``suffix`` left for the shell to expand: ``/opt/x`` + ``/*.ini``.

    The suffix is checked against a fixed allow-list; a base that needs quoting is quoted, so a `*` in the BASE
    never globs."""
    if not _GLOB_SUFFIX_RE.match(suffix or ""):
        raise ValueError(f"glob suffix {suffix!r} is not engine-written glob text")
    return Raw(q(base) + suffix)


def safe_path(value) -> str:
    """``value`` when it is an absolute path of plain characters (and no `..` segment), else ``""``."""
    v = str(value or "")
    if not _SAFE_PATH_RE.match(v) or "/../" in v + "/" or v.endswith("/.."):
        return ""
    return v


def safe_name(value) -> str:
    """``value`` when it is a plain unit/user/process name, else ``""``."""
    v = str(value or "")
    return v if _SAFE_NAME_RE.match(v) and not v.startswith("-") else ""


def guest_prefix(gid, vm: bool = False) -> str:
    """`pct exec N --` / `qm guest exec N --`. The id must be digits: it is the one splice left in the text."""
    g = str(gid or "").strip()
    if not _GID_RE.match(g):
        raise ValueError(f"guest id {gid!r} is not a number")
    return f"qm guest exec {g} --" if vm else f"pct exec {g} --"


def in_guest(gid, vm: bool, *argv) -> str:
    """argv run inside guest ``gid`` with no shell in between: `pct exec 101 -- hostname -I`."""
    return f"{guest_prefix(gid, vm)} {words(*argv)}"


def sh_c(text: str, shell: str = "sh") -> str:
    """`sh -c '<text>'` -- ``text`` becomes ONE word, so nothing in it reaches the shell that runs `sh`."""
    if shell not in ("sh", "bash"):
        raise ValueError(f"shell {shell!r}")
    return f"{shell} -c {q(text)}"


def in_guest_sh(gid, vm: bool, text: str, shell: str = "sh") -> str:
    """``text`` (already built with ``script``/``words``) run by a shell INSIDE guest ``gid``."""
    return f"{guest_prefix(gid, vm)} {sh_c(text, shell)}"


def ssh(target: str, text: str, options: Iterable[str] = ("-o", "BatchMode=yes")) -> str:
    """`ssh <options> <target> '<text>'`: ssh hands its command to the remote user's shell as one string, so the
    script is one quoted word and the target is checked, never quoted into meaning."""
    t = str(target or "")
    if not _SSH_TARGET_RE.match(t) or t.startswith("-"):
        raise ValueError(f"ssh target {target!r}")
    return f"ssh {words(*options)} {t} {q(text)}" if options else f"ssh {t} {q(text)}"


def heredoc_delimiter(stem: str = "REMOTE", body: Optional[str] = None) -> str:
    """§17.2356 — a here-document delimiter no line of ``body`` equals.

    A fixed delimiter (`<<'REMOTE'` … `REMOTE`) ends at the FIRST line that is only the delimiter: a model line
    `REMOTE` (a heredoc of its own, with the name the engine's runbooks taught it) closed the guest script early and
    every later model line ran in the host script, as root. ``stem`` itself is kept when no body line could close
    it -- the shape every reader and gate already knows; otherwise a random suffix nobody can predict at drafting
    time (`REMOTE_9F3A…`, 16 hex digits), re-drawn if the body somehow holds it. Readers match either form with
    ``REMOTE_HEREDOC_RE``, whose back-reference closes on the SAME delimiter."""
    lines = {ln.strip() for ln in str(body or "").split("\n")}
    if stem not in lines:
        return stem
    while True:
        d = f"{stem}_{secrets.token_hex(8).upper()}"
        if d not in lines:
            return d


#: §17.2356 — the guest script a template carries: `<<'REMOTE'` (or a §17.2356 suffixed delimiter) … the SAME
#: delimiter. One copy, used by every reader that judges the body (supervised_runs, prints_a_secret, guest_tools,
#: machine_values), so a gate never judges a body cut at a line the shell would not stop at.
REMOTE_HEREDOC_RE = re.compile(r"<<'(?P<delim>REMOTE(?:_[0-9A-F]{16})?)'\n(?P<body>.*?)\n(?P=delim)(?=\n|$)", re.S)
