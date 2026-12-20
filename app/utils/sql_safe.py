"""§17.3260 — the two shapes in which SQL text may vary by more than a bound parameter.

Every value a request, a model, a job, a file or the web can carry goes into a query as a bound parameter
(``:name`` through ``text()``). Two things cannot be bound: an identifier (a table or column name) and a choice of
SQL keyword. Both go through here, so a name that varies is either a member of a closed set the code defines, or a
plain identifier the code quotes, and anything else raises before any SQL is built.
"""
from __future__ import annotations

import re
from collections.abc import Collection
from typing import TypeVar

_T = TypeVar("_T")

#: A plain Postgres identifier: ASCII letter or underscore, then letters, digits, underscores (NAMEDATALEN-1 = 63).
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")


def one_of(value: _T, allowed: Collection[_T], what: str = "SQL name") -> _T:
    """``value`` when it is a member of ``allowed`` (a closed set defined in code); ValueError otherwise."""
    if value not in allowed:
        raise ValueError(f"{what} {value!r} is not one of the allowed names")
    return value


def ident(name: str) -> str:
    """``name`` double-quoted when it is a plain identifier; ValueError otherwise (a quote, a space, a dot, a
    semicolon -- nothing that could close the quoting is ever let through)."""
    if not isinstance(name, str) or not _IDENT_RE.fullmatch(name):
        raise ValueError(f"not a plain SQL identifier: {name!r}")
    return f'"{name}"'
