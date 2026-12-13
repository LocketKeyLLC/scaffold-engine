"""§17.2531 — reset mode is set by the note that declares it and cleared by the next commit / fact capture.

On the real row: the mark rides the stored note (record_note), the renderer
honours it, and the one-statement clear ends it without touching the other notes."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from app.database import async_session

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.timeout(900)]


async def test_the_rebuild_mark_is_set_by_the_note_and_cleared_once(tracked_jobs):
    from app.modules import assist_agent, assist_notes
    from app.modules.assist_render import render_session_memory
    jid = str(uuid.uuid4())
    tracked_jobs.append(jid)
    async with async_session() as db:
        await db.execute(text("INSERT INTO jobs (id, title, status, input_text, job_type) "
                              "VALUES (:j, '§17.2531 reset', 'awaiting_assist', 'x', 'legacy')"), {"j": jid})
        await db.execute(text(
            "INSERT INTO dag_nodes (job_id,node_key,title,description,node_type,status,depends_on,"
            "execution_order,tool,prompt_template) VALUES (:j,'T1','T1','T1','task','pending','{}',0,'LLM','T1')"),
            {"j": jid})
        await db.commit()
        sess = await assist_agent.start_assist_session(job_id=jid, db=db)
        sid = str(sess.get("session_id") or sess.get("id"))
        await assist_notes.record_note(session_id=sid, text_="the box has 16 GB of RAM", kind="constraint", db=db)
        n = await assist_notes.record_note(session_id=sid, text_="let's rebuild VM 106 from scratch",
                                           kind="decision", db=db)
        assert n["reset"] == {"active": True, "entity": {"label": "VM 106", "id": "106"}}
        notes = await assist_notes.list_notes(session_id=sid, db=db)
        env = {"facts": ["VM 106 boots from scsi0", "CT 104 runs caddy"], "substitutions": {}, "profile": ""}
        assert "CHANGED DIRECTION for VM 106" in render_session_memory(env, notes)
        assert await assist_notes.clear_reset_marks(session_id=sid, db=db) is True
        assert await assist_notes.clear_reset_marks(session_id=sid, db=db) is False      # nothing left to clear
        notes = await assist_notes.list_notes(session_id=sid, db=db)
        assert [x["text"] for x in notes] == ["the box has 16 GB of RAM", "let's rebuild VM 106 from scratch"]
        assert notes[1]["reset"]["active"] is False and "reset" not in notes[0]
        assert "CHANGED DIRECTION" not in render_session_memory(env, notes)
        # said again → current again
        await assist_notes.record_note(session_id=sid, text_="let's rebuild VM 106 from scratch",
                                       kind="decision", db=db)
        notes = await assist_notes.list_notes(session_id=sid, db=db)
        assert notes[1]["reset"]["active"] is True and len(notes) == 2
