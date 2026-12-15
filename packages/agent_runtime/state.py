"""Small, versioned checkpoint state; large payloads stay in object storage."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

AGENT_STATE_VERSION = "agent-state.v0.1"


class StrictStateModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=True)


class CapabilitySnapshot(StrictStateModel):
    available_tools: list[str] = Field(default_factory=list)
    network_allowed: bool = False
    max_model_calls: NonNegativeInt = 0


class AnalysisPlan(StrictStateModel):
    goal: str
    steps: list[str] = Field(default_factory=list)
    deadline_seconds: NonNegativeInt
    tools: list[str] = Field(default_factory=list)
    policy_notes: list[str] = Field(default_factory=list)
    prompt_version: str = "planner.v0.1"


class ValidationIssue(StrictStateModel):
    code: str
    message: str
    source_ref: str | None = None


class RetryBudget(StrictStateModel):
    remaining_tool_retries: NonNegativeInt
    remaining_model_retries: NonNegativeInt


class GateSummary(StrictStateModel):
    """What the publication gate actually decided, or ``None`` when it never ran.

    This is deliberately a summary rather than the full verdict: the checkpoint
    stores state, and the per-issue detail already lives in the report.  The
    field exists so a checkpoint can answer "was this report gated?" without
    re-running the gate — before this, a run that never consulted the gate looked
    exactly like one that passed it.
    """

    publishable: bool
    checked_claims: NonNegativeInt
    issue_count: NonNegativeInt
    issue_codes: list[str] = Field(default_factory=list)


class AgentState(StrictStateModel):
    schema_version: Literal["agent-state.v0.1"] = AGENT_STATE_VERSION
    run_id: UUID
    job_id: UUID
    user_goal: str
    mode: Literal["image", "video", "structured"]
    asset_ids: list[UUID] = Field(default_factory=list)
    capabilities: CapabilitySnapshot
    plan: AnalysisPlan | None = None
    retrieved_chunk_ids: list[UUID] = Field(default_factory=list)
    observation_ids: list[UUID] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    artifact_ids: list[UUID] = Field(default_factory=list)
    validation_errors: list[ValidationIssue] = Field(default_factory=list)
    retry_budget: RetryBudget
    requires_review: bool = False
    final_status: str | None = None
    graph_version: str = "classroom-agent.v0.1"
    current_node: str = "initialize"
    #: Where to continue after a human review approves or modifies the run.
    #: Set when the graph branches into ``create_review_items``, because at that
    #: point ``current_node`` is the review node itself and resuming from it would
    #: re-create the review item forever.  Keeping the target in the state means
    #: the resume point travels with the checkpoint instead of being hard-coded in
    #: the caller.
    resume_node: str | None = None
    completed_nodes: list[str] = Field(default_factory=list)
    trace: list[str] = Field(default_factory=list)
    checkpoint_id: str | None = None
    model_calls: int = 0
    tool_calls: int = 0
    repair_rounds: int = 0
    #: ``None`` means "the gate did not run for this run".  Do not default this to a
    #: passing summary: an ungated report must be distinguishable from a gated one.
    gate: GateSummary | None = None
