"""§17.174 — prompt inspection + editing endpoints.

Extracted from ``app/main.py`` as part of the §17.174 router refactor.
Endpoint paths, function names, tags, and response_models are
preserved verbatim so the committed ``docs/openapi.json`` snapshot
stays byte-identical post-refactor.

Routes:
  GET  /prompts/{job_id}                          — prompts_list
  GET  /prompts/{job_id}/{node_key}               — prompts_detail
  GET  /prompts/{job_id}/{node_key}/history       — prompts_history
  POST /prompts/{job_id}/{node_key}               — prompts_update

§17.2122 — every route is ownership-gated through ``nodes._guard`` (the same
validate + assert_visible the node CRUD surface uses): a non-owner key gets a
404 and can neither read nor rewrite another owner's node prompt.
"""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from app.modules.audit import AuditedRoute  # §17.3030 — every mutating route is audited
from sqlalchemy.ext.asyncio import AsyncSession

from app.authz import Principal, get_principal
from app.database import get_db
from app.modules.prompt_inspector import list_prompts, get_prompt, update_prompt, get_history
from app.routers.nodes import _guard
from app.schemas import (PromptDetailResponse, PromptHistoryResponse, PromptListResponse, PromptUpdateInput,
                         PromptUpdateResponse)
from app.utils.ids import UuidPath

router = APIRouter(route_class=AuditedRoute)


@router.get("/prompts/{job_id}", response_model=PromptListResponse)   # §17.2804
async def prompts_list(
    job_id: UuidPath, db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """List all prompts for a job's DAG nodes."""
    await _guard(db, principal, job_id)
    try:
        result = await list_prompts(UUID(job_id), db)
        if "error" in result:
            raise HTTPException(status_code=404, detail=result["error"])
        return result
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None


@router.get("/prompts/{job_id}/{node_key}", response_model=PromptDetailResponse)
async def prompts_detail(
    job_id: UuidPath, node_key: str, db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Get full prompt for a specific node."""
    await _guard(db, principal, job_id)
    try:
        result = await get_prompt(UUID(job_id), node_key, db)
        if "error" in result:
            raise HTTPException(status_code=404, detail=result["error"])
        return result
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None


@router.get("/prompts/{job_id}/{node_key}/history", response_model=PromptHistoryResponse)
async def prompts_history(
    job_id: UuidPath, node_key: str, db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Return the audit trail of prompt edits for a node, newest-first.

    Closes audit items #7.8 (no audit trail) and #7.9 (structured response).
    """
    await _guard(db, principal, job_id)
    try:
        result = await get_history(UUID(job_id), node_key, db)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.post("/prompts/{job_id}/{node_key}", response_model=PromptUpdateResponse)
async def prompts_update(
    job_id: UuidPath,
    node_key: str,
    body: PromptUpdateInput,
    db: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
):
    """Update the optimized prompt for a pending/failed node."""
    await _guard(db, principal, job_id)
    new_prompt = body.prompt.strip()
    if not new_prompt:
        raise HTTPException(status_code=400, detail="Missing 'prompt' in request body")
    try:
        # §17.2446 — the revision row says who edited
        result = await update_prompt(UUID(job_id), node_key, new_prompt, db, edited_by=principal.identity)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid job_id format") from None
    if "error" in result:
        raise HTTPException(status_code=409 if result.get("conflict") else 400, detail=result["error"])
    return result
