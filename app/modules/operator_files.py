"""§17.3960 — a file from the operator's own run, attached to a step: read word for word, kept across resets.

Live (job 62bcf026 T13, the test record, 2026-12-27): the operator's measured run wrote `benchmark_comparison.json`
-- every question's answer, `warning`, `forced`, survivors and eliminations at every cut-off -- and the record was
asked for per-question warning flags. The only way the run reached the step was a review note typed from the file;
that note carried the scores and answers and dropped the flags, so the record could not state them and the coherence
check (T15) called it a reporting gap. The engine had no way to hand a step the operator's file itself.

A file is stored on the step (``tool_config.operator_files``: name, content, sha256, when, who), so a reset or a
send-back keeps it; attaching or removing one is a `dag_node_edits` row with its pre-image (§17.1047). The step's prompt
carries each file whole (`render`), and its value check counts the file's text as the operator's confirmed words
(`text_of`), not as plan. A file over the size limit is refused, never cut.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings

logger = logging.getLogger("scaffold")

KEY = "operator_files"
_NAME_RE = re.compile(r"^[\w][\w .,()+-]{0,119}$")


def files_of(tool_config) -> list[dict]:
    """The files attached to a step, from its ``tool_config`` (a dict or its JSON text); [] when none."""
    tc = tool_config
    if isinstance(tc, str):
        try:
            tc = json.loads(tc)
        except (ValueError, TypeError):
            return []
    if not isinstance(tc, dict):
        return []
    return [f for f in (tc.get(KEY) or []) if isinstance(f, dict) and f.get("name") and isinstance(f.get("content"), str)]


def render(files: Optional[list]) -> str:
    """The prompt block: each file whole, under its name, as the operator's own results ('' when none)."""
    if not files:
        return ""
    parts = ["\n\nFILES FROM THE OPERATOR'S OWN RUN -- attached to this step by the operator. They are the record of "
             "what actually happened: every number, flag and result you state about that run comes from here, copied "
             "exactly, never estimated or recalled. Where they disagree with a note or with an earlier draft, the files "
             "win."]
    for f in files:
        parts.append(f"\n\n<operator_file name=\"{f['name']}\">\n{f['content']}\n</operator_file>")
    return "".join(parts) + "\n"


_BLOCK_RE = re.compile(r'<operator_file name="[^"\n]*">\n(.*?)\n</operator_file>', re.S)


def text_in(prompt_text: str) -> str:
    """The text of the files `render` put in ``prompt_text``, for the value check's confirmed tier ('' when none)."""
    return "\n".join(_BLOCK_RE.findall(prompt_text or ""))


async def _row(db: AsyncSession, job_id: str, node_key: str):
    return (await db.execute(text(
        "SELECT tool_config FROM dag_nodes WHERE job_id = :j AND node_key = :nk"),
        {"j": job_id, "nk": node_key})).mappings().first()


def _summary(files: list[dict]) -> list[dict]:
    return [{"name": f["name"], "chars": len(f["content"]), "sha256": f.get("sha256"), "added_at": f.get("added_at"),
             "added_by": f.get("added_by")} for f in files]


async def list_files(db: AsyncSession, job_id: str, node_key: str) -> dict:
    row = await _row(db, job_id, node_key)
    if row is None:
        return {"error": f"node {node_key} not found", "http_status": 404}
    return {"node_key": node_key, "files": _summary(files_of(row["tool_config"]))}


async def _write(db: AsyncSession, job_id: str, node_key: str, tc: dict, files: list[dict]) -> None:
    tc = {**tc, KEY: files} if files else {k: v for k, v in tc.items() if k != KEY}
    await db.execute(text(
        "UPDATE dag_nodes SET tool_config = CAST(:tc AS JSONB), updated_at = NOW() WHERE job_id = :j AND node_key = :nk"),
        {"tc": json.dumps(tc) if tc else None, "j": job_id, "nk": node_key})


def _config(raw) -> dict:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = None
    return dict(raw) if isinstance(raw, dict) else {}


async def attach(db: AsyncSession, job_id: str, node_key: str, *, name: str, content: str,
                 edited_by: Optional[str]) -> dict:
    """Attach (or replace, by name) one file. Refused -- never cut -- when it is too large or there are too many."""
    from app.modules.node_editor import _audit
    name = (name or "").strip()
    if not _NAME_RE.match(name):
        return {"error": "name must be a plain file name (letters, digits, space . , ( ) + - _; at most 120 chars)",
                "http_status": 422}
    if not (content or "").strip():
        return {"error": "the file is empty", "http_status": 422}
    if len(content) > settings.operator_file_max_chars:
        return {"error": f"{name} is {len(content):,} characters; a step takes files up to "
                         f"{settings.operator_file_max_chars:,} (operator_file_max_chars) -- refused, not cut",
                "http_status": 413}
    row = await _row(db, job_id, node_key)
    if row is None:
        return {"error": f"node {node_key} not found", "http_status": 404}
    tc = _config(row["tool_config"])
    before = files_of(tc)
    kept = [f for f in before if f["name"] != name]
    if len(kept) >= settings.operator_files_max_per_step:
        return {"error": f"{node_key} already has {len(kept)} files (operator_files_max_per_step); remove one first",
                "http_status": 409}
    entry = {"name": name, "content": content, "sha256": hashlib.sha256(content.encode()).hexdigest(),
             "added_at": datetime.now(timezone.utc).isoformat(), "added_by": edited_by}
    files = kept + [entry]
    await _write(db, job_id, node_key, tc, files)
    await _audit(db, job_id, node_key, "file_attached", {KEY: before}, {KEY: _summary(files)}, edited_by)
    await db.commit()
    logger.info("operator_file_attached job=%s node=%s name=%s chars=%d replaced=%s", job_id, node_key, name,
                len(content), len(kept) < len(before))
    return {"status": "ok", "node_key": node_key, "files": _summary(files)}


async def remove(db: AsyncSession, job_id: str, node_key: str, *, name: str, edited_by: Optional[str]) -> dict:
    from app.modules.node_editor import _audit
    row = await _row(db, job_id, node_key)
    if row is None:
        return {"error": f"node {node_key} not found", "http_status": 404}
    tc = _config(row["tool_config"])
    before = files_of(tc)
    files = [f for f in before if f["name"] != name]
    if len(files) == len(before):
        return {"error": f"{node_key} has no file named {name!r}", "http_status": 404}
    await _write(db, job_id, node_key, tc, files)
    await _audit(db, job_id, node_key, "file_removed", {KEY: before}, {KEY: _summary(files)}, edited_by)
    await db.commit()
    logger.info("operator_file_removed job=%s node=%s name=%s", job_id, node_key, name)
    return {"status": "ok", "node_key": node_key, "files": _summary(files)}
