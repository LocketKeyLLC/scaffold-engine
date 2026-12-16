"""§17.3060 — which engine is running.

The image carries its own identity: the Dockerfile's ``ENGINE_COMMIT`` / ``ENGINE_VERSION`` build args become ENV
(scripts/deploy.sh and ``make build`` pass the checkout's commit and describe string, the release workflow its tag),
and Settings reads them. This is the one place that turns them into what callers see — ``/health`` (keyed detail),
``/auth/whoami`` and scripts/deploy_smoke.sh's "the running engine is the deployed HEAD" check all read it.
"""
from __future__ import annotations

from app.config import settings

UNKNOWN = "unknown"


def engine_identity() -> dict[str, str | bool]:
    """``{"version", "commit", "dirty"}`` of the running engine; ``"unknown"`` for a value the build never got.

    ``dirty`` is True when the image was built from a checkout whose tracked files differed from the commit (the
    commit then ends in ``-dirty``)."""
    commit = (settings.engine_commit or "").strip() or UNKNOWN
    version = (settings.engine_version or "").strip() or UNKNOWN
    return {"version": version, "commit": commit, "dirty": commit.endswith("-dirty")}
