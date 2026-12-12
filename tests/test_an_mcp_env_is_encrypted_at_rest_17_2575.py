"""§17.2575 — a stdio MCP server's env values are encrypted at rest like its header values (§17.1177); they read
back decrypted, and a row written before the change reads back as stored."""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from app.modules import mcp_registry as mr

TOKEN = "tok-" + "9f3c" * 8


@pytest.mark.integration
async def test_env_values_are_ciphertext_in_the_row_and_plain_on_read(monkeypatch):
    from app.database import async_session
    monkeypatch.setattr(mr.settings, "mcp_allow_stdio", True)
    name = f"t-{uuid.uuid4().hex[:8]}"
    spec = mr.McpServerSpec(name=name, transport="stdio", command="some-mcp", args=[],
                            env={"API_TOKEN": TOKEN, "REGION": "eu-west"}, headers={"Authorization": f"Bearer {TOKEN}"},
                            enabled=False, description="t")
    try:
        async with async_session() as db:
            await mr.upsert_server(db, spec)
            await db.commit()
            raw = (await db.execute(text("SELECT env, headers FROM mcp_servers WHERE name = :n"), {"n": name})).one()
            env = raw[0] if isinstance(raw[0], dict) else json.loads(raw[0])
            assert TOKEN not in json.dumps(env) and all(v.startswith(mr._ENC_PREFIX) for v in env.values())
            back = (await mr._db_servers(db))[name]
            assert back.env == {"API_TOKEN": TOKEN, "REGION": "eu-west"}
            assert back.headers == {"Authorization": f"Bearer {TOKEN}"}
            # a row written before §17.2575 (plaintext env) still reads back as stored
            await db.execute(text("UPDATE mcp_servers SET env = CAST(:e AS jsonb) WHERE name = :n"),
                             {"e": json.dumps({"OLD": "plain"}), "n": name})
            await db.commit()
            assert (await mr._db_servers(db))[name].env == {"OLD": "plain"}
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM mcp_servers WHERE name = :n"), {"n": name})
            await db.commit()
