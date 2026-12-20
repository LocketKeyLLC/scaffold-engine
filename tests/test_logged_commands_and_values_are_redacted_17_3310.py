"""§17.3310 — two INFO lines that logged raw text a person or a source supplied now pass it through the redactor.

* ``assist_supervised.run_block`` logs each command it ran (``cmd=``): a command can carry a password typed inline.
* ``assist_agent._record_sourced_values`` logs the values a turn's sources confirmed: a source can state a default
  password.
Both drive the production function; only the transport / the ledger write is faked.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest

from app.modules import assist_agent as aa
from app.modules import assist_supervised as sw
from tests.test_routine_events_are_not_warnings_17_2061 import _bash, _spec

pytestmark = pytest.mark.smoke

PASSWORD = "S3cr3tPassw0rd!"  # noqa: S105 — a made-up value the redactor must hide
KEY = "sk-scaffold-" + "a1b2c3d4" * 6


async def test_a_command_with_an_inline_password_is_logged_redacted(caplog):
    block = ["true", f"echo mysql -u root -p{PASSWORD} -e select1"]
    with patch("app.modules.mcp_client.call_tool", new=_bash), caplog.at_level(logging.DEBUG, logger="scaffold"):
        await sw.run_block(_spec(), block)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("supervised_run ")]
    assert len(lines) == 2, lines
    assert "cmd='true'" in lines[0], "a plain command is logged as before"
    assert PASSWORD not in caplog.text and "REDACTED" in lines[1]


async def test_sourced_values_are_logged_redacted(caplog):
    values = [{"value": "10.0.0.5", "kind": "ip"}, {"value": KEY, "kind": "token"},
              {"value": f"password={PASSWORD}", "kind": "credential"}]
    with patch("app.modules.assist_environment.set_environment", new=AsyncMock()), \
            caplog.at_level(logging.DEBUG, logger="scaffold"):
        await aa._record_sourced_values(session_id="s1", node_key="T2", values=values, db=None)
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("assist_sourced_values_recorded"))
    assert "10.0.0.5" in line, "an ordinary value is still logged"
    assert KEY not in caplog.text and PASSWORD not in caplog.text
