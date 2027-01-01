"""§17.478 (Phase 4) — interactive node control (CRUD) for dag_nodes.

Operations: edit / insert / delete / reorder / reset. Every mutation:
  * validates the post-edit graph is acyclic with valid depends_on refs,
  * renumbers execution_order contiguously,
  * honors an optimistic-lock ``edit_version`` (stale expected → 409),
  * writes an append-only ``dag_node_edits`` audit row (before/after JSONB),
  * cascade-resets any DONE/terminal node whose inputs were invalidated.

``reset_node`` generalizes ``execution_retry.retry_failed_node`` beyond
FAILED: it resets ANY status to pending (a deliberate re-run, so it does NOT
bump retry_count) and cascade-resets transitive downstream.

Each op returns a dict. On failure: ``{"error": msg, "http_status": N}`` —
the router maps it to that HTTP status. On success: ``{"status": "ok", ...}``.
"""
from __future__ import annotations

import json
import logging
from collections import deque

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.node_liveness import owned_running

logger = logging.getLogger("scaffold.node_editor")

# Fields a PATCH /nodes edit may change. title/description/is_deliverable are
# metadata (no output invalidation); the INVALIDATING set changes what the
# node produces, so editing them on an already-run node resets it + downstream.
# §17.614 (audit #11) — prompt_template (not optimized_prompt) is editable: it is
# the field _build_prompt consumes on re-execution. Editing optimized_prompt was a
# no-op the executor overwrote, silently discarding the operator's prompt fix.
EDITABLE_FIELDS = {
    "title", "description", "prompt_template", "tool",
    "depends_on", "assigned_model", "is_deliverable",
    "tool_config",  # §17.772 — an MCP node's {server, tool, args}
    "node_type",    # §17.1902 — a plan pass that makes a step the operator's question (`decision`) says so on the node
}
INVALIDATING_FIELDS = {"prompt_template", "tool", "depends_on", "tool_config", "node_type"}
NODE_TYPES = frozenset({"task", "decision", "parallel_group", "checkpoint"})     # the dag_nodes CHECK
_TERMINAL = ("done", "failed", "skipped")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

async def _load_nodes(db: AsyncSession, job_id: str) -> list[dict]:
    # §17.611 (audit #37) — a non-UUID job_id would raise asyncpg DataError
    # against the UUID `job_id` column, propagating as an uncaught HTTP 500 (the
    # /web node-action POST routes are auth-exempt, so a crafted garbage id hit
    # a raw 500 + error_logs row). Return empty so every op emits its normal
    # "not found" error dict and the web layer renders the graceful banner.
    from uuid import UUID
    try:
        UUID(str(job_id))
    except (ValueError, TypeError):
        return []
    rows = (await db.execute(
        text(
            "SELECT node_key, status, depends_on, execution_order, "
            "       edit_version, is_deliverable, node_type "
            "FROM dag_nodes WHERE job_id = :j ORDER BY execution_order, node_key"
        ),
        {"j": job_id},
    )).mappings().all()
    return [dict(r) for r in rows]


async def list_nodes(job_id: str, db: AsyncSession) -> dict:
    """Full editable node list for the /ui plan editor.

    Returns every column ``PATCH /nodes/{job_id}/{node_key}`` accepts plus
    ``edit_version`` (the optimistic-lock token the editor round-trips) and
    ``status``/``execution_order``. Distinct from ``execution_handler.node_outputs``
    (output bodies, no versions/prompt) and ``GET /dag/{id}`` (topology only) —
    those omit ``edit_version`` and the editable payload, so the editor could
    neither pre-fill the form nor PATCH with a correct ``expected_version``.

    On a malformed/missing job returns the standard ``{"error", "http_status"}``
    dict the ``nodes`` router maps to an HTTPException. ``tool_config`` (JSONB)
    is normalized to a dict/None since a raw ``text()`` read can surface it as a
    JSON string (see ``mcp_node.parse_tool_config``)."""
    from uuid import UUID
    try:
        UUID(str(job_id))
    except (ValueError, TypeError):
        return {"error": "Invalid job_id format", "http_status": 400}
    job = (await db.execute(
        text("SELECT status FROM jobs WHERE id = :j"), {"j": job_id},
    )).mappings().first()
    if not job:
        return {"error": f"Job {job_id} not found", "http_status": 404}
    rows = (await db.execute(
        text(
            "SELECT node_key, title, description, status, depends_on, "
            "       execution_order, edit_version, prompt_template, "
            "       assigned_model, tool, "
            "       COALESCE(is_deliverable, FALSE) AS is_deliverable, tool_config, "
            # §17.2031 — why a failed step failed, under the name /exec/status gives it (§17.450): the graph is where
            # an auto run is watched (§17.1513), and it showed a blocked job's failed step as a red box and nothing else
            "       CASE WHEN status = 'failed' THEN last_verification_reason END AS failure_reason "
            "FROM dag_nodes WHERE job_id = :j "
            "ORDER BY execution_order, node_key"
        ),
        {"j": job_id},
    )).mappings().all()
    nodes = []
    for r in rows:
        n = dict(r)
        tc = n.get("tool_config")
        if isinstance(tc, str):
            try:
                tc = json.loads(tc)
            except (ValueError, TypeError):
                tc = None
        n["tool_config"] = tc
        n["depends_on"] = list(n.get("depends_on") or [])
        nodes.append(n)
    return {
        "job_id": str(job_id),
        "job_status": job["status"],
        "nodes": nodes,
    }


def _transitive_downstream(nodes: list[dict], node_key: str) -> set[str]:
    """Keys that transitively depend on ``node_key`` (excludes it)."""
    rev: dict[str, set[str]] = {}
    for n in nodes:
        for parent in (n["depends_on"] or []):
            rev.setdefault(parent, set()).add(n["node_key"])
    seen: set[str] = set()
    queue = deque(rev.get(node_key, set()))
    while queue:
        k = queue.popleft()
        if k in seen:
            continue
        seen.add(k)
        queue.extend(rev.get(k, set()))
    return seen


def _cycle_nodes(deps_by_key: dict[str, list[str]]) -> set[str]:
    """The nodes Kahn's cannot order — those in a cycle, or behind one."""
    keys = set(deps_by_key)
    indeg = {k: len(deps_by_key[k]) for k in keys}
    adj: dict[str, list[str]] = {k: [] for k in keys}
    for k, deps in deps_by_key.items():
        for d in deps:
            if d in adj:
                adj[d].append(k)
    queue = deque([k for k in keys if indeg[k] == 0])
    ordered: set[str] = set()
    while queue:
        k = queue.popleft()
        ordered.add(k)
        for nxt in adj[k]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    return keys - ordered


def _find_cycle(deps_by_key: dict[str, list[str]]) -> list[str]:
    """One concrete cycle as a path, so the message can NAME it. An operator
    told "there is a cycle" and nothing else cannot act on it."""
    color: dict[str, int] = {}
    stack: list[str] = []

    def walk(u: str) -> list[str] | None:
        color[u] = 1
        stack.append(u)
        for v in deps_by_key.get(u, []):
            if v not in deps_by_key:
                continue
            if color.get(v) == 1:
                return stack[stack.index(v):] + [v]
            if color.get(v, 0) == 0:
                hit = walk(v)
                if hit:
                    return hit
        stack.pop()
        color[u] = 2
        return None

    for k in deps_by_key:
        if color.get(k, 0) == 0:
            hit = walk(k)
            if hit:
                return hit
    return []


def _validate_graph(
    deps_by_key: dict[str, list[str]], *,
    baseline: dict[str, list[str]] | None = None,
) -> str | None:
    """Return an error message if any dep ref is unknown or the graph has a
    cycle, else None.

    §17.1210 — `baseline` is the graph WITHOUT the caller's edit, and it exists
    because this function used to answer "edit would create a dependency cycle"
    for a plan that was already cyclic before anyone touched it. Two harms, and
    the second is the bad one:

    1. It blamed the edit. Live, on a 131-node plan carrying EIGHT cycles from
       earlier re-plans, every insert was refused with a message pointing at the
       wrong thing — and naming no node, so there was nothing to go and look at.
    2. It made the cycles PERMANENT. Every call site validates the whole graph,
       so with a cycle present no edit passed — including the edits that would
       remove it. The only tool for fixing a cycle was locked behind the cycle.

    So: an edit is judged on whether it makes things WORSE. When the baseline is
    already cyclic, an edit that adds no node to the tangle is allowed through
    (that is how a plan gets repaired), and one that widens it is refused naming
    what it added. With an acyclic baseline the old behaviour stands exactly.
    """
    keys = set(deps_by_key)
    for k, deps in deps_by_key.items():
        for d in deps:
            if d not in keys:
                return f"node {k} depends on unknown node {d}"
            if d == k:
                return f"node {k} depends on itself"
    stuck = _cycle_nodes(deps_by_key)
    if not stuck:
        return None
    cyc = _find_cycle(deps_by_key)
    shown = " → ".join(cyc) if cyc else ", ".join(sorted(stuck)[:8])
    if baseline is None:
        return f"the plan's dependencies contain a cycle: {shown}"
    was = _cycle_nodes(baseline)
    if stuck <= was:
        logger.warning(
            "node_edit_on_cyclic_plan: allowed (no worse) cycle=%s stuck=%d", shown, len(stuck),
        )
        return None
    added = sorted(stuck - was)
    return (f"this edit would pull {', '.join(added[:6])} into a dependency cycle: {shown}"
            if was else f"this edit would create a dependency cycle: {shown}")


async def _renumber(db: AsyncSession, job_id: str, ordered_keys: list[str]) -> None:
    for i, nk in enumerate(ordered_keys):
        await db.execute(
            text(
                "UPDATE dag_nodes SET execution_order = :i, updated_at = now() "
                "WHERE job_id = :j AND node_key = :nk"
            ),
            {"i": i, "j": job_id, "nk": nk},
        )


async def _audit(
    db: AsyncSession, job_id: str, node_key: str, op: str,
    before, after, edited_by: str | None,
) -> None:
    await db.execute(
        text(
            "INSERT INTO dag_node_edits (job_id, node_key, op, before, after, edited_by) "
            "VALUES (:j, :nk, :op, CAST(:b AS JSONB), CAST(:a AS JSONB), :by)"
        ),
        {
            "j": job_id, "nk": node_key, "op": op,
            "b": json.dumps(before) if before is not None else None,
            "a": json.dumps(after) if after is not None else None,
            "by": edited_by,
        },
    )


async def _drop_engine_half_marks(db: AsyncSession, job_id: str, keys: list[str]) -> list[str]:
    """§17.1493 — a reset step is the engine's to try again, so its "the rest is the operator's" mark goes.

    Live, ADD169: a failed login was handed to the operator as `engine_half_done` (a sentence in the step
    misread as their part); the step was edited and reset, and the mark — which every hand-off site honours
    without asking how old it is — sent it straight back to them. Only that mark is dropped; an approval
    keeps its own staleness rule (§17.1245)."""
    from app.modules.operator_steps import ENGINE_HALF_DONE
    decided = (await db.execute(
        text("SELECT metadata->'decisions' FROM jobs WHERE id = :j"), {"j": job_id})).scalar()
    if not isinstance(decided, dict):
        return []
    gone = [k for k in keys if isinstance(decided.get(k), dict) and decided[k].get("result") == ENGINE_HALF_DONE]
    for k in gone:
        await db.execute(
            text("UPDATE jobs SET metadata = metadata #- ARRAY['decisions', :k]::text[] WHERE id = :j"),
            {"j": job_id, "k": k})
    return gone


async def _held_conflict(db: AsyncSession, job_id: str, keys) -> dict | None:
    """§17.2139 — the 409 for an edit that would reset a step a live executor holds (``node_liveness.owned_running``:
    the job's run is live, or the step's executor beat recently). Same rule as the §17.854 (A6) / §17.1179 (M8)
    re-asserts on the retry path: a running step is its worker's until the worker lands or the run is stopped."""
    held = await owned_running(db, job_id, keys)
    if not held:
        return None
    return {"error": (f"{', '.join(held)} {'is' if len(held) == 1 else 'are'} running and an executor holds "
                      f"{'it' if len(held) == 1 else 'them'} -- resetting would hand the step to a second worker "
                      f"while the first still writes. Wait for it to land, or stop the run (POST /jobs/{job_id}/cancel)."),
            "http_status": 409, "held": held}


async def _reset_keys(db: AsyncSession, job_id: str, keys: list[str], edited_by: str | None = None) -> None:
    """Reset nodes to pending — and write down what they were first. §17.1896 — and WHO asked: the `reset` row carries
    `edited_by` after the `node_editor:reset` mark, so a reset the engine made for itself (a fix step opened for a
    sibling module, §17.1831) is told apart from the operator's -- the keep-list window (§17.1884) restarts at the
    operator's only.

    §17.1211 — this destroyed status, output, both timestamps and the failure
    reason for every key, and recorded NOTHING. When it fired wrongly on a live
    job the only reason the work was recoverable is that `assist_steps` happened
    to carry the same record; an autonomous job has no such second copy and the
    loss would have been permanent. The pre-image goes to `dag_node_edits` as a
    `reset` row, which is the table a revert would read.
    """
    if not keys:
        return
    # §17.2139 — never a step a live executor holds: reset to pending, the frontier claims it again while the first
    # worker still runs, and that worker's final write (status still `running`) then lands over the reset. The
    # operator's paths refuse 409 before getting here (`_held_conflict`); an engine caller's reset skips the step.
    held = await owned_running(db, job_id, keys)
    if held:
        logger.warning("node_reset_skipped_held job=%s held=%s", job_id, held)
        keys = [k for k in keys if k not in set(held)]
        if not keys:
            return
    rows = (await db.execute(
        text("SELECT node_key, status, output_text, started_at, completed_at, "
             "       last_verification_reason, retry_count "
             "  FROM dag_nodes WHERE job_id = :j AND node_key = ANY(:keys) "
             "   AND status <> 'pending'"),
        {"j": job_id, "keys": keys},
    )).mappings().all()
    for r in rows:
        await _audit(
            db, job_id, r["node_key"], "reset",
            {"status": r["status"], "output_text": r["output_text"],
             "started_at": r["started_at"].isoformat() if r["started_at"] else None,
             "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
             "last_verification_reason": r["last_verification_reason"],
             "retry_count": r["retry_count"]},
            {"status": "pending"}, "node_editor:reset" + (f" by {edited_by}" if edited_by else ""),
        )
    await db.execute(
        text(
            "UPDATE dag_nodes SET status = 'pending', output_text = NULL, "
            "started_at = NULL, completed_at = NULL, "
            "last_verification_reason = NULL, retry_count = 0, updated_at = now() "
            "WHERE job_id = :j AND node_key = ANY(:keys)"
        ),
        {"j": job_id, "keys": keys},
    )
    # §17.1989 — a reset step's draft is gone with it, whoever reset it (a plan re-apply, §17.1928/§17.1908, too)
    await _drop_parked_frame(db, job_id, keys, "reset")
    if rows:
        logger.warning("node_reset_preimage job=%s nodes=%d keys=%s",
                       job_id, len(rows), sorted(r["node_key"] for r in rows))


async def _reopen_job(db: AsyncSession, job_id: str) -> None:
    """A reset/edit that invalidates output re-opens a TERMINAL job so the
    executor will pick the reset nodes back up.

    §17.1211 — `blocked` is not terminal and must not be swept up here. It is
    re-enterable already, and rewriting it to `executing` claims a run is in
    flight when none is: live, a `blocked` job became `executing` with zero
    running nodes because an edit touched it, and every surface then said the
    engine was working on something it was not. The three genuinely terminal
    statuses still reopen, because there the status would otherwise outrank the
    work that has just been invalidated.
    """
    # §17.2069b — the reopened job's deliverable is retracted whole (`DELIVERABLE_RETRACT_SET`, shared with a retry,
    # a skip and a completion with nothing to compile): the text alone left its kind and grounding score behind.
    # §17.2071 — `retract_deliverable` drops the job's artifact rows too, in this transaction, only when it reopened.
    from app.modules.execution_compile import retract_deliverable
    if await retract_deliverable(db, job_id, to="executing", expected_from=("completed", "failed", "cancelled"),
                                 reason="node_edit_reopen"):
        # §17.2067 — reopening a finished job is what an edit to it MEANS (every redeploy adds its step to a completed
        # job): routine, INFO. Refusals of an edit still warn where they happen.
        logger.info("node_edit_reopened_terminal_job job=%s -> executing", job_id)


async def _drop_parked_frame(db: AsyncSession, job_id: str, node_keys: list[str], why: str) -> bool:
    """§17.1639 — a node edit that removes or settles the step the run is PARKED on drops that step's frame.

    `jobs.metadata.awaiting_decision` is the question on screen. Only answering it (`decide`) or `reask` cleared it, so
    deleting, resetting or marking satisfied the very step it asks about left the job `awaiting_decision` on a frame
    for a step that no longer exists or is no longer that draft. Live (job 0fb4ea7f, 2026-10-18): LT2, a stop step held
    ready during a load test, was deleted while parked; the job kept the frame, and after the next run reached
    `completed` it still carried it. The job goes to `blocked` -- nothing is running, and Run picks the plan up again
    (§17.1211: not `executing`, which would claim a run in flight). Returns True when a frame was dropped.

    §17.1989 — one withdrawal for every path (`decision_pause.withdraw_stale_frame`): it is written down, so a late
    `decide` on the frame is refused with why, and a job with another step running re-derives to `executing`."""
    from app.modules import decision_pause
    return await decision_pause.withdraw_stale_frame(db, job_id, node_keys=list(node_keys), why=why) is not None


def _version_conflict(node: dict, expected_version: int | None) -> dict | None:
    """Optimistic-lock check. expected_version=None → lenient (last-write-wins,
    logged). Mismatch → 409 dict."""
    if expected_version is None:
        return None
    if int(node["edit_version"]) != int(expected_version):
        return {
            "error": (
                f"stale edit_version: expected {expected_version}, "
                f"current {node['edit_version']}"
            ),
            "http_status": 409,
        }
    return None


async def _bump_version(db: AsyncSession, job_id: str, node_key: str) -> None:
    await db.execute(
        text(
            "UPDATE dag_nodes SET edit_version = edit_version + 1, updated_at = now() "
            "WHERE job_id = :j AND node_key = :nk"
        ),
        {"j": job_id, "nk": node_key},
    )


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

async def edit_node(
    job_id: str, node_key: str, fields: dict, *,
    expected_version: int | None = None, edited_by: str | None = None,
    db: AsyncSession, cascade: bool = False,
) -> dict:
    """§17.1288r — an INVALIDATING edit (depends_on, prompt, …) of a node that
    is not pending resets that node; the cascade over its transitive
    downstream is OPT-IN, as §17.1284 made it for `reset_node`. Live: making
    ADD82 and ADD65 depend on a new install step reset twenty-one nodes behind
    them, un-doing sixteen `skipped` decisions settled weeks earlier (restored
    from the pre-images). What was NOT touched is returned as ``downstream_kept``."""
    nodes = await _load_nodes(db, job_id)
    by_key = {n["node_key"]: n for n in nodes}
    node = by_key.get(node_key)
    if not node:
        return {"error": f"node {node_key} not found", "http_status": 404}

    # §17.2568 — the version is checked against the LOCKED row, not the unlocked read above: two edits carrying
    # the same expected_version both passed the check and both wrote (a lost update, the version ending +2). The
    # row lock holds to this transaction's end, so the second edit waits, reads the bumped version and gets 409.
    _locked = (await db.execute(text(
        "SELECT edit_version FROM dag_nodes WHERE job_id = :j AND node_key = :nk FOR UPDATE"),
        {"j": job_id, "nk": node_key})).scalar()
    if isinstance(_locked, int):
        node = {**node, "edit_version": _locked}
    conflict = _version_conflict(node, expected_version)
    if conflict:
        await db.rollback()
        return conflict

    updates = {k: v for k, v in fields.items() if k in EDITABLE_FIELDS}
    if not updates:
        return {"error": "no editable fields provided", "http_status": 400}
    if "node_type" in updates and updates["node_type"] not in NODE_TYPES:
        return {"error": f"node_type must be one of {sorted(NODE_TYPES)}", "http_status": 400}

    # If depends_on changes, validate the post-edit graph.
    if "depends_on" in updates:
        new_deps = list(updates["depends_on"] or [])
        base = {n["node_key"]: list(n["depends_on"] or []) for n in nodes}
        deps_by_key = {**base, node_key: new_deps}
        err = _validate_graph(deps_by_key, baseline=base)
        if err:
            return {"error": err, "http_status": 400}

    # §17.1795 — the pre-image is the row's real current values: `_load_nodes` carries key/status/depends_on only, so
    # an edit of prompt_template / tool / tool_config / title recorded `null` as what it replaced (live f00ea97f T25:
    # the §17.1793 split could not be undone from the ledger)
    _cols = [c for c in updates if c in EDITABLE_FIELDS]
    _cur = (await db.execute(text(
        f"SELECT {', '.join(_cols)} FROM dag_nodes WHERE job_id = :j AND node_key = :k"),  # noqa: S608 — EDITABLE_FIELDS allow-list
        {"j": job_id, "k": node_key})).mappings().first() if _cols else None
    before = {k: (_cur[k] if _cur is not None and k in _cur else node.get(k)) for k in updates}

    # Output invalidation: an invalidating edit to an already-run node resets
    # it + transitive downstream (their inputs / this output are now stale).
    # §17.2139 — decided BEFORE anything is written, so an edit that would reset a step a live executor holds is
    # refused whole (409) rather than half-applied.
    reset_keys: list[str] = []
    downstream_kept: list[str] = []
    # §17.1211 — an edit that only REMOVES dependencies invalidates nothing.
    # The node ran; dropping a prerequisite it never actually needed does not
    # make what it produced stale. This reset fired on ANY `depends_on` change,
    # so cutting eight spurious edges out of a tangled plan reset 31 finished
    # nodes to pending and wiped their output — on a live job, and with no
    # pre-image (see `_reset_keys`). The recovery only existed because
    # `assist_steps` happened to hold the same record.
    touched = set(updates)
    if touched == {"depends_on"}:
        was = set(node["depends_on"] or [])
        now = set(updates["depends_on"] or [])
        if now <= was:                      # purely a removal (or a no-op)
            touched = set()
            logger.info(
                "node_edit_deps_narrowed job=%s node=%s dropped=%s (no reset)",
                job_id, node_key, sorted(was - now),
            )
    if INVALIDATING_FIELDS & touched and node["status"] != "pending":
        # Compute downstream over the POST-edit graph (the node's new deps
        # don't affect who depends on IT, but keep the snapshot consistent).
        post_nodes = [dict(n) for n in nodes]
        if "depends_on" in updates:
            for n in post_nodes:
                if n["node_key"] == node_key:
                    n["depends_on"] = list(updates["depends_on"] or [])
        all_downstream = _transitive_downstream(post_nodes, node_key)
        downstream = all_downstream if cascade else set()          # §17.1288r — opt-in
        downstream_kept = sorted(all_downstream - downstream)
        reset_keys = sorted({node_key} | downstream)
        held = await _held_conflict(db, job_id, reset_keys)
        if held:
            return held

    # Build the UPDATE. depends_on is a text[]; the rest are scalar columns.
    set_parts = []
    params: dict = {"j": job_id, "nk": node_key}
    # §17.1904 — every editable field is the column of its name: derived, so a field added to EDITABLE_FIELDS is
    # written (live 2026-11-04 17:08 UTC: §17.1902 added `node_type` there and not here -- `KeyError: 'node_type'`,
    # every plan re-apply that changed a type a 500)
    col_map = {f: f for f in EDITABLE_FIELDS}
    for k, v in updates.items():
        col = col_map[k]
        if k == "tool_config":
            # JSONB column — bind the JSON text and cast (§17.772).
            set_parts.append(f"{col} = CAST(:{k} AS jsonb)")
            params[k] = json.dumps(v) if v is not None else None
        else:
            set_parts.append(f"{col} = :{k}")
            params[k] = v
    await db.execute(
        text(
            f"UPDATE dag_nodes SET {', '.join(set_parts)}, updated_at = now() "  # noqa: S608 — EDITABLE_FIELDS allow-list
            f"WHERE job_id = :j AND node_key = :nk"
        ),
        params,
    )
    await _bump_version(db, job_id, node_key)

    if reset_keys:
        await _reset_keys(db, job_id, reset_keys, edited_by)
        await _reopen_job(db, job_id)
    # §17.1989 — a step whose text, tool or dependencies changed is not the step its parked frame drafted: live
    # (69fe61c4 T4), complete-plan made a parked Shell step CodeGen and the Shell frame stayed up after T4 was done
    if INVALIDATING_FIELDS & {k for k in updates if before.get(k) != updates[k]}:
        await _drop_parked_frame(db, job_id, [node_key], "edited")

    after = {k: updates[k] for k in updates}
    await _audit(db, job_id, node_key, "edit", before, after, edited_by)
    await db.commit()
    logger.info(
        "node_edit job=%s node=%s fields=%s reset=%s",
        job_id, node_key, list(updates), reset_keys,
    )
    return {"status": "ok", "node_key": node_key, "updated": list(updates),
            "reset": reset_keys, "downstream_kept": downstream_kept}


async def insert_node(
    job_id: str, spec: dict, *, edited_by: str | None = None, db: AsyncSession,
) -> dict:
    node_key = spec.get("node_key")
    title = spec.get("title")
    if not node_key or not title:
        return {"error": "node_key and title are required", "http_status": 400}
    nodes = await _load_nodes(db, job_id)
    if not nodes:
        return {"error": f"job {job_id} has no DAG", "http_status": 404}
    by_key = {n["node_key"]: n for n in nodes}
    if node_key in by_key:
        return {"error": f"node {node_key} already exists", "http_status": 409}

    new_deps = list(spec.get("depends_on") or [])
    base = {n["node_key"]: list(n["depends_on"] or []) for n in nodes}
    deps_by_key = {**base, node_key: new_deps}
    err = _validate_graph(deps_by_key, baseline=base)
    if err:
        return {"error": err, "http_status": 400}

    # Append at the end of execution order (renumber keeps it contiguous).
    new_order = len(nodes)
    await db.execute(
        text(
            "INSERT INTO dag_nodes "
            "(job_id, node_key, title, description, node_type, status, "
            " depends_on, tool, prompt_template, assigned_model, "
            " execution_order, is_deliverable, tool_config) "
            "VALUES (:j, :nk, :title, :descr, :ntype, 'pending', :deps, :tool, "
            "        :prompt, :model, :order, :deliv, CAST(:tcfg AS jsonb))"
        ),
        {
            "j": job_id, "nk": node_key, "title": title,
            "descr": spec.get("description"),
            "ntype": spec.get("node_type", "task"),
            "deps": new_deps, "tool": spec.get("tool", "LLM"),
            "prompt": spec.get("prompt_template"),
            "model": spec.get("assigned_model"),
            "order": new_order,
            "deliv": bool(spec.get("is_deliverable", False)),
            "tcfg": json.dumps(spec["tool_config"])
            if spec.get("tool_config") is not None else None,
        },
    )
    # Re-number so order is contiguous (defensive if prior gaps existed).
    ordered = [n["node_key"] for n in nodes] + [node_key]
    await _renumber(db, job_id, ordered)
    await _audit(db, job_id, node_key, "insert", None, spec, edited_by)
    # §17.600 — re-open a terminal job so the newly-inserted 'pending' node is
    # actually scheduled. edit/delete/reset_node all do this; insert_node
    # didn't, so inserting into a completed/failed/blocked/cancelled job left
    # it terminal and the new node never ran (with a misleading 200 'ok').
    await _reopen_job(db, job_id)
    await db.commit()
    logger.info("node_insert job=%s node=%s deps=%s", job_id, node_key, new_deps)
    return {"status": "ok", "node_key": node_key}


async def delete_node(
    job_id: str, node_key: str, *, edited_by: str | None = None, db: AsyncSession,
) -> dict:
    nodes = await _load_nodes(db, job_id)
    by_key = {n["node_key"]: n for n in nodes}
    node = by_key.get(node_key)
    if not node:
        return {"error": f"node {node_key} not found", "http_status": 404}
    if len(nodes) <= 1:
        return {"error": "cannot delete the last node", "http_status": 400}

    # Dependents must be rewired (drop the deleted key from their depends_on).
    dependents = [n["node_key"] for n in nodes if node_key in (n["depends_on"] or [])]
    deps_by_key = {
        n["node_key"]: [d for d in (n["depends_on"] or []) if d != node_key]
        for n in nodes if n["node_key"] != node_key
    }
    err = _validate_graph(
        deps_by_key,
        baseline={n["node_key"]: list(n["depends_on"] or []) for n in nodes},
    )
    if err:
        return {"error": err, "http_status": 400}
    # §17.2139 — the step deleted and every step its deletion resets (the rewired dependents and theirs)
    held = await _held_conflict(db, job_id, {node_key} | _transitive_downstream(nodes, node_key))
    if held:
        return held

    # Apply the rewire.
    for dep_key in dependents:
        await db.execute(
            text(
                "UPDATE dag_nodes SET depends_on = :deps, updated_at = now() "
                "WHERE job_id = :j AND node_key = :nk"
            ),
            {"deps": deps_by_key[dep_key], "j": job_id, "nk": dep_key},
        )
    await db.execute(
        text("DELETE FROM dag_nodes WHERE job_id = :j AND node_key = :nk"),
        {"j": job_id, "nk": node_key},
    )
    await _drop_parked_frame(db, job_id, [node_key], "deleted")   # §17.1639
    # Renumber remaining nodes and cascade-reset rewired dependents (+ their
    # downstream) since their input set changed.
    remaining = [n["node_key"] for n in nodes if n["node_key"] != node_key]
    await _renumber(db, job_id, remaining)
    reset_keys: list[str] = []
    if dependents:
        post = await _load_nodes(db, job_id)
        ds: set[str] = set(dependents)
        for d in dependents:
            ds |= _transitive_downstream(post, d)
        reset_keys = sorted(ds)
        await _reset_keys(db, job_id, reset_keys, edited_by)
        await _reopen_job(db, job_id)
    await _audit(db, job_id, node_key, "delete", node, None, edited_by)
    await db.commit()
    logger.info(
        "node_delete job=%s node=%s rewired=%s reset=%s",
        job_id, node_key, dependents, reset_keys,
    )
    return {"status": "ok", "node_key": node_key, "rewired": dependents,
            "reset": reset_keys}


async def reorder_nodes(
    job_id: str, ordered_keys: list[str], *, edited_by: str | None = None,
    db: AsyncSession,
) -> dict:
    nodes = await _load_nodes(db, job_id)
    existing = {n["node_key"] for n in nodes}
    if set(ordered_keys) != existing:
        return {
            "error": "ordered_keys must be a permutation of the job's node_keys",
            "http_status": 400,
        }
    before = [n["node_key"] for n in nodes]
    await _renumber(db, job_id, ordered_keys)
    await _audit(db, job_id, "*", "reorder", {"order": before},
                 {"order": ordered_keys}, edited_by)
    await db.commit()
    logger.info("node_reorder job=%s order=%s", job_id, ordered_keys)
    return {"status": "ok", "order": ordered_keys}


async def mark_satisfied(
    job_id: str, node_key: str, *, evidence: str, edited_by: str | None = None, db: AsyncSession,
) -> dict:
    """§17.1226 — record that ONE step's goal is already met, with the evidence,
    and cascade NOTHING.

    The gap this closes, live: ADD50 ran `pct start 111` through the runner, the
    SSE response was lost, and the step was recorded `failed`. Two read-only
    checks then showed container 111 running with `node` listening on `*:3001`
    — the work HAD happened. There was no way to say so. `reset_node` is the
    only status write the API offers and it resets the transitive downstream,
    which here would have re-opened a `skipped` sibling, "Set VM 106's scsi0
    disk to 40G", on a disk that had just been grown to 100G. The only safe
    option was to leave a true thing recorded as false.

    So: this marks exactly the named node `done`, appends the evidence to its
    output, records the pre-image (§17.1211) and touches nothing else. It is
    NOT a way to skip work — the caller supplies the evidence and it is written
    into the node where the next step reads it.

    Refuses a node already `done` (nothing to correct) and a `running` one (a
    worker owns it).
    """
    if not (evidence or "").strip():
        return {"error": "evidence is required — a step is not done because someone said so",
                "http_status": 422}
    nodes = await _load_nodes(db, job_id)
    node = next((n for n in nodes if n["node_key"] == node_key), None)
    if not node:
        return {"error": f"node {node_key} not found", "http_status": 404}
    if node["status"] == "done":
        return {"error": f"{node_key} is already done", "http_status": 409}
    if node["status"] == "running":
        return {"error": f"{node_key} is running — a worker owns it; wait for it to land",
                "http_status": 409}
    prior = (await db.execute(
        text("SELECT output_text FROM dag_nodes WHERE job_id = :j AND node_key = :nk"),
        {"j": job_id, "nk": node_key})).scalar() or ""
    block = ("## Recorded as already done\n\n" + evidence.strip())
    await db.execute(
        text("UPDATE dag_nodes SET status = 'done', completed_at = NOW(), updated_at = NOW(), "
             "started_at = COALESCE(started_at, NOW()), "
             "output_text = CASE WHEN COALESCE(output_text, '') = '' THEN :block "
             "ELSE output_text || :sep || :block END, "
             "last_verification_reason = :why "
             "WHERE job_id = :j AND node_key = :nk AND status <> 'running'"),
        {"j": job_id, "nk": node_key, "block": block, "sep": "\n\n",
         "why": "recorded as already done, with evidence (§17.1226)"})
    await _drop_parked_frame(db, job_id, [node_key], "satisfied")   # §17.1639
    await _audit(db, job_id, node_key, "satisfied",
                 {"status": node["status"], "output_text": prior[:8000]},
                 {"status": "done", "evidence": evidence[:4000], "cascade": []},
                 edited_by)
    await db.commit()
    logger.info("node_marked_satisfied job=%s node=%s was=%s evidence_chars=%d",
                job_id, node_key, node["status"], len(evidence))
    return {"status": "ok", "node_key": node_key, "was": node["status"],
            "node_status": "done", "cascade": []}


async def recheck_evidence(job_id: str, node_key: str, *, edited_by: str | None, db: AsyncSession) -> dict:
    """§17.4070 — re-read a finished step's evidence footer with the engine's current value rules, without running
    the step: its text, status and downstream are untouched (`execution_evidence.recheck_summary`). Records the
    pre-image (§17.1211). Refuses a step that is running or has no checked evidence."""
    from app.modules.execution_evidence import recheck_summary
    row = (await db.execute(text(
        "SELECT status, output_text, evidence, tool FROM dag_nodes WHERE job_id = :j AND node_key = :nk "
        "AND superseded_by IS NULL"), {"j": job_id, "nk": node_key})).mappings().first()
    if not row:
        return {"error": f"node {node_key} not found", "http_status": 404}
    if row["status"] == "running":
        return {"error": f"{node_key} is running — a worker owns it; wait for it to land", "http_status": 409}
    ev = row["evidence"]
    if isinstance(ev, str):
        ev = json.loads(ev or "{}")
    if not (ev or {}).get("checked"):
        return {"error": f"{node_key} has no checked evidence to recheck", "http_status": 409}
    new, dropped = recheck_summary(ev, row["output_text"] or "", tool=row["tool"])
    if dropped:
        await db.execute(text("UPDATE dag_nodes SET evidence = CAST(:ev AS jsonb), updated_at = NOW() "
                              "WHERE job_id = :j AND node_key = :nk AND superseded_by IS NULL"),
                         {"ev": json.dumps(new), "j": job_id, "nk": node_key})
        await _audit(db, job_id, node_key, "recheck_evidence", {"evidence": ev}, {"evidence": new}, edited_by)
        await db.commit()
    logger.info("node_evidence_rechecked job=%s node=%s dropped=%r", job_id, node_key, dropped)
    return {"status": "ok", "node_key": node_key, "dropped": dropped,
            "plan_only": new.get("plan_only") or [], "unsupported": new.get("unsupported") or [],
            "footer": new.get("footer") or ""}


async def _give_back_rounds(db: AsyncSession, job_id: str, node_key: str, edited_by: str | None) -> int:
    """§17.2012 — the operator's reset gives the step its extra rounds back, as §17.1752 gives its retries: the rounds
    §17.1923 grants a converging step are counted in its tool_config and never cleared. Live (69fe61c4 NOKEY2,
    2026-11-24): both rounds went on attempts the engine's own gates refused wrongly (§17.2008-2011); after those
    fixes and a reset the step converged 24 -> 20 -> 13 -> 6 failing of 61, and was failed with no round left. A
    reset the engine makes for itself (`edited_by` naming the engine, §17.1896) keeps the count. Returns the rounds
    given back."""
    if "engine" in (edited_by or ""):
        return 0
    row = (await db.execute(text(
        "SELECT tool_config->>'converging_rounds' FROM dag_nodes WHERE job_id = :j AND node_key = :k "
        "AND jsonb_typeof(tool_config) = 'object'"), {"j": job_id, "k": node_key})).scalar()
    if not row:
        return 0
    await db.execute(text(
        "UPDATE dag_nodes SET tool_config = tool_config - 'converging_rounds' WHERE job_id = :j AND node_key = :k"),
        {"j": job_id, "k": node_key})
    return int(row)


async def reset_node(
    job_id: str, node_key: str, *, edited_by: str | None = None, db: AsyncSession,
    cascade: bool = False, base_edit: int | None = None, commit: bool = True,
) -> dict:
    """Reset ANY-status node to pending; with ``cascade=True`` also its
    transitive downstream. Generalizes retry_failed_node beyond FAILED; does
    NOT bump retry_count -- it gives the step its retries back (§17.1752).

    §17.1752 — it used to leave retry_count where it was. Live (job 2772acae
    T3, 2026-10-22): a step that had spent 3/3 on a starved verifier was reset,
    its one new attempt was refused (§17.1749) for a fixable reason, and with
    retry_count still 3 the run stopped there -- a reset was worth exactly one
    attempt. The old count is kept in the reset's pre-image.

    §17.1284 — the cascade is OPT-IN. Resetting ADD26 (failed, to retry it)
    reset sixteen nodes behind it, un-doing one `done` and twelve `skipped`
    steps the operator had settled weeks earlier -- recoverable only because
    §17.1211's pre-image existed, the shape §17.1216 recorded as still open. A
    retry of a failed step is the common case and touches nothing else; work
    built on an answer that CHANGED is `revise_decision`'s job, and it cascades
    on purpose. What was NOT touched is returned as ``downstream_kept``.

    §17.4100 — ``commit=False``: the reset joins the caller's transaction (the engine's own reset of a stale importer,
    inside the step's settle, under a savepoint)."""
    nodes = await _load_nodes(db, job_id)
    node = next((n for n in nodes if n["node_key"] == node_key), None)
    if not node:
        return {"error": f"node {node_key} not found", "http_status": 404}

    if base_edit is not None:                   # §17.3810 — a finished version of THIS step, saved by a reset
        ok = (await db.execute(text(
            "SELECT 1 FROM dag_node_edits WHERE id = :id AND job_id = :j AND node_key = :nk AND op = 'reset' "
            "AND before->>'status' = 'done' AND COALESCE(before->>'output_text', '') <> ''"),
            {"id": base_edit, "j": job_id, "nk": node_key})).scalar()
        if not ok:
            return {"error": f"edit {base_edit} is not a reset that saved a finished version of {node_key}",
                    "http_status": 400}
    all_downstream = _transitive_downstream(nodes, node_key)
    downstream = all_downstream if cascade else set()
    reset_keys = sorted({node_key} | downstream)
    held = await _held_conflict(db, job_id, reset_keys)      # §17.2139
    if held:
        return held
    await _reset_keys(db, job_id, reset_keys, edited_by)
    await _drop_engine_half_marks(db, job_id, reset_keys)
    await _drop_parked_frame(db, job_id, reset_keys, "reset")   # §17.1639 — its draft is gone with it
    await _reopen_job(db, job_id)
    rounds = await _give_back_rounds(db, job_id, node_key, edited_by)
    await _audit(
        db, job_id, node_key, "reset",
        {"status": node["status"], **({"converging_rounds": rounds} if rounds else {})},
        {"status": "pending", "cascade": sorted(downstream), **({"base_edit": base_edit} if base_edit else {})},
        edited_by,
    )
    if commit:
        await db.commit()
    logger.info(
        "node_reset job=%s node=%s downstream=%s", job_id, node_key, sorted(downstream),
    )
    return {"status": "ok", "node_key": node_key, "reset": reset_keys,
            "downstream_reset": sorted(downstream),
            "downstream_kept": sorted(all_downstream - downstream)}


async def revise_decision(
    job_id: str, node_key: str, *, choice: str, note: str = "",
    edited_by: str | None = None, db: AsyncSession,
) -> dict:
    """§17.1241 — the operator changed their mind, and there was no way to say so.

    A decision is recorded once, into the node's ``output_text``, and downstream
    steps read it as their specification. Nothing could revise it. Live: ADD99
    ("what should the control panel do for you?") was answered, and the operator
    then corrected the answer — four capabilities down to three. The recorded
    decision still said four, ADD100 read the record over the corrected
    description, and built four. Getting the record right took resetting the
    decision node, running the job until the executor re-parked it, and
    answering the pause a second time — three steps and a full run, for a
    sentence.

    So: rewrite the record in place, keep the pre-image (§17.1211), and reset the
    steps that were built on the old answer so they build on the new one. That
    cascade is the POINT here, unlike §17.1226's — work derived from a decision
    the operator has changed is work against a spec that no longer exists.

    The node must be a ``decision`` that has already been answered; anything else
    is a different operation (``reset_node`` to ask again, ``mark_satisfied`` to
    correct a status).
    """
    if not (choice or "").strip():
        return {"error": "choice is required — a revision has to say what the answer is now",
                "http_status": 422}
    nodes = await _load_nodes(db, job_id)
    node = next((n for n in nodes if n["node_key"] == node_key), None)
    if not node:
        return {"error": f"node {node_key} not found", "http_status": 404}
    if (node.get("node_type") or "") != "decision":
        return {"error": f"{node_key} is not a decision node", "http_status": 409}
    if node["status"] != "done":
        return {"error": f"{node_key} has not been answered yet (it is {node['status']}) — "
                         f"there is nothing to revise", "http_status": 409}

    held = await _held_conflict(db, job_id, _transitive_downstream(nodes, node_key))   # §17.2139
    if held:
        return held
    from app.modules.decision_pause import decision_record
    prior = (await db.execute(
        text("SELECT output_text FROM dag_nodes WHERE job_id = :j AND node_key = :nk"),
        {"j": job_id, "nk": node_key})).scalar() or ""
    record = decision_record(choice, note, None)

    await db.execute(
        text("UPDATE dag_nodes SET output_text = :out, updated_at = NOW(), "
             "last_verification_reason = :why WHERE job_id = :j AND node_key = :nk"),
        {"j": job_id, "nk": node_key, "out": record,
         "why": "decision revised by the operator (§17.1241)"})
    # the steps built on the old answer have to be built again
    downstream = sorted(_transitive_downstream(nodes, node_key))
    if downstream:
        await _reset_keys(db, job_id, downstream, edited_by)
        await _reopen_job(db, job_id)
    await _audit(db, job_id, node_key, "revise_decision",
                 {"output_text": prior[:8000]},
                 {"output_text": record[:8000], "cascade": downstream}, edited_by)
    await db.commit()
    logger.info("decision_revised job=%s node=%s cascade=%d", job_id, node_key, len(downstream))
    return {"status": "ok", "node_key": node_key, "decision": record,
            "rebuilt": downstream}


#: §17.1747 — the statuses a plan nobody has started can sit in; `running` is a live run and is never touched
REPLAN_FROM = ("planning", "executing", "awaiting_decision", "blocked", "failed")


async def clear_an_unstarted_plan(db: AsyncSession, job_id: str, *, edited_by: str | None = None) -> dict:
    """§17.1747 — drop a plan no step of which has run, so it can be planned again from the same brief.

    `generate_dag` re-plans by itself only when the brief CHANGED (§17.181's input hash). After a fix to the planner the
    brief is the same and the answer was "DAG already exists"; live (job f9ca3ee1, 2026-10-21), the Kubernetes plan was
    re-planned four times by a script that deleted its nodes and nulled the hash by hand. Refused when any step has
    left `pending` or any question has been answered: that plan has work or answers in it, and `reset`/`revise` are
    the tools for it. The whole plan is written to `dag_node_edits` (op `replan`) before it goes.
    """
    from app.modules import job_state
    row = (await db.execute(
        text("SELECT status, COALESCE(metadata->'decisions', '{}'::jsonb) AS decisions FROM jobs WHERE id = :j FOR UPDATE"),
        {"j": job_id})).mappings().first()
    if not row:
        await db.rollback()
        return {"error": f"job {job_id} not found", "http_status": 404}
    if row["status"] not in REPLAN_FROM:
        await db.rollback()
        return {"error": f"a job that is {row['status']} cannot be re-planned (only {', '.join(REPLAN_FROM)})",
                "http_status": 409}
    nodes = (await db.execute(
        text("SELECT node_key, title, description, status, depends_on, tool, node_type, execution_order "
             "  FROM dag_nodes WHERE job_id = :j ORDER BY execution_order"), {"j": job_id})).mappings().all()
    started = [n["node_key"] for n in nodes if n["status"] != "pending"]
    if started or row["decisions"]:
        await db.rollback()
        return {"error": "this plan has already started -- re-planning would throw away work or answers; reset or "
                         "revise the steps instead",
                "started": started, "answered": sorted(row["decisions"]), "http_status": 409}
    await _audit(db, job_id, "*", "replan", {"nodes": [{**dict(n), "depends_on": list(n["depends_on"] or [])} for n in nodes]},
                 {"nodes": []}, edited_by)
    await db.execute(text("DELETE FROM dag_nodes WHERE job_id = :j"), {"j": job_id})
    await db.execute(text("UPDATE jobs SET dag_input_hash = NULL, metadata = COALESCE(metadata, '{}'::jsonb) "
                          "- 'awaiting_decision' WHERE id = :j"), {"j": job_id})
    if row["status"] != "planning":
        await job_state.transition(db, job_id, to="planning", expected_from=[row["status"]], reason="replan")
    await db.commit()
    logger.warning("plan_cleared_for_replan job=%s nodes=%d by=%s", job_id, len(nodes), edited_by)
    return {"cleared": len(nodes), "previous_status": row["status"]}
