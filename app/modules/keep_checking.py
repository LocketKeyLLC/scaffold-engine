"""§17.2311 — "Keep checking this": a finished job's own checks, re-run on a schedule, with a push when one fails.

Live, 2026-10-19: the "re-check everything still works" pass (17/17 + 7/7) was a job the operator started by
hand. Every run step already records the checks that proved it (`## Verify results`, `$ <command>` then its
output) — the evidence for "is it still true" was sitting on the job.

The checks are the job's own, re-run read-only through the runner (`assist_local_runner.run_probes`, which
gates each with `read_only_command` again), and judged by the SAME judge the run path uses
(`supervised_runs._verify_verdicts`), with the recorded output as the expectation. Asymmetric like §17.1233:
only `contradicted` is a failure; a check that could not be read is "not read", never "failed".
State lives on the job (`metadata.keep_checking`): no migration.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import text

logger = logging.getLogger("scaffold")

KIND = "job.check_failed"
EVERY_HOURS = (6, 24, 168)
MAX_CHECKS = 30              # a 300-step job keeps its LAST 30 checks: the state the job ended in
_SECTION = re.compile(r"^## Verify results\s*$", re.M)


#: §17.2373 — the frame's own list of checks, which the engine writes ABOVE any machine output
#: (`_frame_runbook`: "## Verify" then a ```bash block, one command per line)
_FRAME_VERIFY = re.compile(r"^## Verify\s*\n```bash\n(.*?)\n```", re.M | re.S)


def checks_in(output_text: str) -> list[dict]:
    """Pure: ``[{command, recorded}]`` from a step's `## Verify results` section (`$ cmd` then its output).

    §17.2373 — a `$ ` line starts a check only when it IS one of the frame's own verify commands (the `## Verify`
    block the engine wrote before anything ran): the results are written unindented, so a line of MACHINE output
    that begins `$ ` became a scheduled command. A step whose record has no such block yields nothing to re-run."""
    text_ = output_text or ""
    fv = _FRAME_VERIFY.search(text_)
    m = _SECTION.search(text_)
    if not m or not fv:
        return []
    known = {ln.strip() for ln in fv.group(1).splitlines() if ln.strip()}
    body = text_[m.end():]
    nxt = re.search(r"^## ", body, re.M)
    if nxt:
        body = body[:nxt.start()]
    out: list[dict] = []
    for line in body.splitlines():
        if line.startswith("$ ") and line[2:].strip() in known:
            out.append({"command": line[2:].strip(), "recorded": []})
        elif out:
            out[-1]["recorded"].append(line)
    return [{"command": c["command"], "recorded": "\n".join(c["recorded"]).strip()} for c in out if c["command"]]


def plan_checks(nodes: list[dict]) -> list[dict]:
    """Pure: the job's checks — read-only only, each command once (the last step that ran it wins), the last
    MAX_CHECKS by plan order. ``[{node_key, title, command, recorded}]``."""
    from app.modules.assist_state_check import read_only_command
    by_cmd: dict[str, dict] = {}
    for n in sorted(nodes, key=lambda n: n.get("execution_order") or 0):
        if n.get("status") != "done":
            continue
        for c in checks_in(n.get("output_text") or ""):
            if read_only_command(c["command"]):
                by_cmd.pop(c["command"], None)
                by_cmd[c["command"]] = {"node_key": n["node_key"], "title": n.get("title") or "", **c}
    return list(by_cmd.values())[-MAX_CHECKS:]


def is_due(state: Optional[dict], now: datetime) -> bool:
    s = state or {}
    hours = int(s.get("every_hours") or 0)
    if hours <= 0:
        return False
    last = s.get("last_run")
    if not last:
        return True
    try:
        t = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
    except ValueError:
        return True
    return now - t >= timedelta(hours=hours)


async def run_checks(db, job_id: str) -> dict[str, Any]:
    """Run the job's checks now; record and return ``{at, total, held, failed:[…], unread}``."""
    from app.modules import assist_local_runner as _lr
    from app.modules.supervised_runs import _verify_verdicts
    rows = [dict(r) for r in (await db.execute(text(
        "SELECT node_key, title, status, execution_order, output_text FROM dag_nodes WHERE job_id = :j"),
        {"j": job_id})).mappings()]
    checks = plan_checks(rows)
    now = datetime.now(timezone.utc).isoformat()
    result: dict[str, Any] = {"at": now, "total": len(checks), "held": 0, "failed": [], "unread": 0}
    if not checks:
        result["note"] = "this job recorded no checks the engine can re-run"
        return await _record(db, job_id, result)
    spec = await _lr.runner_spec(db)
    if spec is None:
        result["unread"] = len(checks)
        result["note"] = "no runner is connected"
        return await _record(db, job_id, result)
    # §17.2372 — the way the first verify ran them: a `$NAME` check with its stored value (run_verify's supervised
    # path), a plain one read-only; a check whose value is not held is not sent and counts as unread below
    from app.modules.supervised_runs import run_checks_with_their_values
    pasted, _executed, _unread = await run_checks_with_their_values(db, spec, [c["command"] for c in checks])
    sections = dict(re.findall(r"^== (V\d+) ==\n(.*?)(?=^== V\d+ ==|\Z)", pasted or "", re.M | re.S))
    for i, c in enumerate(checks, 1):
        vid = f"V{i}"
        if vid not in sections:
            result["unread"] += 1
            continue
        verdicts = await _verify_verdicts(c["title"], [c["command"]], f"== V1 ==\n{sections[vid]}",
                                          expects={c["command"]: _stable_expect(c["recorded"])})
        v = (verdicts or [{}])[0]
        if v.get("verdict") == "contradicted":
            result["failed"].append({"node_key": c["node_key"], "title": c["title"], "command": c["command"],
                                     "reason": str(v.get("reason") or "")[:300]})
        else:
            result["held"] += 1
    return await _record(db, job_id, result)


def _stable_expect(recorded: str) -> str:
    """The recorded output as the judge's literal expectation only when it is short and single-line (`1`,
    `active`, `running`) — a long multi-line record carries counters and times, so the judge reads it instead."""
    r = (recorded or "").strip()
    return r if r and "\n" not in r and len(r) <= 60 else ""


async def _record(db, job_id: str, result: dict) -> dict:
    await db.execute(text(
        "UPDATE jobs SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{keep_checking}', "
        "COALESCE(metadata->'keep_checking', '{}'::jsonb) || CAST(:patch AS jsonb)) WHERE id = :j"),
        {"j": job_id, "patch": __import__("json").dumps({"last_run": result["at"], "last_result": result})})
    await db.commit()
    return result


async def tick(now: Optional[datetime] = None) -> dict:
    """The sweep: run every due job's checks; push one alert per failed check (per day). Never raises."""
    from app.config import settings
    if not settings.keep_checking_enabled:
        return {"skipped": "keep_checking_enabled=false"}
    from app.database import async_session
    from app.observability import alerts
    now = now or datetime.now(timezone.utc)
    ran: list[str] = []
    try:
        async with async_session() as db:
            jobs = [dict(r) for r in (await db.execute(text(
                "SELECT id, title, metadata->'keep_checking' AS kc FROM jobs "
                "WHERE metadata ? 'keep_checking' AND status = 'completed'"))).mappings()]
        for j in jobs:
            if not is_due(j["kc"] if isinstance(j["kc"], dict) else None, now):
                continue
            async with async_session() as db:
                res = await run_checks(db, str(j["id"]))
            ran.append(str(j["id"]))
            for f in res["failed"]:
                await alerts.emit(
                    kind=KIND, severity="warning",
                    message=f"Step {f['node_key']} ({f['title'][:80]}) no longer holds: {f['reason'][:200]}",
                    payload={"job_id": str(j["id"]), "node_key": f["node_key"], "href": f"/ui/#/job/{j['id']}/output",
                             "title": f"Check failed: {str(j['title'] or 'a job')[:120]}"},
                    dedup_key=f"{KIND}:{j['id']}:{f['node_key']}:{now.date().isoformat()}", cooldown_seconds=20 * 3600)
    except Exception as exc:
        logger.error('event="keep_checking_tick_failed" err=%r', exc)
        return {"error": repr(exc)}
    if ran:
        logger.info('event="keep_checking_ran" jobs=%s', ",".join(ran))
    return {"ran": ran}
