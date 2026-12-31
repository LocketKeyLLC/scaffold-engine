"""Scaffold Engine — Pydantic schemas for all 8 tables.

Each table has three schema variants:
  - Base:     shared fields (used for creation input)
  - Create:   alias for Base (explicit intent)
  - Read:     includes id, timestamps, and DB-generated fields

Step 6 of 23-step build plan.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# ---------------------------------------------------------------------------
# Shared types
# ---------------------------------------------------------------------------

JobStatus = Literal[
    "pending", "refining", "awaiting_confirmation", "researching", "planning", "executing",
    "running", "completed", "failed", "cancelled", "blocked",
    "assisted_executing", "assisted_running", "assisted_paused",
    # §17.525 — umbrella job alive while its component children still run.
    "aggregating",
    # §17.624 — hands-on assist gate parked the job as a plan (predominantly
    # Shell/human DAG); nodes stay pending, operator drives it via /assist.
    "awaiting_assist",
    # §17.1184 — the autonomous run stopped at a decision step to ask the
    # operator; POST /jobs/{id}/decide records the answer and resumes it.
    "awaiting_decision",
]

# Runtime-iterable mirror of JobStatus, derived directly from the Literal
# so the two cannot drift. Used by /jobs filter validation and any future
# status-aware code paths (cleanup reaper, etc.). Adding a new status to
# JobStatus automatically extends this tuple.
JOB_STATUSES: tuple[str, ...] = get_args(JobStatus)

# Statuses the cleanup reaper must NOT touch on its normal cadence.
# Assist sessions are user-driven and may legitimately stay open for
# days; the reaper consults `assist_sessions.last_activity_at` separately
# (see app/modules/cleanup.py:_REAP_ABANDONED_ASSIST_SQL).
ASSIST_PROTECTED_STATUSES: tuple[str, ...] = (
    "assisted_executing", "assisted_running", "assisted_paused",
)

# Whitelist of values the research_sessions.status column accepts. Mirror
# of the values written by app.modules.research_state and the pause flow
# from migration 013. Used by /research/sessions list filtering so an
# arbitrary status string can't ILIKE-match unrelated rows.
RESEARCH_SESSION_STATUSES: tuple[str, ...] = (
    "pending", "running", "paused_awaiting_reply",
    "completed", "failed", "cancelled",
)

NodeStatus = Literal["pending", "running", "done", "failed", "skipped"]

NodeType = Literal["task", "decision", "parallel_group", "checkpoint"]

LogLevel = Literal["debug", "info", "warning", "error", "critical"]

ErrorType = Literal[
    "transient", "timeout", "validation", "unrecoverable",
]

RecoveryAction = Literal["retry", "model_swap", "dag_replan", "manual", "none"]

ArtifactType = Literal[
    "dag", "prompt", "toon_file", "plan",
    "code", "report", "mermaid", "other",
]

RequestType = Literal["generate", "embed", "rerank", "classify"]

Severity = Literal["critical", "high", "medium", "low"]

BlockerCategory = Literal[
    "infrastructure", "model", "pipeline",
    "ui", "data", "performance", "other",
]

BlockerStatus = Literal["open", "in_progress", "resolved", "wont_fix"]
ResearchDepth = Literal["shallow", "medium", "deep"]


# ---------------------------------------------------------------------------
# 1. Jobs
# ---------------------------------------------------------------------------

class JobBase(BaseModel):
    title: str
    description: str | None = None
    input_text: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class JobCreate(JobBase):
    pass


class JobUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    status: JobStatus | None = None
    refined_brief: dict[str, Any] | None = None
    error_summary: str | None = None
    metadata: dict[str, Any] | None = None


class JobRead(JobBase):
    id: UUID
    status: JobStatus
    refined_brief: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    error_summary: str | None = None

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# 2. DAG Nodes
# ---------------------------------------------------------------------------

class DagNodeBase(BaseModel):
    node_key: str
    title: str
    description: str | None = None
    node_type: NodeType = "task"
    depends_on: list[str] = Field(default_factory=list)
    assigned_model: str | None = None
    prompt_template: str | None = None
    max_retries: int = 3
    parallel_group: int | None = None
    execution_order: int | None = None
    tool: str | None = None
    domain: str | None = None
    # §17.772 — generic per-node config blob. For a tool='MCP' node this
    # carries {"server", "tool", "args"} identifying the external MCP call.
    tool_config: dict | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    is_output_node: bool = False
    # §17.475 — model-asserted final-deliverable marker. Primary signal for
    # compile Strategy 0; is_output_node is the topological-leaf fallback.
    is_deliverable: bool = False


class DagNodeCreate(DagNodeBase):
    job_id: UUID


class DagNodeUpdate(BaseModel):
    status: NodeStatus | None = None
    assigned_model: str | None = None
    optimized_prompt: str | None = None
    output_text: str | None = None
    output_artifact_id: UUID | None = None
    retry_count: int | None = None
    tool: str | None = None
    tool_config: dict | None = None  # §17.772 — edit an MCP node's target/args


class DagNodeRead(DagNodeBase):
    id: UUID
    job_id: UUID
    status: NodeStatus
    optimized_prompt: str | None = None
    output_text: str | None = None
    output_artifact_id: UUID | None = None
    retry_count: int = 0
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# 3. Execution Logs
# ---------------------------------------------------------------------------

class ExecutionLogBase(BaseModel):
    job_id: UUID
    node_id: UUID | None = None
    log_level: LogLevel = "info"
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ExecutionLogCreate(ExecutionLogBase):
    pass


class ExecutionLogRead(ExecutionLogBase):
    id: UUID
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# 4. Error Logs
# ---------------------------------------------------------------------------

class ErrorLogBase(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    job_id: UUID | None = None
    node_id: UUID | None = None
    error_type: ErrorType
    error_message: str
    stack_trace: str | None = None
    model_used: str | None = None
    recovery_action: RecoveryAction | None = None
    recovery_model: str | None = None


class ErrorLogCreate(ErrorLogBase):
    pass


class ErrorLogUpdate(BaseModel):
    retry_count: int | None = None
    recovery_action: RecoveryAction | None = None
    recovery_model: str | None = None
    resolved: bool | None = None
    resolution: str | None = None


class ErrorLogRead(ErrorLogBase):
    id: UUID
    retry_count: int = 0
    resolved: bool = False
    resolution: str | None = None
    created_at: datetime
    resolved_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True, protected_namespaces=())


# ---------------------------------------------------------------------------
# 5. Artifacts
# ---------------------------------------------------------------------------

class ArtifactBase(BaseModel):
    job_id: UUID
    node_id: UUID | None = None
    artifact_type: ArtifactType
    title: str
    content: str | None = None
    file_path: str | None = None
    mime_type: str = "text/plain"
    size_bytes: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ArtifactCreate(ArtifactBase):
    pass


class ArtifactRead(ArtifactBase):
    id: UUID
    created_at: datetime

    model_config = {"from_attributes": True}


# §17.565 — list response for GET /jobs/{job_id}/artifacts.
class ArtifactListResponse(BaseModel):
    artifacts: list[ArtifactRead] = []
    total: int = 0


# ---------------------------------------------------------------------------
# 6. Performance Logs
# ---------------------------------------------------------------------------

class PerfLogBase(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    job_id: UUID | None = None
    node_id: UUID | None = None
    model: str
    endpoint: str
    request_type: RequestType = "generate"
    ttft_ms: int | None = None
    total_duration_ms: int
    tokens_prompt: int | None = None
    tokens_completion: int | None = None
    tokens_per_sec: float | None = None
    success: bool = True
    error_message: str | None = None


class PerfLogCreate(PerfLogBase):
    pass


class PerfLogRead(PerfLogBase):
    id: UUID
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, protected_namespaces=())


# ---------------------------------------------------------------------------
# 7. Benchmark Results
# ---------------------------------------------------------------------------

class BenchmarkBase(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    model: str
    domain: str
    benchmark_name: str
    score: float
    max_score: float = 1.0
    sample_count: int | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class BenchmarkCreate(BenchmarkBase):
    pass


class BenchmarkRead(BenchmarkBase):
    id: UUID
    run_at: datetime

    model_config = ConfigDict(from_attributes=True, protected_namespaces=())


# ---------------------------------------------------------------------------
# 8. Blockers
# ---------------------------------------------------------------------------

class BlockerBase(BaseModel):
    title: str
    description: str | None = None
    severity: Severity = "medium"
    category: BlockerCategory | None = None


class BlockerCreate(BlockerBase):
    pass


class BlockerUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    severity: Severity | None = None
    category: BlockerCategory | None = None
    status: BlockerStatus | None = None
    resolution: str | None = None


class BlockerRead(BlockerBase):
    id: UUID
    status: BlockerStatus
    resolution: str | None = None
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None = None

    model_config = {"from_attributes": True}

# ---------------------------------------------------------------------------
# Step 14: Prompt Optimizer
# ---------------------------------------------------------------------------

# §17.441 — upper bounds on free-text fields that feed cloud LLM calls / network
# fetches. Without these a single authenticated request could push megabytes of
# text straight into a billed LLM (only the 2 MB BodySizeLimitMiddleware stood
# between a 1 MB `idea` and the model). Generous enough never to reject realistic
# input; mirrors DesignCreateInput.brief (max_length=10000). Surfaced by the
# §17.441 stress test.
MAX_LLM_TEXT_LEN = 50_000   # long free-form prose (idea, prompt, feedback, reply)
MAX_QUERY_LEN = 10_000      # topics + search queries


class PromptOptimizeInput(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    prompt: str = Field(max_length=MAX_LLM_TEXT_LEN)
    model_optimizer: str | None = None
    model_verifier: str | None = None
    skip_verify: bool = False
    model_overrides: dict | None = None

class ProfileApplyInput(BaseModel):
    """§17.809 — activate a named runtime compute profile (e.g. ``quick``)."""
    model_config = ConfigDict(protected_namespaces=())
    name: str = Field(min_length=1, max_length=64)


class PromptOptimizeResult(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    original_prompt: str
    optimized_prompt: str
    pre_cleaned: str
    token_count_before: int
    token_count_after: int
    token_reduction_pct: float
    clarity_score: float
    intent_preserved: bool
    issues_found: list[str]
    issues_resolved: list[str]
    model_used: str
    verifier_used: str

# ---------------------------------------------------------------------------
# Step 15: Execution Agent
# ---------------------------------------------------------------------------

class ExecuteNextInput(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    job_id: str
    skip_optimize: bool = False
    skip_verify: bool = False
    model_overrides: dict | None = None

class ResumeJobInput(BaseModel):
    """Body for POST /jobs/{job_id}/resume. ``job_id`` comes from the path."""
    model_config = ConfigDict(protected_namespaces=())
    skip_optimize: bool = False
    skip_verify: bool = False
    model_overrides: dict | None = None

class AutoRunInput(BaseModel):
    """§17.2307 — body for POST /jobs/{job_id}/auto_run: how much this job may
    run without asking. ``default`` clears the job's own level (the engine
    setting ``auto_run_safe_steps`` applies)."""
    level: str = Field(pattern="^(off|reads|allowlisted|default)$")


class AutoRunResult(BaseModel):
    """§17.2307 — the job's auto-run level after the change, and how many of its
    steps the engine has approved on the operator's behalf so far."""
    job_id: str
    level: str
    job_level: str | None = None
    auto_approved: int = 0


class KeepCheckingInput(BaseModel):
    """§17.2311 — body for POST /jobs/{job_id}/keep_checking: how often to re-run the job's own checks
    (hours; 0 stops)."""
    every_hours: int = Field(ge=0, le=168)


class KeepCheckingState(BaseModel):
    """§17.2311 — a job's keep-checking schedule, its checks and the last result."""
    job_id: str
    every_hours: int = 0
    checks: int = 0
    last_run: str | None = None
    last_result: dict | None = None


class TryAgainInput(BaseModel):
    """§17.2312 — body for POST /jobs/{job_id}/try_again: what to change from that attempt (may be empty)."""
    changes: str = Field(default="", max_length=4000)


class TryAgainResult(BaseModel):
    """§17.2312 — the new job, started from the old one with its answers and decisions carried over."""
    job_id: str
    status: str
    previous_attempt: str
    carried_answers: int = 0
    carried_decisions: int = 0


class DecideInput(BaseModel):
    """§17.1184 — body for POST /jobs/{job_id}/decide. Either the operator's
    ``choice`` (an option label or their own words) or ``delegate=True``
    ("let the engine decide"); ``note`` rides along as context."""
    node_key: str = Field(min_length=1, max_length=64)
    choice: str | None = Field(default=None, max_length=2000)
    note: str | None = Field(default=None, max_length=4000)
    delegate: bool = False
    # §17.1187 — the values a run pause asked for (<NAME> placeholders in the
    # runbook's commands), keyed by name. Never stored on the job.
    inputs: dict[str, str] | None = None
    # §17.1661 — when the operator SKIPS a check it settled another way (a read of its own), what that read showed: a
    # fix step conditional on the check (§17.1644) then knows whether there is anything to fix
    verdict: Literal["passed", "failed"] | None = None
    # §17.1681 — the `frame_id` of the frame the operator read (metadata.awaiting_decision.frame_id): when the parked
    # frame has changed since, nothing runs and the call answers 409 with the new id
    frame_id: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _choice_or_delegate(self):
        if not self.delegate and not (self.choice or "").strip():
            raise ValueError("choice is required unless delegate=true")
        return self


class DecideResult(BaseModel):
    job_id: str
    node_key: str
    resolved: Literal["operator", "engine"]
    status: str = "executing"
    run_started: bool = False
    # §17.1186 — what a run pause did: resolved | delegated | ran | failed | runbook | skipped | already_met (§17.2059)
    outcome: str = "resolved"
    node_status: str | None = None
    # §17.1266 — and WHAT HAPPENED. §17.1261 put the run's detail into
    # `resolve_decision`'s return and this model silently dropped every field of
    # it, because a response_model filters what it does not declare. Live: the
    # operator approved ADD115, the block stopped on its second indexer, and the
    # answer was `{"outcome": "failed", "node_status": "failed"}` — no reason, no
    # executed count, none of the diagnosis the engine had already paid a web
    # search for. Fixing the function below the surface fixed nothing a caller
    # could see; this is the surface (feedback: verify the OPERATOR'S surface).
    executed: list[dict] | None = None      # the commands that ran, with output
    verify: str | None = None               # the read-only checks' report
    reason: str | None = None               # why it stopped, when it stopped
    diagnosis: str | None = None            # §17.1230 — the researched diagnosis
    unknown_outcome: bool | None = None     # §17.1201 — the runner dropped mid-block
    confirmed_after_drop: bool | None = None
    met_before_drop: bool | None = None     # §17.2050 — done on what ran before the runner dropped
    already_met: bool | None = None         # §17.2059 — its checks, read after the approval, showed it already done
    evidence: str | None = None             # §17.1458 — what the operator-step checks read on the machine


class SkipNodeInput(BaseModel):
    job_id: str
    node_key: str
    # §17.2065 — why the step is skipped: written to the step's reason ("skipped by <who>: <why>") and the edit log
    reason: str | None = Field(default=None, max_length=500)

    @field_validator("job_id")
    @classmethod
    def _validate_job_id(cls, v: str) -> str:
        try:
            UUID(v)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError(f"job_id must be a valid UUID: {exc}") from exc
        return v

    @field_validator("node_key")
    @classmethod
    def _validate_node_key(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("node_key must be non-empty")
        return v.strip()

class ExecutionResult(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    status: str
    job_id: str | None = None
    node_key: str | None = None
    title: str | None = None
    output: str | None = None
    verified: bool | None = None
    verification_reason: str | None = None
    confidence: float | None = None
    model_used: str | None = None
    prompt_used: str | None = None
    awaiting_approval: bool | None = None
    message: str | None = None
    tool: str | None = None
    error: str | None = None
    # §17.1040 — the §17.1039 per-node evidence report (unsupported values,
    # plan-only values, command shape, citation score, regenerated).
    evidence: dict | None = None

# ---------------------------------------------------------------------------
# Research Agent
# ---------------------------------------------------------------------------

def _ideation_domain_or_422(v: str | None) -> str | None:
    """§17.820 (plan 5.9) — ideation-facing domain allowlist. Uses the TIGHTER
    ``idea_refinement.ALLOWED_DOMAINS`` (not config.VALID_DOMAINS, which adds
    retrieval-only partitions like code/qa) because ``create_ideation_job``
    enforces exactly that set. Pre-retirement, only the /web form validated
    this — the JSON API let unknown domains through to a bare ValueError → 500.
    ``None`` (auto-detect) is allowed. Imported lazily to avoid import cycles."""
    if v is None:
        return v
    from app.modules.idea_refinement import ALLOWED_DOMAINS
    if v not in ALLOWED_DOMAINS:
        raise ValueError(f"domain must be one of {sorted(ALLOWED_DOMAINS)}")
    return v


def _domain_or_422(v: str | None) -> str | None:
    """§17.769 (Phase 3) — reject an explicit unknown domain. Retrieval fans out
    only over VALID_DOMAINS, and ingest writes the partition-key value verbatim,
    so an unvalidated domain silently STRANDS data in a partition no search ever
    queries. Fail fast with a clear 422 instead. ``None`` (auto-detect) is allowed.
    Imported lazily to avoid any schemas→config import-cycle risk."""
    if v is None:
        return v
    from app.config import VALID_DOMAINS
    if v not in VALID_DOMAINS:
        raise ValueError(f"domain must be one of {sorted(VALID_DOMAINS)}")
    return v


class ResearchInput(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    # §17.820 — blank topics rejected at the schema (the /web form used to
    # gate this; a whitespace topic would start a real 20-60 min session).
    topic: str = Field(min_length=1, max_length=MAX_QUERY_LEN)
    depth: ResearchDepth = "medium"
    domain: str | None = None
    model_overrides: dict | None = None

    @field_validator("topic")
    @classmethod
    def _topic_nonblank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("topic must be non-empty")
        return v

    @field_validator("domain")
    @classmethod
    def _validate_domain(cls, v: str | None) -> str | None:
        return _domain_or_422(v)


class ResearchReplyInput(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    session_id: str
    reply: str = Field(max_length=MAX_LLM_TEXT_LEN)
    model_overrides: dict | None = None
# ---------------- Scheduled research jobs ----------------

class ScheduleCreate(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    topic: str = Field(max_length=MAX_QUERY_LEN)
    cron_expression: str  # e.g. "0 9 * * 1" = Mondays at 09:00 in `timezone`
    depth: ResearchDepth = "medium"
    timezone: str = "UTC"  # IANA tz name, e.g. "America/New_York"
    # §17.797 — optional ingest-domain override for the recurring run. None =
    # auto-detect (the pre-existing behavior). Required to feed partitions the
    # classifier never routes to on its own — notably eng_design (§17.796).
    domain: str | None = None
    model_overrides: dict | None = None

    @field_validator("domain")
    @classmethod
    def _validate_domain(cls, v: str | None) -> str | None:
        return _domain_or_422(v)


class ScheduleResponse(BaseModel):
    id: int
    topic: str
    depth: str
    cron_expression: str
    timezone: str = "UTC"
    domain: str | None = None  # §17.797 — ingest-domain override (None = auto-detect)
    enabled: bool
    last_run_at: datetime | None = None
    last_status: str | None = None
    last_job_id: str | None = None
    next_run_at: datetime | None = None
    run_count: int
    failure_count: int
    created_at: datetime

# ---------------------------------------------------------------------------
# Phase 2 (fix-list #13, #14): endpoint body schemas moved from main.py
#   + two new schemas for raw-request → Pydantic conversion.
# ---------------------------------------------------------------------------


class IdeaInput(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    # §17.820 — min_length + the validators below port the /web form's input
    # gate to the API: a blank/whitespace idea created a real job row, and an
    # unknown domain 500'd (bare ValueError from create_ideation_job).
    idea: str = Field(min_length=1, max_length=MAX_LLM_TEXT_LEN)
    domain: str | None = None
    model: str | None = None
    model_overrides: dict | None = None
    # §17.809 — per-job --quick: flag the job quick-mode so every phase layers
    # the fast "quick" model map, without touching global settings.
    quick: bool = False
    # §17.1811 — the finished jobs whose code this one continues; their done code steps count as its own siblings.
    builds_on: list[UUID] = Field(default_factory=list, max_length=5)

    @field_validator("idea")
    @classmethod
    def _idea_nonblank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("idea must be non-empty")
        return v

    @field_validator("domain")
    @classmethod
    def _validate_domain(cls, v: str | None) -> str | None:
        return _ideation_domain_or_422(v)


class ConfirmInput(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    job_id: str
    feedback: str | None = Field(default=None, max_length=MAX_LLM_TEXT_LEN)
    push_to_github: bool = False
    model_overrides: dict | None = None


class ReviseInput(BaseModel):
    """§17.1007 — body for POST /ideate/revise: send a brief back for another
    refinement pass instead of approving it or cancelling the job.

    `notes` is what the operator wants changed. It is REQUIRED: a revise with
    nothing to act on would burn a full Phase-1 pass to produce the same brief.
    """
    model_config = ConfigDict(protected_namespaces=())
    job_id: str
    notes: str = Field(min_length=1, max_length=MAX_LLM_TEXT_LEN)
    model_overrides: dict | None = None


class AdvanceInput(BaseModel):
    """§17.855 (audit F6) — body for POST /jobs/{id}/advance (job_id is the path
    param). The server-side auto-chain: confirm(research+compile) → plan(DAG) →
    optionally execute."""
    model_config = ConfigDict(protected_namespaces=())
    feedback: str | None = Field(default=None, max_length=MAX_LLM_TEXT_LEN)
    execute: bool = False
    model_overrides: dict | None = None


class ApproveInput(BaseModel):
    """§17.1036 — body for POST /jobs/{id}/approve (job_id is the path param).
    The operator's approval at the gate, owned by the SERVER as a detached,
    idempotent chain: research → plan → (assist session | execute). A client
    that disconnects mid-way changes nothing; the chain finishes and the
    client polls GET /jobs/{id}/approve."""
    model_config = ConfigDict(protected_namespaces=())
    feedback: str | None = Field(default=None, max_length=MAX_LLM_TEXT_LEN)
    assist: bool = False
    execute: bool = False
    push_to_github: bool = False
    model_overrides: dict | None = None


class DagInput(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    job_id: str
    model: str | None = None
    model_overrides: dict | None = None


class RagInput(BaseModel):
    # §17.390 — reject empty/blank queries at the schema layer. A missing
    # `query` field already 422s, but an empty string ("") previously passed
    # pydantic's presence check and reached retrieval, returning arbitrary
    # top-3 matches with HTTP 200 instead of an error. min_length catches ""
    # on the raw value; the _validate_query validator below strips and re-checks
    # so whitespace-only ("   ") is caught too.
    query: str = Field(min_length=1, max_length=MAX_QUERY_LEN)
    top_k: int = Field(default=10, ge=1, le=100)
    confidence_threshold: float = Field(default=0.8, ge=0.0, le=1.0)
    skip_rerank: bool = False
    include_history: bool = False
    domain: str | None = None
    # §17.118 — per-intent embedder instruction. Validated against the
    # EMBED_QUERY_TEMPLATES keys at the endpoint layer; pydantic Literal
    # gives a clean 422 response shape for unknown intents.
    query_intent: Literal["general", "code", "qa", "paper"] = "general"
    # §17.234 — per-request override for settings.rerank_max_candidates.
    # When None (default), the global config value applies. When set,
    # caps the candidates passed into the CrossEncoder so an interactive
    # /rag can trade some marginal recall for latency (rerank cost is
    # ~7s per pair on CPU with default doc_truncate=2000; see §17.233).
    # Same bounds as the underlying setting.
    max_candidates: int | None = Field(default=None, ge=1, le=512)
    # §17.252 (closes §17.236 candidate C) — per-request override for
    # settings.rerank_doc_truncate. When None (default), the global
    # config value applies. When set, controls how many characters of
    # each doc the CrossEncoder sees — the QUADRATIC lever (sequence-
    # length-squared attention) vs §17.234's LINEAR lever (candidate
    # count). §17.235's sweep showed truncate=500 holds quality on
    # this corpus while a smaller value (250) regresses g007 because
    # its matching content lives between chars 250-500. Same bounds as
    # the underlying setting.
    doc_truncate: int | None = Field(default=None, ge=100, le=20000)

    @field_validator("query")
    @classmethod
    def _validate_query(cls, v: str) -> str:
        # min_length=1 already rejects "", but whitespace-only ("   ")
        # passes the length check — strip and re-check so it 422s too.
        # Returns the stripped value so retrieval never sees leading/
        # trailing whitespace.
        v = (v or "").strip()
        if not v:
            raise ValueError("query must be non-empty")
        return v

    @field_validator("domain")
    @classmethod
    def _validate_domain(cls, v: str | None) -> str | None:
        return _domain_or_422(v)   # §17.769 (Phase 3)


class GtInput(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    topic: str = Field(max_length=MAX_QUERY_LEN)
    queries: list[str] | None = None
    push_to_github: bool = False
    target_file: str | None = None
    model: str | None = None
    github_owner: str | None = None
    github_repo: str | None = None


class GtSearchInput(BaseModel):
    domain: str | None = None
    query: str = Field(max_length=MAX_QUERY_LEN)
    top_k: int = 10
    include_history: bool = False


class PromptUpdateInput(BaseModel):
    """Body for POST /prompts/{job_id}/{node_key} — fix-list #14."""
    prompt: str


# §17.478 (Phase 4) — interactive node control (CRUD) request bodies.
class NodeEditInput(BaseModel):
    """Body for PATCH /nodes/{job_id}/{node_key}. All edit fields optional;
    only provided ones change. expected_version drives the optimistic lock
    (omit for last-write-wins)."""
    title: str | None = None
    description: str | None = None
    # §17.614 (audit #11) — prompt_template is the field execution actually
    # consumes (_build_prompt reads it, then re-optimizes). optimized_prompt was
    # accepted+invalidating but the executor overwrites it every run, so a prompt
    # edit was silently discarded. Kept in the schema for back-compat but no
    # longer in node_editor.EDITABLE_FIELDS (editing it alone now 400s).
    prompt_template: str | None = None
    optimized_prompt: str | None = None
    tool: str | None = None
    depends_on: list[str] | None = None
    #: §17.1288r — an invalidating edit resets the node; its downstream only when asked
    cascade: bool = False
    assigned_model: str | None = None
    is_deliverable: bool | None = None
    expected_version: int | None = None
    edited_by: str | None = None


class NodeInsertInput(BaseModel):
    """Body for POST /nodes/{job_id}."""
    node_key: str
    title: str
    description: str | None = None
    node_type: str = "task"
    depends_on: list[str] = Field(default_factory=list)
    tool: str = "LLM"
    prompt_template: str | None = None
    assigned_model: str | None = None
    is_deliverable: bool = False
    edited_by: str | None = None


class DecisionReviseInput(BaseModel):
    """§17.1241 — body for POST /nodes/{job_id}/{node_key}/revise."""
    choice: str = Field(min_length=1, max_length=2000,
                        description="What the operator's answer is NOW, in their words.")
    note: str | None = Field(default=None, max_length=4000)
    edited_by: str | None = None


class NodeReorderInput(BaseModel):
    """Body for POST /nodes/{job_id}/reorder."""
    ordered_keys: list[str]
    edited_by: str | None = None


class NodeResetInput(BaseModel):
    """Body for POST /nodes/{job_id}/{node_key}/reset. §17.1284 — ``cascade``
    is opt-in: a retry of one step touches nothing else unless asked."""
    edited_by: str | None = None
    cascade: bool = False
    #: §17.3810 — the finished version the step revises when it runs again: the id of the `reset` edit
    #: (dag_node_edits) that saved it; omitted, it revises its newest finished version
    base_edit: int | None = Field(default=None, ge=1)


class NodeFileInput(BaseModel):
    """§17.3960 — body for POST /nodes/{job_id}/{node_key}/files: a file from the operator's own run, attached to the
    step and read by it word for word (replaces a file of the same name)."""
    name: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1)
    edited_by: str | None = None


class NodeRecheckInput(BaseModel):
    """§17.4070 — body for POST /nodes/{job_id}/{node_key}/recheck."""
    edited_by: str | None = None


class NodeSatisfiedInput(BaseModel):
    """§17.1226 — body for POST /nodes/{job_id}/{node_key}/satisfied."""
    evidence: str = Field(min_length=1, max_length=8000,
                          description="What shows the step's goal is already met — the commands "
                                      "read back and their output. Written into the node.")
    edited_by: str | None = None


class ExecRetryInput(BaseModel):
    """Body for POST /exec/retry — fix-list #14.

    `job_id` kept as str (not UUID) to preserve current 400 'Invalid job_id
    format' error on malformed UUIDs. Pydantic UUID type would return 422
    instead → would break any client parsing the 400 shape.
    """
    job_id: str
    node_key: str

class PromptRevision(BaseModel):
    """Single historical prompt revision (audit items #7.8, #7.9)."""
    revision_number: int
    prompt_text: str
    edited_at: datetime
    edited_by: str | None = None
    source: str = "manual"


class PromptHistoryResponse(BaseModel):
    """Response for GET /prompts/{job_id}/{node_key}/history."""
    job_id: str
    node_key: str
    current_prompt: str
    revision_count: int
    revisions: list[PromptRevision]


# §17.2804 — the /prompts routes returned bare dicts, so docs/openapi.json had no
# 200 schema for them and the §17.2183 client-contract scan could not see the CLI
# reading `prompt` / `revision` / `created_at` — keys these routes never send.
class PromptNodeSummary(BaseModel):
    """One node in GET /prompts/{job_id} (prompt_inspector.list_prompts)."""
    node_key: str
    title: str | None = None
    status: str | None = None
    execution_order: int | None = None
    has_template: bool = False
    has_optimized: bool = False
    template_preview: str = ""
    optimized_preview: str = ""


class PromptListResponse(BaseModel):
    """Response for GET /prompts/{job_id}."""
    job_id: str
    node_count: int
    nodes: list[PromptNodeSummary]


class PromptDetailResponse(BaseModel):
    """Response for GET /prompts/{job_id}/{node_key} (prompt_inspector.get_prompt).
    The prompt that runs is ``optimized_prompt`` when set, else ``prompt_template``."""
    job_id: str
    node_key: str
    title: str | None = None
    status: str | None = None
    execution_order: int | None = None
    assigned_model: str | None = None
    prompt_template: str = ""
    optimized_prompt: str = ""
    has_output: bool = False
    output_preview: str = ""


class PromptUpdateResponse(BaseModel):
    """Response for POST /prompts/{job_id}/{node_key} (prompt_inspector.update_prompt).
    ``revision_number`` is the revision that holds the PREVIOUS prompt (0 when
    there was none)."""
    job_id: str
    node_key: str
    updated: bool
    revision_number: int
    old_length: int
    new_length: int



# ---------------- Job + research-session management (Phase C) ----------------

class JobRenameInput(BaseModel):
    title: str

    @field_validator("title")
    @classmethod
    def _validate_title(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("title must be non-empty")
        if len(v) > 200:
            raise ValueError("title must be 200 characters or fewer")
        return v


class JobCostsBreakdownItem(BaseModel):
    """Sprint J.3.b — one row of the per-(provider, model) cost breakdown."""
    provider: str
    model: str
    calls: int
    cost_usd: float
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int


class JobCostsKindItem(BaseModel):
    """§17.90 — one row of the per-call_kind cost breakdown.

    ``kind`` is the literal string from ``llm_call_logs.call_kind``
    with NULL folded into the sentinel ``"uncategorized"`` so consumers
    don't have to handle NULL. Currently only ``"synthesis"`` is set
    explicitly (by ``_synthesize_compiled_output``); everything else
    lands in ``"uncategorized"``.
    """
    kind: str
    calls: int
    cost_usd: float
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int


class JobBudgetStatus(BaseModel):
    """§17.777 — resolved per-job budget caps + current spend.

    ``max_*`` are the *effective* caps after folding the per-job override
    over the settings default; ``0`` = unlimited on that axis. ``*_remaining``
    is ``null`` on an unlimited axis. ``exceeded`` / ``limit`` report whether a
    bounded axis has been reached (``limit`` names it: ``"tokens"`` | ``"cost"``).
    ``enforcement_enabled`` echoes the master valve — the numbers are reported
    regardless, but only *act* (hard-stop) when the valve is on.
    """
    enforcement_enabled: bool
    max_tokens: int
    max_cost_usd: float
    spent_tokens: int
    spent_cost_usd: float
    tokens_remaining: int | None
    cost_remaining_usd: float | None
    exceeded: bool
    limit: str | None


class JobCostsResponse(BaseModel):
    """Sprint J.3.b — aggregate cost + latency for one job, with breakdown.

    ``by_provider`` is sorted descending by cost_usd then calls so the
    biggest spend lines surface first. ``call_count``/``total_*`` are
    job-wide totals across all (provider, model) combinations.

    §17.90 added ``by_kind`` — same shape, grouped by ``call_kind``.
    Useful for splitting compile-time synthesis spend from execution
    spend (W.7 follow-up).

    §17.284 added ``data_source`` (``"ok"`` | ``"error"``). The rollup
    fails open on transient DB errors and returns the zero-shape rather
    than 500ing — pre-§17.284 that was indistinguishable from a real
    empty rollup. ``"error"`` here means at least one of the three
    component queries (totals / by_provider / by_kind) raised; operators
    should re-poll or check logs before trusting the numbers.
    """
    job_id: str
    total_cost_usd: float
    total_prompt_tokens: int
    total_completion_tokens: int
    total_latency_ms: int
    call_count: int
    by_provider: list[JobCostsBreakdownItem]
    by_kind: list[JobCostsKindItem] = []
    data_source: Literal["ok", "error"] = "ok"
    # §17.777 — resolved budget caps + remaining for this job. None only if the
    # budget read failed; otherwise present so operators see the cap alongside
    # spend on every /jobs/{id}/costs poll.
    budget: JobBudgetStatus | None = None


class LlmTraceItem(BaseModel):
    """§17.787 — one ``llm_traces`` row: the full request/response content of a
    single LLM call, surfaced for debugging or replaying a run.

    Companion to ``JobCostsBreakdownItem`` (metrics): where that carries
    tokens/cost, this carries the actual bytes we sent and got back. Content
    fields (``system_prompt``/``request_content``/``response_content``/
    ``error``) are truncated at *write* time to ``settings.trace_capture_max_
    chars``; an over-length value ends in ``…[+N chars]`` so a reader knows the
    trace is partial. They're ``None`` when the field was empty at call time.
    ``tool_calls`` is the decoded JSON array the model emitted (or ``None``).
    Rows exist only for calls made while ``trace_capture_enabled`` was on.
    """
    id: int
    node_id: str | None = None
    call_kind: str | None = None
    request_kind: str
    provider: str
    model: str
    system_prompt: str | None = None
    request_content: str | None = None
    response_content: str | None = None
    tool_calls: Any | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    latency_ms: int = 0
    success: bool = True
    error: str | None = None
    created_at: str | None = None


class JobTracesResponse(BaseModel):
    """§17.787 — a job's LLM traces in call order, paginated.

    ``traces`` is ordered oldest-first (the order the calls happened) so a
    reader follows the run top-to-bottom. ``count`` is the number of rows in
    *this page* (bounded by ``limit``), not the job total. ``capture_enabled``
    echoes the ``trace_capture_enabled`` valve so an empty ``traces`` can be
    read correctly: capture-off means "no content was ever recorded", not
    "this job made no LLM calls".

    ``data_source`` (``"ok"`` | ``"error"``) mirrors the rest of the
    observability surface — the reader fails open on a DB error (e.g. a test
    env without the 063 migration) and returns the empty shape rather than
    500ing; ``"error"`` flags that the zeros are a fallback, not real emptiness.
    """
    job_id: str
    count: int
    limit: int
    offset: int
    capture_enabled: bool
    traces: list[LlmTraceItem] = []
    data_source: Literal["ok", "error"] = "ok"


class JobSynthesisOverrideInput(BaseModel):
    """Sprint X.6 — per-job opt-in for the W.7 LLM synthesis pass.

    None inherits ``settings.compile_synthesis_enabled``; True forces
    synthesis on for this job; False forces it off. The field is
    explicitly Optional[bool] (not ``bool | None`` with a default) so
    consumers MUST declare intent — sending an absent body would be
    indistinguishable from "set to null".
    """
    override: bool | None


class JobSynthesisOverrideResponse(BaseModel):
    job_id: str
    override: bool | None


class JobBudgetInput(BaseModel):
    """§17.777 — set per-job token/cost budget overrides.

    Each field is optional with no default so the caller declares intent per
    axis: a value sets the cap (``0`` = unlimited on that axis), ``null``
    clears the override so the axis inherits the settings default, and
    *omitting* the field from the JSON body leaves that axis unchanged (the
    endpoint keys off ``model_fields_set``).
    """
    token_budget: int | None = Field(default=None, ge=0)
    cost_budget_usd: float | None = Field(default=None, ge=0.0)


class JobBudgetResponse(BaseModel):
    job_id: str
    token_budget: int | None
    cost_budget_usd: float | None
    status: JobBudgetStatus


class ErrorLogResolveInput(BaseModel):
    """Audit M4 — input for PATCH /observability/errors/{id}.

    ``resolved`` is required so the caller declares intent explicitly.
    ``resolution`` is a free-form note describing the triage decision
    (e.g. "fixed_by: W.6 tool_call migration"); empty / None means
    no note. The endpoint stamps ``resolved_at = NOW()`` when
    resolved=true, and clears it when resolved=false.
    """
    resolved: bool
    resolution: str | None = None


class ErrorLogResolveResponse(BaseModel):
    error_id: str
    resolved: bool
    resolution: str | None
    resolved_at: str | None


class JobSummary(BaseModel):
    id: str
    title: str
    status: str
    node_count: int = 0
    created_at: str
    updated_at: str
    # §17.467 — finish time, None until the job reaches a terminal state
    # (the §17.466 trg_jobs_completed_at invariant). Optional/defaulted so the
    # PATCH /jobs/{id} response (also JobSummary) and any older client stay
    # compatible.
    completed_at: str | None = None
    # §17.525 — task decomposition. parent_job_id links a component child to its
    # umbrella; component_index is its ordinal within that umbrella. Both None
    # for ordinary (non-decomposed) jobs and umbrellas themselves.
    parent_job_id: str | None = None
    component_index: int | None = None


class JobListResponse(BaseModel):
    jobs: list[JobSummary]
    total: int
    limit: int
    offset: int


class BriefUpdateInput(BaseModel):
    """§17.845 — operator edits to the living project brief.

    Every provided field REPLACES its section; omitted (None) fields are left
    untouched. ``user_feedback`` and unknown keys are never editable here —
    the approval-gate answers stay an immutable receipt."""
    model_config = ConfigDict(protected_namespaces=())
    description: str | None = Field(default=None, max_length=MAX_LLM_TEXT_LEN)
    goals: list[str] | None = None
    constraints: list[str] | None = None
    inputs_available: list[str] | None = None
    outputs_expected: list[str] | None = None


class BriefUpdateResponse(BaseModel):
    job_id: str
    refined_brief: dict


class JobDetailResponse(BaseModel):
    """Response for GET /jobs/{job_id} — single-job detail.

    Surfaces the Phase-1 ``refined_brief`` + ``feasibility`` (stashed in
    ``jobs.research_data.feasibility``) so the /ui approval gate can render the
    review, plus ``deliverable_kind`` and a ``has_compiled_output`` flag the
    output/compare views key off. Distinct from ``JobSummary`` (list rows, no
    brief) — this is the detail read the list endpoint intentionally omits."""
    id: str
    title: str
    status: str
    input_text: str | None = None
    refined_brief: dict | None = None
    feasibility: dict | None = None
    # §17.843 — the operator's approval-gate answers as the SERVER received
    # them (research_data.brief.user_feedback). Rendered post-approve so
    # "did it read my answers?" is answerable from the source of truth.
    user_feedback: str | None = None
    deliverable_kind: str | None = None
    has_compiled_output: bool = False
    node_count: int = 0
    created_at: str
    updated_at: str
    completed_at: str | None = None
    parent_job_id: str | None = None
    component_index: int | None = None
    metadata: dict | None = None


class ResearchSessionRenameInput(BaseModel):
    topic: str

    @field_validator("topic")
    @classmethod
    def _validate_topic(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("topic must be non-empty")
        if len(v) > 500:
            raise ValueError("topic must be 500 characters or fewer")
        return v


class ResearchSessionSummary(BaseModel):
    id: str
    topic: str
    status: str
    depth: str
    domain: str
    iterations_completed: int
    total_entries_ingested: int
    coverage_pct: float | None = None
    created_at: str
    updated_at: str


class ResearchSessionListResponse(BaseModel):
    sessions: list[ResearchSessionSummary]
    total: int
    limit: int
    offset: int


class DeleteResponse(BaseModel):
    deleted: bool
    id: str


class CancelJobResult(BaseModel):
    """§17.322 — POST /jobs/{job_id}/cancel response.

    Status-conditional cancel that distinguishes three operator-relevant
    outcomes via HTTP code + body shape:

    - 200 + ``cancelled=True, was_already_cancelled=False`` — flipped from
      an active status (pending/refining/awaiting_confirmation/researching/
      planning/executing/running/blocked/assisted_*) to ``cancelled``.
    - 200 + ``cancelled=True, was_already_cancelled=True`` — already
      ``cancelled`` before the call; idempotent OK. The router exposes
      this so chat clients can render a different message ("already
      cancelled" vs "now cancelled") without re-querying state.
    - 409 (no body field) — job is in a terminal non-cancellable status
      (``completed`` or ``failed``); current_status returned in the
      HTTPException detail so the client can guide the operator.

    ``status_before`` captures the row's status at the moment of the
    UPDATE attempt. For ``was_already_cancelled=True`` it equals
    ``'cancelled'``; for the active→cancelled flip it carries the prior
    status (operator-debugging signal — useful when the cancel races
    against an ``/execute/all`` SSE).
    """
    id: str
    cancelled: bool
    was_already_cancelled: bool
    status_before: str
    status_after: str


class CancelJobInput(BaseModel):
    """§17.2207 — optional body of POST /jobs/{job_id}/cancel: why the job is
    cancelled and, when another job replaces it, which one. Both land on the job
    (``jobs.status_reason`` / ``jobs.superseded_by``) and in its ``job_events``
    history. No body (or ``{}``) records the operator cancel as the reason."""
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=1000)
    superseded_by: UUID | None = None


# §17.145 — Spec confirmation gate (engineering-design pipeline).

class SpecRead(BaseModel):
    """Serializable view of a row from the ``specs`` table. Used by
    the /specs/* endpoints and by any caller that needs to hand a
    confirmation state to a client."""
    id: UUID
    job_id: UUID | None = None
    schema_version: str
    spec_json: dict[str, Any]
    spec_sha256: str
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    created_at: datetime


class SpecPendingListResponse(BaseModel):
    """Response for GET /specs/pending — list of specs awaiting
    operator confirmation."""
    pending: list[SpecRead]
    count: int


# §17.146 — Topology-selection stage (first reasoning step in the
# engineering-design pipeline).

class TopologyCandidateRead(BaseModel):
    """One LLM-proposed topology, with citations into the RAG
    retrieval set. ``citations`` are entry_ids the wrapper has already
    validated against the retrieval set — a response carrying this
    type is guaranteed not to contain hallucinated citations."""
    name: str
    description: str
    rationale: str
    citations: list[str]


class TopologySelectionRead(BaseModel):
    """Response for POST /specs/{spec_id}/topology-select. Carries
    both the candidates and the retrieval-audit columns so a client
    can render the citations as live links into the corpus."""
    id: UUID
    spec_id: UUID
    candidates: list[TopologyCandidateRead]
    rag_chunk_ids: list[str]
    rag_query: str
    rag_domain: str | None = None
    model_used: str
    created_at: datetime


# §17.147 — Device-sizing stage (first closed-loop stage of the
# engineering-design pipeline).

class DeviceSizingRead(BaseModel):
    """Response for POST /topology-selections/{id}/size when
    ``design.kind == 'analog_circuit'``. Returns the persisted
    device_sizings row whether or not the loop converged —
    ``converged`` is the outcome flag, ``errors`` carries the loop's
    diagnostic. The wider pipeline accepts a sizing as ready only
    when ``converged == True``."""
    id: UUID
    kind: Literal["analog"] = "analog"
    spec_id: UUID
    topology_selection_id: UUID
    candidate_idx: int
    converged: bool
    iterations: int
    final_params: dict[str, str]
    final_netlist: str
    final_measurements: dict[str, float]
    sim_run_ids: list[UUID]
    model_used: str
    errors: list[str]
    created_at: datetime


class DigitalSizingRead(BaseModel):
    """§17.152 — Response for POST /topology-selections/{id}/size
    when ``design.kind == 'digital_logic'``. Mirror of
    ``DeviceSizingRead`` with ``final_sv_source`` + ``top_module``
    instead of ``final_netlist``. The ``kind`` discriminator field
    lets clients distinguish the two response shapes without parsing
    the ``id`` table provenance."""
    id: UUID
    kind: Literal["digital"] = "digital"
    spec_id: UUID
    topology_selection_id: UUID
    candidate_idx: int
    converged: bool
    iterations: int
    final_params: dict[str, str]
    final_sv_source: str
    top_module: str
    final_measurements: dict[str, float]
    sim_run_ids: list[UUID]
    model_used: str
    errors: list[str]
    created_at: datetime


# §17.148 — Terminal report stage (regenerable-from-artifacts).

class ReportConstraintRead(BaseModel):
    id: str
    kind: str
    description: str
    target: float | None = None
    min: float | None = None
    max: float | None = None
    tolerance_pct: float | None = None
    unit: str
    criticality: str
    measured: float | None = None
    status: str  # ok | out_of_tolerance | violated_min | violated_max | not_measured | skipped


class ReportCitationRead(BaseModel):
    entry_id: str
    title: str = ""
    snippet: str = ""
    source_url: str = ""
    available: bool = False


class ReportSimRunRead(BaseModel):
    sim_run_id: UUID
    iteration: int
    tool: str
    tool_version: str
    exit_code: int
    timed_out: bool
    duration_ms: int
    measurements: dict[str, float]
    verdict: str | None = None


# §17.151 — design_circuit job type (orchestrator front door).

class DesignCreateInput(BaseModel):
    """POST /design body. ``brief`` is the natural-language design
    intent. Optional ``model_role`` lets operators override the
    extractor model (e.g. for offline-only deployments)."""
    brief: str = Field(..., min_length=1, max_length=10000)
    model_role: str | None = None


class DesignAmbiguityRead(BaseModel):
    field: str
    reason: str
    question: str


class DesignCreateResponse(BaseModel):
    """POST /design response. Exactly one of the three result groups
    is non-empty: success (``job_id`` + ``spec_id``), ambiguity
    (``ambiguities`` populated), or extractor error (``errors``)."""
    job_id: UUID | None = None
    spec_id: UUID | None = None
    ambiguities: list[DesignAmbiguityRead] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    model_used: str = ""


class DesignStateRead(BaseModel):
    """GET /design/{job_id} response — aggregated pipeline state."""
    job_id: UUID
    job_type: str
    status: str
    brief: str
    created_at: datetime
    spec_id: UUID | None = None
    spec_confirmed_at: datetime | None = None
    topology_selection_id: UUID | None = None
    device_sizing_id: UUID | None = None
    device_sizing_converged: bool | None = None
    # §17.416 — formal-verify stage surface (digital designs). NULL until the
    # verify stage has run for this job's topology selection.
    formal_verification_id: UUID | None = None
    formal_verdict: str | None = None


class ReportRead(BaseModel):
    """Structured report — a deterministic projection of the audit
    tables for a single device_sizings OR digital_sizings row. No LLM
    content, no new data beyond what's already attested in the
    underlying rows.

    §17.153: the ``kind`` discriminator (``'analog'`` / ``'digital'``)
    tells clients which source-text field to read. Analog populates
    ``final_netlist`` (SPICE); digital populates ``final_sv_source``
    + ``top_module`` (SystemVerilog). The unused field for each kind
    stays as the empty default."""
    report_schema_version: str
    generated_at: datetime
    sizing_id: UUID
    spec_id: UUID
    topology_selection_id: UUID
    candidate_idx: int
    converged: bool
    iterations: int
    design_name: str
    design_kind: str
    design_description: str
    spec_schema_version: str
    constraints: list[ReportConstraintRead]
    interfaces: list[dict[str, Any]]
    environment: dict[str, Any]
    selected_topology: dict[str, str]
    citations: list[ReportCitationRead]
    final_params: dict[str, str]
    kind: str = "analog"
    final_netlist: str = ""
    final_sv_source: str = ""
    top_module: str = ""
    final_measurements: dict[str, float]
    sim_runs: list[ReportSimRunRead]
    errors: list[str]
    model_used: str
    # §17.416 — formal-verification summary (digital designs that ran the
    # verify stage; defaults for analog / unverified).
    formal_verdict: str | None = None
    formal_converged: bool | None = None
    formal_mode: str = ""
    formal_engine: str = ""
    formal_depth: int | None = None
    formal_depth_reached: int | None = None
    formal_iterations: int | None = None
    formal_properties: str = ""
    # §17.2971 — the DUT the formal check ran on, pinned by its sha256, and whether the delivered design carries it:
    # "identical" (it is the simulated DUT), "resimulated" (the rewrite passed the sizing's testbench) or
    # "not_resimulated" (the verdict does not cover the design)
    formal_dut_sha256: str = ""
    formal_delivery: str = ""


# ---------------------------------------------------------------------------
# §17.203 — system-endpoint response models (AUDIT 3.7)
# ---------------------------------------------------------------------------
#
# /health, /config, /rag/dedup pre-§17.203 returned bare dicts with no
# response_model annotation — OpenAPI inferred a permissive
# ``additionalProperties: true`` schema. SDK consumers got no typed
# access to the documented fields. The models below pin the top-level
# shape; nested dynamic dicts (per-subsystem health blocks, per-config-
# field metadata) keep their permissive shape via ``dict[str, Any]``.
# ``model_config = ConfigDict(extra="allow")`` on the top-level wrappers
# means a future field addition doesn't fail validation against the
# pinned schema — it just isn't typed.


class HealthCheckResponse(BaseModel):
    """Top-level shape for ``GET /health``.

    The ``checks`` dict has one entry per probed subsystem
    (``postgresql``, ``ollama``, ``milvus``, ``redis``, ``reranker``,
    sim sidecars, embedding/verifier/rag/fetch caches, calibration);
    inner shapes are subsystem-specific and documented in the
    ``_check_*`` helpers in ``app/main.py``. ``model_config =
    extra="allow"`` so a future top-level field (e.g. a new aggregate
    summary) doesn't break this schema.
    """
    status: str  # one of "healthy" / "degraded" / "unhealthy"
    checks: dict[str, Any]
    timestamp: str
    auth_enabled: bool
    # §17.446 (Phase B / B5) — advisory conditions that do NOT degrade the
    # top-level status (Redis/cache down, sidecar down, OOM events in window)
    # but that an operator skimming only `status` would otherwise miss. Empty
    # list = nothing notable. Never affects the healthy/degraded/unhealthy gate.
    warnings: list[str] = Field(default_factory=list)
    # §17.2940 — "full" for a caller with a valid X-API-Key; "liveness" (empty ``checks`` and ``warnings``) without.
    detail: Literal["full", "liveness"] = "full"
    # §17.3060 — the full (keyed) body also carries ``engine``: {"version", "commit", "dirty"} of the running build
    # (app.version.engine_identity). Left undeclared ON PURPOSE (it rides ``extra="allow"``): a declared optional
    # field would serialize as ``"engine": null`` into the key-less liveness body.

    model_config = ConfigDict(extra="allow")


class ConfigFieldEntry(BaseModel):
    """One row of ``GET /config``'s ``fields`` list."""
    name: str
    value: Any
    type: str
    default: Any
    is_default: bool
    description: str = ""


class ConfigResponse(BaseModel):
    """Top-level shape for ``GET /config``."""
    fields: list[ConfigFieldEntry]
    redacted: list[str]
    count: int

    model_config = ConfigDict(extra="allow")


class DedupLogEntry(BaseModel):
    """One row of ``GET /rag/dedup``'s ``entries`` list."""
    id: Any  # UUID — may serialize as str or UUID depending on driver
    new_content_hash: str
    existing_entry_id: str
    similarity_score: float
    action_taken: str
    created_at: Any  # datetime — orchestrator may serialize as ISO str

    model_config = ConfigDict(extra="allow")


class DedupLogResponse(BaseModel):
    """Top-level shape for ``GET /rag/dedup``."""
    total: int
    limit: int
    offset: int
    entries: list[DedupLogEntry]

    model_config = ConfigDict(extra="allow")
