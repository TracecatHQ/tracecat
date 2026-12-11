"""Wire contracts shared with the built-in durable agent workflow."""

import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from temporalio.common import Priority, RetryPolicy

from tracecat.agent.common.stream_types import HarnessType
from tracecat.agent.schemas import RunAgentArgs
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.types import DeferredToolApprovalResult
from tracecat.auth.types import Role
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.triggers.chain import TriggerChain


class AgentWorkflowArgs(BaseModel):
    """Arguments for starting an agent workflow."""

    # Temporal stores the original workflow input in history. Keep stale keys
    # replayable after workflow args evolve, including the removed legacy
    # ``use_workspace_credentials`` flag.
    model_config = ConfigDict(extra="ignore")

    role: Role
    agent_args: RunAgentArgs
    environment: str = Field(
        default=DEFAULT_SECRETS_ENVIRONMENT,
        description="Environment used to resolve secrets for this agent run's tools.",
    )
    # Session metadata
    title: str = Field(default="New Chat", description="Session title")
    entity_type: AgentSessionEntity = Field(
        ..., description="Type of entity this session is associated with"
    )
    entity_id: uuid.UUID = Field(..., description="ID of the associated entity")
    tools: list[str] | None = Field(
        default=None, description="Tools available to the agent"
    )
    agent_preset_id: uuid.UUID | None = Field(
        default=None, description="Agent preset used for this session"
    )
    agent_preset_version_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Pinned preset version used for this workflow run. "
            "If null, the run follows the preset's current version."
        ),
    )
    harness_type: HarnessType | None = Field(
        default=None,
        description="Agent harness type. Reserved for future multi-harness support.",
    )
    continue_existing_session: bool = Field(
        default=False,
        description=("If true, session_id is caller-supplied and must already exist."),
    )
    prompt_run_id: uuid.UUID | None = Field(
        default=None,
        description="The run that first sent a retried prompt; None for a new message.",
    )
    trigger_chain: TriggerChain = Field(
        default_factory=list,
        description=(
            "Triggers that led to this run (from a calling workflow or a "
            "direct trigger start), set on a session the turn creates. "
            "Empty for chat turns."
        ),
    )
    source_wf_exec_id: str | None = Field(
        default=None,
        description=(
            "Execution ID of the calling workflow run, recorded on the session. "
            "None for chat turns."
        ),
    )

    @property
    def provider_key_preset_id(self) -> uuid.UUID | None:
        """The preset whose bound provider keys the run's root agent resolves.

        A preset run uses the session's preset; an inline config carries its own.
        """
        config = self.agent_args.config
        if self.agent_args.preset_slug is not None or config is None:
            return self.agent_preset_id
        # Configs built by an older release, or replayed from one, lack the preset id.
        return config.preset_id or self.agent_preset_id


class WorkflowApprovalSubmission(BaseModel):
    approvals: dict[str, bool | DeferredToolApprovalResult]
    approved_by: uuid.UUID | None = None
    decision_metadata: dict[str, dict[str, Any]] | None = None
    new_stream_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Rotated per-turn Redis stream ID. When set, the workflow sends every "
            "event emitted after approval resumes to this new stream instead of "
            "the stream that ended at the approval pause, which may already have "
            "expired."
        ),
    )


class WorkflowCancelRequest(BaseModel):
    reason: Literal["user_cancel"] = "user_cancel"


class ChildAgentTurn(BaseModel):
    """A prepared turn that its caller starts as a child workflow by type name."""

    backend_id: str
    session_id: uuid.UUID
    run_id: uuid.UUID
    workflow_type: str
    workflow_id: str
    task_queue: str
    priority: Priority
    retry_policy: RetryPolicy
    # The selected backend's own workflow input, kept opaque so the caller's
    # workflow never imports another backend's types. The child decodes it.
    args: Any
