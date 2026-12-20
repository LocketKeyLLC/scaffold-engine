"""Assistant Mode routes.

Mounted in `app/main.py` via `app.include_router(assist_router)`.
All routes inherit the global `Depends(require_api_key)` via the
FastAPI app dependencies — no per-route auth needed.

See app/modules/assist_agent.py for the underlying state machine and
OVERVIEW.md §9 ("Assist Mode") for the design.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from app.modules.audit import AuditedRoute  # §17.3030 — every mutating route is audited
from pydantic import BaseModel, Field
from sqlalchemy import text
from starlette.responses import StreamingResponse

from app.authz import (
    Principal,
    assert_visible,
    assert_visible_by_query,
    get_principal,
    require_admin_for,
)
from app.config import settings
from app.database import async_session, get_db
from app.utils.savepoint import savepoint
from app.modules import assist_agent, assist_policy, assist_session_map
from app.modules.idempotency import IdempotencyContext, idempotency_context, run_idempotent
from app.utils.ids import UuidPath, is_uuid

logger = logging.getLogger("scaffold")


def _note_submit_step_failed(step: str, session_id: str, node_key, exc: BaseException, *,
                             level: int = logging.WARNING) -> None:
    """§17.3290 — a post-commit step (learn, grounding, facts, reconcile scheduling) never fails the submit, but
    one that RAISED is said: these sites were `except Exception: pass` beside siblings that already logged."""
    from app.utils.best_effort import note_swallowed
    note_swallowed(f"assist_submit_{step}_failed", exc, level=level, log=logger,
                   session_id=session_id, node_key=node_key)


# §17.810 — an assist_session has no owner column of its own; it derives from
# its parent job (assist_sessions.job_id → jobs.owner). This router-level
# dependency gates EVERY session-scoped route ({session_id} path param) in one
# place: a non-admin who isn't the parent job's owner gets a 404, identical to a
# missing session. Routes without a session_id path param (/assist/start,
# /assist/candidates, /assist/_chatmap/*) short-circuit here and enforce their
# own ownership where relevant. Admin / single-user installs no-op (no query).
async def _require_assist_session_visible(
    request: Request,
    # §17.2127 — function scope: the guard's session closes when the handler
    # returns, not when a minutes-long SSE response finishes (idle in txn).
    db=Depends(get_db, scope="function"),
    principal: Principal = Depends(get_principal),
) -> None:
    sid = request.path_params.get("session_id")
    # §17.1131 — a malformed id is nobody's session: step aside so the
    # endpoint's UuidPath validation answers 422 (this dependency runs first
    # and its 404 used to win — the last route that 500'd/404'd on garbage).
    if sid and not is_uuid(sid):
        return
    if sid:
        # §17.1068 — a malformed session id is a 404 HERE, for everyone. The
        # earlier "leave it to the handler" left every handler to cast it in
        # SQL, and asyncpg's invalid-uuid error surfaced as a 500 on eleven
        # GET routes (schemathesis, 2026-09-14: `GET /assist/0/...`).
        try:
            UUID(str(sid))
        except (ValueError, AttributeError, TypeError):
            raise HTTPException(status_code=404, detail=f"assist session not found: {sid}") from None
    if principal.is_admin:
        return
    if not sid:
        return
    await assert_visible_by_query(
        db, principal,
        "SELECT j.owner FROM assist_sessions s JOIN jobs j ON j.id = s.job_id "
        "WHERE s.id = :sid",
        {"sid": str(sid)},
        detail=f"assist session not found: {sid}",
    )


router = APIRouter(
    route_class=AuditedRoute,
    tags=["Assist"],
    dependencies=[Depends(_require_assist_session_visible)],
)


class AssistStartInput(BaseModel):
    job_id: str
    handoff_policy: Literal["manual", "auto_on_skip", "auto_all_remaining"] = "manual"
    replan_policy: Literal["context_only", "selective", "full", "disabled"] = "context_only"


class AssistSubmitInput(BaseModel):
    node_key: str
    output: str = Field(default="", description="Human-supplied evidence (required for action='submit')")
    evidence_kind: Literal[
        "text", "command_output", "file_diff", "screenshot_ref", "url", "none"
    ] = "text"
    evidence_meta: dict = Field(default_factory=dict)
    action: Literal["submit", "skip"] = "submit"
    friction_note: Optional[str] = None
    operator_affirmed: bool = Field(
        default=False,
        description=(
            "§17.971 — the operator has EXPLICITLY affirmed this step is done, "
            "in answer to a staged completion offer (§17.951). Carries the "
            "§17.890 exemption from the verify hard-block as DATA rather than "
            "leaving it to be re-derived from the submitted text."
        ),
    )
    history: list[dict] = Field(
        default_factory=list,
        description=(
            "§17.689 — recent conversation turns [{role, content}] so a DECISION "
            "step's concrete artifact can be assembled across turns before commit."
        ),
    )


class AssistHandoffInput(BaseModel):
    node_key: str
    mode: Literal["single", "all_remaining"] = "single"


class AssistFrictionInput(BaseModel):
    node_key: str
    note: str


class AssistChatMapInput(BaseModel):
    session_id: str
    last_node_key: Optional[str] = None


class AssistNoteInput(BaseModel):
    text: str = Field(description="The requirement / constraint / preference / decision to remember.")
    kind: Literal["note", "addition", "decision", "constraint", "preference"] = "note"
    node_key: Optional[str] = Field(
        default=None, description="The step it was raised on, if any (context only)."
    )


class AssistReplanDecisionInput(BaseModel):
    # §17.677 — resolve a pending note-triggered plan-fix proposal.
    decision: Literal["apply", "discard"] = "apply"


class AssistGuideInput(BaseModel):
    node_key: Optional[str] = Field(
        default=None, description="Defaults to the session's current step."
    )
    refine: Optional[str] = Field(
        default=None, description="Refinement hint, e.g. 'redo for macOS'."
    )
    research: Optional[bool] = Field(
        default=None, description="Override assist_guide_research for this call."
    )
    force: bool = Field(
        default=True, description="Regenerate even if a cached walkthrough exists."
    )
    history: list[dict] = Field(
        default_factory=list,
        description=(
            "§17.687 — recent conversation turns [{role, content}] (oldest "
            "first, current message excluded) so the walkthrough resolves "
            "references back to what was just discussed."
        ),
    )


class AssistResearchInput(BaseModel):
    question: str
    node_key: Optional[str] = None
    history: list[dict] = Field(
        default_factory=list,
        description="§17.687 — recent conversation turns [{role, content}].",
    )


class AssistFixInput(BaseModel):
    error: str = Field(description="The error / what went wrong while doing the step.")
    node_key: Optional[str] = None
    history: list[dict] = Field(
        default_factory=list,
        description="§17.687 — recent conversation turns [{role, content}].",
    )


class AssistAddStepInput(BaseModel):
    request: str = Field(
        description="What the new step should accomplish (the operator's request)."
    )
    before_node_key: Optional[str] = Field(
        default=None,
        description="Insert before this step (defaults to the current step).",
    )


class AssistInterpretInput(BaseModel):
    message: str = Field(description="The operator's plain-language message.")
    node_key: Optional[str] = Field(
        default=None, description="Defaults to the session's current step."
    )
    history: list[dict] = Field(
        default_factory=list,
        description="§17.687 — recent conversation turns [{role, content}].",
    )


class AssistTurnInput(BaseModel):
    # §17.710a — a raw turn for the append-only transcript. Captured
    # unconditionally by the pipeline for every chat message, before routing.
    role: str = Field(default="operator", description="'operator' | 'engine'.")
    kind: str = Field(
        default="message",
        description="submit | message | skip | note | guidance | decision.",
    )
    content: str = Field(default="", description="The raw turn text.")
    node_key: Optional[str] = Field(default=None)
    evidence_kind: Optional[str] = Field(default=None)


class AssistEnvInput(BaseModel):
    profile: Optional[str] = Field(
        default=None, description="Free-text environment profile (OS, shell, package manager)."
    )
    substitutions: dict = Field(
        default_factory=dict, description="Concrete value map, e.g. {HOST_IP: 10.0.0.5}."
    )
    banned_values: Optional[list] = Field(
        default=None,
        description="§17.893 — values ruled out for new use: [{value, reason}]. "
                    "Enforced deterministically on generated guide/fix output.",
    )
    verbosity: Optional[str] = Field(
        default=None, description="Walkthrough verbosity: terse | normal | detailed."
    )


# ── Per-chat session map ─────────────────────────────────────────────
# Path scoped under `/assist/_chatmap/` to avoid colliding with
# `/assist/{session_id}/...`. The `_` prefix marks this as pipeline
# UX state, not part of the assist-session lifecycle.


@router.put("/assist/_chatmap/{chat_id}")
async def assist_chatmap_put(
    chat_id: str, body: AssistChatMapInput, db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    # §17.854 (audit C7) — the router-level visibility guard keys on the
    # `session_id` PATH param; this route's session id is in the BODY, so the
    # guard no-ops here. Without this, a non-admin scoped key could bind ANY
    # session_id to a chat it controls (and the GET below would then leak that
    # session's status). Check the body's session_id explicitly. Admin /
    # single-user no-op, matching _require_assist_session_visible.
    if not principal.is_admin:
        try:
            UUID(str(body.session_id))
            await assert_visible_by_query(
                db, principal,
                "SELECT j.owner FROM assist_sessions s JOIN jobs j "
                "ON j.id = s.job_id WHERE s.id = :sid",
                {"sid": str(body.session_id)},
                detail=f"assist session not found: {body.session_id}",
            )
        except (ValueError, AttributeError, TypeError):
            # Malformed session id can't own anything → let remember() handle it.
            pass
    await assist_session_map.remember(
        chat_id, session_id=body.session_id, last_node_key=body.last_node_key,
    )
    # §17.538 — persist the link durably on the session row so it survives
    # Redis LRU eviction (the chatmap key is tiny + rarely read → prime
    # eviction bait under embedding-cache memory pressure, which was silently
    # orphaning active assist sessions from their chat → §17.537 gate saw
    # nothing → back to triage). Best-effort: Redis is still set above, so a
    # DB hiccup degrades to the pre-§17.538 (Redis-only) behaviour, not a 500.
    try:
        await db.execute(
            text("UPDATE assist_sessions SET chat_id = :cid WHERE id = :sid"),
            {"cid": chat_id, "sid": body.session_id},
        )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.warning("chatmap durable-link write failed for %s: %s", chat_id, exc)
    return {"chat_id": chat_id, "stored": True}


_CHATMAP_SESSION_OWNER_SQL = (
    "SELECT j.owner FROM assist_sessions s JOIN jobs j "
    "ON j.id = s.job_id WHERE s.id = :sid"
)


async def _chatmap_session_visible(db, principal: Principal, chat_id: str, sid) -> None:
    """§17.2128 — the GET/DELETE twin of the §17.854 C7 PUT check: a chat map
    entry is visible only to the owner of the session it names. A non-owner
    (or an entry naming no readable session) gets the same 404 as no entry."""
    if principal.is_admin:
        return
    if not sid or not is_uuid(str(sid)):
        raise HTTPException(status_code=404, detail=f"no chat map for {chat_id}")
    await assert_visible_by_query(
        db, principal, _CHATMAP_SESSION_OWNER_SQL, {"sid": str(sid)},
        detail=f"no chat map for {chat_id}",
    )


@router.get("/assist/_chatmap/{chat_id}")
async def assist_chatmap_get(
    chat_id: str, db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    entry = await assist_session_map.recall(chat_id)
    if entry is None:
        # §17.538 — Redis miss (typically LRU eviction). Recover the durable
        # link from Postgres: the most-recently-active session bound to this
        # chat. Re-seed Redis so subsequent reads are fast again (self-heal).
        # Only `active` sessions are recoverable — a terminal session must NOT
        # capture plain chat back into assist.
        try:
            async with savepoint(db):  # §17.1132 — a failure here rolls back ONLY this optional work
                row = (await db.execute(
                    text("""
                        SELECT id, current_node_key
                          FROM assist_sessions
                         WHERE chat_id = :cid AND status = 'active'
                         ORDER BY last_activity_at DESC
                         LIMIT 1
                    """),
                    {"cid": chat_id},
                )).mappings().first()
        except Exception as exc:
            logger.warning("chatmap PG recovery failed for %s: %s", chat_id, exc)
            row = None
        if row is None:
            raise HTTPException(status_code=404, detail=f"no chat map for {chat_id}")
        sid = str(row["id"])
        await _chatmap_session_visible(db, principal, chat_id, sid)
        last_node_key = row["current_node_key"]
        await assist_session_map.remember(
            chat_id, session_id=sid, last_node_key=last_node_key,
        )
        return {
            "chat_id": chat_id, "session_id": sid,
            "last_node_key": last_node_key, "status": "active",
        }
    # §17.537 — Redis hit: surface the mapped session's live status so the
    # pipeline can decide whether plain chat routes INTO assist (active) or
    # falls back to triage (terminal/missing). Best-effort: a purged session
    # row yields status=None, which the pipeline treats as "don't auto-route".
    status = None
    sid = entry.get("session_id")
    await _chatmap_session_visible(db, principal, chat_id, sid)
    if sid:
        try:
            row = (await db.execute(
                text("SELECT status FROM assist_sessions WHERE id = :sid"),
                {"sid": sid},
            )).mappings().first()
            status = row["status"] if row else None
        except Exception:
            status = None
    return {"chat_id": chat_id, **entry, "status": status}


@router.delete("/assist/_chatmap/{chat_id}")
async def assist_chatmap_delete(
    chat_id: str, db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    if not principal.is_admin:
        entry = await assist_session_map.recall(chat_id)
        if entry is not None:   # nothing mapped → nothing to clear (idempotent)
            await _chatmap_session_visible(db, principal, chat_id, entry.get("session_id"))
    await assist_session_map.forget(chat_id)
    return {"chat_id": chat_id, "cleared": True}


@router.post("/assist/start")
async def assist_start(
    body: AssistStartInput,
    db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    # §17.810 — a session can only be started on a job the caller owns.
    await assert_visible(
        db, principal, body.job_id,
        detail=f"job not found: {body.job_id}",
    )
    try:
        result = await assist_agent.start_assist_session(
            job_id=body.job_id,
            handoff_policy=body.handoff_policy,
            replan_policy=body.replan_policy,
            db=db,
        )
        # §17.761 — attach a WHERE-YOU-ARE orientation so the reconnect leads with
        # project context, not a raw step. Only for a real started session.
        if (isinstance(result, dict) and result.get("session_id")
                and not result.get("assist_unavailable")):
            orient = await assist_agent.build_reconnect_orientation(
                session_id=result["session_id"], db=db)
            if orient:
                result["orientation"] = orient
        return result
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


# §17.1209 — declared BEFORE `/assist/{session_id}` for the same reason as
# `candidates` below: the literal path must win the route match.
@router.get("/assist/for-job/{job_id}")
async def assist_session_for_job(
    job_id: UuidPath,
    db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1209 — resolve a job's assist session WITHOUT touching it.

    Opening a job in the console used to `POST /assist/start` to learn the
    session id, on the comment that it was "idempotent, unique-per-job". It is
    idempotent about *creating* a session and not about anything else: the
    resume path runs §17.1052's stranded-session repair, which finalizes a
    session whose steps are all terminal — and §17.1208 showed what that then
    did to the job. So merely LOOKING at a job could finish it. Live, on this
    operator's job, opening the page took it from `blocked` to `completed`
    across 21 pending and 2 failed nodes.

    A page view is a read. This is the read: the session id and its status, or
    404 when the job has none. Starting one stays an explicit POST.
    """
    await assert_visible(db, principal, str(job_id),
                         detail=f"job not found: {job_id}")
    row = (await db.execute(text(
        "SELECT id, status, current_node_key FROM assist_sessions "
        " WHERE job_id = :jid ORDER BY updated_at DESC LIMIT 1"
    ), {"jid": str(job_id)})).mappings().first()
    if not row:
        raise HTTPException(status_code=404,
                            detail=f"no assist session for job {job_id}")
    return {"session_id": str(row["id"]), "status": row["status"],
            "current_node_key": row["current_node_key"]}


# §17.626 — declared BEFORE `/assist/{session_id}` so the literal path wins the
# route match (FastAPI matches in declaration order; otherwise `candidates`
# binds to `{session_id}`).
@router.get("/assist/candidates")
async def assist_candidates(
    in_progress: bool = False,
    db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Jobs a user could step through in Assist Mode (natural-language start).

    §17.681 — ``in_progress=true`` excludes terminal (completed/cancelled) jobs.
    The automatic cross-chat continuity paths pass it so a "continue"/topic
    match can't silently re-open a finished or reaper-cancelled job; the
    explicit-redo default keeps the full re-openable list.

    §17.810 — a non-admin sees only their own jobs as candidates."""
    return {
        "candidates": await assist_agent.list_assist_candidates(
            db=db, in_progress=in_progress,
            owner=None if principal.is_admin else principal.identity,
        )
    }


@router.get("/assist/{session_id}")
async def assist_get_session(session_id: UuidPath, db=Depends(get_db)):
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    # §17.863 — expose the un-resolved §17.677 note-replan proposal so clients
    # can re-render its apply/discard card after a reload (it previously lived
    # only in session metadata; a proposal surfaced mid-conversation was LOST
    # to any navigation until the next note happened to stage a new one).
    try:
        sess["pending_replan"] = await assist_agent.get_pending_replan(
            session_id=session_id, db=db)
    except Exception:
        sess["pending_replan"] = None
    return sess


@router.get("/assist/{session_id}/next")
async def assist_next(session_id: UuidPath, db=Depends(get_db)):
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    if sess["status"] in ("completed", "abandoned", "cancelled"):
        return {"status": sess["status"], "session_id": session_id, "node_key": None}
    step = await assist_agent.get_next_step(session_id=session_id, db=db)
    if step is None:
        # No claimable pending step — could mean (a) all steps terminal, or
        # (b) some are in flight (presented / awaiting_input). Echo the
        # rollup so the client can tell.
        sess2 = await assist_agent.get_session(session_id=session_id, db=db)
        return {
            "status": sess2["status"] if sess2 else "unknown",
            "session_id": session_id,
            "node_key": None,
            "step_counts": (sess2 or {}).get("step_counts", {}),
        }
    # §17.647 — carry the session step roll-up on the claimed step too, so the
    # pipeline can tell a first walkthrough from a later one and trim the
    # repetitive "how to report back" footer after the operator has done a step.
    # (committed/skipped/handed_off don't change during a claim, so the pre-claim
    # sess counts are accurate for that decision.)
    if isinstance(step, dict):
        step["step_counts"] = sess.get("step_counts", {})
        # §17.864 — verify the claimed step's premise against the current
        # facts ledger BEFORE the operator walks into it. Valve-gated +
        # fail-soft inside; additive field, old clients ignore it.
        from app.modules import assist_premise
        verdict = await assist_premise.check_step_premise(
            session_id=session_id, step=step, db=db,
        )
        if verdict:
            step["premise_check"] = verdict
    return step


class AssistMessageInput(BaseModel):
    """§17.868 — one operator turn for the server-side turn loop."""
    message: Optional[str] = Field(default=None, description="The operator's message (command='message').")
    command: Literal["message", "guide", "verify_state"] = Field(
        default="message",
        description="'message' runs the full loop; 'guide' goes straight to claim-and-guide; "
                    "'verify_state' (§17.1050) starts a state check of everything the plan believes.",
    )
    node_key: Optional[str] = Field(default=None, description="Defaults to the session's current step.")
    history: list[dict] = Field(default_factory=list)


async def _start_turn_or_409(**kw) -> str:
    """§17.2145 — one running turn per session: a second start is a 409 naming
    the live run (the SPA's dropped-stream path re-attaches to it)."""
    from app.modules import assist_turn
    try:
        return await assist_turn.start_turn_run(**kw)
    except assist_turn.TurnAlreadyRunning as exc:
        raise _turn_running_409(exc.run_id) from None


def _turn_running_409(run_id: str | None) -> HTTPException:
    return HTTPException(status_code=409, detail={
        "error_code": "turn_already_running", "run_id": run_id,
        "error": "A turn is still running for this session — your message was not sent. "
                 "It will finish on its own; send yours again once it has.",
    })


@router.post("/assist/{session_id}/message")
async def assist_message(
    session_id: UuidPath, body: AssistMessageInput, request: Request,
    db=Depends(get_db, scope="function"),   # §17.2127 — released before the stream
):
    """§17.868 — the server-side turn loop: ONE stream owns capture → gates →
    decide → dispatch → claim/premise → guidance, with a status frame at every
    stage (no silent phases). Clients render events; they never sequence the
    loop — the §17.861–867 seam-failure class ends here. Validates up front so
    bad input is an HTTP error, not a half-open stream."""
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    if sess["status"] not in ("active", "paused"):
        raise HTTPException(status_code=409, detail=f"session status {sess['status']!r} cannot take a turn")

    from app.modules import assist_turn
    from app.utils.sse import _sse_with_disconnect_watch

    # §17.1146 — the engine learns its own reachable address from this request
    # (the one fact every setup step needs and no ledger records). Fail-soft.
    try:
        from app.modules import engine_setup as _es
        await _es.remember_engine_url(db, session_id, str(request.base_url))
    except Exception:
        logger.warning("engine_url_remember_failed sid=%s", session_id)

    # §17.869 — DETACHED: the loop runs as a background task writing frames to
    # assist_turn_runs; this response only TAILS the row. A disconnect (reload,
    # impatient navigation) kills the tail, never the turn — reconnecting via
    # GET /message/active replays every frame and resumes live.
    # §17.2202 — the same text sent again while its turn is live, or seconds
    # after it started (a double click, a client retry), FOLLOWS that turn
    # instead of starting a second identical one or being refused as "not sent".
    attached = assist_turn.duplicate_send_run(session_id, body.message, body.command)
    if attached:
        run_id = attached
    else:
        try:
            run_id = await assist_turn.start_turn_run(
                session_id=session_id, message=body.message, command=body.command,
                node_key=body.node_key, history=body.history,
            )
        except assist_turn.TurnAlreadyRunning as exc:
            attached = assist_turn.duplicate_send_run(
                session_id, body.message, body.command, active_run_id=exc.run_id)
            if not attached:
                raise _turn_running_409(exc.run_id) from None
            run_id = attached
    if attached:
        logger.info("assist_duplicate_send_attached sid=%s run_id=%s", session_id, attached)

    async def _gen():
        if attached:
            from app.sse_events import ASSIST_TURN_STATUS
            yield assist_agent._sse(ASSIST_TURN_STATUS, {
                "text": "You sent this same message a moment ago — following the turn it already started "
                        "instead of running it twice."})
        try:
            # §17.2735 — persisted frames carry SSE ids, so a re-attach via /tail resumes after them
            async for fid, name, data in assist_turn.tail_turn_run_ids(run_id, session_id=session_id):
                yield _sse_with_id(fid, name, data)
        except Exception as exc:  # surface tail errors as an SSE frame
            yield assist_agent._sse("error", {"detail": str(exc)})

    return StreamingResponse(
        _sse_with_disconnect_watch(request, _gen()),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


def _sse_with_id(fid: str | None, name: str, data: dict) -> str:
    """§17.2735 — one SSE frame, with ``id:`` when the frame is a persisted turn frame (resumable)."""
    frame = assist_agent._sse(name, data)
    return f"id: {fid}\n{frame}" if fid else frame


class AssistRunInput(BaseModel):
    """§17.1185 — the operator's APPROVAL of one block: run it through the
    local runner's supervised channel. ``block`` is the exact fenced text
    (the sentinel echo may be included; it is kept and run)."""
    block: str = Field(min_length=1, max_length=8000)
    node_key: Optional[str] = Field(default=None, description="The step the block belongs to (attribution).")
    history: list[dict] = Field(default_factory=list)


@router.post("/assist/{session_id}/run")
async def assist_run_block(
    session_id: UuidPath, body: AssistRunInput, request: Request, db=Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """§17.1185 — run an approved block on the operator's machine.

    This call IS the approval: it names the exact block and is authenticated
    as the operator. The engine gates every command first (the runner's own
    denylist and ``--write-allow`` list, byte-equal) and refuses the whole
    block with the reasons when anything fails — nothing runs. Otherwise each
    command is signed (single-use, short-lived) and sent to ``run_supervised``
    in order, stopping at the first failure; the output becomes an operator
    turn marked ``[local-runner]`` and re-enters the turn loop exactly as a
    paste would (``run_id`` tails it, like ``/message``).

    409: no runner, or one without the supervised channel; 422: the block has
    no commands; 200 ``{refused:[…], executed:[]}`` when the gate refused.

    §17.2124 — 403 for a non-admin key: the local runner is the OPERATOR's
    machine, shared by the whole engine, so owning a session is not enough to
    run commands on it.
    """
    require_admin_for(principal, True, "run commands on the engine's shared local runner")
    from app.modules import assist_local_runner as _lr
    from app.modules import assist_supervised as _sw
    from app.modules import assist_turn
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    if sess["status"] not in ("active", "paused"):
        raise HTTPException(status_code=409, detail=f"session status {sess['status']!r} cannot take a turn")
    spec = await _lr.runner_spec(db)
    if spec is None or not settings.mcp_tool_enabled:
        raise HTTPException(status_code=409, detail={"error": "no local runner is connected",
                                                     "hint": "Capabilities → Let the state check run its own commands"})
    policy = await _sw.write_policy(spec)
    if policy is None:
        raise HTTPException(status_code=409, detail={
            "error": "the runner has no supervised write channel",
            "hint": "re-run the runner install with --write-allow \"<prefix>\" … (Capabilities → Let the engine run approved commands)"})
    commands = _sw.block_commands(body.block)
    if not commands:
        raise HTTPException(status_code=422, detail="the block has no commands")
    runnable, refused = _sw.gate_block(commands, policy["allow"])
    if not refused:
        # §17.2890 — the final-text gates `resolve_run` applies (run_gates.RUN_GATES, path run_assist): a block
        # approved in a walkthrough must not put a secret into its output (the record becomes a transcript turn) or
        # onto `pct exec`'s / ssh's command line, nor rewrite what the machine holds, any more than a job step may
        from app.modules import supervised_runs as _sr
        from app.modules.rewrite_guard import destructive_rewrites
        refused = (_sr.secret_output_refusals(commands, [], [])
                   + _sr.secret_command_line_refusals(commands, [], [], policy, targets=False))
        if not refused:
            refused = await destructive_rewrites(runnable, spec, [])
    if refused:
        from app.modules.run_gates import with_codes
        refused = with_codes(refused)
        logger.warning("supervised_block_refused sid=%s refused=%d first=%r code=%s why=%r",
                       session_id, len(refused), refused[0]["command"][:80], refused[0]["code"], refused[0]["why"])
        return {"session_id": session_id, "executed": [], "refused": refused, "run_id": None,
                "allow": policy["allow"]}
    node_key = body.node_key or sess.get("current_node_key")
    logger.warning("supervised_block_approved sid=%s node=%s commands=%d runner=%s", session_id, node_key,
                   len(runnable), spec.name)
    # §17.2521 — RESERVE the session's one turn BEFORE anything runs, and carry the record on that same run.
    # Checking for a live turn and starting one only after the block (up to 24 commands × 180 s) let a
    # concurrent /run pass the check and execute the writes twice, or made the post-run start 409 after the
    # commands HAD run — the record was lost and the operator, told nothing ran, approved again.
    from app.modules.assist_paste import block_hash as _block_hash
    _bkey = f"{node_key}:{_block_hash(body.block)}"
    _dup = assist_turn.duplicate_block_run(session_id, _bkey)
    if _dup:
        logger.warning("supervised_block_duplicate sid=%s run_id=%s (attached, not re-run)", session_id, _dup)
        return {"session_id": session_id, "node_key": node_key, "run_id": _dup, "refused": [],
                "executed": [], "duplicate": True,
                "note": "That approval was already received — following the run it started."}
    try:
        run_id = await assist_turn.reserve_turn_run(session_id)
    except assist_turn.TurnAlreadyRunning as exc:
        raise HTTPException(status_code=409, detail={
            "error_code": "turn_already_running", "run_id": exc.run_id,
            "error": "A turn is still running for this session — nothing was run. "
                     "Approve the block again once it has finished."}) from None
    assist_turn.note_block_run(session_id, _bkey, run_id)
    try:
        executed = await _sw.run_block(spec, runnable)
    except BaseException as exc:
        await asyncio.shield(assist_turn.release_reserved_run(
            run_id, f"The approved block did not finish running ({type(exc).__name__}) — check the machine "
                    f"before approving it again."))
        raise
    record = _sw.record_text(spec.name, executed)
    # the transcript record + the turn loop: the same path a paste takes, on the reserved run
    assist_turn.drive_reserved_run(run_id, session_id=session_id, message=record, command="message",
                                   node_key=node_key, history=body.history)
    return {"session_id": session_id, "node_key": node_key, "run_id": run_id, "refused": [],
            "executed": [{k: e[k] for k in ("command", "exit", "ok", "approval_id", "refused")} for e in executed],
            "note": _sw.render_note(spec.name, executed, [])}


@router.get("/assist/{session_id}/message/active")
async def assist_message_active(session_id: UuidPath, db=Depends(get_db)):
    """§17.869 — the session's still-running turn (if any), for resume-on-load."""
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    from app.modules import assist_turn
    run_id = await assist_turn.get_active_run(session_id)
    return {"session_id": session_id, "run_id": str(run_id) if run_id else None}


@router.get("/assist/{session_id}/message/{run_id}/tail")
async def assist_message_tail(
    session_id: UuidPath, run_id: UuidPath, request: Request,
    db=Depends(get_db, scope="function"),   # §17.2127 — released before the stream
):
    """§17.869 — (re)attach to a turn run: replays every frame from the start,
    then follows live until the run finishes."""
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    # §17.2126 — the run must be THIS session's (the router guard checked the
    # caller owns session_id, not run_id). Same 404 as a missing run.
    owned = (await db.execute(
        text("SELECT 1 FROM assist_turn_runs WHERE id = :rid AND session_id = :sid"),
        {"rid": run_id, "sid": session_id},
    )).first()
    if owned is None:
        raise HTTPException(status_code=404, detail=f"turn run not found: {run_id}")
    from app.modules import assist_turn
    from app.utils.sse import _sse_with_disconnect_watch

    # §17.2735 — a client that sends the Last-Event-ID of a frame of THIS run resumes after it
    after = assist_turn.cursor_after(str(run_id), request.headers.get("last-event-id"))

    async def _gen():
        try:
            async for fid, name, data in assist_turn.tail_turn_run_ids(run_id, session_id=session_id, after=after):
                yield _sse_with_id(fid, name, data)
        except Exception as exc:
            yield assist_agent._sse("error", {"detail": str(exc)})

    return StreamingResponse(
        _sse_with_disconnect_watch(request, _gen()),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


@router.post("/assist/{session_id}/guide")
async def assist_guide(session_id: UuidPath, body: AssistGuideInput, db=Depends(get_db)):
    """Generate (or return cached) the human walkthrough for a step.

    Separate from `/next` on purpose: this can take 10-60s (a thinking-model
    call plus an optional research pre-pass), so it must not block the fast
    atomic claim. `force=true` (the default; `/assist guide`) regenerates;
    the auto-guide path calls with `force=false` to hit the cache.
    """
    try:
        return await assist_agent.generate_step_guidance(
            session_id=session_id,
            node_key=body.node_key,
            refine=body.refine,
            research=body.research,
            force=body.force,
            history=body.history,
            db=db,
        )
    except ValueError as exc:
        msg = str(exc)
        if "not found" in msg:
            raise HTTPException(status_code=404, detail=msg) from None
        raise HTTPException(status_code=409, detail=msg) from None


@router.post("/assist/{session_id}/guide/stream")
async def assist_guide_stream(
    session_id: UuidPath, body: AssistGuideInput, request: Request,
    db=Depends(get_db, scope="function"),   # §17.2127 — validation only
):
    """§17.493 — streaming variant of `/guide`. SSE: one `assist_guide_delta`
    per content chunk, then a single `assist_guide_done` with status +
    guidance_meta. A cache hit streams the cached text as one delta + done.
    Validates the session up front so bad input is an HTTP error, not a
    half-open stream (mirrors `/handoff`)."""
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    if sess["status"] not in ("active", "paused"):
        raise HTTPException(status_code=409, detail=f"session status {sess['status']!r} cannot generate guidance")
    nk = body.node_key or sess.get("current_node_key")
    if not nk:
        raise HTTPException(status_code=409, detail="no node_key supplied and session has no current step")

    from app.utils.sse import _sse_with_disconnect_watch
    from app.sse_events import ASSIST_GUIDE_DELTA, ASSIST_GUIDE_DONE, ASSIST_GUIDE_REPLACE

    async def _gen():
        # §17.2127 — the stream's own session (the §17.855 /advance pattern):
        # the request session above is closed once this handler returns.
        try:
            async with async_session() as sdb:
                async for ev in assist_agent.generate_step_guidance_stream(
                    session_id=session_id, node_key=body.node_key, refine=body.refine,
                    research=body.research, force=body.force, history=body.history, db=sdb,
                ):
                    if ev.get("type") == "delta":
                        yield assist_agent._sse(ASSIST_GUIDE_DELTA, {"text": ev["text"]})
                    elif ev.get("type") == "replace":   # §17.1165
                        yield assist_agent._sse(ASSIST_GUIDE_REPLACE, {"text": ev.get("text") or "", "reason": ev.get("reason") or ""})
                    else:
                        yield assist_agent._sse(ASSIST_GUIDE_DONE, {
                            "status": ev.get("status"),
                            "node_key": nk,
                            "guidance_meta": ev.get("guidance_meta") or {},
                            "cached": ev.get("cached", False),
                        })
        except Exception as exc:  # surface mid-stream errors as an SSE error frame
            yield assist_agent._sse("error", {"detail": str(exc)})

    return StreamingResponse(
        _sse_with_disconnect_watch(request, _gen()),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


@router.post("/assist/{session_id}/research")
async def assist_research(session_id: UuidPath, body: AssistResearchInput, db=Depends(get_db)):
    """Confirm an operator-supplied question via SearXNG/Milvus + a short
    cited synthesis. A side query — not persisted to the step's guidance."""
    try:
        return await assist_agent.run_step_research(
            session_id=session_id,
            node_key=body.node_key,
            question=body.question,
            history=body.history,
            db=db,
        )
    except ValueError as exc:
        msg = str(exc)
        if "not found" in msg:
            raise HTTPException(status_code=404, detail=msg) from None
        raise HTTPException(status_code=409, detail=msg) from None


@router.post("/assist/{session_id}/fix")
async def assist_fix(session_id: UuidPath, body: AssistFixInput, db=Depends(get_db)):
    """Diagnose an operator-reported error on a step and return corrected steps."""
    # §17.710a/§17.812 — lossless capture of the operator's error report, BEFORE
    # diagnosis. Slash/CLI/SDK fixes never pass the pipeline's /turn capture, so
    # the reported error lived only as a truncated friction note — invisible to
    # the recap/transcript and never derived. NL-path fixes reach the funnel
    # twice (raw message via /turn, error text here); the transcript renderer
    # collapses identical rows and the derive funnel dedupes recent content.
    await assist_agent.ingest_turn(
        session_id=session_id, role="operator", kind="fix",
        content=body.error, node_key=body.node_key, db=db,
    )
    try:
        return await assist_agent.run_step_fix(
            session_id=session_id,
            node_key=body.node_key,
            error=body.error,
            history=body.history,
            db=db,
        )
    except ValueError as exc:
        msg = str(exc)
        if "not found" in msg:
            raise HTTPException(status_code=404, detail=msg) from None
        raise HTTPException(status_code=409, detail=msg) from None


@router.post("/assist/{session_id}/interpret")
async def assist_interpret(session_id: UuidPath, body: AssistInterpretInput, db=Depends(get_db)):
    """§17.626 — classify a plain-language turn into an assist intent so the
    pipeline can route it (advance / skip / submit / fix / finalize / pause /
    question) without the operator typing a /assist subcommand. Fail-soft: an
    unresolvable step or classifier hiccup returns intent='question'."""
    return await assist_agent.classify_session_turn(
        session_id=session_id, message=body.message, node_key=body.node_key,
        history=body.history, db=db,
    )


@router.post("/assist/{session_id}/decide")
async def assist_decide_turn(session_id: UuidPath, body: AssistInterpretInput, db=Depends(get_db)):
    """§17.771 (Phase 1) — the UNIFIED assist decision: one context-rich call that
    subsumes classify + progress-tracker + reroute, returning a full Decision
    {action, evidence/error_text/query/note_*, plan_impact, suggestion,
    confidence, rationale}. Gated by `assist_unified_decision_enabled` (default
    off; Phase 1 uses it only in shadow). Fail-soft: returns a low-confidence
    `question` decision on any hiccup so the caller can fall back to the cascade."""
    if not settings.assist_unified_decision_enabled:
        raise HTTPException(status_code=404, detail="unified decision disabled")
    from app.modules import assist_decide
    return await assist_decide.decide_turn(
        session_id=session_id, message=body.message, node_key=body.node_key,
        history=body.history, db=db,
    )


@router.put("/assist/{session_id}/env")
async def assist_set_env(session_id: UuidPath, body: AssistEnvInput, db=Depends(get_db)):
    """Set the operator's environment so walkthroughs use concrete commands."""
    # §17.1046 — the pins BEFORE this update are the old values a re-pin corrects.
    old_subs: dict = {}
    job_id: str | None = None
    if body.substitutions:
        try:
            sess = await assist_agent.get_session(session_id=session_id, db=db)
            job_id = str((sess or {}).get("job_id") or "") or None
            prev = await assist_agent.get_environment(session_id=session_id, db=db)
            old_subs = dict((prev or {}).get("substitutions") or {})
        except Exception:
            old_subs, job_id = {}, None
    try:
        env = await assist_agent.set_environment(
            session_id=session_id,
            profile=body.profile,
            substitutions=body.substitutions,
            banned_values=body.banned_values,  # §17.893
            verbosity=body.verbosity,
            db=db,
        )
    except ValueError as exc:
        # not-found → 404; invalid verbosity → 409
        if "not found" in str(exc):
            raise HTTPException(status_code=404, detail=str(exc)) from None
        raise HTTPException(status_code=409, detail=str(exc)) from None
    out = {"session_id": session_id, "environment": env}
    if body.substitutions and job_id:
        from app.modules.plan_reconcile import reconcile_after_substitution, render_note
        rec = await reconcile_after_substitution(
            db=db, session_id=session_id, job_id=job_id, old_subs=old_subs,
            new_subs=dict(body.substitutions), node_key=None,
        )
        if rec:
            out["reconciliation"] = rec
            out["reconciliation_note"] = render_note(rec)
    return out


@router.get("/assist/{session_id}/env")
async def assist_get_env(session_id: UuidPath, db=Depends(get_db)):
    env = await assist_agent.get_environment(session_id=session_id, db=db)
    # §17.1090 — the SYSTEM MAP (§17.1083) is what every prompt sees about the
    # operator's machines; the operator must see it too — it names the
    # conflicts only they can settle. Rendered text, same as the prompt gets.
    try:
        from app.modules.assist_inventory import render_system_map
        system_map = render_system_map(env)
    except Exception:
        system_map = ""
    if env is None:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    return {"session_id": session_id, "environment": env, "system_map": system_map}


@router.get("/assist/{session_id}/checklist")
async def assist_get_checklist(session_id: UuidPath, db=Depends(get_db)):
    """§17.707 — the operator-input checklist (decisions to make + info to
    supply) for the session's plan, with live done/open status + values learned
    so far."""
    try:
        return await assist_agent.build_inputs_checklist(session_id=session_id, db=db)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@router.post("/assist/{session_id}/turn")
async def assist_record_turn(session_id: UuidPath, body: AssistTurnInput, db=Depends(get_db)):
    """§17.710a — record ONE raw turn to the append-only transcript. The pipeline
    calls this first for every chat message so capture is unconditional (never
    gated on how the message later classifies). No-op unless the unified-memory
    capture valve is on; always returns 200 (fail-soft) so it never blocks the
    conversation."""
    recorded = await assist_agent.ingest_turn(
        session_id=session_id, role=body.role, kind=body.kind, content=body.content,
        node_key=body.node_key, evidence_kind=body.evidence_kind, db=db,
    )
    # §17.715/§17.812 — the per-message derive now rides the capture funnel
    # itself (ingest_turn schedules it for operator turns), so every capture
    # site — this endpoint, /submit, /note, /fix — gets identical treatment.
    return {"session_id": session_id, "recorded": recorded}


@router.get("/assist/{session_id}/turns")
async def assist_list_turns(session_id: UuidPath, limit: int = Query(200, ge=1, le=2000), db=Depends(get_db)):  # §17.1068 — a 24-digit limit reached SQL (schemathesis: 500)
    """§17.710a — the session's raw transcript, oldest-first."""
    turns = await assist_agent.list_turns(session_id=session_id, limit=limit, db=db)
    return {"session_id": session_id, "turns": turns}


@router.post("/assist/{session_id}/submit")
async def assist_submit(session_id: UuidPath, body: AssistSubmitInput, db=Depends(get_db),
                        idem: IdempotencyContext | None = Depends(idempotency_context)):
    """Record the operator's evidence (or a skip) for a step. §17.2910 — an ``Idempotency-Key`` makes a retry
    return the first answer instead of verifying and committing the step again."""
    return await run_idempotent(idem, lambda: submit_impl(session_id, body, db=db))


async def submit_impl(session_id: str, body: AssistSubmitInput, db, *, auto_handoff: bool = True):
    """The /submit body. §17.2522 — ``auto_handoff=False`` for a caller whose skip must stay a skip
    whatever the session's handoff_policy: PARK sets a step aside; under auto_on_skip /
    auto_all_remaining the policy branch handed the step (or the whole plan) to the autonomous
    executor while the park flow reported it parked."""
    # §17.2114 — mask credentials ONCE, before the paste reaches the transcript,
    # the shell-context capture, the verifier, the deliberation, the commit or
    # the reconcile. Every one below read body.output raw.
    from app.modules.redaction import redact_operator_text
    body.output = redact_operator_text(body.output, where="submit",
                                       session_id=session_id, node_key=body.node_key)
    # §17.710a — lossless capture, BEFORE any verify/deliberate/commit branching.
    # Source of truth for ALL clients (slash / curl / NL), so a submit is
    # recorded even on paths that never call the pipeline's /turn. No-op unless
    # the capture valve is on; fail-soft.
    await assist_agent.ingest_turn(
        session_id=session_id, role="operator",
        kind=("skip" if body.action == "skip" else "submit"),
        content=body.output, node_key=body.node_key,
        evidence_kind=body.evidence_kind, db=db,
    )
    # §17.487 — success verification. Runs BEFORE submit_step (so the slow LLM
    # call never holds submit_step's row lock, and submit_step stays pure).
    # Only for action='submit'; verify_submit_outcome returns None unless the
    # step is genuinely claimable ('presented').
    # §17.621 (audit #20) — consume handoff_policy. On a SKIP with a non-manual
    # policy, delegate to the autonomous executor instead of leaving the step
    # skipped: auto_on_skip hands off THIS step (mode=single, then back to
    # assist); auto_all_remaining hands off the step + the rest of the DAG
    # (mode=all_remaining). The node is still 'pending'/'presented' here (the
    # skip hasn't been committed), so handoff_step can claim it. Runs as a
    # background task (own session) so /submit still returns JSON immediately.
    if body.action == "skip" and auto_handoff:
        _sess = await assist_agent.get_session(session_id=session_id, db=db)
        if _sess and _sess.get("status") == "active":
            _policy = _sess.get("handoff_policy", "manual")
            if _policy in ("auto_on_skip", "auto_all_remaining"):
                _mode = "all_remaining" if _policy == "auto_all_remaining" else "single"
                assist_agent.spawn_handoff_background(
                    session_id=session_id, node_key=body.node_key, mode=_mode,
                )
                return {
                    "session_id": session_id,
                    "node_key": body.node_key,
                    "status": "auto_handoff",
                    "committed": False,
                    "no_op": False,
                    "next_node_key": None,
                    "handoff_policy": _policy,
                    "handoff_mode": _mode,
                    "mirror_divergence": False,
                }

    # §17.703 — execution-environment monitor. Capture the operator's shell
    # context (`user@host` in ONE interactive shell) from THIS submit's evidence,
    # unconditionally and up front — BEFORE the verify block can early-return on a
    # failed verdict, and independent of the substitution-learning valve. This is
    # the fix for "the engine forgot I was operating through root@pve": the old
    # §17.701 capture only ran inside learn_from_submit, i.e. only on a committed,
    # non-failed submit with learning enabled, so an error/failed paste (which
    # still carries the real prompt) never recorded the context. Fail-soft.
    captured_ctx = await assist_agent.capture_execution_context(
        session_id=session_id, evidence=body.output, db=db,
    )

    # §17.689 — decision deliberation. A decision node's concrete artifact is
    # assembled ACROSS turns: a partial answer must NOT terminally commit. Runs
    # before verify/submit; returns None (→ plain single-turn commit) unless this
    # is a claimable decision step and the model produced a usable result.
    deliberation = None
    if body.action == "submit" and settings.assist_decision_deliberation_enabled:
        deliberation = await assist_agent.run_step_decision(
            session_id=session_id, node_key=body.node_key,
            message=body.output, history=body.history, db=db,
        )
    if deliberation is not None and deliberation["status"] == "needs_input":
        # Do NOT commit — keep the step open and hand back the proposal / the
        # still-missing items so the operator can continue on the next turn.
        return {
            "session_id": session_id,
            "node_key": body.node_key,
            "status": "deliberating",
            "committed": False,
            "no_op": False,
            "next_node_key": None,
            "decision_message": deliberation["message"],
            "collect_kind": deliberation.get("collect_kind"),
            "mirror_divergence": False,
        }

    verdict = None
    # §17.689 — a resolved decision commits the concrete artifact the engine
    # assembled (not the operator's "looks good"); deliberation replaces the
    # generic success verify for that path.
    commit_evidence = body.output
    decision_message = None
    decision_kind = None
    # §17.1148 — a step the ENGINE wrote (an engine-capability recipe step) is
    # verified BY THE RECIPE: the verify step re-runs the engine's own probe of
    # the runner, the install step reads the installer's verdict line. Live:
    # the operator's install printed OK on pve, the probe could not reach it,
    # and the model paths had nothing true to say about why. Runs regardless
    # of the step's claim state (the pointer is the claim, §17.1052).
    _recipe_verdict = None
    if body.action == "submit" and deliberation is None:
        try:
            from app.modules import engine_setup as _es
            _recipe_verdict = await _es.verify_recipe_submit(
                db=db, session_id=session_id, node_key=body.node_key, evidence=body.output)
        except Exception as exc:
            logger.warning("recipe_verify_failed sid=%s nk=%s err=%r", session_id, body.node_key, exc)
            _recipe_verdict = None
    if deliberation is not None and deliberation["status"] == "resolved":
        commit_evidence = deliberation["decision_record"]
        decision_message = deliberation.get("message") or None
        decision_kind = deliberation.get("collect_kind")
    elif _recipe_verdict is not None:
        verdict = _recipe_verdict
        if verdict["outcome"] in ("incomplete", "failed"):
            # the engine established this itself; no operator word overrides
            # it (⏩ Skip is the override), and no model fix flow rewrites it.
            await assist_agent.record_friction(
                session_id=session_id, node_key=body.node_key,
                note=f"recipe-verify blocked ({verdict['outcome']}): {verdict.get('summary', '')}", db=db,
            )
            return {
                "session_id": session_id,
                "node_key": body.node_key,
                "status": {"incomplete": "step_incomplete", "failed": "verification_failed"}[verdict["outcome"]],
                "committed": False,
                "no_op": False,
                "next_node_key": None,
                "success_verdict": verdict,
                "mirror_divergence": False,
                "execution_context": captured_ctx,
            }
    elif body.action == "submit" and settings.assist_verify_on_submit:
        verdict = await assist_agent.verify_submit_outcome(
            session_id=session_id, node_key=body.node_key, evidence=body.output, db=db,
        )
        _v_outcome = verdict.get("outcome") if verdict else None
        # §17.731 — block a commit that would mark the step done when the
        # evidence shows either a clear failure OR the step's deliverable isn't
        # actually done yet ('incomplete' — e.g. the OS installer was only
        # downloaded / is at its boot menu). Each is independently valve-gated;
        # the step stays 'presented' so the operator finishes it (or /assist
        # skip to override a false block).
        # §17.1016 — 'unclear' + the operator saying they cannot tell. See the
        # valve's note in config.py: an evidence-free hedge never reaches
        # 'incomplete', so without this the step commits on a non-answer.
        _unsure = assist_policy.expresses_uncertainty(body.output or "")
        _blocked = (
            (_v_outcome == "failed" and settings.assist_block_on_failed_verify)
            or (_v_outcome == "incomplete" and settings.assist_block_on_incomplete_verify)
            or (_v_outcome == "unclear" and _unsure
                and settings.assist_block_on_unclear_when_unsure)
        )
        if _blocked and _v_outcome == "unclear":
            logger.info(
                "assist_block_unclear_unsure node_key=%s — verdict unclear and "
                "the operator stated uncertainty; holding the step open",
                body.node_key)
        # §17.890 — the operator's explicit word outranks the verifier. A bare
        # completion CLAIM ("I did that already", "it's installed") carries no
        # evidence for the verifier to judge, so it reliably comes back
        # 'incomplete' — and the block above turned every repeat of the claim
        # into another fix-flow loop ("the engine won't move on even though I
        # told it multiple times"). The hard block exists to catch pasted
        # evidence that SHOWS unfinished work; it must never overrule a human
        # asserting completion of work the engine cannot see. Commit, tag the
        # verdict operator_affirmed, and leave an honest friction-trail entry.
        # §17.971 — the affirmation arrives as a FLAG, not as prose to re-parse.
        #
        # Live (T35, 2026-09-07 18:53:55): the §17.951 confirm path resolved the
        # operator's "i think its complete due to the following: <paste>",
        # constructed `output="Operator confirmed this step is complete: …"`
        # with their message embedded, and submitted it — and this very line
        # said False, because that string is 228 chars and carries a shell
        # paste, so it is not a BARE claim. The submit came back
        # `step_incomplete, committed: False`, the confirm path fell through,
        # the turn continued into a normal submit, and the offer was re-staged.
        # The operator answered the question three times and was asked again
        # each time. §17.951's own comment asserted this path was exempt; it
        # never was, because it round-tripped its intent through a detector
        # whose entire job is to be strict about prose.
        _affirmed = bool(getattr(body, "operator_affirmed", False))
        if _blocked and (
                _affirmed
                or assist_policy.looks_like_completion_claim(body.output or "")):
            _blocked = False
            verdict["operator_affirmed"] = True
            await assist_agent.record_friction(
                session_id=session_id, node_key=body.node_key,
                note=(f"verify said {_v_outcome} but the operator explicitly "
                      f"affirmed completion"
                      + (" (answering the completion offer)" if _affirmed else "")
                      + f" — committed on their word: "
                      f"{verdict.get('reason', '')}"), db=db,
            )
        if _blocked and settings.assist_evidence_step_match_enabled:
            # §17.1101 — the evidence didn't verify against THIS step; maybe it
            # completes a DIFFERENT pending step (the cursor drifted). Match it
            # to the pending step(s) it actually completes and commit those,
            # each verified against its own 'Done when'. The current step is
            # left as-is.
            matched = await assist_agent.match_and_commit_evidence(
                session_id=session_id, evidence=body.output,
                exclude_node_key=body.node_key, db=db,
            )
            if matched and matched.get("committed"):
                await assist_agent.record_friction(
                    session_id=session_id, node_key=body.node_key,
                    note=("evidence didn't fit this step but completed "
                          + ", ".join(m["node_key"] for m in matched["committed"])
                          + " — committed those"), db=db,
                )
                return {
                    "session_id": session_id,
                    "node_key": body.node_key,
                    "status": "committed_elsewhere",
                    "committed": False,       # the CURRENT step was not committed
                    "matched_commits": matched["committed"],
                    "no_op": False,
                    "next_node_key": None,
                    "success_verdict": verdict,
                    "mirror_divergence": False,
                    "execution_context": captured_ctx,
                }
        if _blocked:
            # Hard-block: do NOT commit — the step stays 'presented' (claimable)
            # for a clean re-submit. Log the blocker to the friction trail.
            await assist_agent.record_friction(
                session_id=session_id, node_key=body.node_key,
                note=f"verify-blocked ({_v_outcome}): {verdict.get('reason', '')}", db=db,
            )
            return {
                "session_id": session_id,
                "node_key": body.node_key,
                # §17.1016 — an 'unclear' verdict is NOT a failure. Reporting
                # "verification_failed" to an operator who said they could not
                # tell states that their work failed, which the verifier never
                # claimed; its own reason is "there is no evidence to verify".
                "status": ("step_incomplete" if _v_outcome == "incomplete"
                           else "step_unverified" if _v_outcome == "unclear"
                           else "verification_failed"),
                "committed": False,
                "no_op": False,
                "next_node_key": None,
                "success_verdict": verdict,
                "mirror_divergence": False,
                # §17.703 — even a blocked submit records the operator's shell
                # context; surface it so the re-submit's guidance stays anchored.
                "execution_context": captured_ctx,
            }
    # §17.771 — a goal-met-via-alternative commit: the step succeeded but via a
    # different method than the plan named, because a hardware/software constraint
    # ruled the named one out. The endpoint runs a dedicated constraint-adaptation
    # after commit (record the constraint + re-plan the pending steps that assumed
    # otherwise), so the plain divergence re-plan inside submit_step is suppressed.
    _via_alt = bool(verdict) and bool(verdict.get("goal_met_via_alternative")) \
        and bool((verdict.get("constraint") or "").strip())
    try:
        result = await assist_agent.submit_step(
            session_id=session_id,
            node_key=body.node_key,
            evidence=commit_evidence,
            evidence_kind=body.evidence_kind,
            evidence_meta=body.evidence_meta,
            action=body.action,
            friction_note=body.friction_note,
            # §17.708 — a failed-verdict submit skips divergence re-plan (a failed
            # command is a recover situation, not a plan divergence). §17.731 —
            # an 'incomplete' commit (blocking valve off) is likewise not a
            # divergence.
            verdict_failed=(bool(verdict)
                            and verdict.get("outcome") in ("failed", "incomplete")),
            skip_divergence_replan=_via_alt,
            db=db,
        )
        # §17.2531 — a committed step describes the system as it is now: reset mode (a rebuild note's
        # demotion of the facts) ends here instead of riding every later prompt of the session.
        if isinstance(result, dict) and result.get("status") == "committed":
            try:
                from app.modules.assist_notes import clear_reset_marks
                await clear_reset_marks(session_id=session_id, db=db)
            except Exception as exc:
                logger.warning("assist_reset_clear_failed sid=%s err=%r", session_id, exc)
        # §17.1152 — a recipe/repair step commits → back to the step it ran before
        if _recipe_verdict is not None and result.get("status") == "committed":
            try:
                from app.modules import engine_setup as _es2
                _back = await _es2.repoint_after_repair(db, session_id, body.node_key)
                if _back:
                    result["next_node_key"] = _back
            except Exception as exc:
                logger.warning("repoint_after_repair_failed sid=%s err=%r", session_id, exc)
        if verdict is not None and isinstance(result, dict):
            result["success_verdict"] = verdict
        # §17.771 — ADAPT THE PLAN TO REALITY on a goal-met-via-alternative commit:
        # record the constraint durably + re-plan the pending steps that assumed
        # the impossible method. Fail-soft; surfaced via result['adaptation'].
        if (_via_alt and isinstance(result, dict)
                and result.get("status") == "committed"):
            try:
                adaptation = await assist_agent.adapt_step_to_constraint(
                    session_id=session_id, node_key=body.node_key,
                    constraint=verdict.get("constraint", ""), db=db,
                )
                if adaptation:
                    result["adaptation"] = adaptation
            except Exception:  # never fail a commit on the adaptation step
                logger.warning("assist_adapt_constraint_failed", exc_info=True)
        # §17.689 — surface the deliberation confirmation so the pipeline can
        # show what was recorded alongside the commit.
        if decision_message and isinstance(result, dict):
            result["decision_message"] = decision_message
        if decision_kind and isinstance(result, dict):
            result["collect_kind"] = decision_kind
        # §17.490 — learn the concrete values the operator used for this step's
        # placeholders so later walkthroughs are concrete. Best-effort; only
        # fires on a real commit and when the step's guidance had placeholders.
        # §17.644 — but NOT when the verifier judged the evidence a failure /
        # unrelated to the step: that evidence is about a different step (or is
        # noise), so learning from it produces garbage substitutions (e.g.
        # STORAGE=4TB scraped from "the 4TB drive is partitioned") that then
        # propagate into later steps' placeholders. `unclear`/`succeeded`/None
        # still learn — a definite `failed` OR `incomplete` (§17.731) verdict
        # suppresses it (incomplete evidence = setup only, wrong to learn from).
        _verdict_failed = bool(verdict) and verdict.get("outcome") in ("failed", "incomplete")
        if (settings.assist_learn_substitutions and body.action == "submit"
                and not _verdict_failed
                and isinstance(result, dict) and result.get("status") == "committed"):
            try:
                learned = await assist_agent.learn_from_submit(
                    session_id=session_id, node_key=body.node_key,
                    evidence=body.output, db=db,
                )
                if learned:
                    result["learned_substitutions"] = learned
            except Exception as exc:  # never fail a submit on the learn step
                # §17.3290 — the siblings above (adaptation, repoint, reset-clear) were loud; these five were not:
                # a learn/grounding/facts/reconcile step that RAISED left no line at all.
                _note_submit_step_failed("learn_substitutions", session_id, body.node_key, exc)
        # §17.710c — warn-only grounding gate. BEFORE capturing this submit's own
        # facts, check the result against prior memory; a contradiction (e.g. a
        # decision assuming a fresh host when memory says an existing one)
        # surfaces a non-blocking warning. No-op unless the grounding valve is on.
        if (body.action == "submit"
                and isinstance(result, dict) and result.get("status") == "committed"):
            try:
                grounding = await assist_agent.check_submit_grounding(
                    session_id=session_id, node_key=body.node_key,
                    evidence=body.output, db=db,
                )
                if grounding:
                    result["grounding_warning"] = grounding
            except Exception as exc:  # never fail a submit on the grounding gate
                _note_submit_step_failed("grounding_check", session_id, body.node_key, exc)
        # §17.709 — distill durable facts about the operator's system from this
        # submit into the session facts ledger (the retention layer placeholder
        # learning misses — an audit/inventory step has real state but no
        # placeholders). Runs even on a FAILED verdict: a failed audit
        # ("Connection refused") is itself a fact ("state unverified"), and
        # capturing it is what stops the next decision assuming a fresh system.
        if (settings.assist_capture_facts_enabled and body.action == "submit"
                and isinstance(result, dict) and result.get("status") == "committed"):
            try:
                facts = await assist_agent.capture_session_facts(
                    session_id=session_id, node_key=body.node_key,
                    evidence=body.output, db=db,
                )
                if facts:
                    result["captured_facts"] = facts
            except Exception as exc:  # never fail a submit on the facts step
                _note_submit_step_failed("capture_facts", session_id, body.node_key, exc)
        # §17.881 — commit-time memory reconciliation: retire facts the
        # committed outcome contradicts + fold proven/ruled-out methods into
        # the session playbook. Background (own DB session); fail-soft.
        if (isinstance(result, dict) and result.get("status") == "committed"
                and body.action == "submit"):
            try:
                assist_agent.schedule_reconcile_on_commit(
                    session_id=session_id, node_key=body.node_key or "",
                    evidence=body.output or "",
                )
            except Exception as exc:  # scheduling must never fail a submit
                _note_submit_step_failed("schedule_reconcile", session_id, body.node_key, exc)
        # §17.703 — surface a newly-captured / switched shell context so the
        # pipeline can confirm it ("noted: you're on root@pve").
        if captured_ctx and isinstance(result, dict):
            result["execution_context"] = captured_ctx
        # §17.1007 — what the operator just ACCOMPLISHED, in words, on commit.
        #
        # Closing a step incremented a counter and said nothing else. A number
        # is scorekeeping, not acknowledgement, and this is the one place in the
        # engine where the work was done by the operator's own hands. The §17.738
        # recap already distils a DONE list from the whole step transcript; it
        # was computed, stored, and read by nothing on this path.
        #
        # Reads the CACHED recap directly rather than calling get_step_recap(),
        # which can trigger an LLM refresh — a commit must not pay for that. A
        # short step with no recap yet returns nothing and the client renders
        # nothing: an empty list is honest, an invented one would not be.
        if (isinstance(result, dict) and result.get("status") == "committed"
                and body.node_key):
            try:
                from app.modules.assist_render import parse_recap
                row = (await db.execute(
                    text("SELECT progress_recap FROM assist_steps "
                         "WHERE session_id = :sid AND node_key = :nk"),
                    {"sid": session_id, "nk": body.node_key},
                )).mappings().first()
                done = parse_recap((row or {}).get("progress_recap"))["done"]
                if done:
                    result["recap_done"] = done
            except Exception as exc:  # never fail a commit on the acknowledgement step
                _note_submit_step_failed("recap_done", session_id, body.node_key, exc, level=logging.DEBUG)
            # §17.1043 — the confirmed fix applied to the steps ahead, rendered
            # once here so the SPA's button path and the turn loop say the same.
            try:
                from app.modules.plan_reconcile import render_note
                note = render_note(result.get("reconciliation") or {})
                if note:
                    result["reconciliation_note"] = note
            except Exception as exc:
                _note_submit_step_failed("reconciliation_note", session_id, body.node_key, exc)
        return result
    except ValueError as exc:
        msg = str(exc)
        if "not found" in msg:
            raise HTTPException(status_code=404, detail=msg) from None
        if msg.startswith("must_claim_first:"):
            raise HTTPException(
                status_code=409,
                detail={"error_code": "must_claim_first", "message": msg.split(": ", 1)[1]},
            ) from None
        raise HTTPException(status_code=409, detail=msg) from None


@router.post("/assist/{session_id}/handoff")
async def assist_handoff(session_id: UuidPath, body: AssistHandoffInput, request: Request, db=Depends(get_db)):
    # Validate session/node before opening the SSE stream — caller gets a
    # proper HTTP error instead of a half-empty stream.
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    if sess["status"] != "active":
        raise HTTPException(status_code=409, detail=f"session status {sess['status']!r} cannot handoff")

    from app.utils.sse import _sse_with_disconnect_watch  # moved from app.main (§17.540)

    source = assist_agent.handoff_step(
        session_id=session_id,
        node_key=body.node_key,
        mode=body.mode,
        db=db,
    )
    return StreamingResponse(
        _sse_with_disconnect_watch(request, source),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


@router.get("/assist/{session_id}/handoff/preview")
async def assist_handoff_preview(session_id: UuidPath, db=Depends(get_db)) -> dict:
    """§17.1190 — what handing the REST of this plan to the engine would mean.

    Read-only and deterministic: the steps left, how many change a machine,
    whether a runner's write channel is open to carry them, and whether the
    §17.624 gate would simply park the job back to this walkthrough. The
    control that offers the handoff reads this first, so it can say what will
    happen — or why pressing it would achieve nothing.
    """
    from app.modules import assist_handoff
    try:
        return await assist_handoff.preview_all_remaining(db, str(session_id))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@router.post("/assist/{session_id}/handoff/all")
async def assist_handoff_all(session_id: UuidPath, db=Depends(get_db)) -> dict:
    """§17.1190 — hand every remaining step to the engine and start the run.

    The run is DETACHED (`run_broker`, the seam `/jobs/{id}/decide` uses), so
    closing the tab does not cancel it; the Run stage attaches via
    `/execute/all`. From here the engine works the plan on its own and stops to
    ask — at a decision node, and at every step that would change a machine,
    where it shows the exact commands and waits for approval.

    409 when the handoff would achieve nothing (the walkthrough is not active,
    nothing is left, or the plan is predominantly hands-on with no open write
    channel — the gate would hand it straight back); the body says which.
    """
    from app.modules import assist_handoff
    try:
        res = await assist_handoff.start_all_remaining(db, str(session_id))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if not res.get("started"):
        raise HTTPException(status_code=409, detail={"error": res.get("blocker") or "could not start the run",
                                                     "preview": res})
    return res


@router.post("/assist/{session_id}/pause")
async def assist_pause(session_id: UuidPath, db=Depends(get_db)):
    try:
        return await assist_agent.pause_session(session_id=session_id, db=db)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.post("/assist/{session_id}/resume")
async def assist_resume(session_id: UuidPath, db=Depends(get_db)):
    try:
        return await assist_agent.resume_session(session_id=session_id, db=db)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.delete("/assist/{session_id}")
async def assist_abandon(session_id: UuidPath, db=Depends(get_db)):
    try:
        return await assist_agent.abandon_session(session_id=session_id, db=db)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.post("/assist/{session_id}/friction")
async def assist_friction(session_id: UuidPath, body: AssistFrictionInput, db=Depends(get_db)):
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    await assist_agent.record_friction(
        session_id=session_id, node_key=body.node_key, note=body.note, db=db,
    )
    return {"recorded": True, "session_id": session_id, "node_key": body.node_key}


@router.get("/assist/{session_id}/friction")
async def assist_friction_list(session_id: UuidPath, db=Depends(get_db)):
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    notes = await assist_agent.list_friction(session_id=session_id, db=db)
    return {"session_id": session_id, "friction": notes}


# §17.654 — session notes & additions (project-scoped, feed-forward into guidance)
@router.post("/assist/{session_id}/note")
async def assist_note(session_id: UuidPath, body: AssistNoteInput, db=Depends(get_db)):
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    # §17.710a — capture the note as a raw turn too (source of truth for all
    # clients); no-op unless the capture valve is on.
    await assist_agent.ingest_turn(
        session_id=session_id, role="operator", kind="note",
        content=body.text, node_key=body.node_key, db=db,
    )
    note = await assist_agent.record_note(
        session_id=session_id, text_=body.text, kind=body.kind,
        # §17.906 — carry §17.854's dedupe to THIS endpoint too. The decide path
        # routes note-shaped messages here, so a restated message re-recorded the
        # SAME note every time: live session 613dd1df carried the identical
        # "wants to build a markdown linter" addition FOUR times (plus a near-
        # duplicate), and every note rides every later prompt. Dedupe returns the
        # existing note rather than None, so the 409 below is unaffected.
        node_key=body.node_key, dedupe=True, db=db,
    )
    if note is None:
        raise HTTPException(status_code=409, detail="empty note text")
    # §17.677 — a plan-affecting note (constraint/decision/addition/preference)
    # gets an impact pass over the pending nodes; a non-empty proposal is
    # surfaced for the operator to confirm via POST /assist/{sid}/replan/apply.
    proposal = await assist_agent.assess_note_impact(
        session_id=session_id, note_kind=note["kind"], note_text=note["text"], db=db,
    )
    out = {"recorded": True, "session_id": session_id, "note": note}
    if proposal:
        out["replan_proposal"] = proposal
    # §17.1045 — a correction the note states in its own words is applied to
    # the steps ahead deterministically (structural impact is the proposal above).
    # §17.1451 — a repeated note re-checks the plan too: the correction is idempotent (a value already replaced
    # matches nothing), and live the repeat was the operator re-sending a correction a since-fixed bug dropped.
    from app.modules.plan_reconcile import reconcile_after_note, render_note
    rec = await reconcile_after_note(
        db=db, session_id=session_id, job_id=str(sess["job_id"]),
        note_text=note["text"], note_kind=note["kind"], node_key=body.node_key,
    )
    if rec:
        out["reconciliation"] = rec
        out["reconciliation_note"] = render_note(rec)
    # §17.755 — if THIS note declares a reset/rebuild (§17.714), retract the facts
    # about the now-abandoned system so the ledger stops dragging dead state into
    # later steps. Fail-soft; surfaces what was retracted so the operator sees it.
    from app.modules import assist_guide
    if assist_guide._operator_reset_intent([note]):
        swept = await assist_agent.sweep_superseded_facts(
            session_id=session_id, note_text=note["text"], db=db,
        )
        if swept.get("retracted"):
            out["retracted_facts"] = swept["retracted"]
    return out


@router.post("/assist/{session_id}/add_step")
async def assist_add_step(session_id: UuidPath, body: AssistAddStepInput, db=Depends(get_db)):
    """§17.736 — insert a new guided step (a foundational task the plan didn't
    cover) to run before the current step, then point the session at it. The
    caller follows with GET /assist/{sid}/next to present its walkthrough."""
    if not (body.request or "").strip():
        raise HTTPException(status_code=422, detail="request text is empty")
    try:
        return await assist_agent.add_step(
            session_id=session_id, request=body.request,
            before_node_key=body.before_node_key, db=db,
        )
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(
            status_code=404 if "not found" in msg else 409, detail=msg
        ) from None


@router.post("/assist/{session_id}/reroute")
async def assist_reroute(session_id: UuidPath, body: AssistInterpretInput, db=Depends(get_db)):
    """§17.693 — semantic pivot check for a substantive turn the classifier read
    as skip/question. Runs the §17.677 impact analyzer over the pending plan; if
    the message invalidates steps, records it as a decision note + stages a
    pending_replan and returns ``{has_impact: true, proposal}``. Otherwise
    ``{has_impact: false}`` — a pure dry run so the caller proceeds with the
    original intent. Reuses AssistInterpretInput ({message, node_key, history})."""
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    proposal = await assist_agent.detect_reroute(
        session_id=session_id, message=body.message, db=db,
    )
    return {"session_id": session_id, "has_impact": bool(proposal),
            "proposal": proposal}


async def _retire_step_mirrored(
    *, db, job_id: str, session_id: str, node_key: str, evidence: str | None = None,
) -> bool:
    """§17.754/§17.852 — mark a tracker-verified step DONE on BOTH dag_nodes and
    assist_steps in one commit (mirror invariant §17.286).

    Was 'skipped' ("the safe terminal state") — but the tracker only retires a
    step it is CONFIDENT the operator completed, and 'skipped' erased that work
    from the completed-work digest: downstream guidance believed the early
    steps never happened and re-prescribed them (live symptom: "the engine
    appears to be repeating the first step"). Done-with-evidence is the truth;
    the operator's own words become the node output so digests/recaps carry
    what actually happened. The ⏩ Skip verb (deliberate skip, work NOT done)
    still writes 'skipped' via the submit path — the two are semantically
    different and now recorded differently."""
    # §17.915 — A STEP NEVER COMMITS WITHOUT EVIDENCE. This is the sink every
    # tracker retire funnels through, so the guard lives here rather than at
    # each caller. §17.891 gated retires on `has_advancement_signal`, which
    # also accepts a bare next/continue/skip intent — that moves the pointer,
    # it does not evidence the work. Live (613dd1df, 20:06:16): ADD5 "Install
    # Ubuntu Server 22.04 on VM 106" — the step inserted precisely BECAUSE the
    # operator could not install the OS — was marked `done` with
    # `evidence_kind` NULL while the OS was not installed.
    #
    # Refusing is safe in a way committing is not: an unretired step is
    # re-presented (a visible, correctable annoyance), while a wrongly retired
    # one silently deletes work from the plan and every later step inherits a
    # false premise.
    if not assist_policy.is_completion_evidence(evidence or ""):
        logger.warning(  # §17.882b — enforcement vetoes log LOUD
            "assist_retire_vetoed_no_evidence session=%s node=%s msg=%r",
            session_id, node_key, (evidence or "")[:160])
        return False
    note = "Completed by the operator in assist mode (progress-tracker verified, §17.754)."
    if (evidence or "").strip():
        note += f"\nOperator's account: {evidence.strip()[:600]}"
    # §17.2148 — READ AND LOCK before writing anything. This wrote dag_nodes
    # 'done' first and looked at the step afterwards, unlocked; the step UPDATE
    # matched only pending/presented/awaiting_input, so a HANDED-OFF step whose
    # node the executor was running got that node marked done under the live
    # executor, the step untouched — and the retire still returned True.
    # Lock order is the session's (§17.2149): session row, then the step.
    await db.execute(text("SELECT 1 FROM assist_sessions WHERE id = :sid FOR UPDATE"), {"sid": session_id})
    _row = (await db.execute(
        text("SELECT s.status AS step_status, n.status AS node_status "
             "  FROM assist_steps s "
             "  JOIN dag_nodes n ON n.job_id = s.job_id AND n.node_key = s.node_key "
             " WHERE s.session_id = :sid AND s.node_key = :nk "
             "   FOR UPDATE OF s, n"),
        {"sid": session_id, "nk": node_key})).mappings().first()
    _prior = (_row or {}).get("step_status")
    if not _row or _prior not in ("pending", "presented", "awaiting_input") or _row.get("node_status") != "pending":
        logger.warning(
            "assist_retire_refused session=%s node=%s step=%r node_status=%r "
            "(only a live step on a pending node is retired)",
            session_id, node_key, _prior, (_row or {}).get("node_status"))
        await db.commit()   # nothing was written; release the locks now
        return False
    await db.execute(
        text("UPDATE dag_nodes SET status='done', "
             "output_text=COALESCE(NULLIF(output_text,''), :n), "
             "completed_at=NOW(), updated_at=NOW() "
             "WHERE job_id=:jid AND node_key=:nk AND status = 'pending'"),
        {"n": note, "jid": job_id, "nk": node_key},
    )
    # §17.1112 (ledger D-2/D-3) — the FSM forbids pending → committed: a step
    # the operator finished before it was ever presented is PRESENTED first
    # (claim), then committed from presented|awaiting_input — the
    # `_present_and_commit_step` shape, through the oracle.
    from app.modules.assist_step_fsm import check as _fsm_check
    if _prior == "pending":
        _fsm_check("tracker_retire_claim", src="pending", dst="presented", node_status="pending",
                   node_key=node_key, trigger="claim")
        await db.execute(
            text("UPDATE assist_steps SET status='presented', presented_at=COALESCE(presented_at, NOW()), "
                 "updated_at=NOW() WHERE session_id=:sid AND node_key=:nk AND status='pending'"),
            {"sid": session_id, "nk": node_key},
        )
        _prior = "presented"
    if _prior in ("presented", "awaiting_input"):
        _fsm_check("tracker_retire", src=_prior, dst="committed", node_status="done",
                   node_key=node_key, trigger="commit")
    await db.execute(
        text("UPDATE assist_steps SET status='committed', committed_at=NOW(), "
             "submitted_at=COALESCE(submitted_at, NOW()), "
             # §17.915 — persist the justification. ADD5 closed with
             # evidence_kind NULL, so nothing downstream could tell a
             # tracker-retire from a real submit, and §17.899's denial path had
             # nothing to check.
             "evidence=COALESCE(NULLIF(evidence,''), :ev), "
             "evidence_kind=COALESCE(evidence_kind, 'text'), "
             "evidence_meta=evidence_meta || CAST(:meta AS jsonb), "
             "updated_at=NOW() "
             "WHERE session_id=:sid AND node_key=:nk AND status IN ('presented','awaiting_input')"),
        {"sid": session_id, "nk": node_key, "ev": (evidence or "").strip()[:4000],
         "meta": json.dumps({"by": "tracker_retire", "evidence_kind": "text"})},
    )
    # §17.880 — retiring a step must also MOVE the session pointer, exactly as
    # the submit-commit path does. The live incident: the tracker retired T14
    # here but current_node_key stayed on it, so every Guide/Done press
    # re-resolved the finished step ("this node is done" on repeat). Point at
    # the next claimable step (None when the plan is exhausted); the claim path
    # re-sets it idempotently when the operator walks in.
    #
    # §17.1112 (ledger D-2) — but ONLY when the retired step IS the cursor (or
    # the cursor is empty). The tracker deliberately retires a step that "can
    # sit on a DIFFERENT step" from the pointer (see the caller); moving the
    # pointer then yanked the operator off the step they were working — the
    # sibling of submit_step's `advance_cursor=False` (§17.1103) that never
    # got it. An out-of-cursor retire leaves the pointer where it was.
    _cur = (await db.execute(
        text("SELECT current_node_key FROM assist_sessions WHERE id = :sid"),
        {"sid": session_id})).scalar()
    if _cur is None or str(_cur) == str(node_key):
        nxt = await assist_agent._next_pending_node_key(session_id=session_id, db=db)
        await db.execute(
            text("UPDATE assist_sessions SET current_node_key = :nk, updated_at = NOW() "
                 "WHERE id = :sid AND status IN ('active', 'paused')"),
            {"nk": nxt, "sid": session_id},
        )
    else:
        logger.info("assist_retire_out_of_cursor session=%s retired=%s cursor=%s (pointer kept, §17.1112)",
                    session_id, node_key, _cur)
    await db.commit()
    # §17.881 — the tracker's retire is a commit too: reconcile memory with the
    # completed outcome (retire contradicted facts, fold playbook lessons).
    try:
        assist_agent.schedule_reconcile_on_commit(
            session_id=session_id, node_key=node_key, evidence=evidence or "",
        )
    except Exception as exc:  # scheduling must never fail the retire
        _note_submit_step_failed("schedule_reconcile", session_id, node_key, exc)
    return True  # §17.915 — the retire happened, with evidence on record


@router.post("/assist/{session_id}/track")
async def assist_track(session_id: UuidPath, body: AssistInterpretInput, db=Depends(get_db)):
    """§17.754 — the progress-tracking agent. Reconcile the session pointer with
    where the operator actually is, and ACT to keep the plan in sync:

    - ``add_step`` (confident) — the operator raised a concrete sub-task no step
      covers, so insert a guided step (§17.736) and return it for the caller to
      present its walkthrough. This is the fix for "I asked for help with X and it
      repeated the current step."
    - ``advance`` / ``on_step`` — no mutation; the caller proceeds normally
      (advance is a hint that the current step looks done).

    Fail-soft: a disabled valve / flaky agent / low confidence all return
    ``{action: 'proceed'}`` so the caller falls through to its normal handling."""
    from app.config import settings
    from app.modules import assist_tracker

    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    # Capture the step the operator is leaving BEFORE add_step repoints the session.
    prior = (await db.execute(
        text("SELECT job_id, current_node_key FROM assist_sessions WHERE id = :sid"),
        {"sid": session_id},
    )).mappings().first()
    # §17.812 (audit I-3/M14) — thread the caller's node_key + history through:
    # cross-chat, the session pointer can sit on a DIFFERENT step than the one
    # the operator is discussing, and the retire below must hit the discussed
    # step. The tracker validates the key and reports which step it assessed.
    verdict = await assist_tracker.assess_progress(
        session_id=session_id, message=body.message, db=db,
        node_key=body.node_key, history=body.history,
    )
    out = {"session_id": session_id, "action": "proceed", "verdict": verdict}
    v = verdict.get("verdict")
    confident = float(verdict.get("confidence") or 0.0) >= settings.assist_tracker_confidence
    prior_nk = verdict.get("node_key") or (prior or {}).get("current_node_key")
    job_id = str((prior or {}).get("job_id"))
    # §17.891 — deterministic backstop: the tracker's LLM verdict alone must
    # never retire a step. Live incident (2026-08-31 02:40): confidence above
    # threshold + current_step_done=true retired "Create PalWorld VM" off the
    # message "I want to build a markdown linter" — the operator was jumped
    # past work they never did, and the next walkthrough assumed a VM that
    # doesn't exist. A retire requires an ADVANCEMENT SIGNAL in the operator's
    # own words (explicit completion claim §17.890, explicit next/skip intent,
    # or a clean shell paste). Without one, add_step still adds; advance
    # degrades to 'proceed' so the caller re-orients on the current step.
    adv_signal = assist_policy.has_advancement_signal(body.message or "")
    if v == "add_step" and confident and (verdict.get("new_step_request") or "").strip():
        try:
            step = await assist_agent.add_step(
                session_id=session_id, request=verdict["new_step_request"], db=db,
            )
            out["action"] = "added_step"
            out["step"] = step
            # §17.754 — the tracker judged the prior step already complete (the
            # operator moved past it), so RETIRE it — else, after the new step, the
            # plan would loop the operator back to a step they've finished.
            if (verdict.get("current_step_done") and adv_signal and prior_nk
                    and prior_nk != (step or {}).get("node_key")):
                # §17.915 — the sink refuses without completion evidence.
                if await _retire_step_mirrored(
                        db=db, job_id=job_id, session_id=session_id,
                        node_key=prior_nk, evidence=body.message):
                    out["retired_prior_step"] = prior_nk
                else:
                    out["retire_vetoed_no_evidence"] = prior_nk
            elif verdict.get("current_step_done") and not adv_signal:
                logger.warning(  # §17.891 — enforcement veto logs LOUD (§17.882b)
                    "tracker_retire_vetoed site=add_step session=%s nk=%s msg=%r",
                    session_id, prior_nk, (body.message or "")[:120])
                out["advance_vetoed"] = True
        except ValueError as exc:
            # A bad add (e.g. terminal session) must not 500 the tracker — fall
            # back to normal handling.
            out["action"] = "proceed"
            out["add_error"] = str(exc)
    elif v == "advance" and confident and verdict.get("current_step_done") and prior_nk:
        # §17.891 — veto a retire the operator's own words don't support.
        if not adv_signal:
            logger.warning(
                "tracker_retire_vetoed site=advance session=%s nk=%s msg=%r",
                session_id, prior_nk, (body.message or "")[:120])
            out["advance_vetoed"] = True
            return out
        # §17.754 (#2) — the tracker is confident the current step is DONE and the
        # next work is an EXISTING pending step. Retire the current step (mirror
        # §17.286) so the next claimable step advances; the caller presents it.
        # §17.915 — the sink refuses without completion evidence. A bare
        # "next"/"continue" still ADVANCES the pointer; it just no longer marks
        # the step it is leaving as done, which is the distinction
        # `has_advancement_signal` collapses.
        _retired = await _retire_step_mirrored(
            db=db, job_id=job_id, session_id=session_id, node_key=prior_nk,
            evidence=body.message)
        if not _retired:
            # §17.2144 — the sink REFUSED (no completion evidence: "next", "ok
            # next step"; or the step is not live). Nothing was committed and
            # the pointer did not move, so this is not an advance: reporting
            # "advanced" made the turn loop emit a committed step outcome for
            # a step that was never committed and guide "the next step" from a
            # cursor still on this one. The caller proceeds on the current step.
            out["retire_vetoed_no_evidence"] = prior_nk
            return out
        out["action"] = "advanced"
        out["retired_prior_step"] = prior_nk
        # §17.766 — retiring the step via the tracker must be able to FINALIZE the
        # session, exactly as a submit does (_maybe_finalize_session is otherwise
        # ONLY reached from submit_step). Without this, retiring the LAST
        # non-terminal step left the session 'active' with no claimable step and
        # the job never reached 'completed' (deliverable never compiled) — a
        # permanent stuck-at-completion that §17.765 (tracker-advance now reachable
        # from a how-to/help turn) made easy to hit. Idempotent: no-ops unless
        # every step is now terminal. On finalize, tell the caller so it renders
        # the completion instead of a confusing "no step ready".
        await assist_agent._maybe_finalize_session(session_id=session_id, db=db)
        if (await assist_agent.get_session(session_id=session_id, db=db) or {}).get(
            "status"
        ) == "completed":
            out["action"] = "finalized"
            out["session_finalized"] = True
    return out


class AssistStepBackInput(BaseModel):
    node_key: Optional[str] = Field(
        default=None,
        description=(
            "Step to reopen. Omit to undo the most recently completed or "
            "skipped step (the mis-click case)."
        ),
    )


class AssistGotoStepInput(BaseModel):
    node_key: str = Field(description="Step to move to and present.")


class AssistRestoreStepInput(BaseModel):
    node_key: str = Field(description="A step reopened by a confirmed re-plan or state check, to put back as it was.")


@router.post("/assist/{session_id}/step/restore")
async def assist_restore_step(
    session_id: UuidPath, body: AssistRestoreStepInput, db=Depends(get_db),
):
    """§17.1056 — undo a reopen from its pre-image (evidence + output are
    captured before every reopen now). Refused once the operator has worked
    on the step since, or when it is not in a reopened state."""
    from app.modules import assist_notes
    try:
        return await assist_notes.restore_reopened_step(
            session_id=session_id, node_key=body.node_key, db=db)
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(status_code=404 if "not found" in msg else 409, detail=msg) from None


@router.get("/assist/{session_id}/steps")
async def assist_list_steps(session_id: UuidPath, db=Depends(get_db)):
    """§17.938 — the session's steps, for the step picker.

    Title + both statuses in one call, ordered the way the plan runs.
    """
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    steps = await assist_agent.list_steps(session_id=session_id, db=db)
    # §17.2199 — read-only overlays the Follow view renders: a parked step's reason, and what each paste
    # has proven on a multi-goal step. Both were written (§17.2196 / §17.2193) and shown by nothing.
    overlays = await _step_overlays(session_id, db)
    for st in steps:
        st.update(overlays.get(st.get("node_key"), {"parked": None, "goals": None}))
    return {"session_id": session_id,
            "current_node_key": sess.get("current_node_key"),
            "steps": steps,
            "expected_wait": await _expected_wait(db)}


def _parked_view(status: Optional[str], meta, committed_at) -> Optional[dict]:
    """§17.2199 — ``{reason, at}`` for a PARKED step (a skip carrying ``evidence_meta.parked``, §17.2196),
    else None. An unparked step is reopened, so a non-skipped status is never parked whatever its meta
    still says. ``at`` is the skip's own timestamp (the park writes no time of its own)."""
    if status != "skipped":
        return None
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return None
    parked = meta.get("parked") if isinstance(meta, dict) else None
    if not isinstance(parked, dict):
        return None
    at = parked.get("at") or (committed_at.isoformat() if hasattr(committed_at, "isoformat") else committed_at)
    return {"reason": str(parked.get("reason") or ""), "at": at}


def _goals_view(ledger, *, title: str, task_prompt: str) -> Optional[dict]:
    """§17.2199 — the step's goal ledger (§17.2193) as a checklist, ONLY while it still describes the step's
    current text (``assist_goal_ledger.current``): a re-planned step's old goals are not shown."""
    from app.modules import assist_goal_ledger as _gl
    if isinstance(ledger, str):
        try:
            ledger = json.loads(ledger)
        except ValueError:
            return None
    cur = _gl.current(ledger, title=title, task_prompt=task_prompt)
    if not cur:
        return None
    proven = cur.get("proven") or {}
    items = []
    for g in cur["goals"]:
        p = proven.get(_gl._key(g)) or None
        items.append({"goal": g, "proven": bool(p),
                      "proof": p.get("proof") if p else None, "at": p.get("at") if p else None})
    return {"total": len(items), "proven_count": sum(1 for i in items if i["proven"]), "items": items}


async def _step_overlays(session_id: str, db) -> dict:
    """node_key → {parked, goals}. Fail-soft: an overlay must never break the steps list."""
    try:
        async with savepoint(db):
            rows = (await db.execute(text("""
                SELECT s.node_key, s.status, s.evidence_meta, s.committed_at, s.goal_ledger,
                       n.title, n.prompt_template
                  FROM assist_steps s
                  JOIN dag_nodes n ON n.job_id = s.job_id AND n.node_key = s.node_key
                 WHERE s.session_id = :sid
            """), {"sid": session_id})).mappings().all()
    except Exception as exc:
        logger.warning("assist_step_overlays_failed sid=%s err=%r", session_id, exc)
        return {}
    out = {}
    for r in rows:
        # the judge's title is the node's title, or its key when it has none (assist_agent._judge_step_evidence)
        out[r["node_key"]] = {
            "parked": _parked_view(r["status"], r["evidence_meta"], r["committed_at"]),
            "goals": _goals_view(r["goal_ledger"], title=r["title"] or r["node_key"],
                                 task_prompt=r["prompt_template"] or ""),
        }
    return out


#: §17.2199 — how many recent finished turns the expected-wait medians are taken over
_WAIT_WINDOW = 300


async def _expected_wait(db) -> dict:
    """§17.2199 — per-kind p50 turn time over the engine's recent finished turns (assist_wait). Fail-soft
    to the measured static default: a hint must never break the steps list."""
    from app.modules import assist_wait
    try:
        async with savepoint(db):
            rows = (await db.execute(text("""
                SELECT timings, frames->-1->'d'->>'handled' AS handled
                  FROM assist_turn_runs
                 WHERE status = 'done' AND timings IS NOT NULL
                 ORDER BY created_at DESC
                 LIMIT :n
            """), {"n": _WAIT_WINDOW})).mappings().all()
        return assist_wait.expected_wait(
            (r["timings"] if isinstance(r["timings"], dict) else None, r["handled"]) for r in rows)
    except Exception as exc:
        logger.warning("assist_expected_wait_failed err=%r", exc)
        return assist_wait.default()


@router.post("/assist/{session_id}/step/goto")
async def assist_goto_step(
    session_id: UuidPath, body: AssistGotoStepInput, db=Depends(get_db),
):
    """§17.938 — jump to an arbitrary step.

    The only navigation the operator had was ✓ Done (forward one), ↩ Back a
    step (back one, terminal only) and ↻ Re-show (stay put). Reaching any other
    step meant walking the whole plan or hand-editing the database.

    Refuses a terminal step on purpose: silently un-completing finished work to
    satisfy a menu selection is a plan mutation nobody asked for, and
    ↩ Back a step already exists for the deliberate reopen.
    """
    res = await assist_agent.goto_step(
        session_id=session_id, node_key=body.node_key, db=db)
    if not res.get("ok"):
        reason = res.get("reason")
        if reason == "no_session":
            raise HTTPException(status_code=404,
                                detail=f"assist session not found: {session_id}")
        detail = {
            "session_terminal": "this session is finished — nothing to navigate",
            "unknown_step": f"{body.node_key} is not a step in this plan",
            "executor_running": (
                f"{body.node_key} is being run by the engine right now; "
                "wait for it to finish or pause the session"),
            "terminal_step": (
                f"{body.node_key} is already "
                f"{res.get('step_status', 'finished')} — use ↩ Back a step to "
                "reopen it deliberately, which records that you did"),
        }.get(reason, f"cannot move to {body.node_key}")
        raise HTTPException(status_code=409, detail=detail)

    # §17.938 — leave a DURABLE trace. The transcript is the operator's sense of
    # where they are, and it is rebuilt from assist_turns on every reload: a
    # jump that only rendered client-side left the chat tail showing the step
    # they came FROM, so a refresh read as "it moved me forward again". Lived
    # exactly that on the live session after a T21 reopen.
    # §17.1137 (ledger D-10) — through the ONE assistant-row writer (bound,
    # deduped, file-write ledger), not a raw ingest_turn with role="assistant"
    await assist_agent.capture_assistant_reply(
        session_id=session_id, node_key=res["node_key"], kind="track",
        content=(f"↪ Moved to **{res['node_key']}: {res['title']}**. "
                 "Nothing else in the plan changed."),
        db=db,
    )
    return res


@router.post("/assist/{session_id}/step/back")
async def assist_step_back(
    session_id: UuidPath, body: AssistStepBackInput, db=Depends(get_db),
):
    """§17.901 — undo the last completed step and return the operator to it.

    `✓ Done → next step` was a one-way door: a mis-click closed a step that
    wasn't finished, and the only nearby verb (`↻ Re-show step`) re-presents
    whatever the pointer moved TO — the next step, not the one you wanted back.

    The reopened step keeps its walkthrough: nothing about the project changed,
    and regenerating would hand the operator a DIFFERENT set of instructions
    for work they were halfway through (§17.899's denial path redraws, on
    purpose — that case is exactly the one where the project HAS moved on).
    """
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    res = await assist_agent.step_back(
        session_id=session_id, node_key=body.node_key, db=db,
    )
    if not res:
        # §17.936 — name the two distinguishable causes. The old text said only
        # "not completed", which was actively misleading for a handed-off step
        # the engine is still working: the operator reads it as "nothing to undo"
        # and goes looking for a bug that isn't there.
        raise HTTPException(
            status_code=409,
            detail=(
                "no step to go back to — a step must be completed, skipped or "
                "handed off, and a handed-off step cannot be reopened while the "
                "engine is still running it"
                + (f" ({body.node_key})" if body.node_key else "")
            ),
        )
    # §17.938 — same durable trace as `goto`. The SPA rendered the reopen with
    # appendBubble, which is client-only: after a reload the transcript tail
    # still showed the step the operator had been moved forward to, so the
    # reopen looked like it had not happened.
    await assist_agent.capture_assistant_reply(  # §17.1137 (ledger D-10)
        session_id=session_id, node_key=res["node_key"], kind="track",
        content=(f"↩ Reopened **{res['node_key']}: {res.get('title') or ''}** — "
                 "back on it with the same walkthrough. Nothing else in the "
                 "plan moved."),
        db=db,
    )
    return {"session_id": session_id, "reopened": res,
            "current_node_key": res["node_key"]}


@router.get("/assist/{session_id}/replan")
async def assist_replan_get(session_id: UuidPath, db=Depends(get_db)):
    """§17.677 — the session's un-resolved note-triggered plan-fix proposal.
    Returns ``{pending: <proposal>|null}`` (used by the pipeline confirm-gate)."""
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    pending = await assist_agent.get_pending_replan(session_id=session_id, db=db)
    return {"session_id": session_id, "pending": pending}


@router.post("/assist/{session_id}/replan/apply")
async def assist_replan_apply(
    session_id: UuidPath, body: AssistReplanDecisionInput, db=Depends(get_db),
):
    """§17.677 — apply or discard the session's pending note-triggered plan fix."""
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    try:
        result = await assist_agent.apply_pending_replan(
            session_id=session_id, decision=body.decision, db=db,
        )
    except ValueError as e:
        # §17.2516 — a proposal the engine cannot apply is a conflict with the staged state, not a 500;
        # Discard still clears it.
        await db.rollback()
        raise HTTPException(status_code=409, detail={
            "error_code": "replan_not_applicable",
            "message": f"This plan change cannot be applied ({e}). Discard it to clear the card."}) from e
    return {"session_id": session_id, **result}


@router.get("/assist/{session_id}/notes")
async def assist_notes_list(session_id: UuidPath, db=Depends(get_db)):
    sess = await assist_agent.get_session(session_id=session_id, db=db)
    if not sess:
        raise HTTPException(status_code=404, detail=f"assist session not found: {session_id}")
    notes = await assist_agent.list_notes(session_id=session_id, db=db)
    return {"session_id": session_id, "notes": notes}
