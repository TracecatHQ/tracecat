"""API schemas for agent LLM budgets and usage visibility."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Self
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from tracecat.agent.usage.enums import (
    AgentBudgetAuthorLevel,
    AgentBudgetPeriod,
    AgentBudgetScope,
)

_MODEL_BREAKDOWN_DESCRIPTION = (
    "Per-model breakdown aggregated from retained usage ledger partitions; "
    "cumulative queries exclude pruned partitions while totals retain lifetime counts."
)


class UnpricedModelWarning(BaseModel):
    """A catalog model that lacks pricing rates and will fail closed under USD caps."""

    catalog_id: UUID
    model_provider: str
    model_name: str


class AgentBudgetUpsert(BaseModel):
    """Create or update a budget cap for one scope and period.

    Subagent spend counts against the root session and the root session's preset;
    ``session`` budgets must target a root session, and ``agent_preset`` budgets
    apply to sessions rooted at that preset rather than presets used only as subagents.
    """

    scope_type: AgentBudgetScope = Field(
        description=(
            "Budget scope. Subagent spend counts against the root session and "
            "the root session's preset."
        )
    )
    scope_id: UUID = Field(
        description=(
            "Target resource UUID (organization, workspace, "
            "root agent preset, or root agent session)."
        )
    )
    period: AgentBudgetPeriod = Field(default=AgentBudgetPeriod.MONTHLY)
    cap_usd: Decimal | None = Field(
        default=None, gt=0, max_digits=20, decimal_places=10
    )
    cap_tokens: int | None = Field(default=None, gt=0, le=9_223_372_036_854_775_807)
    enabled: bool = Field(default=True)

    @model_validator(mode="after")
    def _validate_cap_and_period(self) -> Self:
        if self.cap_usd is None and self.cap_tokens is None:
            raise ValueError("At least one of cap_usd or cap_tokens must be set")
        if (
            self.scope_type is AgentBudgetScope.SESSION
            and self.period is not AgentBudgetPeriod.CUMULATIVE
        ):
            raise ValueError("Session budgets must use the cumulative period")
        return self


class AgentBudgetRead(BaseModel):
    """Budget configuration together with current-period spend and headroom."""

    id: UUID
    organization_id: UUID
    workspace_id: UUID | None = Field(default=None)
    scope_type: AgentBudgetScope
    scope_id: UUID
    period: AgentBudgetPeriod
    author_level: AgentBudgetAuthorLevel
    cap_usd: Decimal | None = Field(default=None)
    cap_tokens: int | None = Field(default=None)
    enabled: bool
    spent_usd: Decimal = Field(default=Decimal(0))
    spent_tokens: int = Field(default=0)
    remaining_usd: Decimal | None = Field(default=None)
    remaining_tokens: int | None = Field(default=None)
    created_at: datetime
    updated_at: datetime


class AgentBudgetMutationResponse(BaseModel):
    """Result of creating or updating a budget, including unpriced-model warnings."""

    budget: AgentBudgetRead
    unpriced_models: list[UnpricedModelWarning] = Field(default_factory=list)


class AgentBudgetListResponse(BaseModel):
    """Cursor-paginated list of budgets."""

    items: list[AgentBudgetRead]
    next_cursor: str | None = Field(default=None)
    prev_cursor: str | None = Field(default=None)
    has_more: bool = Field(default=False)
    has_previous: bool = Field(default=False)


class AgentUsageTotals(BaseModel):
    """Aggregated token counts, priced spend, and call counts."""

    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    cache_read_tokens: int = Field(default=0)
    cache_write_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)
    cost_usd: Decimal = Field(default=Decimal(0))
    call_count: int = Field(default=0)
    unpriced_call_count: int = Field(default=0)

    @model_validator(mode="after")
    def _compute_total_tokens(self) -> Self:
        computed = (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )
        if self.total_tokens == 0 and computed > 0:
            self.total_tokens = computed
        return self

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

    scope_id: UUID | None = Field(default=None)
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
    period: AgentBudgetPeriod
    period_start: date | None = Field(default=None)
    observed_at: datetime
    totals: AgentUsageTotals
    budgets: list[AgentBudgetRead] = Field(default_factory=list)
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
    period: AgentBudgetPeriod
    period_start: date | None = Field(default=None)
    observed_at: datetime
    totals: AgentUsageTotals
    budgets: list[AgentBudgetRead] = Field(default_factory=list)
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
    own_totals: AgentUsageTotals
    subagent_totals: AgentUsageTotals
    budgets: list[AgentBudgetRead] = Field(default_factory=list)
    by_model: list[AgentUsageModelBreakdown] = Field(
        default_factory=list,
        description=_MODEL_BREAKDOWN_DESCRIPTION,
    )
