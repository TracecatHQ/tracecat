"""API schemas for agent LLM usage visibility."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, computed_field

from tracecat.agent.usage.enums import AgentUsagePeriod

_MODEL_BREAKDOWN_DESCRIPTION = (
    "Per-model breakdown aggregated from retained usage ledger partitions; "
    "cumulative queries exclude pruned partitions while totals retain lifetime counts."
)


class AgentUsageTotals(BaseModel):
    """Aggregated token counts, priced spend, and call counts."""

    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    cache_read_tokens: int = Field(default=0)
    cache_write_tokens: int = Field(default=0)
    cost_usd: Decimal = Field(default=Decimal(0))
    call_count: int = Field(default=0)
    unpriced_call_count: int = Field(default=0)

    @computed_field
    @property
    def total_tokens(self) -> int:
        """Input, output, cache read, and cache write tokens combined."""
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )

    def __add__(self, other: AgentUsageTotals) -> AgentUsageTotals:
        return AgentUsageTotals(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            cost_usd=self.cost_usd + other.cost_usd,
            call_count=self.call_count + other.call_count,
            unpriced_call_count=self.unpriced_call_count + other.unpriced_call_count,
        )

    def subtract_clamped(
        self,
        other: AgentUsageTotals,
        *,
        call_count: int,
        unpriced_call_count: int,
    ) -> AgentUsageTotals:
        """Subtract ``other`` token/USD totals (clamped at 0) with explicit call counts."""
        return AgentUsageTotals(
            input_tokens=max(0, self.input_tokens - other.input_tokens),
            output_tokens=max(0, self.output_tokens - other.output_tokens),
            cache_read_tokens=max(0, self.cache_read_tokens - other.cache_read_tokens),
            cache_write_tokens=max(
                0, self.cache_write_tokens - other.cache_write_tokens
            ),
            cost_usd=max(Decimal(0), self.cost_usd - other.cost_usd),
            call_count=call_count,
            unpriced_call_count=unpriced_call_count,
        )


class AgentUsageScopeBreakdown(BaseModel):
    """Usage totals attributed to one workspace, provider key, or preset."""

    scope_id: UUID
    name: str | None = Field(default=None)
    totals: AgentUsageTotals


class AgentUsageModelBreakdown(BaseModel):
    """Usage totals attributed to one model."""

    model_provider: str
    model_name: str
    catalog_id: UUID | None = Field(default=None)
    totals: AgentUsageTotals


class OrganizationAgentUsageRead(BaseModel):
    """Organization LLM usage summary and breakdowns."""

    organization_id: UUID
    period: AgentUsagePeriod
    period_start: date | None = Field(default=None)
    observed_at: datetime
    totals: AgentUsageTotals
    by_workspace: list[AgentUsageScopeBreakdown] = Field(default_factory=list)
    by_credential: list[AgentUsageScopeBreakdown] = Field(default_factory=list)
    by_preset: list[AgentUsageScopeBreakdown] = Field(default_factory=list)
    by_model: list[AgentUsageModelBreakdown] = Field(
        default_factory=list,
        description=_MODEL_BREAKDOWN_DESCRIPTION,
    )


class WorkspaceAgentUsageRead(BaseModel):
    """Workspace LLM usage summary and breakdowns."""

    organization_id: UUID
    workspace_id: UUID
    period: AgentUsagePeriod
    period_start: date | None = Field(default=None)
    observed_at: datetime
    totals: AgentUsageTotals
    by_credential: list[AgentUsageScopeBreakdown] = Field(
        default_factory=list,
        description=(
            "Per-credential breakdown within this workspace aggregated from retained "
            "usage ledger partitions; cumulative queries exclude pruned partitions "
            "while totals retain lifetime counts."
        ),
    )
    by_preset: list[AgentUsageScopeBreakdown] = Field(default_factory=list)
    by_model: list[AgentUsageModelBreakdown] = Field(
        default_factory=list,
        description=_MODEL_BREAKDOWN_DESCRIPTION,
    )


class SessionAgentUsageRead(BaseModel):
    """Session LLM usage totals including spawned subagents."""

    session_id: UUID
    workspace_id: UUID
    observed_at: datetime
    totals: AgentUsageTotals
    own_totals: AgentUsageTotals = Field(
        description=(
            "The session's own calls. Subagents that run inside the session are "
            "split out from retained ledger partitions only; once pruned, their "
            "usage counts here."
        )
    )
    subagent_totals: AgentUsageTotals = Field(
        description=(
            "Spawned child sessions plus subagents that ran inside the session, "
            "the latter from retained ledger partitions only."
        )
    )
    by_model: list[AgentUsageModelBreakdown] = Field(
        default_factory=list,
        description=_MODEL_BREAKDOWN_DESCRIPTION,
    )
