#!/usr/bin/env python3
"""§17.2180c — a Makefile recipe must not pipe a gating command into a filter without pipefail.

`make goldens` ran `sh -c "python scripts/model_ab.py … | grep -vE … | tail -4" || exit 1`: a pipeline's status is its
LAST command's, so `tail` (always 0) decided -- the gate passed when model_ab crashed (and gated CI goldens.yml the
same way). `make test-db` ran `… alembic upgrade head … | grep -v … || true` and printed "ready" after a failed
migration. Each recipe line is its own shell, so only a `pipefail` on that same logical line protects it.

Flagged: a logical recipe line (backslash continuations joined) where a pipeline's producer -- the last command of the
segment before the pipe -- is a gating command (`docker run`, `$(_TEST_RUN)`, `$(THROWAWAY_DEV)`, `python`, `pytest`)
and a later segment is a filter (`grep` without -q/-c, `tail`, `head`), unless the line sets `pipefail`.

    python scripts/check_pipe_exit.py [Makefile ...]     # exit 1 and one line per finding
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_PIPE = re.compile(r"(?<!\|)\|(?!\|)")
_SEP = re.compile(r"&&|\|\||;|\bdo\b|\bthen\b|\belse\b")
_PRODUCER = re.compile(r"^\s*(?:@)?(?:docker\s+run\b|\$\(_TEST_RUN\)|\$\(THROWAWAY_DEV\)|\$\(_TEST_RUN_PRE\)"
                       r"|python3?\b|pytest\b|uv\s+run\b)")
_FILTER = re.compile(r"^\s*(?:grep\b(?![^|]*\s-[a-zA-Z]*[qc])|tail\b|head\b)")


def logical_recipe_lines(text: str) -> list[tuple[int, str]]:
    """``[(first line number, joined text)]`` for every recipe line (tab-led), continuations joined."""
    out: list[tuple[int, str]] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("\t"):
            start, buf = i + 1, ln.rstrip()
            while buf.endswith("\\") and i + 1 < len(lines):
                i += 1
                buf = buf[:-1] + " " + lines[i].strip()
            out.append((start, buf))
        i += 1
    return out


def _strip(cmd: str) -> str:
    return cmd.strip().lstrip("@-({ \t").strip()


def _last_command(segment: str) -> str:
    return _strip(_SEP.split(segment)[-1])


def _first_command(segment: str) -> str:
    return _strip(_SEP.split(segment)[0])


def _mask_quotes(s: str) -> str:
    """Keep the shape of `sh -c "…"` payloads (their pipes count) but drop `'…'` regex/awk bodies' pipes, and the
    inside of `$$( … )` command substitutions (a value read, not the recipe's exit)."""
    s = re.sub(r"'[^']*'", "''", s)
    prev = None
    while prev != s:
        prev, s = s, re.sub(r"\$\$\([^()]*\)", "SUBST", s)
    return s


def findings(text: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for n, line in logical_recipe_lines(text):
        if "pipefail" in line:
            continue
        segs = _PIPE.split(_mask_quotes(line))
        for k in range(len(segs) - 1):
            producer = _last_command(segs[k])
            if _PRODUCER.match(producer) and _FILTER.match(_first_command(segs[k + 1])):
                found.append((n, producer[:80]))
                break
    return found


def main(argv: list[str]) -> int:
    files = argv or ["Makefile"]
    bad = 0
    for f in files:
        for n, producer in findings(Path(f).read_text()):
            print(f"{f}:{n}: `{producer} …` is piped into a filter without pipefail — the filter's exit decides "
                  f"(§17.2180c). Set `set -o pipefail;` on the line, or capture the exit before filtering.")
            bad += 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
