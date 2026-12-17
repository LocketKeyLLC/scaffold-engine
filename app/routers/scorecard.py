"""§17.3131 — the published eval scorecard over the API.

``GET /scorecard`` serves docs/scorecard.json (§17.3040, written by scripts/scorecard.py from a nightly run) exactly as
it was baked into the image at build time, after validating it against docs/scorecard.schema.json. Any authenticated
principal may read it (it inherits the global ``require_api_key``); it is read-only and carries aggregates and dataset
descriptors only (``make scorecard-check`` refuses addresses, hostnames, paths and secrets in it).

No file → 404 naming how to produce one. A file that is not valid JSON or does not match the schema, or a missing
schema → 503: the engine does not serve numbers it cannot vouch for (fail closed).
"""
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from app.modules.audit import AuditedRoute

router = APIRouter(route_class=AuditedRoute, tags=["Meta"])

_DOCS = Path(__file__).resolve().parents[2] / "docs"
SCORECARD_PATH = _DOCS / "scorecard.json"
SCHEMA_PATH = _DOCS / "scorecard.schema.json"

_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "doc": None}


class ScorecardUnavailable(Exception):
    """The scorecard cannot be served; ``status`` is the HTTP status, ``detail`` the operator-facing reason."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _stamp(p: Path) -> tuple[int, int] | None:
    try:
        st = p.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def load_scorecard(path: Path | None = None, schema_path: Path | None = None) -> dict[str, Any]:
    """Read and validate the scorecard; raise :class:`ScorecardUnavailable` when it cannot be served.

    Cached on both files' (mtime, size), so a request re-validates only when a file changed."""
    path = path or SCORECARD_PATH
    schema_path = schema_path or SCHEMA_PATH
    doc_stamp = _stamp(path)
    if doc_stamp is None:
        raise ScorecardUnavailable(404, (
            "No scorecard in this engine: docs/scorecard.json was not in the build. Write it with `make scorecard` "
            "(from a nightly eval run), commit it, and rebuild the image."))
    schema_stamp = _stamp(schema_path)
    if schema_stamp is None:
        raise ScorecardUnavailable(503, (
            "The scorecard's schema (docs/scorecard.schema.json) is missing from this build, so the engine cannot "
            "check the numbers before serving them. Rebuild the image from a checkout that has both files."))
    key = (str(path), doc_stamp, str(schema_path), schema_stamp)
    with _lock:
        if _cache["key"] == key:
            return _cache["doc"]
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ScorecardUnavailable(503, f"The scorecard in this build is unreadable ({type(e).__name__}: {e}).") from e
    import jsonschema  # deferred: only this route needs it

    try:
        jsonschema.Draft202012Validator(schema).validate(doc)
    except jsonschema.exceptions.SchemaError as e:
        raise ScorecardUnavailable(503, f"docs/scorecard.schema.json in this build is not a valid schema: {e.message}") from e
    except jsonschema.ValidationError as e:
        where = "/".join(str(p) for p in e.absolute_path) or "(top level)"
        raise ScorecardUnavailable(503, (
            f"The scorecard in this build does not match its schema at {where}: {e.message}. "
            "Regenerate it with `make scorecard` and check it with `make scorecard-check`.")) from e
    with _lock:
        _cache["key"], _cache["doc"] = key, doc
    return doc


@router.get(
    "/scorecard",
    responses={404: {"description": "No scorecard was baked into this build"},
               503: {"description": "The baked-in scorecard is unreadable or does not match its schema"}},
)
async def get_scorecard() -> dict[str, Any]:
    """The published eval scorecard (docs/scorecard.json, schema docs/scorecard.schema.json) baked into this build.

    Measured suites carry each metric's value, 95% interval, n and the previous run's value; not-measured suites
    carry their reason. docs/SCORECARD.md in the repository holds the commands that reproduce every number."""
    try:
        return await asyncio.to_thread(load_scorecard)
    except ScorecardUnavailable as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from e
