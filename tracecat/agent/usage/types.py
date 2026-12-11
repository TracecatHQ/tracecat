"""Domain types for LLM usage and cost accounting."""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.usage.enums import AgentBudgetPeriod, AgentBudgetScope
from tracecat.identifiers import OrganizationID, WorkspaceID


@dataclass(frozen=True, slots=True)
class LLMUsage:
    """Tokens of one LLM call.

    ``input_tokens`` excludes cache reads and writes, so the four counts are
    disjoint and each is billed at its own rate.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        """Total tokens across all four disjoint categories."""
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )

    @property
    def is_empty(self) -> bool:
        """Whether the call reported no tokens."""
        return self == LLMUsage()


class TokenRates(BaseModel):
    """USD per token for each usage kind, cache fallbacks already applied."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_cost_per_token: float = Field(ge=0)
    output_cost_per_token: float = Field(ge=0)
    cache_read_input_token_cost: float = Field(ge=0)
    cache_creation_input_token_cost: float = Field(ge=0)

    def cost_of(self, usage: LLMUsage) -> Decimal:
        """Price one call's tokens."""
        return (
            usage.input_tokens * Decimal(str(self.input_cost_per_token))
            + usage.output_tokens * Decimal(str(self.output_cost_per_token))
            + usage.cache_read_tokens * Decimal(str(self.cache_read_input_token_cost))
            + usage.cache_write_tokens
            * Decimal(str(self.cache_creation_input_token_cost))
        )


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """How one model's calls are priced."""

    model_provider: str
    rates: TokenRates | None

    @property
    def is_priced(self) -> bool:
        """Whether calls can be priced at all."""
        return self.rates is not None

    def cost_of(self, usage: LLMUsage) -> Decimal | None:
        """Price one call's tokens at its rates, or None when unpriced."""
        return self.rates.cost_of(usage) if self.rates is not None else None


@dataclass(frozen=True, slots=True)
class ResolvedScopeBudget:
    """An active budget scope with its durable spend read from Postgres."""

    scope_type: AgentBudgetScope
    scope_id: uuid.UUID
    period: AgentBudgetPeriod
    cap_usd: Decimal | None
    cap_tokens: int | None
    spent_usd: Decimal = Decimal(0)
    spent_tokens: int = 0
    period_start: date | None = None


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
    credential_id: uuid.UUID | None = None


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
    credential_id: uuid.UUID | None = Field(default=None)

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
            credential_id=self.credential_id,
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
    credential_id: NotRequired[str | None]
