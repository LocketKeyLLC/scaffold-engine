"""§17.3410 — a coroutine from an AsyncMock that nothing awaited fails the session (tests/conftest.py
pytest_sessionfinish), and the shared session double gives sync results, so the engine's own
``res.first()`` / ``.mappings().all()`` / ``begin_nested()`` work on it."""
from types import SimpleNamespace

import pytest

from tests import conftest
from tests.conftest import make_mock_db, mock_session

_UNAWAITED = "coroutine 'AsyncMockMixin._execute_mock_call' was never awaited"


def _session(*messages):
    reports = [SimpleNamespace(message=m, nodeid="tests/test_x.py::test_y", fslocation=("app/x.py", 7))
               for m in messages]
    reporter = SimpleNamespace(stats={"warnings": reports})
    pm = SimpleNamespace(get_plugin=lambda name: reporter if name == "terminalreporter" else None)
    return SimpleNamespace(config=SimpleNamespace(pluginmanager=pm), exitstatus=0)


def test_an_unawaited_async_mock_fails_the_session(capsys):
    s = _session("DeprecationWarning: something else", _UNAWAITED)
    conftest.pytest_sessionfinish(s, 0)
    assert s.exitstatus == 1
    assert "tests/test_x.py::test_y at ('app/x.py', 7)" in capsys.readouterr().out


def test_other_warnings_leave_the_session_green():
    s = _session("coroutine 'Connection._cancel' was never awaited", "DeprecationWarning: on_event")
    conftest.pytest_sessionfinish(s, 0)
    assert s.exitstatus == 0


async def test_the_session_double_answers_sync_calls_synchronously():
    db = mock_session()
    res = await db.execute("SELECT 1")
    assert not hasattr(res.first(), "__await__")
    assert list(res.mappings()) == []
    async with db.begin_nested():
        db.add(object())
    db.add.assert_called_once()


async def test_make_mock_db_rows_and_savepoint():
    from app.utils.savepoint import savepoint
    db = make_mock_db([{"id": 1}])
    async with savepoint(db):
        res = await db.execute("SELECT id")
    assert res.first() == {"id": 1}
    assert res.mappings().all() == [{"id": 1}]
    db.begin_nested.assert_called_once()


@pytest.mark.parametrize("path", ["app/modules/idea_refinement.py", "app/modules/mcp_registry.py"])
def test_the_two_optional_reads_use_the_shared_savepoint(path):
    from pathlib import Path
    src = Path(path).read_text()
    assert "async with db.begin_nested()" not in src
    assert "async with savepoint(db)" in src


def test_a_connection_left_checked_out_fails_the_session(capsys):
    """§17.3440 — SQLAlchemy's GC reap of a checked-out pooled connection fails the run too."""
    s = _session("SAWarning: The garbage collector is trying to clean up non-checked-in connection <AdaptedConnection>")
    conftest.pytest_sessionfinish(s, 0)
    assert s.exitstatus == 1
    assert "§17.3440" in capsys.readouterr().out
