"""§17.299 — node-retry helpers lifted from execution_agent.py.

§17.280-🟢-4 closeout. The audit flagged execution_agent.py (1736 LOC
at audit time, 1818 by §17.298) as the next-largest production module
with "no specific complaint" — operator-picked to extract the
verifier+retry path so future additions land in a focused module
rather than continuing to grow the hot-path file.

What lives here:

- ``_format_reviewer_feedback(node)`` — builds the "Reviewer feedback
  (attempt N)" block that gets prepended to a node's prompt on retry.
  Gated on ``retry_count > 0`` so a first attempt never sees it. The
  ``_build_prompt`` caller in execution_agent imports this name from
  here on every call.

- ``retry_failed_node(job_id, node_key, db)`` — the ``POST /exec/retry``
  request path. Validates the node is failed with retries remaining,
  walks the DAG to BFS-collect transitive downstream nodes, atomically
  resets the failed node + downstream pendings to pending, flips the
  job from failed/blocked → executing. Used both by the explicit
  retry endpoint AND by ``execute_all_nodes``' auto-retry budget
  (when ``execution_global_retry_cap > 0`` and a node fails mid-stream).

What stayed in execution_agent.py:

- ``_verify_output`` already lives in ``execution_verify.py`` (pre-
  §17.299 extraction).
- The auto-retry budget consumption in ``execute_all_nodes`` (around
  line 1700 of execution_agent.py) stays inline because it's
  interleaved with SSE event emission and control-flow ``continue``
  statements — extracting it would require a callback or generator-
  return-decision protocol that adds indirection without simplifying
  the call site.

Tests that import these names from ``app.modules.execution_agent``
keep working via re-export aliases:

    from app.modules.execution_retry import (
        _format_reviewer_feedback,
        retry_failed_node,
    )

The aliases are identity-equal to the vendor names; a
``tests/test_execution_retry_module.py`` regression guard pins that
contract so a re-inlined body would fail review.
"""
from __future__ import annotations

import json
import logging
import re
from collections import deque

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_model, settings

logger = logging.getLogger(__name__)


def _format_reviewer_feedback(node: dict) -> str:
    """Return a Reviewer-feedback block to prepend on retry, or '' if N/A.

    Gated on ``retry_count > 0`` so a first attempt never sees the block,
    even if a stale reason somehow made it onto the row. §17.1997 — but a
    new round's first attempt does, from the run log's window (``round_refusal``).
    """
    retry_count = node.get("retry_count") or 0
    reason = (node.get("last_verification_reason") or "").strip()
    # §17.1997 — a new round's first attempt (retry_count back to 0) answers the newest refusal of the step's
    # §17.1815 window (`round_refusal`, read by `execution_agent._carry_refusals`), never the row's stale reason
    head = (f"## Reviewer feedback (attempt {retry_count + 1})\n"
            f"The previous attempt was rejected by the verifier. Reason:\n")
    if retry_count <= 0:
        reason = str(node.get("round_refusal") or "").strip()
        head = ("## Reviewer feedback (a new round of this step)\n"
                "This step's last attempt, before this round, was rejected by the verifier. Reason:\n")
    if not reason:
        return ""
    # §17.1779 — the earlier refusals too: each one must stay fixed, not only the last
    norm = " ".join(reason.split())[:240]
    prior = [str(r) for r in (node.get("prior_refusals") or [])]          # oldest first
    earlier = [_superseded(r, "\n".join(prior[i + 1:] + [reason])) for i, r in enumerate(prior)
               if " ".join(r.split())[:240] != norm]
    history = ""
    if earlier:
        # §17.2009 — each earlier reason was read against ITS draft; where one asks for what the newest says this
        # draft does not have, the newest one wins
        history = ("Earlier attempts of this step were refused for these too -- every one must stay fixed, except "
                   "where the reason above, read against this draft, says otherwise:\n"
                   + "".join(f"  {i}. {r.strip()[:900]}\n" for i, r in enumerate(earlier, 1)) + "\n")
    return (
        head +
        f"  {reason}\n\n"
        + history +
        "Address that specifically in your next output. Do not repeat the\n"
        "prior failure mode.\n\n"
        + _format_prior_draft(node) +
        "---\n\n"
    )


#: an engine gate's "this draft patches a name the module does not have" (`engine_contracts.unknown_patch_targets`)
_NO_SUCH_PATCH_RE = re.compile(r"patches `(?P<n>\w+)` on `(?P<m>[\w.]+)`, which has no such name")
#: §17.2023 — and every other gate finding that says a module has no such name: an import of it
#: (`engine_source.sibling_refs` / `unresolved_refs`, `engine_contracts.missing_module_attrs`), a call of it, a read
#: of it as a module attribute
_NO_SUCH_NAME_RES = (
    re.compile(r"`from [\w.]+ import \w+`: `(?P<m>[\w.]+)`(?: \(step [^)]*\))? has no `(?P<n>\w+)`"),
    re.compile(r"`\w+\.\w+\(…\)`: `(?P<m>\w+)` \(step [^)]*\) has no `(?P<n>\w+)`"),
    re.compile(r"imports `(?P<n>\w+)` from `(?P<m>[\w.]+)`, which has no such name"),
    re.compile(r"reads `\w+\.\w+`, but `(?P<m>[\w.]+)` has no top-level `(?P<n>\w+)`"),
)


def _superseded(earlier: str, newest: str) -> str:
    """§17.2009 — an earlier refusal, with each patch target it asked for that a later refusal (or the newest) says the
    module does not have marked as not applying. Live (69fe61c4 NOKEY2, 2026-11-24): one draft's module read `values_for`
    itself, so the view gate asked for a test patching `app.modules.paper_wire_engine_entry_module.values_for`; the
    next drafts dropped that read, the patch-target gate refused the patch ("which has no such name"), and the
    history still said "every one must stay fixed" -- the step kept the patch through six attempts and failed.
    §17.2023 — not only a patch: any name the later reason says the module has no longer (imported, called, read) is
    marked wherever the earlier one asks for it as `app.modules.M.N` or `M.N`, and every mention, not the first."""
    gone: dict[tuple[str, str], str] = {}
    for m in _NO_SUCH_PATCH_RE.finditer(newest or ""):
        gone.setdefault((m["m"].rsplit(".", 1)[-1], m["n"]), "patch it nowhere")
    for rx in _NO_SUCH_NAME_RES:
        for m in rx.finditer(newest or ""):
            gone.setdefault((m["m"].rsplit(".", 1)[-1], m["n"]), "use it nowhere")
    for (mod, name), how in gone.items():
        note = f" (no longer: `{mod}` has no `{name}` now -- {how})"
        earlier = re.sub(rf"`(?:app\.modules\.)?{re.escape(mod)}\.{re.escape(name)}(?:\(…\)|\(\))?`(?! \(no longer)",
                         lambda x, note=note: x.group(0) + note, earlier)
    return earlier


def _format_prior_draft(node: dict) -> str:
    """§17.1994 — the refused draft itself, for a code step's retry (`execution_agent.prior_draft`): the findings
    above cite its lines, and a retry that cannot see them writes the module again from nothing and draws new ones.
    Live (69fe61c4 T5, 2026-11-22): 6/5/7/6 findings over four attempts, the module a different shape each time."""
    draft = str(node.get("prior_draft") or "").strip()
    if not draft:
        return ""
    return (
        "Your previous draft -- the one refused above -- is below. The file paths and line numbers in that\n"
        "reason are lines of THIS draft. Correct it, do not start over: keep everything the findings do not\n"
        "name exactly as it is (names, signatures, constants, labels, tests), fix every finding, and return\n"
        "the whole corrected answer in the usual form.\n"
        "<<<<< PREVIOUS DRAFT\n"
        f"{draft}\n"
        ">>>>> END OF PREVIOUS DRAFT\n\n"
    )


def _escalation_model(new_retry_count: int, tool_config: object) -> str | None:
    """§17.577 — the model rung for this retry, or None (no escalation: the step keeps its model).

    §17.1996 — None for a step the engine switched to another model (§17.1848 `model_switched_from`): that model is
    the engine's choice for the step's rounds, and the rung is the model it was switched AWAY from (with
    `node_escalation_order` = [`model_cloud_heavy`], every switch in the corpus left the heavy model). Live (69fe61c4
    T8, 2026-11-21 22:27:58 UTC): switched deepseek-v4-pro -> deepseek-v4.1-flash, and the next retry wrote pro back;
    every attempt since ran on pro, and 6 of 6 switched steps stored sit on the model they were switched from."""
    if not (settings.node_escalation_enabled and settings.node_escalation_order):
        return None
    cfg = tool_config if isinstance(tool_config, dict) else {}
    if isinstance(tool_config, str) and tool_config.strip():
        try:
            cfg = json.loads(tool_config)
        except ValueError:
            cfg = {}
    if isinstance(cfg, dict) and cfg.get("model_switched_from"):
        return None
    order = settings.node_escalation_order
    rung_role = order[min(new_retry_count - 1, len(order) - 1)]
    try:
        return get_model(rung_role)
    except Exception as exc:  # fail-soft — unknown role → no escalation
        logger.warning("escalation_model_resolve_failed: rung=%s err=%s", rung_role, exc)
        return None


async def retry_failed_node(job_id: str, node_key: str, db: AsyncSession) -> dict:
    """Reset a failed node to pending and cascade-reset downstream nodes."""
    # ---- Stage 1: Validate ----
    row = (await db.execute(
        text("""
            SELECT node_key, status, retry_count, max_retries, tool_config
            FROM dag_nodes
            WHERE job_id = :jid AND node_key = :nk
        """),
        {"jid": job_id, "nk": node_key},
    )).fetchone()

    if not row:
        return {"status": "error", "message": "Node %s not found" % node_key}

    if row.status != "failed":
        return {
            "status": "error",
            "message": "Node %s is '%s', not 'failed'" % (node_key, row.status),
        }

    if row.retry_count >= row.max_retries:
        # §17.1831 — its tests kept failing inside another finished module: that module is fixed first
        try:
            from app.modules.engine_plan import fix_upstream_defect
            fixed = await fix_upstream_defect(db, job_id, node_key)
            if fixed:
                return {"status": "reset", "node_key": node_key, "retry_count": 0, "upstream_fix": fixed}
        except Exception as exc:                          # noqa: BLE001 — the step stays failed as before
            logger.warning("fix_upstream_defect_failed job=%s node=%s err=%r", job_id, node_key, exc)
        # §17.1848 — a code step that keeps repeating one kind of refusal runs its next round on the other model
        try:
            from app.modules.engine_plan import switch_code_model
            switched = await switch_code_model(db, job_id, node_key)
            if switched:
                return {"status": "reset", "node_key": node_key, "retry_count": 0, "model_switch": switched}
        except Exception as exc:                          # noqa: BLE001 — the step stays failed as before
            logger.warning("switch_code_model_failed job=%s node=%s err=%r", job_id, node_key, exc)
        # §17.1923 — a code step whose tests were converging when its attempts ran out gets another round
        try:
            from app.modules.engine_plan import extend_converging_step
            more = await extend_converging_step(db, job_id, node_key)
            if more:
                return {"status": "reset", "node_key": node_key, "retry_count": 0, "converging": more}
        except Exception as exc:                          # noqa: BLE001 — the step stays failed as before
            logger.warning("extend_converging_step_failed job=%s node=%s err=%r", job_id, node_key, exc)
        # §17.1793 — a code step for the engine that keeps leaving out part of its own task is split in two and
        # starts again (fresh attempts), before any other escalation
        try:
            from app.modules.engine_plan import split_oversized_step
            split = await split_oversized_step(db, job_id, node_key)
            if split:
                return {"status": "reset", "node_key": node_key, "retry_count": 0, "split": split}
        except Exception as exc:                          # noqa: BLE001 — the step stays failed as before
            logger.warning("split_oversized_step_failed job=%s node=%s err=%r", job_id, node_key, exc)
        # §17.577 — final escalation rung: hand the job to Assist Mode (human)
        # instead of just failing. Opt-in + fail-soft (falls through to the
        # normal exhausted error if assist can't start).
        if settings.node_escalation_enabled and settings.node_escalation_to_assist:
            try:
                from app.modules.assist_agent import start_assist_session
                await start_assist_session(job_id=job_id, db=db)
                logger.info(
                    "node_escalated_to_assist job=%s node=%s retries=%d/%d",
                    job_id, node_key, row.retry_count, row.max_retries,
                )
                return {"status": "escalated_to_assist", "node_key": node_key}
            except Exception as exc:  # fail-soft
                logger.warning("escalate_to_assist_failed job=%s err=%s", job_id, exc)
        return {
            "status": "error",
            "message": "Node %s exhausted retries (%d/%d)" % (
                node_key, row.retry_count, row.max_retries
            ),
        }

    new_retry_count = row.retry_count + 1

    # §17.577 — adaptive escalation: pick the model rung for THIS retry
    # (retry 1 → order[0], clamped to the last rung). Set on the node row in
    # Stage 5 so both serial + parallel re-execution honor it via assigned_model.
    escalation_model = _escalation_model(new_retry_count, getattr(row, "tool_config", None))

    # ---- Stage 2: Load full DAG topology ----
    all_rows = (await db.execute(
        text("""
            SELECT node_key, status, depends_on
            FROM dag_nodes
            WHERE job_id = :jid
        """),
        {"jid": job_id},
    )).fetchall()

    # ---- Stage 3: Build reverse adjacency map ----
    downstream_map: dict[str, set[str]] = {}
    for r in all_rows:
        for parent_key in (r.depends_on or []):
            downstream_map.setdefault(parent_key, set()).add(r.node_key)

    # ---- Stage 4: BFS for transitive downstream nodes ----
    queue = deque(downstream_map.get(node_key, set()))
    visited: set[str] = set()
    while queue:
        nk = queue.popleft()
        if nk in visited:
            continue
        visited.add(nk)
        queue.extend(downstream_map.get(nk, set()))

    status_lookup = {r.node_key: r.status for r in all_rows}
    downstream_to_reset = [
        nk for nk in visited
        if status_lookup.get(nk) in ("pending", "failed")
    ]

    # ---- Stage 5: Atomic reset ----
    # §17.854 (audit A6) — re-assert status='failed' in the WHERE so this reset
    # is a no-op if the node was re-claimed to 'running' (or reset) between the
    # Stage-1 validate and here (concurrent auto-retry + operator /exec retry, or
    # a stream retry racing the frontier). Without it, two validators both reset
    # → double retry_count bump, or a running node is flipped back to pending and
    # claimed by a second executor while the first still writes.
    reset_row = (await db.execute(
        text("""
            UPDATE dag_nodes
            SET status   = 'pending',
                output_text  = NULL,
                started_at   = NULL,
                completed_at = NULL,
                retry_count  = retry_count + 1,
                assigned_model = COALESCE(:esc_model, assigned_model),
                updated_at   = now()
            WHERE job_id = :jid AND node_key = :nk AND status = 'failed'
            RETURNING node_key
        """),
        {"jid": job_id, "nk": node_key, "esc_model": escalation_model},
    )).fetchone()
    if reset_row is None:
        # Lost the race — another caller already claimed/reset this node.
        return {
            "status": "error",
            "message": "Node %s changed status during retry; not reset" % node_key,
        }

    if downstream_to_reset:
        # §17.1179 (audit M8) — the SAME re-assert the root reset above has
        # carried since §17.854 (audit A6), which this statement never got.
        # `downstream_to_reset` is filtered to ('pending','failed') back at
        # Stage 4, but Stages 4 and 5 are not one statement: a node can be
        # claimed to 'running' in between (auto-retry racing an operator retry,
        # or the frontier advancing). Without the predicate this flips a
        # RUNNING node to pending with output_text=NULL — the first executor
        # keeps writing while a second claims it. The root was hardened against
        # exactly this and its downstream sibling was left open.
        reset = (await db.execute(
            text("""
                UPDATE dag_nodes
                SET status   = 'pending',
                    output_text  = NULL,
                    started_at   = NULL,
                    completed_at = NULL,
                    updated_at   = now()
                WHERE job_id = :jid AND node_key = ANY(:keys)
                  AND status IN ('pending', 'failed')
                RETURNING node_key
            """),
            {"jid": job_id, "keys": downstream_to_reset},
        )).fetchall()
        missed = sorted(set(downstream_to_reset) - {r[0] for r in reset})
        if missed:
            logger.warning(
                "retry_downstream_reset_skipped job_id=%s node_key=%s nodes=%r — "
                "status changed between the BFS and the reset; left as-is",
                job_id, node_key, missed,
            )

    # §17.1179 (audit M9) — clearing the TEXT and keeping every other compile
    # artifact left the job advertising a `deliverable_kind` and a grounding
    # score for a deliverable that no longer exists. `metadata->'grounding'` is
    # not cosmetic: observability_rollups AVG/MIN it into the quality metrics,
    # so a retried job kept contributing a score for output it had just
    # discarded. They are one fact — "this job has a compiled deliverable" — and
    # retract together: §17.2069b moved the column set to ONE fragment
    # (`DELIVERABLE_RETRACT_SET`) shared with node edits, skips and completions.
    # §17.2071 — through `retract_deliverable`, which drops the job's artifact rows with the columns, and only when this
    # guarded UPDATE matched (a live run's auto-retry leaves an `executing` job's deliverable and artifacts alone).
    from app.modules.execution_compile import retract_deliverable
    await retract_deliverable(db, job_id, to="executing", expected_from=("failed", "blocked"),
                              reason=f"retry_failed_node:{node_key}")

    await db.commit()

    # ---- Stage 6: Structured log ----
    logger.info(
        "node_retry job_id=%s node_key=%s retry_count=%s downstream_reset=%s",
        job_id, node_key, new_retry_count, len(downstream_to_reset),
    )

    # ---- Stage 7: Return result ----
    return {
        "status": "reset",
        "node_key": node_key,
        "retry_count": new_retry_count,
        "downstream_reset": downstream_to_reset,
    }
