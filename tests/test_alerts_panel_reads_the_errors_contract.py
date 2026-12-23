"""§17.2757 (review-1212 clients3-6) — the Alerts panel reads the fields GET /observability/errors returns.

The panel read ``component``/``source``/``path`` and ``message``/``error``; the rollup returns
``error_type``/``error_message``/``job_id``/``node_id``/``model_used``. Every row showed "?" and an empty
Error column, and a failed DB read (``errors: []`` + ``data_source: "error"``) showed "✓ No unresolved
errors". This pins every ``r.<field>`` the panel's row view reads, and every ``res.<field>`` its loader
reads, to the keys the real producer returns; and a failed read is logged at WARNING.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from tests.conftest import mock_session
from uuid import uuid4

from app.modules.observability_rollups import recent_errors

ALERTS_JS = Path(__file__).resolve().parents[1] / "app" / "ui" / "static" / "views" / "alerts.js"


def _db_with(rows):
    result = MagicMock()
    result.mappings.return_value.all.return_value = rows
    db = mock_session()
    db.execute = AsyncMock(return_value=result)
    return db


def _row(**over):
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    r = {
        "id": uuid4(), "job_id": uuid4(), "node_id": uuid4(), "error_type": "timeout",
        "error_message": "model call timed out after 120 s", "model_used": "qwen3:8b", "retry_count": 1,
        "recovery_action": None, "recovery_model": None, "resolved": False, "resolution": None,
        "created_at": now, "resolved_at": None,
    }
    r.update(over)
    return r


def _block(src: str, start: str) -> str:
    i = src.index(start)
    depth, j = 0, src.index("{", i)
    while True:
        c = src[j]
        depth += c == "{"
        depth -= c == "}"
        j += 1
        if depth == 0:
            return src[i:j]


async def test_every_field_the_row_view_reads_is_one_the_rollup_returns():
    payload = await recent_errors(resolved=False, limit=50, db=_db_with([_row(), _row(job_id=None, node_id=None)]))
    row_keys = set(payload["errors"][0])
    src = ALERTS_JS.read_text()
    view = _block(src, "export function errorRowView(")
    read = set(re.findall(r"\br\.(\w+)", view))
    assert read, "the row view reads no fields — the parse is blind"
    assert read <= row_keys, f"alerts.js reads fields the API never returns: {sorted(read - row_keys)}"
    assert {"error_type", "error_message", "job_id"} <= read
    loader = _block(src, "async function loadErrors(")
    top = set(re.findall(r"\bres\.(\w+)", loader + _block(src, "export function errorsReadFailed(")))
    assert top <= set(payload), f"alerts.js reads top-level fields the API never returns: {sorted(top - set(payload))}"
    assert "data_source" in top, "the panel must look at data_source, or a failed read looks like 'nothing wrong'"


async def test_a_failed_read_is_marked_and_logged_at_warning(caplog):
    db = mock_session()
    db.execute = AsyncMock(side_effect=RuntimeError("connection refused"))
    with caplog.at_level(logging.WARNING, logger="scaffold.observability"):
        payload = await recent_errors(resolved=False, limit=50, db=db)
    assert payload["errors"] == [] and payload["data_source"] == "error"
    assert any("recent_errors_failed" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)
