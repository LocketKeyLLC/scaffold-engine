"""§17.4180 — the files of the jobs a job builds on, written onto the machine by the engine itself.

A job that `builds_on` a finished job stands on that job's code (§17.1811, `engine_source.code_rows`), but the code
lives in the engine, not on the operator's machine. A hands-on step that needs it there could only ask for "the
folder holding job X's files" -- a folder that may never have existed. Live (job c937f020 T1, 2027-01-01 21:37): T1
asked for job 62bcf026's folder; no copy of its engine.py / harness.py / cli.py was anywhere under the operator's home.

The engine holds the exact bytes, so it writes them: each held file goes to ``/tmp/scaffold-<job8>-<name>`` through
the runner's file channel (the runner writes only under /tmp by default, into an existing directory), in the block
the operator approves -- the approval covers each file's path and digest. The step's own commands copy them where
the step needs them and check each against the digest the draft was given. The model never retypes the code.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass

from sqlalchemy import text

logger = logging.getLogger("scaffold")

#: where the runner's file channel may write (its default allow-list root) -- flat, so the parent always exists
HELD_DIR = "/tmp"  # noqa: S108 — the runner's write root, not a temp file of ours


@dataclass(frozen=True)
class HeldFile:
    job8: str
    name: str
    content: str

    @property
    def path(self) -> str:
        return f"{HELD_DIR}/scaffold-{self.job8}-{self.name}"

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content.encode()).hexdigest()


async def builds_on_files(db, job_id: str) -> list[HeldFile]:
    """The finished code files of each job ``job_id`` builds on (its done CodeGen steps, named as the sandbox names
    them, `sibling_files`); [] when it builds on nothing."""
    from app.sandbox.job_files import sibling_files
    prior = (await db.execute(text(
        "SELECT CASE WHEN jsonb_typeof(metadata->'builds_on') = 'array' THEN metadata->'builds_on' ELSE '[]'::jsonb END "
        "FROM jobs WHERE id = :j"), {"j": job_id})).scalar() or []
    out: list[HeldFile] = []
    for jid in prior:
        rows = (await db.execute(text(
            "SELECT node_key, output_text FROM dag_nodes WHERE job_id = CAST(:j AS uuid) "
            "AND lower(coalesce(tool, '')) = 'codegen' AND status = 'done' AND output_text IS NOT NULL "
            "ORDER BY execution_order"), {"j": str(jid)})).mappings().all()
        files, _own = sibling_files([dict(r) for r in rows], "", "")
        out += [HeldFile(str(jid)[:8], name, body) for name, body in files.items() if body.strip()]
    return out


#: §17.4181 — how much of one held file's outline the draft is shown
OUTLINE_CHARS = 8_000


def outline(h: HeldFile) -> str:
    """§17.4181 — what a held file defines, as the sandbox step's plan sees it (`sandbox_step.plan_prompt`): its
    interface (constants, signatures, one-line docstrings) and, for a command line, each command and option whole.

    Live (job c937f020 T2, 2027-01-01 22:40): told only the held files' names and digests, T2 asked the operator for
    job 62bcf026's task_set.jsonl -- which harness.py embeds and writes itself (`ensure_task_set(path)`: "Write the
    embedded task set to `path` when it is missing"). T1's first draft had invented `harness.py --task-set … --out …`
    for the same reason."""
    if not h.name.endswith(".py"):
        return ""
    from app.modules.code_interface import python_interface
    from app.modules.sandbox_step import _cli_lines
    iface = (python_interface(f"```python\n{h.content}\n```") or "").strip()
    cli = _cli_lines(h.content)
    text_out = iface + ("\nIts command line:\n" + "\n".join(cli) if cli else "")
    return text_out[:OUTLINE_CHARS] + (" …(cut)" if len(text_out) > OUTLINE_CHARS else "")


def held_block(held: list[HeldFile]) -> str:
    """The draft's view: what the engine holds, what each file defines (§17.4181), and how a step gets it on the
    machine ('' when nothing)."""
    if not held:
        return ""
    jobs = ", ".join(dict.fromkeys(f"job {h.job8}" for h in held))
    lines = "\n".join(f"- `{h.name}` (from job {h.job8}): `{h.path}`, sha256 `{h.sha256}`" for h in held)
    shapes = "\n\n".join(f"`{h.name}` defines:\n{o}" for h in held if (o := outline(h)))
    return ("\n\nFILES THIS JOB BUILDS ON — " + jobs + "'s finished files are held by the ENGINE, not on this machine: "
            "there is no folder of " + jobs + " to find or ask for, so never ask the operator for one. If this step "
            "needs one of them on the machine, name its path below in a command: the engine writes that exact file "
            "there before your commands run, in the block the operator approves. Copy it where the step needs it "
            "(`cp <held path> <folder>/<name>`) and check the copy (`sha256sum <folder>/<name>`, against the value "
            "below). Never retype, edit or write these files yourself, and do not copy one a step does not need:\n"
            + lines
            + ("\n\nWhat they define — use these functions, commands and options as they are; a file or value one "
               "of them writes or holds (an embedded data set, a default path) comes from it, never from the operator, "
               "and an option not listed here does not exist:\n" + shapes if shapes else ""))


def attach(files: list[dict], texts: list[str], held: list[HeldFile] | None) -> list[dict]:
    """``files`` plus each held file whose path the block's commands or checks name, with the engine's exact bytes
    (``verbatim``: never filled or scanned for placeholders). A file the draft wrote at a held path is replaced by
    the held bytes."""
    if not held:
        return files
    block = "\n".join(str(t) for t in texts or [])
    named = [h for h in held if h.path in block]
    if not named:
        return files
    paths = {h.path for h in named}
    kept = [f for f in files or [] if str((f or {}).get("path") or "") not in paths]
    logger.info("held_files_attached files=%s", [h.path for h in named])
    return kept + [{"path": h.path, "content": h.content, "verbatim": True} for h in named]

