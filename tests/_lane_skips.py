"""§17.2835 — a test that skips because a REPO FILE is missing from the lane is a gate that never ran.

~17 tests (the coderunner sandbox isolation tests among them) skipped in every automated lane on 2026-12-12:
no lane mounted docker/, Dockerfile, requirements*.txt or pyrightconfig.json, and one skip message even claimed
"checked by make test on the host" (it was not). Both lanes now mount them; under SCAFFOLD_CI=1 (the CI unit
shards) tests/conftest.py fails the run when any skip reason still says a file is not mounted / not in this
image / not available, so a lane that drops a mount cannot go green by skipping.
"""
from __future__ import annotations

import os
import re

#: The phrases the suite's own skip messages use for "the file this test reads is not in this lane".
MISSING_FILE_SKIP = re.compile(r"\bnot mounted\b|\bnot in this image\b|\bnot available inside\b", re.I)


#: A gate that says it is host-only (ci-tier-0 runs it on the host, by name) skips in the container by design.
HOST_ONLY = re.compile(r"\bhost-only\b", re.I)


def is_missing_file_skip(reason: str) -> bool:
    reason = reason or ""
    return bool(MISSING_FILE_SKIP.search(reason)) and not HOST_ONLY.search(reason)


def skip_reason(report) -> str:
    """The reason text of a skipped pytest report ('' when there is none)."""
    longrepr = getattr(report, "longrepr", None)
    if isinstance(longrepr, tuple) and len(longrepr) == 3:
        return str(longrepr[2])
    return str(longrepr or "")


def enforced(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return env.get("SCAFFOLD_CI", "").strip().lower() in ("1", "true", "yes", "on")
