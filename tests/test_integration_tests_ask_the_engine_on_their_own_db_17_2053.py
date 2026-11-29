"""§17.2053 — an integration test must ask an engine that reads the database it wrote.

The test process's database is the TEST database: tests/conftest.py refuses any
``DATABASE_URL`` whose name does not end in ``_test`` (§17.1108). The running
orchestrator (``scaffold-orchestrator:8000`` / ``localhost:8000``) reads
PRODUCTION. So a tests/integration module that seeds rows through
``async_session`` (or the conftest fixtures built on it) and then calls that
engine over HTTP can never find its rows: on main 6e4aa3b3 six files did exactly
this and produced 14 ``assert 404 == 200`` failures (``spec <uuid> not found``,
``job <uuid> not found`` ...), unseen because CI's Tier 2 is gated off and the
Postgres-only lane skipped them as ``needs_orchestrator``.

The fix is to ask an engine on the same database: in-process through
``engine_client`` (tests/integration/conftest.py) or an engine subprocess the
test starts itself on its own port (test_runner_loop_live.py's pattern). This
gate fails any module that pairs a test-DB write with the live engine, using
``_live_write_guard.targets_live_engine`` — the suite's one definition of "the
live engine" — so the two cannot drift apart.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from tests._live_write_guard import targets_live_engine

pytestmark = pytest.mark.smoke

INTEGRATION_DIR = Path(__file__).resolve().parent / "integration"

#: What says "this module reads/writes the test process's database": the session
#: factory itself, or a tests/integration/conftest.py fixture built on it.
_TEST_DB_TOKENS = ("async_session", "insert_job", "db_session", "track_job", "tracked_jobs")

#: A URL fragment inside any string literal (including f-string parts).
_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s\"'{}]+", re.IGNORECASE)


def _string_fragments(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def _live_engine_urls(source: str) -> list[str]:
    """Every literal URL in ``source`` that addresses the running orchestrator.

    A URL whose port is filled in by formatting (``f"http://127.0.0.1:{PORT}"``
    leaves the fragment ``http://127.0.0.1:``) is an engine the test starts for
    itself and is not judged.
    """
    hits = []
    for frag in _string_fragments(ast.parse(source)):
        for url in _URL.findall(frag):
            if url.endswith(":"):
                continue
            if targets_live_engine(url):
                hits.append(url)
    return hits


def _touches_test_db(source: str) -> bool:
    tree = ast.parse(source)
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {a.arg for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
              for a in n.args.args}
    names |= {alias.asname or alias.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
              for alias in n.names}
    return any(t in names for t in _TEST_DB_TOKENS)


def _marks_needs_orchestrator(source: str) -> bool:
    tree = ast.parse(source)
    return any(isinstance(n, ast.Attribute) and n.attr == "needs_orchestrator" for n in ast.walk(tree))


def offence(source: str) -> str | None:
    """Why this module asks the wrong engine for its rows, or None."""
    if not _touches_test_db(source):
        return None
    urls = _live_engine_urls(source)
    if urls:
        return f"uses the test DB and calls the live engine at {urls[0]}"
    if _marks_needs_orchestrator(source):
        return "uses the test DB and is marked needs_orchestrator (calls the live engine)"
    return None


def offenders(root: Path) -> list[str]:
    out = []
    for path in sorted(root.glob("test_*.py")):
        why = offence(path.read_text(encoding="utf-8"))
        if why:
            out.append(f"{path.name}: {why}")
    return out


def test_no_integration_test_asks_the_live_engine_for_rows_it_wrote_to_the_test_db():
    assert INTEGRATION_DIR.is_dir(), INTEGRATION_DIR
    found = offenders(INTEGRATION_DIR)
    assert not found, (
        "these tests/integration modules seed the TEST database (§17.1108) and then ask "
        "the running orchestrator, which reads PRODUCTION — every lookup 404s. Call the "
        "app in-process with the `engine_client` fixture, or start an engine of your own "
        "on another port (§17.2053):\n  " + "\n  ".join(found)
    )


# -- the gate must bite (a hit) and must not fire on the fixed shapes (a miss) ------

_MAIN_SHAPE = '''
import httpx
from app.database import async_session
ORCHESTRATOR_URL = "http://scaffold-orchestrator:8000"

async def test_confirm(inserted_spec):
    async with httpx.AsyncClient(timeout=10.0) as client:
        await client.post(f"{ORCHESTRATOR_URL}/specs/x/confirm")
'''

_LOCALHOST_SHAPE = '''
from app.database import async_session
BASE_URL = "http://localhost:8000"
'''

_MARKER_ONLY_SHAPE = '''
import pytest
pytestmark = pytest.mark.needs_orchestrator

async def test_x(insert_job):
    pass
'''

_FIXED_SHAPE = '''
from app.database import async_session

async def test_confirm(engine_client, inserted_spec):
    async with engine_client(timeout=10.0) as client:
        await client.post("/specs/x/confirm")
'''

_OWN_ENGINE_SHAPE = '''
from app.database import async_session
ENGINE_PORT = 8001
BASE = f"http://127.0.0.1:{ENGINE_PORT}"
'''

_NO_DB_SHAPE = '''
import httpx
async def test_health():
    httpx.get("http://scaffold-orchestrator:8000/health")
'''


@pytest.mark.parametrize("source", [_MAIN_SHAPE, _LOCALHOST_SHAPE, _MARKER_ONLY_SHAPE])
def test_the_gate_flags_a_test_db_write_paired_with_the_live_engine(source):
    assert offence(source)


@pytest.mark.parametrize("source", [_FIXED_SHAPE, _OWN_ENGINE_SHAPE, _NO_DB_SHAPE])
def test_the_gate_passes_an_engine_on_the_same_db_or_no_db_at_all(source):
    assert offence(source) is None


# -- §17.2085 — no integration-marked module names the live engine at all -----------
#
# The gate above needed a test-DB token, so it never looked at
# tests/test_integration.py: that module reaches the test database through the
# APP (`from app.main import app`), not through a session fixture, and its
# test_job_submission POSTed /ideas to http://localhost:8000 — failing every run
# in a throwaway lane (nothing listens there) and writing a real job when run
# inside the orchestrator container. Every integration-marked module, wherever
# it lives, runs on the test database (§17.1108), so none of them has a reason
# to address the running orchestrator. The runtime half is
# `_live_write_guard.install_engine_guard()`; this is the static half, so the
# defect is caught by ci-tier-0 even though the integration lane runs rarely.

TESTS_DIR = Path(__file__).resolve().parent


def _is_integration_marked(source: str, in_integration_dir: bool) -> bool:
    if in_integration_dir:
        return True
    tree = ast.parse(source)
    return any(isinstance(n, ast.Attribute) and n.attr == "integration"
               and isinstance(n.value, ast.Attribute) and n.value.attr == "mark"
               for n in ast.walk(tree))


def integration_live_engine_offenders(root: Path) -> list[str]:
    out = []
    integration_dir = root / "integration"
    for path in sorted(root.rglob("test_*.py")):
        source = path.read_text(encoding="utf-8")
        if not _is_integration_marked(source, integration_dir in path.parents):
            continue
        urls = _live_engine_urls(source)
        if urls:
            out.append(f"{path.relative_to(root)}: addresses the live engine at {urls[0]}")
    return out


def test_no_integration_marked_module_addresses_the_live_engine():
    found = integration_live_engine_offenders(TESTS_DIR)
    assert not found, (
        "these integration-marked modules run on the TEST database (§17.1108) but "
        "address the running orchestrator, which reads PRODUCTION. Use the in-process "
        "`client` / `engine_client` fixture (httpx.ASGITransport) or start an engine of "
        "your own on another port (§17.2085):\n  " + "\n  ".join(found)
    )


_PRE_2085_SHAPE = '''
import httpx, pytest
pytestmark = pytest.mark.integration

async def test_job_submission():
    async with httpx.AsyncClient(base_url="http://localhost:8000") as live:
        await live.post("/ideas", json={})
'''

_DECORATED_SHAPE = '''
import pytest, requests

@pytest.mark.integration
def test_x():
    requests.get("http://127.0.0.1:8000/health")
'''

_POST_2085_SHAPE = '''
import pytest
pytestmark = pytest.mark.integration

async def test_job_submission(client):
    await client.post("/ideas", json={})
'''

_UNIT_FIXTURE_SHAPE = '''
def test_a_step_text_mentions_the_health_url():
    assert "curl -s http://localhost:8000/health" in render()
'''

_OWN_PORT_SHAPE = '''
import pytest
pytestmark = pytest.mark.integration
BASE = "http://127.0.0.1:8003"
'''


@pytest.mark.parametrize("source", [_PRE_2085_SHAPE, _DECORATED_SHAPE])
def test_the_integration_gate_flags_a_live_engine_url(source, tmp_path):
    (tmp_path / "test_a.py").write_text(source)
    (tmp_path / "test_b.py").write_text(_POST_2085_SHAPE)
    found = integration_live_engine_offenders(tmp_path)
    assert [f.split(":", 1)[0] for f in found] == ["test_a.py"]


@pytest.mark.parametrize("source", [_POST_2085_SHAPE, _UNIT_FIXTURE_SHAPE, _OWN_PORT_SHAPE])
def test_the_integration_gate_passes_an_own_engine_or_a_unit_fixture_string(source, tmp_path):
    (tmp_path / "test_a.py").write_text(source)
    (tmp_path / "test_b.py").write_text(_POST_2085_SHAPE)
    assert integration_live_engine_offenders(tmp_path) == []


def test_the_integration_gate_reads_the_integration_dir_without_a_marker(tmp_path):
    (tmp_path / "integration").mkdir()
    (tmp_path / "integration" / "test_c.py").write_text('BASE_URL = "http://localhost:8000"\n')
    (tmp_path / "test_d.py").write_text('BASE_URL = "http://localhost:8000"\n')  # unit: not judged
    assert [f.split(":", 1)[0] for f in integration_live_engine_offenders(tmp_path)] == ["integration/test_c.py"]
