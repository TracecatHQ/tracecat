"""Read org, workspace, and session LLM usage from counters and the ledger."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import func, or_, select

from tracecat.agent.usage.budget_service import AgentBudgetService
from tracecat.agent.usage.counters import current_utc_month
from tracecat.agent.usage.enums import AgentBudgetPeriod, AgentBudgetScope
from tracecat.agent.usage.rls import org_rls_read_scope
from tracecat.agent.usage.schemas import (
    AgentUsageModelBreakdown,
    AgentUsageScopeBreakdown,
    AgentUsageTotals,
    OrganizationAgentUsageRead,
    SessionAgentUsageRead,
    WorkspaceAgentUsageRead,
)
from tracecat.authz.controls import check_scopes
from tracecat.db.models import (
    AgentPreset,
    AgentProviderKey,
    AgentSession,
    AgentSessionUsage,
    AgentUsageCounter,
    AgentUsageEvent,
    Workspace,
)
from tracecat.exceptions import TracecatNotFoundError
from tracecat.service import BaseOrgService

_USAGE_SUM_FIELDS: tuple[tuple[str, int | Decimal], ...] = (
    ("input_tokens", 0),
    ("output_tokens", 0),
    ("cache_read_tokens", 0),
    ("cache_write_tokens", 0),
    ("cost_usd", Decimal(0)),
)
_TOTAL_FIELD_NAMES: tuple[str, ...] = (
    *(field for field, _ in _USAGE_SUM_FIELDS),
    "call_count",
    "unpriced_call_count",
)


def _month_bounds(month_start: date) -> tuple[datetime, datetime]:
    """Return half-open UTC timestamps ``[start, next_month_start)`` for a month."""
    start = datetime(month_start.year, month_start.month, 1, tzinfo=UTC)
    if month_start.month == 12:
        end = datetime(month_start.year + 1, 1, 1, tzinfo=UTC)
    else:
        end = datetime(month_start.year, month_start.month + 1, 1, tzinfo=UTC)
    return start, end


def _sum_columns(
    model: type[AgentUsageCounter] | type[AgentUsageEvent],
) -> tuple[sa.Label[Any], ...]:
    """Labelled 7-column totals aggregation for counter or ledger tables."""
    cols = model.__table__.c
    if model is AgentUsageCounter:
        calls: sa.ColumnElement[Any] = func.coalesce(
            func.sum(AgentUsageCounter.call_count), 0
        )
        unpriced: sa.ColumnElement[Any] = func.coalesce(
            func.sum(AgentUsageCounter.unpriced_call_count), 0
        )
    else:
        calls = func.count()
        unpriced = func.coalesce(
            func.sum(sa.case((AgentUsageEvent.cost_usd.is_(None), 1), else_=0)), 0
        )
    return (
        *(
            func.coalesce(func.sum(cols[field]), default).label(field)
            for field, default in _USAGE_SUM_FIELDS
        ),
        calls.label("call_count"),
        unpriced.label("unpriced_call_count"),
    )


def _totals_from_tuple(values: Sequence[object]) -> AgentUsageTotals:
    return AgentUsageTotals.model_validate(
        dict(zip(_TOTAL_FIELD_NAMES, values, strict=True))
    )


class AgentUsageReportingService(BaseOrgService):
    """Polling read service for org, workspace, and session LLM usage."""

    service_name = "agent_usage_reporting"

    async def _resolve_period_start(
        self, period: AgentBudgetPeriod, month: date | None
    ) -> date | None:
        if period is AgentBudgetPeriod.CUMULATIVE:
            return None
        if month is not None:
            return date(month.year, month.month, 1)
        return await current_utc_month(self.session)

    async def _read_counter_totals(
        self,
        *,
        scope_type: AgentBudgetScope,
        scope_id: UUID,
        period_start: date | None,
    ) -> AgentUsageTotals:
        conditions = [
            AgentUsageCounter.organization_id == self.organization_id,
            AgentUsageCounter.scope_type == scope_type.value,
            AgentUsageCounter.scope_id == scope_id,
        ]
        if period_start is not None:
            conditions.append(AgentUsageCounter.period_start == period_start)
        row = (
            (
                await self.session.execute(
                    select(*_sum_columns(AgentUsageCounter)).where(*conditions)
                )
            )
            .tuples()
            .one()
        )
        return _totals_from_tuple(row)

    async def _credential_names(self, ids: Sequence[UUID]) -> dict[UUID, str]:
        """Resolve human-readable names for a batch of named provider keys."""
        if not ids:
            return {}
        name_rows = (
            (
                await self.session.execute(
                    select(AgentProviderKey.id, AgentProviderKey.name).where(
                        AgentProviderKey.id.in_(ids),
                        AgentProviderKey.organization_id == self.organization_id,
                    )
                )
            )
            .tuples()
            .all()
        )
        return dict(name_rows)

    async def _read_counter_breakdown(
        self,
        *,
        scope_type: AgentBudgetScope,
        period_start: date | None,
        workspace_id: UUID | None = None,
    ) -> list[AgentUsageScopeBreakdown]:
        conditions = [
            AgentUsageCounter.organization_id == self.organization_id,
            AgentUsageCounter.scope_type == scope_type.value,
        ]
        if period_start is not None:
            conditions.append(AgentUsageCounter.period_start == period_start)
        if workspace_id is not None:
            conditions.append(AgentUsageCounter.workspace_id == workspace_id)

        sum_cols = _sum_columns(AgentUsageCounter)
        rows = (
            (
                await self.session.execute(
                    select(AgentUsageCounter.scope_id, *sum_cols)
                    .where(*conditions)
                    .group_by(AgentUsageCounter.scope_id)
                    .order_by(sum_cols[4].desc(), AgentUsageCounter.scope_id.asc())
                )
            )
            .tuples()
            .all()
        )
        if not rows:
            return []

        ids = [row[0] for row in rows]
        names: dict[UUID, str] = {}
        if scope_type is AgentBudgetScope.WORKSPACE:
            name_rows = (
                (
                    await self.session.execute(
                        select(Workspace.id, Workspace.name).where(
                            Workspace.id.in_(ids),
                            Workspace.organization_id == self.organization_id,
                        )
                    )
                )
                .tuples()
                .all()
            )
            names = dict(name_rows)
        elif scope_type is AgentBudgetScope.CREDENTIAL:
            names = await self._credential_names(ids)
        elif scope_type is AgentBudgetScope.AGENT_PRESET:
            preset_conds = [
                AgentPreset.id.in_(ids),
                Workspace.organization_id == self.organization_id,
            ]
            if workspace_id is not None:
                preset_conds.append(AgentPreset.workspace_id == workspace_id)
            async with org_rls_read_scope(self.session, self.role):
                name_rows = (
                    (
                        await self.session.execute(
                            select(AgentPreset.id, AgentPreset.name)
                            .join(Workspace, Workspace.id == AgentPreset.workspace_id)
                            .where(*preset_conds)
                        )
                    )
                    .tuples()
                    .all()
                )
            names = dict(name_rows)

        return [
            AgentUsageScopeBreakdown(
                scope_id=row[0],
                name=names.get(row[0]),
                totals=_totals_from_tuple(row[1:]),
            )
            for row in rows
        ]

    async def _descendant_session_ids(
        self, *, workspace_id: UUID, root_session_id: UUID
    ) -> list[UUID]:
        """Return every descendant session spawned under ``root_session_id``."""
        base = (
            select(AgentSession.id)
            .where(
                AgentSession.workspace_id == workspace_id,
                AgentSession.spawned_by_session_id == root_session_id,
            )
            .cte(name="descendants", recursive=True)
        )
        descendants = base.union_all(
            select(AgentSession.id).where(
                AgentSession.workspace_id == workspace_id,
                AgentSession.spawned_by_session_id == base.c.id,
            )
        )
        return list((await self.session.scalars(select(descendants.c.id))).all())

    async def _read_ledger_breakdown(
        self,
        group_cols: Sequence[Any],
        *,
        period_start: date | None,
        workspace_id: UUID | None = None,
        extra_conditions: Sequence[Any] = (),
        order_by_cols: Sequence[Any] = (),
    ) -> list[tuple[Any, ...]]:
        """Aggregate retained ``agent_usage_event`` rows grouped by ``group_cols``."""
        conditions: list[Any] = [
            AgentUsageEvent.organization_id == self.organization_id,
            *extra_conditions,
        ]
        if workspace_id is not None:
            conditions.append(AgentUsageEvent.workspace_id == workspace_id)
        if period_start is not None:
            start_ts, end_ts = _month_bounds(period_start)
            conditions.append(AgentUsageEvent.created_at >= start_ts)
            conditions.append(AgentUsageEvent.created_at < end_ts)
        sum_cols = _sum_columns(AgentUsageEvent)
        return list(
            (
                await self.session.execute(
                    select(*group_cols, *sum_cols)
                    .where(*conditions)
                    .group_by(*group_cols)
                    .order_by(sum_cols[4].desc(), *order_by_cols)
                )
            )
            .tuples()
            .all()
        )

    async def _read_model_breakdown(
        self,
        *,
        period_start: date | None,
        workspace_id: UUID | None = None,
        root_session_id: UUID | None = None,
        descendant_session_ids: Sequence[UUID] = (),
    ) -> list[AgentUsageModelBreakdown]:
        """Aggregate per-model usage from retained ``agent_usage_event`` partitions."""
        extra: list[Any] = []
        if root_session_id is not None:
            session_match = [
                AgentUsageEvent.root_session_id == root_session_id,
                AgentUsageEvent.session_id == root_session_id,
            ]
            if descendant_session_ids:
                session_match.append(
                    AgentUsageEvent.session_id.in_(descendant_session_ids)
                )
            extra.append(or_(*session_match))
        rows = await self._read_ledger_breakdown(
            (
                AgentUsageEvent.model_provider,
                AgentUsageEvent.model_name,
                AgentUsageEvent.catalog_id,
            ),
            period_start=period_start,
            workspace_id=workspace_id,
            extra_conditions=extra,
            order_by_cols=(
                AgentUsageEvent.model_provider.asc(),
                AgentUsageEvent.model_name.asc(),
            ),
        )
        return [
            AgentUsageModelBreakdown(
                model_provider=row[0],
                model_name=row[1],
                catalog_id=row[2],
                totals=_totals_from_tuple(row[3:]),
            )
            for row in rows
        ]

    async def _read_workspace_credential_breakdown(
        self,
        *,
        workspace_id: UUID,
        period_start: date | None,
    ) -> list[AgentUsageScopeBreakdown]:
        """Aggregate per-key spend within one workspace from retained ledger rows."""
        rows = await self._read_ledger_breakdown(
            (AgentUsageEvent.credential_id,),
            period_start=period_start,
            workspace_id=workspace_id,
            extra_conditions=(AgentUsageEvent.credential_id.is_not(None),),
            order_by_cols=(AgentUsageEvent.credential_id.asc(),),
        )
        if not rows:
            return []
        names = await self._credential_names([row[0] for row in rows])
        return [
            AgentUsageScopeBreakdown(
                scope_id=row[0],
                name=names.get(row[0]),
                totals=_totals_from_tuple(row[1:]),
            )
            for row in rows
        ]

    async def get_organization_usage(
        self,
        *,
        period: AgentBudgetPeriod = AgentBudgetPeriod.MONTHLY,
        month: date | None = None,
    ) -> OrganizationAgentUsageRead:
        """Read org totals, active org budgets, and breakdowns by workspace, key, preset, and model."""
        check_scopes(self.role, "org:settings:read")
        period_start = await self._resolve_period_start(period, month)
        totals = await self._read_counter_totals(
            scope_type=AgentBudgetScope.ORGANIZATION,
            scope_id=self.organization_id,
            period_start=period_start,
        )
        budget_service = AgentBudgetService(session=self.session, role=self.role)
        budgets = await budget_service.active_budgets_for_scope(
            scope_type=AgentBudgetScope.ORGANIZATION,
            scope_id=self.organization_id,
        )
        by_workspace = await self._read_counter_breakdown(
            scope_type=AgentBudgetScope.WORKSPACE,
            period_start=period_start,
        )
        by_credential = await self._read_counter_breakdown(
            scope_type=AgentBudgetScope.CREDENTIAL,
            period_start=period_start,
        )
        by_preset = await self._read_counter_breakdown(
            scope_type=AgentBudgetScope.AGENT_PRESET,
            period_start=period_start,
        )
        by_model = await self._read_model_breakdown(period_start=period_start)
        return OrganizationAgentUsageRead(
            organization_id=self.organization_id,
            period=period,
            period_start=period_start,
            observed_at=datetime.now(UTC),
            totals=totals,
            budgets=budgets,
            by_workspace=by_workspace,
            by_credential=by_credential,
            by_preset=by_preset,
            by_model=by_model,
        )

    async def get_workspace_usage(
        self,
        workspace_id: UUID,
        *,
        period: AgentBudgetPeriod = AgentBudgetPeriod.MONTHLY,
        month: date | None = None,
    ) -> WorkspaceAgentUsageRead:
        """Read workspace totals, active budgets, and breakdowns by key, preset, and model."""
        check_scopes(self.role, "agent:read", "org:settings:read", require_all=False)
        exists = await self.session.scalar(
            select(Workspace.id).where(
                Workspace.id == workspace_id,
                Workspace.organization_id == self.organization_id,
            )
        )
        if exists is None:
            raise TracecatNotFoundError(f"Workspace {workspace_id} not found")
        period_start = await self._resolve_period_start(period, month)
        totals = await self._read_counter_totals(
            scope_type=AgentBudgetScope.WORKSPACE,
            scope_id=workspace_id,
            period_start=period_start,
        )
        budget_service = AgentBudgetService(session=self.session, role=self.role)
        budgets = await budget_service.active_budgets_for_scope(
            scope_type=AgentBudgetScope.WORKSPACE,
            scope_id=workspace_id,
        )
        by_credential = await self._read_workspace_credential_breakdown(
            workspace_id=workspace_id,
            period_start=period_start,
        )
        by_preset = await self._read_counter_breakdown(
            scope_type=AgentBudgetScope.AGENT_PRESET,
            period_start=period_start,
            workspace_id=workspace_id,
        )
        by_model = await self._read_model_breakdown(
            period_start=period_start,
            workspace_id=workspace_id,
        )
        return WorkspaceAgentUsageRead(
            organization_id=self.organization_id,
            workspace_id=workspace_id,
            period=period,
            period_start=period_start,
            observed_at=datetime.now(UTC),
            totals=totals,
            budgets=budgets,
            by_credential=by_credential,
            by_preset=by_preset,
            by_model=by_model,
        )

    async def get_session_usage(
        self,
        workspace_id: UUID,
        session_id: UUID,
    ) -> SessionAgentUsageRead:
        """Read a session's cumulative LLM usage including all spawned subagents."""
        check_scopes(self.role, "agent:read")
        session_row = (
            (
                await self.session.execute(
                    select(AgentSession.id, AgentSession.spawned_by_session_id)
                    .join(Workspace, Workspace.id == AgentSession.workspace_id)
                    .where(
                        AgentSession.id == session_id,
                        AgentSession.workspace_id == workspace_id,
                        Workspace.organization_id == self.organization_id,
                    )
                )
            )
            .tuples()
            .one_or_none()
        )
        if session_row is None:
            raise TracecatNotFoundError(f"Agent session {session_id} not found")
        is_root = session_row[1] is None

        descendant_ids = await self._descendant_session_ids(
            workspace_id=workspace_id, root_session_id=session_id
        )
        subtree_ids = [session_id, *descendant_ids]

        is_own_usage = AgentSessionUsage.session_id == session_id
        is_child_usage = AgentSessionUsage.session_id != session_id
        session_cols = AgentSessionUsage.__table__.c
        usage_cols = [
            func.coalesce(
                func.sum(session_cols[field]).filter(predicate),
                default,
            )
            for predicate in (is_own_usage, is_child_usage)
            for field, default in _USAGE_SUM_FIELDS
        ]
        usage_row = (
            (
                await self.session.execute(
                    select(*usage_cols).where(
                        AgentSessionUsage.workspace_id == workspace_id,
                        AgentSessionUsage.session_id.in_(subtree_ids),
                    )
                )
            )
            .tuples()
            .one()
        )
        n_fields = len(_USAGE_SUM_FIELDS)

        is_own_event = AgentUsageEvent.session_id == session_id
        is_child_event = AgentUsageEvent.session_id != session_id
        unpriced_event = sa.case((AgentUsageEvent.cost_usd.is_(None), 1), else_=0)
        calls_row = (
            (
                await self.session.execute(
                    select(
                        func.count().filter(is_own_event),
                        func.coalesce(
                            func.sum(unpriced_event).filter(is_own_event),
                            0,
                        ),
                        func.count().filter(is_child_event),
                        func.coalesce(
                            func.sum(unpriced_event).filter(is_child_event),
                            0,
                        ),
                    ).where(
                        AgentUsageEvent.organization_id == self.organization_id,
                        AgentUsageEvent.workspace_id == workspace_id,
                        or_(
                            AgentUsageEvent.session_id.in_(subtree_ids),
                            AgentUsageEvent.root_session_id == session_id,
                        ),
                    )
                )
            )
            .tuples()
            .one()
        )
        own_calls, own_unpriced, child_calls, child_unpriced = (
            int(calls_row[0]),
            int(calls_row[1]),
            int(calls_row[2]),
            int(calls_row[3]),
        )
        own_totals = _totals_from_tuple(
            (*usage_row[:n_fields], own_calls, own_unpriced)
        )
        if is_root:
            totals = await self._read_counter_totals(
                scope_type=AgentBudgetScope.SESSION,
                scope_id=session_id,
                period_start=None,
            )
            subagent_totals = totals.subtract_clamped(
                own_totals,
                call_count=child_calls,
                unpriced_call_count=child_unpriced,
            )
            budgets = await AgentBudgetService(
                session=self.session, role=self.role
            ).active_budgets_for_scope(
                scope_type=AgentBudgetScope.SESSION,
                scope_id=session_id,
                precomputed_spend={
                    (
                        AgentBudgetScope.SESSION.value,
                        session_id,
                        AgentBudgetPeriod.CUMULATIVE.value,
                    ): (totals.cost_usd, totals.total_tokens)
                },
            )
        else:
            subagent_totals = _totals_from_tuple(
                (*usage_row[n_fields:], child_calls, child_unpriced)
            )
            totals = own_totals + subagent_totals
            budgets = []
        by_model = await self._read_model_breakdown(
            period_start=None,
            workspace_id=workspace_id,
            root_session_id=session_id,
            descendant_session_ids=descendant_ids,
        )
        return SessionAgentUsageRead(
            session_id=session_id,
            workspace_id=workspace_id,
            observed_at=datetime.now(UTC),
            totals=totals,
            own_totals=own_totals,
            subagent_totals=subagent_totals,
            budgets=budgets,
            by_model=by_model,
        )
