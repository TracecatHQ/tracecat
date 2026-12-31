"""Domain types for LLM usage and cost accounting."""

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Self, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.identifiers import OrganizationID, WorkspaceID


@dataclass(frozen=True, slots=True)
class LLMUsage:
    """Tokens of one LLM call.

    ``input_tokens`` excludes cache reads and writes, so the four primary
    counts are disjoint. ``reasoning_tokens`` is a subset of ``output_tokens``
    (``0 <= reasoning_tokens <= output_tokens``) used only when pricing entries
    with a separate ``output_cost_per_reasoning_token`` rate; ``output_tokens``
    retains the full completion count so token sums stay unchanged.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0

    def __post_init__(self) -> None:
        clamped = min(max(self.reasoning_tokens, 0), max(self.output_tokens, 0))
        if clamped != self.reasoning_tokens:
            object.__setattr__(self, "reasoning_tokens", clamped)

    @property
    def is_empty(self) -> bool:
        """Whether the call reported no tokens."""
        return self == LLMUsage()

    @property
    def total_input_tokens(self) -> int:
        """Total prompt tokens including cache reads and writes."""
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


@dataclass(frozen=True, slots=True)
class LLMUsageAttribution:
    """Agent session, and its tenant, that LLM call usage is recorded against.

    The optional fields say who and what made the call; each writer fills
    them from its own context and leaves what it cannot know as None.
    """

    session_id: uuid.UUID
    workspace_id: WorkspaceID
    organization_id: OrganizationID
    run_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    agent_preset_id: uuid.UUID | None = None
    agent_preset_version_id: uuid.UUID | None = None
    entity_type: str | None = None
    entity_id: uuid.UUID | None = None
    root_session_id: uuid.UUID | None = None
    root_preset_id: uuid.UUID | None = None


class LLMUsageClaim(BaseModel):
    """Who and what a token's LLM calls are recorded against in the usage ledger.

    Every field is optional, so tokens minted by a previous release still verify.
    """

    model_config = ConfigDict(extra="ignore")

    run_id: uuid.UUID | None = Field(default=None)
    user_id: uuid.UUID | None = Field(default=None)
    agent_preset_id: uuid.UUID | None = Field(default=None)
    agent_preset_version_id: uuid.UUID | None = Field(default=None)
    entity_type: str | None = Field(default=None)
    entity_id: uuid.UUID | None = Field(default=None)
    root_session_id: uuid.UUID | None = Field(default=None)
    root_preset_id: uuid.UUID | None = Field(default=None)

    def attribution(
        self,
        *,
        session_id: uuid.UUID,
        workspace_id: WorkspaceID,
        organization_id: OrganizationID,
    ) -> LLMUsageAttribution:
        """The ledger attribution of this token's calls in one session."""
        return LLMUsageAttribution(
            session_id=session_id,
            workspace_id=workspace_id,
            organization_id=organization_id,
            run_id=self.run_id,
            user_id=self.user_id,
            agent_preset_id=self.agent_preset_id,
            agent_preset_version_id=self.agent_preset_version_id,
            entity_type=self.entity_type,
            entity_id=self.entity_id,
            root_session_id=self.root_session_id,
            root_preset_id=self.root_preset_id,
        )


@dataclass(frozen=True, slots=True)
class LLMCallTarget:
    """The model one LLM call went to.

    ``subagent_preset`` names a subagent's preset; the call is then recorded
    against it instead of the attribution's preset.
    """

    model_provider: str
    model_name: str
    catalog_id: uuid.UUID | None = None
    subagent_preset: AgentPresetVersionRef | None = None
    credential_id: uuid.UUID | None = None


class LLMUsageRoute(TypedDict):
    """Route-dependent fields of an LLM call's usage, stashed for its success log."""

    provider: str
    catalog_id: str | None
    model_name: str
    # A subagent route's AgentPresetVersionRef in JSON form.
    agent_preset: dict[str, Any] | None
    credential_id: str | None
    call_id: str
    created_at: str


@dataclass(frozen=True, slots=True)
class BudgetEstimate:
    """The most one call may cost: input estimate plus its maximum output."""

    usd: Decimal
    tokens: int


@dataclass(frozen=True, slots=True)
class BudgetCall:
    """One LLM call, keyed by its ledger ``call_id``, and the scopes it is charged to."""

    organization_id: OrganizationID
    workspace_id: WorkspaceID
    session_id: uuid.UUID
    root_session_id: uuid.UUID | None
    root_preset_id: uuid.UUID | None
    credential_id: uuid.UUID | None
    call_id: uuid.UUID
    created_at: datetime

    @property
    def tenant_key(self) -> str:
        return f"{self.organization_id}:{self.workspace_id}"

    @classmethod
    def for_attribution(
        cls,
        attribution: LLMUsageAttribution,
        *,
        credential_id: uuid.UUID | None,
        call_id: uuid.UUID,
        created_at: datetime,
    ) -> Self:
        """Charge the ledger's root session and preset; the DB resolves missing ones."""
        root_session_id = attribution.root_session_id
        root_preset_id = attribution.root_preset_id
        if root_session_id is None:
            root_preset_id = None
        elif root_session_id == attribution.session_id:
            root_preset_id = root_preset_id or attribution.agent_preset_id
        return cls(
            organization_id=attribution.organization_id,
            workspace_id=attribution.workspace_id,
            session_id=attribution.session_id,
            root_session_id=root_session_id,
            root_preset_id=root_preset_id,
            credential_id=credential_id,
            call_id=call_id,
            created_at=created_at,
        )
