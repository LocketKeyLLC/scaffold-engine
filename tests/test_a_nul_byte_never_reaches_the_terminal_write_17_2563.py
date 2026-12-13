"""§17.2563 (backstop) — the Phase-3 terminal writes accept text carrying NUL bytes: Postgres refuses U+0000 in
text/jsonb, the write raised and the step stayed `running`. Real rows."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text


@pytest.mark.integration
async def test_terminal_write_and_log_strip_nul():
    from app.database import async_session
    from app.modules import execution_agent as ea
    jid = str(uuid.uuid4())
    try:
        async with async_session() as db:
            await db.execute(text("INSERT INTO jobs (id, title, status) VALUES (:id, 'x', 'running')"), {"id": jid})
            nid = (await db.execute(text(
                "INSERT INTO dag_nodes (job_id, node_key, title, status, execution_order) "
                "VALUES (:j, 'T1', 'one', 'running', 0) RETURNING id"), {"j": jid})).scalar()
            await db.commit()
        async with async_session() as db:
            ok = await ea._set_node_status(db, str(nid), "done", output="def f():\x00\n    return 1\x00",
                                           verification_reason="ok\x00", expected_status="running")
            await ea._log_execution(db, jid, str(nid), "info", "done\x00",
                                    {"draft": "a\x00b", "items": ["\x00x", {"k": "v\x00"}]})
        assert ok
        async with async_session() as db:
            out, st = (await db.execute(text("SELECT output_text, status FROM dag_nodes WHERE id = :i"),
                                        {"i": nid})).one()
            det = (await db.execute(text("SELECT details FROM execution_logs WHERE job_id = :j"), {"j": jid})).scalar()
        assert st == "done" and out == "def f():\n    return 1"
        assert det == {"draft": "ab", "items": ["x", {"k": "v"}]}
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM execution_logs WHERE job_id = :j"), {"j": jid})
            await db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": jid})
            await db.commit()
