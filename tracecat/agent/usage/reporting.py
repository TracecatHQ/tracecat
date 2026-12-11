"""Read org, workspace, and session LLM usage from counters and the ledger."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import and_, func, or_, select

from tracecat.agent.usage.budget_service import (
    _current_utc_month,
    _load_scope_spend,
    _to_budget_read,
)
from tracecat.agent.usage.enums import AgentBudgetPeriod, AgentBudgetScope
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
    AgentBudget,
    AgentPreset,
    AgentSession,
    AgentSessionUsage,
    AgentUsageCounter,
    AgentUsageEvent,
    Workspace,
)
from tracecat.exceptions import TracecatNotFoundError
from tracecat.service import BaseOrgService


def _month_bounds(month_start: date) -> tuple[datetime, datetime]:
    """Return half-open UTC timestamps ``[start, next_month_start)`` for a month."""
    start = datetime(month_start.year, month_start.month, 1, tzinfo=UTC)
    if month_start.month == 12:
        end = datetime(month_start.year + 1, 1, 1, tzinfo=UTC)
    else:
        end = datetime(month_start.year, month_start.month + 1, 1, tzinfo=UTC)
    return start, end


def _totals_from_values(
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    cost_usd: Decimal,
    call_count: int,
    unpriced_call_count: int,
) -> AgentUsageTotals:
    return AgentUsageTotals(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        total_tokens=(
            input_tokens + output_tokens + cache_read_tokens + cache_write_tokens
        ),
        cost_usd=cost_usd,
        call_count=call_count,
        unpriced_call_count=unpriced_call_count,
    )


def _counter_sum_columns() -> tuple[
    sa.ColumnElement[int],
    sa.ColumnElement[int],
    sa.ColumnElement[int],
    sa.ColumnElement[int],
    sa.ColumnElement[Decimal],
    sa.ColumnElement[int],
    sa.ColumnElement[int],
]:
    return (
        func.coalesce(func.sum(AgentUsageCounter.input_tokens), 0),
        func.coalesce(func.sum(AgentUsageCounter.output_tokens), 0),
        func.coalesce(func.sum(AgentUsageCounter.cache_read_tokens), 0),
        func.coalesce(func.sum(AgentUsageCounter.cache_write_tokens), 0),
        func.coalesce(func.sum(AgentUsageCounter.cost_usd), Decimal(0)),
        func.coalesce(func.sum(AgentUsageCounter.call_count), 0),
        func.coalesce(func.sum(AgentUsageCounter.unpriced_call_count), 0),
    )


def _ledger_sum_columns() -> tuple[
    sa.ColumnElement[int],
    sa.ColumnElement[int],
    sa.ColumnElement[int],
    sa.ColumnElement[int],
    sa.ColumnElement[Decimal | None],
    sa.ColumnElement[int],
    sa.ColumnElement[int],
]:
    return (
        func.coalesce(func.sum(AgentUsageEvent.input_tokens), 0),
        func.coalesce(func.sum(AgentUsageEvent.output_tokens), 0),
        func.coalesce(func.sum(AgentUsageEvent.cache_read_tokens), 0),
        func.coalesce(func.sum(AgentUsageEvent.cache_write_tokens), 0),
        func.coalesce(func.sum(AgentUsageEvent.cost_usd), Decimal(0)),
        func.count(),
        func.coalesce(
            func.sum(sa.case((AgentUsageEvent.cost_usd.is_(None), 1), else_=0)), 0
        ),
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
        return await _current_utc_month(self.session)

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
                    select(*_counter_sum_columns()).where(*conditions)
                )
            )
            .tuples()
            .one()
        )
        in_tok, out_tok, cr_tok, cw_tok, cost, calls, unpriced = row
        return _totals_from_values(
            input_tokens=int(in_tok),
            output_tokens=int(out_tok),
            cache_read_tokens=int(cr_tok),
            cache_write_tokens=int(cw_tok),
            cost_usd=Decimal(cost),
            call_count=int(calls),
            unpriced_call_count=int(unpriced),
        )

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

        sum_cols = _counter_sum_columns()
        cost_sum = sum_cols[4]
        rows = (
            (
                await self.session.execute(
                    select(AgentUsageCounter.scope_id, *sum_cols)
                    .where(*conditions)
                    .group_by(AgentUsageCounter.scope_id)
                    .order_by(cost_sum.desc(), AgentUsageCounter.scope_id.asc())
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
        elif scope_type is AgentBudgetScope.AGENT_PRESET:
            name_rows = (
                (
                    await self.session.execute(
                        select(AgentPreset.id, AgentPreset.name).where(
                            AgentPreset.id.in_(ids)
                        )
                    )
                )
                .tuples()
                .all()
            )
            names = dict(name_rows)

        return [
            AgentUsageScopeBreakdown(
                scope_id=scope_id,
                name=names.get(scope_id),
                totals=_totals_from_values(
                    input_tokens=int(in_tok),
                    output_tokens=int(out_tok),
                    cache_read_tokens=int(cr_tok),
                    cache_write_tokens=int(cw_tok),
                    cost_usd=Decimal(cost or 0),
                    call_count=int(calls),
                    unpriced_call_count=int(unpriced),
                ),
            )
            for scope_id, in_tok, out_tok, cr_tok, cw_tok, cost, calls, unpriced in rows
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

    async def _read_model_breakdown(
        self,
        *,
        period_start: date | None,
        workspace_id: UUID | None = None,
        root_session_id: UUID | None = None,
        descendant_session_ids: Sequence[UUID] = (),
    ) -> list[AgentUsageModelBreakdown]:
        conditions = [AgentUsageEvent.organization_id == self.organization_id]
        if workspace_id is not None:
            conditions.append(AgentUsageEvent.workspace_id == workspace_id)
        if period_start is not None:
            start_ts, end_ts = _month_bounds(period_start)
            conditions.append(AgentUsageEvent.created_at >= start_ts)
            conditions.append(AgentUsageEvent.created_at < end_ts)
        if root_session_id is not None:
            session_match = [
                AgentUsageEvent.root_session_id == root_session_id,
                AgentUsageEvent.session_id == root_session_id,
            ]
            if descendant_session_ids:
                session_match.append(
                    AgentUsageEvent.session_id.in_(descendant_session_ids)
                )
            conditions.append(or_(*session_match))
        sum_cols = _ledger_sum_columns()
        cost_sum = sum_cols[4]
        rows = (
            (
                await self.session.execute(
                    select(
                        AgentUsageEvent.model_provider,
                        AgentUsageEvent.model_name,
                        AgentUsageEvent.catalog_id,
                        *sum_cols,
                    )
                    .where(*conditions)
                    .group_by(
                        AgentUsageEvent.model_provider,
                        AgentUsageEvent.model_name,
                        AgentUsageEvent.catalog_id,
                    )
                    .order_by(
                        cost_sum.desc(),
                        AgentUsageEvent.model_provider.asc(),
                        AgentUsageEvent.model_name.asc(),
                    )
                )
            )
            .tuples()
            .all()
        )
        return [
            AgentUsageModelBreakdown(
                model_provider=provider,
                model_name=model_name,
                catalog_id=catalog_id,
                totals=_totals_from_values(
                    input_tokens=int(in_tok),
                    output_tokens=int(out_tok),
                    cache_read_tokens=int(cr_tok),
                    cache_write_tokens=int(cw_tok),
                    cost_usd=Decimal(cost or 0),
                    call_count=int(calls),
                    unpriced_call_count=int(unpriced),
                ),
            )
            for (
                provider,
                model_name,
                catalog_id,
                in_tok,
                out_tok,
                cr_tok,
                cw_tok,
                cost,
                calls,
                unpriced,
            ) in rows
        ]

    async def _read_workspace_credential_breakdown(
        self,
        *,
        workspace_id: UUID,
        period_start: date | None,
    ) -> list[AgentUsageScopeBreakdown]:
        conditions = [
            AgentUsageEvent.organization_id == self.organization_id,
            AgentUsageEvent.workspace_id == workspace_id,
            AgentUsageEvent.credential_id.is_not(None),
        ]
        if period_start is not None:
            start_ts, end_ts = _month_bounds(period_start)
            conditions.append(AgentUsageEvent.created_at >= start_ts)
            conditions.append(AgentUsageEvent.created_at < end_ts)
        sum_cols = _ledger_sum_columns()
        cost_sum = sum_cols[4]
        rows = (
            (
                await self.session.execute(
                    select(AgentUsageEvent.credential_id, *sum_cols)
                    .where(*conditions)
                    .group_by(AgentUsageEvent.credential_id)
                    .order_by(cost_sum.desc(), AgentUsageEvent.credential_id.asc())
                )
            )
            .tuples()
            .all()
        )
        return [
            AgentUsageScopeBreakdown(
                scope_id=credential_id,
                name=None,
                totals=_totals_from_values(
                    input_tokens=int(in_tok),
                    output_tokens=int(out_tok),
                    cache_read_tokens=int(cr_tok),
                    cache_write_tokens=int(cw_tok),
                    cost_usd=Decimal(cost or 0),
                    call_count=int(calls),
                    unpriced_call_count=int(unpriced),
                ),
            )
            for (
                credential_id,
                in_tok,
                out_tok,
                cr_tok,
                cw_tok,
                cost,
                calls,
                unpriced,
            ) in rows
        ]

    async def _active_budgets_for_scope(
        self, *, scope_type: AgentBudgetScope, scope_id: UUID
    ) -> list:
        rows = list(
            (
                await self.session.scalars(
                    select(AgentBudget)
                    .where(
                        AgentBudget.organization_id == self.organization_id,
                        AgentBudget.scope_type == scope_type.value,
                        AgentBudget.scope_id == scope_id,
                        AgentBudget.enabled.is_(True),
                    )
                    .order_by(AgentBudget.period.asc())
                )
            ).all()
        )
        if not rows:
            return []
        spend = await _load_scope_spend(
            self.session, organization_id=self.organization_id, budgets=rows
        )
        return [
            _to_budget_read(
                row,
                spent_usd=spend.get(
                    (row.scope_type, row.scope_id, row.period), (Decimal(0), 0)
                )[0],
                spent_tokens=spend.get(
                    (row.scope_type, row.scope_id, row.period), (Decimal(0), 0)
                )[1],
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
        check_scopes(self.role, "org:read")
        period_start = await self._resolve_period_start(period, month)
        totals = await self._read_counter_totals(
            scope_type=AgentBudgetScope.ORGANIZATION,
            scope_id=self.organization_id,
            period_start=period_start,
        )
        budgets = await self._active_budgets_for_scope(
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
        check_scopes(self.role, "agent:read", "org:read", require_all=False)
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
        budgets = await self._active_budgets_for_scope(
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
        session_row = await self.session.scalar(
            select(AgentSession.id)
            .join(Workspace, Workspace.id == AgentSession.workspace_id)
            .where(
                AgentSession.id == session_id,
                AgentSession.workspace_id == workspace_id,
                Workspace.organization_id == self.organization_id,
            )
        )
        if session_row is None:
            raise TracecatNotFoundError(f"Agent session {session_id} not found")

        descendant_ids = await self._descendant_session_ids(
            workspace_id=workspace_id, root_session_id=session_id
        )
        tree_session_ids = [session_id, *descendant_ids]

        totals = await self._read_counter_totals(
            scope_type=AgentBudgetScope.SESSION,
            scope_id=session_id,
            period_start=None,
        )
        own_row = await self.session.scalar(
            select(AgentSessionUsage).where(
                AgentSessionUsage.session_id == session_id,
                AgentSessionUsage.workspace_id == workspace_id,
            )
        )
        own_calls_row = (
            (
                await self.session.execute(
                    select(
                        func.count(),
                        func.coalesce(
                            func.sum(
                                sa.case(
                                    (AgentUsageEvent.cost_usd.is_(None), 1), else_=0
                                )
                            ),
                            0,
                        ),
                    ).where(
                        AgentUsageEvent.organization_id == self.organization_id,
                        AgentUsageEvent.workspace_id == workspace_id,
                        AgentUsageEvent.session_id == session_id,
                    )
                )
            )
            .tuples()
            .one()
        )
        own_calls, own_unpriced = int(own_calls_row[0]), int(own_calls_row[1])
        child_match = [
            and_(
                AgentUsageEvent.root_session_id == session_id,
                AgentUsageEvent.session_id != session_id,
            )
        ]
        if descendant_ids:
            child_match.append(AgentUsageEvent.session_id.in_(descendant_ids))
        child_calls_row = (
            (
                await self.session.execute(
                    select(
                        func.count(),
                        func.coalesce(
                            func.sum(
                                sa.case(
                                    (AgentUsageEvent.cost_usd.is_(None), 1), else_=0
                                )
                            ),
                            0,
                        ),
                    ).where(
                        AgentUsageEvent.organization_id == self.organization_id,
                        AgentUsageEvent.workspace_id == workspace_id,
                        or_(*child_match),
                    )
                )
            )
            .tuples()
            .one()
        )
        child_calls, child_unpriced = int(child_calls_row[0]), int(child_calls_row[1])
        if own_row is not None:
            own_totals = _totals_from_values(
                input_tokens=own_row.input_tokens,
                output_tokens=own_row.output_tokens,
                cache_read_tokens=own_row.cache_read_tokens,
                cache_write_tokens=own_row.cache_write_tokens,
                cost_usd=own_row.cost_usd or Decimal(0),
                call_count=own_calls,
                unpriced_call_count=own_unpriced,
            )
        else:
            own_totals = AgentUsageTotals(
                call_count=own_calls, unpriced_call_count=own_unpriced
            )

        # Reconcile with agent_session_usage tree totals so pre-migration sessions
        # never lose historical usage even after new post-migration calls land.
        tree_sum = (
            (
                await self.session.execute(
                    select(
                        func.coalesce(func.sum(AgentSessionUsage.input_tokens), 0),
                        func.coalesce(func.sum(AgentSessionUsage.output_tokens), 0),
                        func.coalesce(func.sum(AgentSessionUsage.cache_read_tokens), 0),
                        func.coalesce(
                            func.sum(AgentSessionUsage.cache_write_tokens), 0
                        ),
                        func.coalesce(func.sum(AgentSessionUsage.cost_usd), Decimal(0)),
                    ).where(
                        AgentSessionUsage.workspace_id == workspace_id,
                        AgentSessionUsage.session_id.in_(tree_session_ids),
                    )
                )
            )
            .tuples()
            .one()
        )
        tree_in, tree_out, tree_cr, tree_cw, tree_cost = tree_sum
        tree_total_tokens = int(tree_in) + int(tree_out) + int(tree_cr) + int(tree_cw)
        if (
            tree_total_tokens > totals.total_tokens
            or Decimal(tree_cost or 0) > totals.cost_usd
        ):
            totals = _totals_from_values(
                input_tokens=max(totals.input_tokens, int(tree_in)),
                output_tokens=max(totals.output_tokens, int(tree_out)),
                cache_read_tokens=max(totals.cache_read_tokens, int(tree_cr)),
                cache_write_tokens=max(totals.cache_write_tokens, int(tree_cw)),
                cost_usd=max(totals.cost_usd, Decimal(tree_cost or 0)),
                call_count=max(totals.call_count, own_calls + child_calls),
                unpriced_call_count=max(
                    totals.unpriced_call_count, own_unpriced + child_unpriced
                ),
            )

        subagent_totals = _totals_from_values(
            input_tokens=max(totals.input_tokens - own_totals.input_tokens, 0),
            output_tokens=max(totals.output_tokens - own_totals.output_tokens, 0),
            cache_read_tokens=max(
                totals.cache_read_tokens - own_totals.cache_read_tokens, 0
            ),
            cache_write_tokens=max(
                totals.cache_write_tokens - own_totals.cache_write_tokens, 0
            ),
            cost_usd=max(totals.cost_usd - own_totals.cost_usd, Decimal(0)),
            call_count=child_calls,
            unpriced_call_count=child_unpriced,
        )
        budgets = await self._active_budgets_for_scope(
            scope_type=AgentBudgetScope.SESSION,
            scope_id=session_id,
        )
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
