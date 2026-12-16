"""§17.174 — ground truth (TOON KB) endpoints.

Extracted from ``app/main.py`` as part of the §17.174 router refactor.
Endpoint paths, function names, tags, and response_models are
preserved verbatim so the committed ``docs/openapi.json`` snapshot
stays byte-identical post-refactor.

Routes:
  POST /gt                      — extract_gt (Step 12)
  GET  /gt/list                 — gt_list_endpoint (Step 19)
  POST /gt/search               — gt_search_endpoint (Step 19)
  GET  /gt/detail/{entry_id}    — gt_detail_endpoint (Step 19)
  GET  /gt/stats                — gt_stats_endpoint (Step 19)
"""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from app.modules.audit import AuditedRoute  # §17.3030 — every mutating route is audited

from app.authz import Principal, get_principal, require_admin_for
from app.modules.gt_browser import gt_list, gt_search, gt_detail, gt_stats
from app.modules.gt_extractor import extract_ground_truths, valid_target_file
from app.schemas import GtInput, GtSearchInput
from app.utils.model_validation import _require_valid_models

router = APIRouter(route_class=AuditedRoute)


@router.post("/gt")
async def extract_gt(body: GtInput, principal: Principal = Depends(get_principal)):
    """Step 12: Extract ground truths via SearXNG + LLM distillation.

    §17.2124 — ``push_to_github`` opens a branch + PR on the engine's
    configured repo with the engine's token: admin only. ``target_file`` must
    be a ``knowledge/<name>.toon`` path (the extractor's own convention), so a
    caller can never aim the push at ``.github/workflows/…`` or ``../``.
    """
    require_admin_for(principal, body.push_to_github, "push to GitHub")
    if body.target_file is not None and not valid_target_file(body.target_file):
        raise HTTPException(
            status_code=422,
            detail="target_file must look like knowledge/<name>.toon",
        )
    await _require_valid_models({"model_general": body.model} if body.model else None)
    return await extract_ground_truths(
        body.topic,
        queries=body.queries,
        push_to_github=body.push_to_github,
        target_file=body.target_file,
        model=body.model,
    )


#: Milvus rejects offset + limit above this (its default query window).
MILVUS_MAX_WINDOW = 16_384


@router.get("/gt/list")
async def gt_list_endpoint(
    # §17.2606 — published bounds (the handler checked 1..100 the contract did not state)
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 20,
    include_history: bool = False,
    domain: str | None = None,
):
    """Step 19: Paginated list of all TOON entries."""
    # §17.1131 — Milvus caps offset + limit at 16,384 per query; a deeper page
    # used to surface as a 503 (schemathesis: page=41171). Say so as a 422.
    if page * per_page > MILVUS_MAX_WINDOW:
        raise HTTPException(
            status_code=422,
            detail=f"page too deep: page * per_page must be <= {MILVUS_MAX_WINDOW} (the vector store's offset+limit cap)",
        )
    if domain is not None:
        from app.config import VALID_DOMAINS
        if domain not in VALID_DOMAINS:
            raise HTTPException(
                status_code=422,
                detail=f"domain must be one of {sorted(VALID_DOMAINS)}",
            )
    return await gt_list(
        page=page,
        per_page=per_page,
        include_history=include_history,
        domain=domain,
    )


@router.post("/gt/search")
async def gt_search_endpoint(body: GtSearchInput):
    """Step 19: Semantic search TOON entries."""
    return await gt_search(query=body.query, top_k=body.top_k, domain=body.domain, include_history=body.include_history)


@router.get("/gt/detail/{entry_id}")
async def gt_detail_endpoint(entry_id: str):
    """Step 19: Full content of a specific TOON entry."""
    return await gt_detail(entry_id=entry_id)


@router.get("/gt/stats")
async def gt_stats_endpoint():
    """Step 19: Collection summary."""
    return await gt_stats()
