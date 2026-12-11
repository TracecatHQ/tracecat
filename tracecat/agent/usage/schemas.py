"""API schemas for agent LLM budgets and usage visibility."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Self
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from tracecat.agent.usage.enums import AgentBudgetPeriod, AgentBudgetScope


class UnpricedModelWarning(BaseModel):
    """A catalog model that lacks pricing rates and will fail closed under USD caps."""

    catalog_id: UUID
    model_provider: str
    model_name: str


class AgentBudgetUpsert(BaseModel):
    """Create or update a budget cap for one scope and period."""

    scope_type: AgentBudgetScope
    scope_id: UUID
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
    by_model: list[AgentUsageModelBreakdown] = Field(default_factory=list)


class WorkspaceAgentUsageRead(BaseModel):
    """Workspace LLM usage summary and breakdowns."""

    organization_id: UUID
    workspace_id: UUID
    period: AgentBudgetPeriod
    period_start: date | None = Field(default=None)
    observed_at: datetime
    totals: AgentUsageTotals
    budgets: list[AgentBudgetRead] = Field(default_factory=list)
    by_credential: list[AgentUsageScopeBreakdown] = Field(default_factory=list)
    by_preset: list[AgentUsageScopeBreakdown] = Field(default_factory=list)
    by_model: list[AgentUsageModelBreakdown] = Field(default_factory=list)


class SessionAgentUsageRead(BaseModel):
    """Session LLM usage totals including spawned subagents."""

    session_id: UUID
    workspace_id: UUID
    observed_at: datetime
    totals: AgentUsageTotals
    own_totals: AgentUsageTotals
    subagent_totals: AgentUsageTotals
    budgets: list[AgentBudgetRead] = Field(default_factory=list)
    by_model: list[AgentUsageModelBreakdown] = Field(default_factory=list)
