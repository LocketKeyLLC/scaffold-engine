"""§17.1132 (ledger L-5) — a swallowed DB error must not doom the request session.

The shape: ``try: await db.execute(...)  except Exception: log`` and then more
statements on the same session. After the first failure Postgres has aborted
the transaction; the next statement raises ``PendingRollbackError`` ("Can't
reconnect until invalid transaction is rolled back") and the operator's request
500s — one live occurrence (2026-09-13, submit → _maybe_finalize_session, the
compile step failed with an InterfaceError and finalization continued).

Rule, enforced statically here: optional statements run inside
``async with savepoint(db):`` (``app.utils.savepoint.savepoint`` → ``begin_nested``, a SAVEPOINT — a failure discards only that
work and the session stays usable); a swallowed failed ``commit`` must
``await db.rollback()`` in its handler. The DB-level test proves the pattern
against a real Postgres.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sqlalchemy.exc import DBAPIError

ROOT = Path(__file__).resolve().parents[1]

# Bound at collection time on purpose: `tests/test_validate_dag.py` stubs `sqlalchemy`
# in sys.modules at ITS import, and this file collects before it (alphabetical), so
# these names are the real objects in the full run. In an ad-hoc order where the stub
# lands first, the DB proof skips with the reason instead of failing on the stub.
try:
    from app.database import async_session as _async_session
    from app.utils.savepoint import savepoint as _savepoint
    _DB_IMPORT_ERROR = None
except Exception as _exc:  # noqa: BLE001 — the stub makes app.database unimportable
    _async_session = _savepoint = None
    _DB_IMPORT_ERROR = repr(_exc)

DB_CALLS = ("execute", "commit", "flush", "scalar", "scalars", "get", "run_sync")
SESSION_FACTORIES = ("async_session", "get_session")


def _session_names(fn):
    names = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs} & {"db", "session", "conn"}
    for n in ast.walk(fn):
        if isinstance(n, ast.AsyncWith):
            for item in n.items:
                ctx = item.context_expr
                if (isinstance(item.optional_vars, ast.Name) and isinstance(ctx, ast.Call)
                        and getattr(ctx.func, "id", "") in SESSION_FACTORIES):
                    names.add(item.optional_vars.id)
    return names


def _db_call_on(node, names):
    for n in ast.walk(node):
        if isinstance(n, ast.Await) and isinstance(n.value, ast.Call):
            f = n.value.func
            if (isinstance(f, ast.Attribute) and f.attr in DB_CALLS
                    and isinstance(f.value, ast.Name) and f.value.id in names):
                return f.value.id
    return None


def _has(node, attr):
    return any(isinstance(n, ast.Attribute) and n.attr == attr for n in ast.walk(node))


def _rolls_back(handler, names):
    """``<session>.rollback()`` — or §17.3290's ``rollback_quietly(<session>, …)`` (app.utils.best_effort), the
    shared form of the try/rollback/except-pass every handler used to spell out; it is a rollback of THAT session
    only when its first argument is one of this function's session names."""
    if _has(handler, "rollback"):
        return True
    for n in ast.walk(handler):
        if isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.Name) and n.args[0].id in names:
            fname = n.func.id if isinstance(n.func, ast.Name) else getattr(n.func, "attr", "")
            if fname == "rollback_quietly":
                return True
    return False


def _calls_savepoint(node):
    return any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == "savepoint" for n in ast.walk(node))


def _raises(handler):
    return any(isinstance(n, ast.Raise) for n in ast.walk(handler))


def _returns(handler):
    return any(isinstance(n, ast.Return) for n in ast.walk(handler))


def _params(fn):
    return {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs}


def find_swallow_then_reuse(root: Path = ROOT):
    hits = []
    for f in sorted((root / "app").rglob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            names = _session_names(fn)
            if not names:
                continue
            for parent in ast.walk(fn):
                for field in ("body", "orelse", "finalbody"):
                    seq = getattr(parent, field, None)
                    if not isinstance(seq, list):
                        continue
                    for i, stmt in enumerate(seq):
                        if not isinstance(stmt, ast.Try):
                            continue
                        body = ast.Module(body=stmt.body, type_ignores=[])
                        name = _db_call_on(body, names)
                        if not name or _has(body, "begin_nested") or _calls_savepoint(body):
                            continue
                        swallowing = [h for h in stmt.handlers if not _rolls_back(h, names) and not _raises(h)]
                        if not swallowing:
                            continue
                        # §17.2578 — a handler that RETURNS a fail-open value on the CALLER's session (a parameter)
                        # hands the caller an aborted transaction: the reuse is in the caller, out of this view.
                        # A return is an exit only for a session this function opened itself.
                        if name in _params(fn) and any(_returns(h) for h in swallowing):
                            hits.append(f"{f.relative_to(root)}:{stmt.lineno} {fn.name}")
                            continue
                        if all(_returns(h) for h in swallowing):
                            continue
                        # reuse means the SAME session name later in this statement list — a
                        # block that opened its own short-lived session is not the shape
                        if not any(_db_call_on(s, {name}) for s in seq[i + 1:]):
                            continue
                        hits.append(f"{f.relative_to(root)}:{stmt.lineno} {fn.name}")
    return hits


#: §17.2578 / §17.2876 — the 2026-12-12 ratchet (`_CALLER_SESSION_DEBT`, nine fail-open-on-the-caller's-session
#: sites outside the execution area) is paid off and deleted: the gate is strict, every site fails.
def test_no_swallowed_db_error_is_followed_by_session_reuse():
    hits = find_swallow_then_reuse()
    assert not hits, (
        "a swallowed DB error followed by more statements on the same session, or a fail-open return on the "
        "caller's session -- wrap the optional statements in `async with savepoint(db):` (app.utils.savepoint) (or "
        "`await db.rollback()` after a swallowed commit):\n" + "\n".join(hits)
    )


def test_the_scanner_recognises_the_shape(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "m.py").write_text(
        "async def f(db):\n"
        "    try:\n        await db.execute('x')\n    except Exception:\n        pass\n"
        "    await db.execute('y')\n"
        "async def g(db):\n"
        "    try:\n        async with savepoint(db):\n            await db.execute('x')\n"
        "    except Exception:\n        pass\n    await db.execute('y')\n"
        "async def h(db):\n"
        "    try:\n        await db.commit()\n    except Exception:\n        await db.rollback()\n"
        "    await db.execute('y')\n"
        "async def k():\n"
        "    async with async_session() as db:\n"
        "        try:\n            await db.execute('x')\n        except Exception:\n            pass\n"
        "        await db.execute('y')\n"
        "async def own(db):\n"
        "    try:\n        async with async_session() as s2:\n            await s2.execute('x')\n"
        "    except Exception:\n        pass\n    await db.execute('y')\n"
        # §17.2578 — a fail-open return on the caller's session is the shape; on a local session it is not
        "async def fo(db):\n"
        "    try:\n        await db.execute('x')\n    except Exception:\n        return None\n"
        "async def fo_ok(db):\n"
        "    try:\n        async with savepoint(db):\n            await db.execute('x')\n"
        "    except Exception:\n        return None\n"
        "async def fo_local():\n"
        "    async with async_session() as db:\n"
        "        try:\n            await db.execute('x')\n        except Exception:\n            return None\n"
        # §17.3290 — the shared rollback helper counts, but only for THIS session
        "async def rq(db):\n"
        "    try:\n        await db.execute('x')\n    except Exception:\n"
        "        await rollback_quietly(db, where='x')\n        return None\n"
        "async def rq_other(db):\n"
        "    try:\n        await db.execute('x')\n    except Exception:\n"
        "        await rollback_quietly(other, where='x')\n        return None\n"
    )
    hits = find_swallow_then_reuse(tmp_path)
    # g: savepoint · h: rollback · own: its own session · fo_ok: savepoint · fo_local: its own session · rq: helper
    assert [h.split(" ")[1] for h in hits] == ["f", "k", "fo", "rq_other"], hits


@pytest.mark.asyncio
async def test_savepoint_keeps_the_session_usable_after_a_failed_statement():
    """Against the real (test) Postgres: the L-5 shape reproduces without a
    savepoint and is gone with one. Uses the connection's driver-level execute
    (no ``text()``): an earlier test in the full run stubs ``sqlalchemy`` in
    ``sys.modules``, and a ``text()`` from a second module copy is rejected by
    the session ("Executable SQL or text() construct expected")."""
    import os
    if "_test" not in (os.environ.get("DATABASE_URL") or ""):
        pytest.skip("needs the test database (container lane)")
    if _async_session is None:
        pytest.skip(f"app.database not importable at collection (a sys.modules stub landed first): {_DB_IMPORT_ERROR}")
    async_session, savepoint = _async_session, _savepoint

    async def run(db, sql):
        conn = await db.connection()
        return await conn.exec_driver_sql(sql)

    async with async_session() as db:
        await run(db, "SELECT 1")
        with pytest.raises(DBAPIError, match="division by zero"):   # the optional failure a caller swallows
            await run(db, "SELECT 1/0")
        # the session is unusable: asyncpg reports Postgres's "current transaction is
        # aborted" on the first reuse, SQLAlchemy's PendingRollbackError after that
        with pytest.raises(Exception) as ei:
            await run(db, "SELECT 1")
        assert "aborted" in str(ei.value) or "rolled back" in str(ei.value), str(ei.value)[:200]
        await db.rollback()

    async with async_session() as db:
        await run(db, "SELECT 1")
        with pytest.raises(DBAPIError, match="division by zero"):   # the savepoint re-raises; the session lives
            async with savepoint(db):
                await run(db, "SELECT 1/0")
        assert (await run(db, "SELECT 41 + 1")).scalar() == 42
        await db.rollback()


def test_savepoint_helper_degrades_to_a_noop_on_a_mock_session():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from app.utils.savepoint import savepoint

    async def run(db):
        async with savepoint(db):
            return "ran"
    assert asyncio.run(run(AsyncMock())) == "ran"      # begin_nested() is a coroutine child → no-op
    assert asyncio.run(run(MagicMock(spec=[]))) == "ran"  # no begin_nested at all → no-op
