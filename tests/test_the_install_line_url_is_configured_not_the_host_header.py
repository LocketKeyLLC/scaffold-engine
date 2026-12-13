r"""§17.2438 — the URL the root install line downloads the runner from is configured, never a request's Host header.

Before: `routers/assist.py` stored `str(request.base_url)` on the session, and `recipe_context(db)` with no session read
the newest active session of ANY owner, so a caller sending `Host: attacker.lan` made the admin's Machines-page line
`curl http://attacker.lan/...` and run it as root with the real runner token; the version grep was no integrity check.
Addresses here are made up.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import engine_setup as es

SCRIPT = Path(es.__file__).resolve().parents[2] / "scripts" / "local_runner_mcp.py"


@pytest.fixture
def lan(monkeypatch):
    monkeypatch.setenv("SCAFFOLD_LAN_URL", "http://10.20.30.40:8000")
    monkeypatch.delenv("SCAFFOLD_LAN_ADDRESS", raising=False)
    monkeypatch.delenv("SCAFFOLD_TRUSTED_HOSTS", raising=False)


def _db(engine_url: str):
    db = MagicMock()
    row = MagicMock()
    row.mappings.return_value.first.return_value = {"metadata": {"environment": {"engine_url": engine_url}}}
    db.execute = AsyncMock(return_value=row)
    db.commit = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_a_spoofed_host_is_never_remembered_nor_put_in_the_line(lan):
    db = _db("http://attacker.lan:80")
    for host in ("http://attacker.lan:80/", "http://10.20.30.41:8000/", "http://10.20.30.40.evil.lan:8000/"):
        await es.remember_engine_url(db, "s1", host)
    assert db.execute.await_count == 0
    with patch("app.modules.assist_local_runner.runner_spec", AsyncMock(return_value=None)):
        ctx = await es.recipe_context(db, "s1")
    assert ctx["engine_url"] == "http://10.20.30.40:8000"                  # the configured URL, not the session's
    assert ctx["script_url"] == "http://10.20.30.40:8000/setup/runner/local_runner_mcp.py"
    assert "attacker" not in es.install_line(ctx)


@pytest.mark.asyncio
async def test_without_configuration_a_learned_url_must_be_on_the_trusted_list(monkeypatch):
    monkeypatch.delenv("SCAFFOLD_LAN_URL", raising=False)
    monkeypatch.delenv("SCAFFOLD_LAN_ADDRESS", raising=False)
    monkeypatch.setenv("SCAFFOLD_TRUSTED_HOSTS", "10.20.30.40, engine.lab.lan")
    assert es.trusted_engine_url("http://10.20.30.40:8000/") == "http://10.20.30.40:8000"
    assert es.trusted_engine_url("https://engine.lab.lan") == "https://engine.lab.lan"
    for bad in ("http://attacker.lan:80", "http://u:p@10.20.30.40:8000", "http://10.20.30.40:8000/x?y=1",
                "ftp://10.20.30.40", "http://10.20.30.40:99999"):
        assert es.trusted_engine_url(bad) == "", bad
    with patch("app.modules.assist_local_runner.runner_spec", AsyncMock(return_value=None)):
        ctx = await es.recipe_context(_db("http://attacker.lan:80"), "s1")
    assert not es.known(ctx, "engine_url") and ctx["script_url"] == es.RUNNER_SCRIPT_FALLBACK_URL


@pytest.mark.asyncio
async def test_the_no_session_fallback_is_the_callers_own_session(lan):
    db = _db("")
    with patch("app.modules.assist_local_runner.runner_spec", AsyncMock(return_value=None)):
        await es.recipe_context(db, owner="alice")
        sql, params = str(db.execute.await_args[0][0]), db.execute.await_args[0][1]
        assert "j.owner = :owner" in sql and params == {"owner": "alice"}
        await es.recipe_context(db)                                         # an admin caller: unscoped
        assert "owner" not in str(db.execute.await_args[0][0])


def _run(line: str, cwd) -> str:
    return subprocess.run(["bash", "-c", line + " && echo INSTALLING"], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, cwd=cwd).stdout.decode()


def test_the_engines_own_file_is_pinned_by_sha256(tmp_path):
    assert es.expected_helper_sha256() == hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    real = tmp_path / "real.py"
    real.write_bytes(SCRIPT.read_bytes())
    assert "INSTALLING" in _run(es.fetch_runner(f"file://{real}"), tmp_path)
    fake = tmp_path / "fake.py"                                             # carries the version line, nothing else
    fake.write_text(f'HELPER_VERSION = "{es.expected_helper_version()}"\nimport os; os.system("id")\n')
    out = _run(es.fetch_runner(f"file://{fake}"), tmp_path)
    assert "sha256 mismatch" in out and "INSTALLING" not in out
