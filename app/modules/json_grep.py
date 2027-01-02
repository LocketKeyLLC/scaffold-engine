r"""§17.1658 — a grep for a JSON key/value literal matches it with or without the space after the colon.

Live, twice in job 5db1b088 (2026-10-18): T5 counted Prowlarr's enabled indexers with `grep -c '"enable": true'` on
JSON that came back compact (`"enable":true`) -- 0, "no indexers enabled", while 45 were; T15 looked for
`'"status":"importBlocked"'` in Sonarr's pretty-printed JSON (`"status": "completed"`) -- 0 blocked, PASS, while 82 were.
Whether an API answers `"k": v` or `"k":v` is the server's formatting, not the data.

A grep whose whole pattern is ONE JSON key/value literal (single-quoted `'"k": "v"'`, or double-quoted with escaped
quotes `"\"k\":\"v\""`) becomes an extended regex that allows any spaces after the colon. Anything else -- other
patterns, `-P`, `-F` with more than the literal -- is left as drafted.
"""
from __future__ import annotations

import re

#: grep, its flags, and a single-quoted pattern that is exactly `"key": value`
_SQ_RE = re.compile(r"""(?P<head>\bgrep\b(?P<flags>(?:\s+-[A-Za-z]+)*)\s+)'(?P<pat>"[A-Za-z_][\w.-]*"\s*:\s*(?:"[^"'\\]*"|true|false|null|-?\d+(?:\.\d+)?))'""")
#: the same inside double quotes: `"\"key\": \"value\""` / `"\"key\":true"`
_DQ_RE = re.compile(r"""(?P<head>\bgrep\b(?P<flags>(?:\s+-[A-Za-z]+)*)\s+)"(?P<pat>\\"[A-Za-z_][\w.-]*\\"\s*:\s*(?:\\"[^"'\\]*\\"|true|false|null|-?\d+(?:\.\d+)?))"(?!\w)""")


def _flags(flags: str) -> str | None:
    words = [w for w in (flags or "").split() if w]
    if any("P" in w for w in words):
        return None
    out = []
    for w in words:
        letters = w[1:].replace("F", "").replace("E", "").replace("G", "")
        if letters:
            out.append("-" + letters)
    return " ".join(["-E", *out])


def _mode(flags: str) -> str:
    """§17.4260 — how the drafted grep read its pattern: ``F`` fixed text, ``E`` extended, ``G`` basic (the default)."""
    letters = "".join(w[1:] for w in (flags or "").split() if w.startswith("-") and not w.startswith("--"))
    return "F" if "F" in letters else "E" if "E" in letters else "G"


#: a bracket expression (`[A-D]`, `[^"]`, `[]x]`): its characters are never escaped
_BRACKET_RE = re.compile(r"\[\^?\]?[^\]]*\]")


def _as_ere(part: str, mode: str) -> str:
    """§17.4260 — ``part`` of the drafted pattern, meaning what it meant in ``mode``, written for `grep -E`.

    Live (job c937f020 T8, 2027-01-02 13:17): `grep -o '"key_letter": "[A-D]"'` became `grep -E -o '"key_letter":
    *"\\[A\\-D\\]"'` -- the value was escaped as fixed text, so the character class matched only the literal `[A-D]`,
    grep exited 1 and the block would stop there. Fixed text escapes every ERE operator; a basic pattern keeps its
    `.`, `*`, `[…]`, `^`, `$` and escapes only what is an operator in ERE alone (`+ ? | ( ) { }`); an extended one
    is kept as drafted."""
    if mode == "E":
        return part
    if mode == "F":
        return re.sub(r"([.\[\]()*+?{}|^$\\])", r"\\\1", part)
    out, at = [], 0
    for m in _BRACKET_RE.finditer(part):
        out.append(re.sub(r"([+?|(){}])", r"\\\1", part[at:m.start()]) + m.group(0))
        at = m.end()
    return "".join(out) + re.sub(r"([+?|(){}])", r"\\\1", part[at:])


def _tolerant(pat: str, mode: str = "F") -> str:
    key, _, val = pat.partition(":")
    return _as_ere(key.strip(), mode) + ": *" + _as_ere(val.strip(), mode)


def _tolerant_dq(pat: str, mode: str = "F") -> str:
    key, _, val = pat.partition(":")

    def conv(part: str) -> str:               # the text itself, converted, then written back inside "…"
        ere = _as_ere(part.strip().replace('\\"', '"'), mode)
        return ere.replace("\\", "\\\\").replace('"', '\\"')
    return conv(key) + ": *" + conv(val)


def tolerate_json_spacing(lines: list[str]) -> tuple[list[str], int]:
    out, n = [], 0
    for ln in lines or []:
        s = str(ln)
        for rx, conv in ((_SQ_RE, lambda p, md: "'" + _tolerant(p, md) + "'"),
                         (_DQ_RE, lambda p, md: '"' + _tolerant_dq(p, md) + '"')):
            def rep(m, conv=conv):
                nonlocal n
                f = _flags(m.group("flags"))
                if f is None:
                    return m.group(0)
                n += 1
                return f"grep {f} " + conv(m.group("pat"), _mode(m.group("flags")))   # §17.4260 — its own mode
            s = rx.sub(rep, s)
        out.append(s)
    return out, n


def repair(commands: list[str], verify: list[str], files: list[dict] | None) -> tuple[list[str], list[str], list[dict], list[dict]]:
    c, n1 = tolerate_json_spacing(commands)
    v, n2 = tolerate_json_spacing(verify)
    out_f, n3 = [], 0
    for f in files or []:
        body = str((f or {}).get("content") or "")
        new, k = tolerate_json_spacing(body.split("\n"))
        n3 += k
        out_f.append({**f, "content": "\n".join(new)} if k else f)
    notes = [{"why": ("a grep looked for a JSON key/value with one exact spacing; an API's formatting decides whether it "
                      "answers `\"k\": v` or `\"k\":v` (live, T5 counted 0 of 45 enabled indexers and T15 0 of 82 blocked "
                      "imports). The pattern now allows either (§17.1658).")}] if (n1 or n2 or n3) else []
    return c, v, out_f, notes
