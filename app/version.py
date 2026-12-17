"""§17.3060 — which engine is running.

The image carries its own identity: the Dockerfile's ``ENGINE_COMMIT`` / ``ENGINE_VERSION`` build args become ENV
(scripts/deploy.sh and ``make build`` pass the checkout's commit and describe string, the release workflow its tag),
and Settings reads them. This is the one place that turns them into what callers see — ``/health`` (keyed detail),
``/auth/whoami`` and scripts/deploy_smoke.sh's "the running engine is the deployed HEAD" check all read it.
"""
from __future__ import annotations

import re
from pathlib import Path

from app.config import settings

UNKNOWN = "unknown"

#: §17.3130 — the console build this engine SERVES (``UI_BUILD`` in the shipped prefs.js). /auth/whoami reports it so
#: a console tab can tell that the engine now serves a newer console than the one it loaded (a tab left open across
#: a deploy). Same pattern as scripts/deploy_helper.ui_build, which reads the served file over HTTP.
_PREFS_JS = Path(__file__).resolve().parent / "ui" / "static" / "prefs.js"
_UI_BUILD = re.compile(r'UI_BUILD\s*=\s*["\']([^"\']+)["\']')


def engine_identity() -> dict[str, str | bool]:
    """``{"version", "commit", "dirty"}`` of the running engine; ``"unknown"`` for a value the build never got.

    ``dirty`` is True when the image was built from a checkout whose tracked files differed from the commit (the
    commit then ends in ``-dirty``)."""
    commit = (settings.engine_commit or "").strip() or UNKNOWN
    version = (settings.engine_version or "").strip() or UNKNOWN
    return {"version": version, "commit": commit, "dirty": commit.endswith("-dirty")}


def served_ui_build(prefs_js: Path = _PREFS_JS) -> str:
    """The ``UI_BUILD`` stamp in the console this engine serves; ``"unknown"`` when the file or the stamp is missing.

    Read per call (a few hundred bytes): the image never changes it, but a bind-mounted dev tree does, and a cached
    value would then report the build the process started with."""
    try:
        m = _UI_BUILD.search(prefs_js.read_text(encoding="utf-8"))
    except OSError:
        return UNKNOWN
    return m.group(1) if m else UNKNOWN
