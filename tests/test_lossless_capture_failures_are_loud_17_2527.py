"""§17.2527 — a failure of the lossless capture or of the memory derived from it is logged at WARNING.

They were DEBUG: a schema drift or a poisoned transaction silently dropped every
operator turn from `assist_turns` (ingest_turn returned False) and every derived
fact/note, with nothing visible at the default INFO level."""
from __future__ import annotations

import ast
import inspect
import logging
from unittest.mock import AsyncMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import assist_memory, assist_turns

_EVENTS = {
    assist_turns: ["ingest_turn_failed"],
    assist_memory: ["capture_session_facts_failed", "check_submit_grounding_failed", "derive_turn_memory_failed",
                    "derive_turn_memory_bg_failed", "consolidate_session_facts_failed",
                    "consolidate_facts_bg_failed", "assist_reconcile_bg_failed"],
}


def _levels(module) -> dict[str, str]:
    out: dict[str, str] = {}
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "logger"
                and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
            out.setdefault(node.args[0].value.split(" ", 1)[0], node.func.attr)
    return out


@pytest.mark.parametrize("module", list(_EVENTS), ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_every_capture_failure_is_a_warning(module):
    levels = _levels(module)
    for ev in _EVENTS[module]:
        assert levels.get(ev) == "warning", (ev, levels.get(ev))


@pytest.mark.asyncio
async def test_a_failed_ingest_is_visible_at_the_default_level(caplog):
    db = mock_session()
    db.execute = AsyncMock(side_effect=RuntimeError("column \"turn_kind\" does not exist"))
    with patch("app.config.settings.assist_unified_memory_enabled", True), \
         patch("app.config.settings.assist_umem_capture", True):
        with caplog.at_level(logging.INFO):
            ok = await assist_turns.ingest_turn(session_id="s", role="operator", kind="message",
                                                content="root@pve:~# qm list", db=db)
    assert ok is False
    rec = [r for r in caplog.records if "ingest_turn_failed" in r.getMessage()]
    assert rec and rec[0].levelno == logging.WARNING
