#!/usr/bin/env python3
"""§17.2211 — replay the planner over the jobs this engine already planned. Read-only.

Two modes, both run inside the dev image with the live DATABASE_URL (``make``-free; see the PR for the one-liner):

    python3 scripts/plan_replay.py                    # offline: every stored plan through the deterministic checks
    python3 scripts/plan_replay.py --json out.json    # ... and the per-job rows as JSON
    python3 scripts/plan_replay.py --generate --jobs 5b4880c0,69fe61c4 --runs 3 --temperature 0 --out t0.json
                                                     # re-ask the planner model on stored briefs (costs model calls)
    python3 scripts/plan_replay.py --critic --out critic.json
                                                     # §17.2259: the coverage critic over every stored plan
                                                     # (one model call per planned job)

Offline mode calls no model: it reads each job's brief and the nodes its plan inserted (the rows sharing the
earliest ``created_at`` -- one INSERT transaction), rebuilds the planner's task list from them, and reports what the
deterministic passes see: same-title step pairs as stored and after §17.2210's naming, steps whose notes state no
"Done when" (what §17.2209's flag would give a bar), steps with ``planned_outputs`` kept, and operator decisions
that wait on build steps.

``--generate`` re-runs ``_generate_dag_with_validator`` (the planner model + its validator loop, exactly as
``generate_dag`` builds its brief) ``--runs`` times per job at ``--temperature`` and reports how stable the plans are
(node count, mean pairwise title overlap). It is how a planner change (temperature, prompt) is measured before it
ships. It persists nothing: every database connection this process opens is ``default_transaction_read_only``, so
the engine's own telemetry writes (``llm_call_logs``, ``llm_traces``) fail and are dropped by their fail-soft
handlers -- nothing reaches the live tables.
"""
from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import re
import sys
from typing import Any

_SPLIT_NOTE_RE = re.compile(r"^Verify: (?P<clause>.*?)\. \(split from (?P<orig>[^:]+): (?P<name>.*)\)\s*$", re.S)
_DONE_WHEN_RE = re.compile(r"\bdone when\b", re.IGNORECASE)


def _read_only_database() -> None:
    """Rebind ``app.database``'s engine and session factory to a read-only engine BEFORE any engine module imports
    them, so every session this process opens -- the harness's and the engine's own -- refuses a write."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    import app.database as d
    from app.config import settings
    d.engine = create_async_engine(
        settings.database_url, poolclass=NullPool,
        connect_args={"timeout": 5, "server_settings": {"default_transaction_read_only": "on"}})
    d.async_session = async_sessionmaker(d.engine, expire_on_commit=False)


def reconstruct_tasks(nodes: list[dict]) -> list[dict]:
    """The planner's task vocabulary from stored plan-time rows (node_key → id, title → name, prompt_template →
    notes, planned_outputs → outputs)."""
    out = []
    for n in sorted(nodes, key=lambda r: (r.get("execution_order") or 0, str(r.get("node_key")))):
        outs = n.get("planned_outputs")
        if isinstance(outs, str):
            outs = json.loads(outs)
        out.append({"id": n["node_key"], "name": n.get("title") or "", "type": n.get("node_type") or "",
                    "tool": n.get("tool") or "", "notes": n.get("prompt_template") or "",
                    "depends_on": list(n.get("depends_on") or []), "outputs": list(outs or [])})
    return out


def same_title_pairs(names: list[str]) -> int:
    seen: dict[str, int] = {}
    for n in names:
        k = " ".join(n.lower().split())
        seen[k] = seen.get(k, 0) + 1
    return sum(c * (c - 1) // 2 for c in seen.values())


def renamed_by_2210(tasks: list[dict]) -> list[str]:
    """Each stored title, as §17.2210 names it when the step is a split check (its notes say which step it came
    from and which clause it checks)."""
    from app.modules.dag_generator import _split_check_name
    names = []
    for t in tasks:
        m = _SPLIT_NOTE_RE.match(str(t.get("notes") or "").strip().split("\n")[0])
        names.append(_split_check_name(m["name"], m["clause"])[0] if m else t["name"])
    return names


def plan_report(job: dict, tasks: list[dict]) -> dict:
    """One job's row: what the deterministic checks see in its stored plan."""
    ids = {t["id"] for t in tasks}
    waiting = [t["id"] for t in tasks if t["type"] == "decision"
                      and any(d in ids for d in t["depends_on"])]
    return {
        "job": job["id"], "title": (job.get("title") or "")[:60], "steps": len(tasks),
        "same_title_pairs": same_title_pairs([t["name"] for t in tasks]),
        "same_title_pairs_2210": same_title_pairs(renamed_by_2210(tasks)),
        "no_done_when": sum(1 for t in tasks if not _DONE_WHEN_RE.search(t["notes"])),
        "planned_outputs": sum(1 for t in tasks if t["outputs"]),
        "decisions_waiting_on_steps": waiting,
    }


def _jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if (a or b) else 1.0


def title_stability(runs: list[list[str]]) -> dict:
    """How alike repeated plans of one brief are: node counts and the mean pairwise overlap of their (normalised)
    step titles. 1.0 = the same steps every time."""
    # §17.2211a — a run that produced no plan is a failure, not "the same steps every time": an empty run is left
    # out of the overlap and counted, and with fewer than two real plans there is no stability to report (None).
    ok = [r for r in runs if r]
    sets = [{" ".join(n.lower().split()) for n in r} for r in ok]
    pairs = list(itertools.combinations(range(len(sets)), 2))
    mean = round(sum(_jaccard(sets[i], sets[j]) for i, j in pairs) / len(pairs), 3) if pairs else None
    return {"runs": len(runs), "failed": len(runs) - len(ok), "node_counts": [len(r) for r in runs],
            "mean_title_jaccard": mean}


async def _load(only: list[str]) -> list[dict]:
    from sqlalchemy import text

    from app.database import async_session
    async with async_session() as db:
        jobs = (await db.execute(text(
            "SELECT id::text AS id, title, refined_brief, research_data, input_text, "
            "COALESCE(metadata->>'prescriptive', '') = 'true' AS prescriptive "
            "FROM jobs WHERE refined_brief IS NOT NULL ORDER BY created_at"))).mappings().all()
        out = []
        for j in jobs:
            if only and not any(j["id"].startswith(p) for p in only):
                continue
            nodes = (await db.execute(text(
                "SELECT node_key, title, node_type, tool, prompt_template, depends_on, execution_order, "
                "       to_jsonb(n) -> 'planned_outputs' AS planned_outputs "      # NULL before migration 0013
                "  FROM dag_nodes n WHERE job_id = CAST(:j AS uuid) "
                "   AND created_at = (SELECT MIN(created_at) FROM dag_nodes WHERE job_id = CAST(:j AS uuid))"),
                {"j": j["id"]})).mappings().all()
            out.append({**dict(j), "nodes": [dict(n) for n in nodes]})
        return out


def _brief_for(job: dict) -> dict:
    """The brief exactly as ``generate_dag`` hands it to the planner."""
    from app.modules import dag_generator as g
    brief = job["refined_brief"] if isinstance(job["refined_brief"], dict) else json.loads(job["refined_brief"])
    if job.get("prescriptive"):
        brief = {**brief, "prescribed": True}
    else:
        brief = g._brief_with_operator_decision(brief, job.get("research_data"))
    return g._brief_with_engine_findings(brief, job.get("research_data"))


async def _generate(jobs: list[dict], runs: int, temperature: float) -> list[dict]:
    from app.config import settings
    from app.database import async_session
    from app.modules import dag_generator as g
    from app.modules.model_overrides import load_overrides_into_settings
    from app.utils.http_clients import init_clients
    # §17.2211a — plan the way the server does: its startup builds the model clients and replays the operator's
    # stored role overrides onto settings. Without them every draw failed ("Ollama client not initialized") and the
    # fallback model was tried instead of the live planner model.
    init_clients()
    async with async_session() as db:
        n = await load_overrides_into_settings(db)
    print(f"model_general={settings.model_general} (stored overrides applied: {n})", file=sys.stderr)
    settings.dag_generation_temperature = temperature
    rows = []
    for job in jobs:
        plans = []
        for _ in range(runs):
            res = await g._generate_dag_with_validator(_brief_for(job), {"role": "model_general", "overrides": None})
            tasks = (res.get("dag_data") or {}).get("tasks") or []
            plans.append([str(t.get("name") or "") for t in tasks if isinstance(t, dict)])
            print(f"  {job['id'][:8]} run {len(plans)}/{runs}: {len(plans[-1])} steps "
                  f"(attempts={res.get('attempts')}, error={res.get('error')})", file=sys.stderr)
        rows.append({"job": job["id"], "temperature": temperature, **title_stability(plans), "plans": plans})
    return rows


def critic_row(job: dict, tasks: list[dict], result: Any) -> dict:
    """§17.2259 — one job's coverage-critic verdict on its stored plan, as the harness reports it."""
    return {
        "job": job["id"], "title": (job.get("title") or "")[:60], "steps": len(tasks),
        "ran": result.ran, "error": result.error, "model": result.model,
        "requirements": len(result.requirements),
        "covered": sum(1 for r in result.requirements if r["covered_by"]),
        "uncovered": [{"requirement": u["requirement"], "why": u["why"],
                       "step": (u.get("step") or {}).get("name"),
                       "after": (u.get("step") or {}).get("depends_on")} for u in result.uncovered],
        "contradictions_dropped": result.dropped,
        "verdict": result.requirements,
    }


async def _critic(jobs: list[dict]) -> list[dict]:
    """§17.2259 — run the coverage critic (``plan_critic.critique_plan``, the call ``generate_dag`` makes with the
    flag on) over each stored plan, exactly as the planner's brief is built. One model call per job; nothing kept."""
    from app.config import settings
    from app.database import async_session
    from app.modules import plan_critic
    from app.modules.model_overrides import load_overrides_into_settings
    from app.utils.http_clients import init_clients
    # judge the way the server does: its startup builds the model clients (without them every call failed) and
    # replays the operator's stored role overrides onto settings (as §17.2211a does for --generate)
    init_clients()
    async with async_session() as db:
        n = await load_overrides_into_settings(db)
    print(f"model_general={settings.model_general} (stored overrides applied: {n})", file=sys.stderr)
    rows = []
    for job in jobs:
        tasks = reconstruct_tasks(job["nodes"])
        if not tasks:
            continue
        res = await plan_critic.critique_plan(_brief_for(job), tasks, {"role": "model_general", "overrides": None})
        rows.append(critic_row(job, tasks, res))
        r = rows[-1]
        print(f"  {job['id'][:8]} steps={r['steps']} ran={r['ran']} requirements={r['requirements']} "
              f"uncovered={len(r['uncovered'])}" + (f" error={r['error']}" if r["error"] else ""), file=sys.stderr)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jobs", default="", help="comma-separated job id prefixes (default: every planned job)")
    ap.add_argument("--json", help="offline mode: write the per-job rows here")
    ap.add_argument("--generate", action="store_true", help="re-ask the planner model (costs model calls)")
    ap.add_argument("--runs", type=int, default=2)
    ap.add_argument("--temperature", type=float, default=None)
    ap.add_argument("--out", help="--generate / --critic: write the rows here")
    ap.add_argument("--critic", action="store_true",
                    help="§17.2259: ask the coverage critic about each stored plan (one model call per job)")
    args = ap.parse_args()
    only = [p.strip() for p in args.jobs.split(",") if p.strip()]

    _read_only_database()
    jobs = asyncio.run(_load(only))
    if not jobs:
        print("no planned jobs on this database — nothing to replay.")
        return 0
    if args.critic:
        rows = asyncio.run(_critic(jobs))
        for r in rows:
            print(f"{r['job'][:8]}  steps={r['steps']:>3}  ran={r['ran']!s:5}  covered {r['covered']}/"
                  f"{r['requirements']}  uncovered={len(r['uncovered'])}  {r['title']}")
            for u in r["uncovered"]:
                print(f"    - {u['requirement']}  [{u['why']}]  -> would add {u['step']!r} after {u['after']}")
        ran = [r for r in rows if r["ran"]]
        print(f"TOTAL  {len(rows)} plans, critic ran on {len(ran)}, flagged {sum(1 for r in ran if r['uncovered'])} "
              f"plans / {sum(len(r['uncovered']) for r in ran)} requirements of "
              f"{sum(r['requirements'] for r in ran)}")
        if args.out:
            json.dump(rows, open(args.out, "w"), indent=1)
        return 0
    if args.generate:
        from app.config import settings
        temp = settings.dag_generation_temperature if args.temperature is None else args.temperature
        rows = asyncio.run(_generate(jobs, max(1, args.runs), temp))
        for r in rows:
            print(f"{r['job'][:8]}  T={r['temperature']}  steps={r['node_counts']}  failed={r['failed']}  "
                  f"mean title overlap={r['mean_title_jaccard']}")
        if args.out:
            json.dump(rows, open(args.out, "w"), indent=1)
        return 1 if any(r["failed"] for r in rows) else 0

    rows = [plan_report(j, reconstruct_tasks(j["nodes"])) for j in jobs]
    print(f"{'job':8}  {'steps':>5}  {'same-title':>10}  {'after 2210':>10}  {'no done-when':>12}  "
          f"{'outputs':>7}  decisions waiting on steps")
    for r in rows:
        print(f"{r['job'][:8]}  {r['steps']:>5}  {r['same_title_pairs']:>10}  {r['same_title_pairs_2210']:>10}  "
              f"{r['no_done_when']:>12}  {r['planned_outputs']:>7}  {','.join(r['decisions_waiting_on_steps'])}")
    tot = {k: sum(r[k] for r in rows) for k in ("steps", "same_title_pairs", "same_title_pairs_2210",
                                                "no_done_when", "planned_outputs")}
    print(f"{'TOTAL':8}  {tot['steps']:>5}  {tot['same_title_pairs']:>10}  {tot['same_title_pairs_2210']:>10}  "
          f"{tot['no_done_when']:>12}  {tot['planned_outputs']:>7}  "
          f"{sum(len(r['decisions_waiting_on_steps']) for r in rows)} over {len(rows)} jobs")
    if args.json:
        json.dump(rows, open(args.json, "w"), indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
