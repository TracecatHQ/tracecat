"""Domain types for LLM usage and cost accounting."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.usage.enums import AgentBudgetScope
from tracecat.identifiers import OrganizationID, WorkspaceID

type CapUnit = Literal["usd", "tokens"]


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

    @property
    def total_input_tokens(self) -> int:
        """Total prompt tokens including cache reads and writes."""
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


class TokenRates(BaseModel):
    """USD per token for each usage kind, cache fallbacks already applied."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_cost_per_token: float = Field(ge=0)
    output_cost_per_token: float = Field(ge=0)
    cache_read_input_token_cost: float = Field(ge=0)
    cache_creation_input_token_cost: float = Field(ge=0)
    output_cost_per_reasoning_token: float | None = Field(default=None, ge=0)
    long_context_threshold: int | None = Field(default=None, gt=0)
    long_context_rates: TokenRates | None = Field(default=None)

    def cost_of(self, usage: LLMUsage) -> Decimal:
        """Price one call's tokens."""
        active = (
            self.long_context_rates
            if self.long_context_threshold is not None
            and self.long_context_rates is not None
            and usage.total_input_tokens > self.long_context_threshold
            else self
        )
        input_rate = Decimal(str(active.input_cost_per_token))
        output_rate = Decimal(str(active.output_cost_per_token))
        reasoning_rate = (
            Decimal(str(active.output_cost_per_reasoning_token))
            if active.output_cost_per_reasoning_token is not None
            else output_rate
        )
        cache_read_rate = Decimal(str(active.cache_read_input_token_cost))
        cache_write_rate = Decimal(str(active.cache_creation_input_token_cost))
        ordinary_output_tokens = usage.output_tokens - usage.reasoning_tokens
        return (
            usage.input_tokens * input_rate
            + ordinary_output_tokens * output_rate
            + usage.reasoning_tokens * reasoning_rate
            + usage.cache_read_tokens * cache_read_rate
            + usage.cache_write_tokens * cache_write_rate
        )


TokenRates.model_rebuild()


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
class BudgetCap:
    """One active USD or token cap with its durable spend read from Postgres."""

    unit: CapUnit
    cap: Decimal
    spent: Decimal = Decimal(0)
    credential_id: uuid.UUID | None = None
    """Named provider key this cap covers; None for run-wide scopes."""


@dataclass(frozen=True, slots=True)
class BudgetScopes:
    """Every budget and counter scope covering one LLM call or agent run."""

    organization_id: OrganizationID
    workspace_id: WorkspaceID
    root_session_id: uuid.UUID | None = None
    root_preset_id: uuid.UUID | None = None
    credential_id: uuid.UUID | None = None

    @classmethod
    def resolve(
        cls,
        *,
        organization_id: OrganizationID,
        workspace_id: WorkspaceID,
        session_id: uuid.UUID | None,
        root_session_id: uuid.UUID | None = None,
        agent_preset_id: uuid.UUID | None = None,
        root_preset_id: uuid.UUID | None = None,
        credential_id: uuid.UUID | None = None,
    ) -> BudgetScopes:
        """Resolve covering scopes, keeping child sessions on their root session/preset."""
        effective_root_session = root_session_id or session_id
        is_child = (
            root_session_id is not None
            and session_id is not None
            and root_session_id != session_id
        )
        effective_root_preset = (
            root_preset_id if is_child else (root_preset_id or agent_preset_id)
        )
        return cls(
            organization_id=organization_id,
            workspace_id=workspace_id,
            root_session_id=effective_root_session,
            root_preset_id=effective_root_preset,
            credential_id=credential_id,
        )

    @classmethod
    def from_source(
        cls,
        source: LLMUsageAttribution | LLMUsageClaim,
        *,
        organization_id: OrganizationID | None = None,
        workspace_id: WorkspaceID | None = None,
        session_id: uuid.UUID | None = None,
        credential_id: uuid.UUID | None = None,
    ) -> BudgetScopes:
        """Build covering scopes from a ledger attribution or gateway token claim."""
        if isinstance(source, LLMUsageAttribution):
            org_id = source.organization_id
            ws_id = source.workspace_id
            sess_id: uuid.UUID | None = source.session_id
        else:
            if organization_id is None or workspace_id is None:
                raise ValueError(
                    "organization_id and workspace_id are required for LLMUsageClaim"
                )
            org_id = organization_id
            ws_id = workspace_id
            sess_id = session_id
        return cls.resolve(
            organization_id=org_id,
            workspace_id=ws_id,
            session_id=sess_id,
            root_session_id=source.root_session_id,
            agent_preset_id=source.agent_preset_id,
            root_preset_id=source.root_preset_id,
            credential_id=credential_id,
        )

    def scope_keys(self) -> list[tuple[AgentBudgetScope, uuid.UUID]]:
        """Return covering ``(scope_type, scope_id)`` pairs for budget lookup."""
        entries: list[tuple[AgentBudgetScope, uuid.UUID]] = [
            (AgentBudgetScope.ORGANIZATION, self.organization_id),
            (AgentBudgetScope.WORKSPACE, self.workspace_id),
        ]
        if self.root_session_id is not None:
            entries.append((AgentBudgetScope.SESSION, self.root_session_id))
        if self.root_preset_id is not None:
            entries.append((AgentBudgetScope.AGENT_PRESET, self.root_preset_id))
        if self.credential_id is not None:
            entries.append((AgentBudgetScope.CREDENTIAL, self.credential_id))
        return entries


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
    credential_id: NotRequired[str | None]
    call_id: str
    created_at: str
