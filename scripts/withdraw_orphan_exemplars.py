"""scripts/withdraw_orphan_exemplars.py — find (and, with --apply, delete)
flywheel exemplars whose job is gone.

§17.2074 — the learning flywheel ingests a completed job's deliverable into
``toon_v2`` as ``source_type="exemplar"``, ``source_url="job:<id>"``. Until
§17.2074 nothing took one out: ``DELETE /jobs/{id}`` cascaded in Postgres but
left the Milvus row, and a withdrawn deliverable kept its exemplar. Ordinary
retrieval filters only on ``domain``, so those rows stayed retrievable sources.
The engine now withdraws an exemplar with its job; this script clears the rows
left behind before it (or by a withdraw that failed while Milvus was down).
§17.2076 — the engine's cleanup cycle now deletes the ``job_missing`` ones on
its own (``EXEMPLAR_ORPHAN_SWEEP_ENABLED``, hourly); this script stays the
manual path for the rest (``no_job_id``, ``--include-not-completed``).

Usage (inside the orchestrator container, or any shell with its env):
    python scripts/withdraw_orphan_exemplars.py                  # dry-run
    python scripts/withdraw_orphan_exemplars.py --include-not-completed
    python scripts/withdraw_orphan_exemplars.py --apply          # actually delete

Default is DRY-RUN: lists each orphan (job id, reason, entry id) and deletes
nothing. Reasons: ``job_missing`` (no such row in ``jobs``), ``no_job_id``
(``source_url`` names no job), and with ``--include-not-completed``
``job_<status>`` (the job exists but is no longer ``completed``).

Exit codes:
  0  no orphans, OR --apply deleted them
  1  dry-run found orphans (the operator decides whether to apply)
  3  Milvus or Postgres error
"""
from __future__ import annotations

import argparse
import asyncio
import sys


async def run(*, apply: bool, include_not_completed: bool, out=print) -> int:
    from app.database import async_session
    from app.modules.flywheel import delete_exemplar_entries, find_orphan_exemplars, list_exemplars

    try:
        total = len(await list_exemplars())
        async with async_session() as db:
            orphans = await find_orphan_exemplars(db, include_not_completed=include_not_completed)
    except Exception as exc:
        out(f"error: could not read the corpus or the jobs table: {exc}")
        return 3
    out(f"exemplars in corpus: {total}; orphans: {len(orphans)}"
        f"{' (incl. jobs no longer completed)' if include_not_completed else ''}")
    for o in sorted(orphans, key=lambda o: (o["reason"], o["job_id"] or o["source_url"])):
        out(f"  {o['reason']:<14} job={o['job_id'] or o['source_url']!s} entry={o['entry_id']}")
    if not orphans:
        return 0
    if not apply:
        out("dry-run: nothing deleted (pass --apply to delete these rows)")
        return 1
    try:
        n = await delete_exemplar_entries([o["entry_id"] for o in orphans])
    except Exception as exc:
        out(f"error: delete failed: {exc}")
        return 3
    out(f"deleted {n} exemplar row(s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="delete the orphans (default: dry-run)")
    ap.add_argument("--include-not-completed", action="store_true",
                    help="also list exemplars whose job exists but is no longer completed")
    args = ap.parse_args(argv)
    return asyncio.run(run(apply=args.apply, include_not_completed=args.include_not_completed))


if __name__ == "__main__":
    sys.exit(main())
