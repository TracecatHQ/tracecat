"""Shared database spend-read helpers over ``agent_usage_counter``.

Counters are rolled up asynchronously from ``agent_usage_outbox`` by the
background worker (~1-2 s lag).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.usage.enums import AgentBudgetPeriod
from tracecat.db.models import AgentBudget, AgentUsageCounter

type SpendKey = tuple[str, UUID, str]

_SESSION_ROOT_SQL = sa.text(
    """
    SELECT root_session_id, root_preset_id
    FROM public.agent_session_usage_root(:workspace_id, :session_id)
    """
)


async def resolve_session_usage_root(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    session_id: UUID,
) -> tuple[UUID, UUID | None]:
    """Resolve ``(root_session_id, root_preset_id)`` via the shared SQL lineage function."""
    row = (
        (
            await session.execute(
                _SESSION_ROOT_SQL,
                {"workspace_id": workspace_id, "session_id": session_id},
            )
        )
        .tuples()
        .first()
    )
    if row is not None and row[0] is not None:
        return row[0], row[1]
    # Never attribute a missing session row's call to a subagent preset.
    return session_id, None


def _current_utc_month_expr() -> sa.ColumnElement[date]:
    return sa.cast(func.date_trunc("month", func.timezone("UTC", func.now())), sa.Date)


async def current_utc_month(session: AsyncSession) -> date:
    """Return the first day of the current UTC month from the database clock."""
    result = await session.scalar(select(_current_utc_month_expr()))
    if result is None:
        raise RuntimeError("Database failed to return current UTC month")
    return result


async def load_budget_spend(
    session: AsyncSession,
    *,
    organization_id: UUID,
    budgets: Sequence[AgentBudget],
) -> dict[SpendKey, tuple[Decimal, int]]:
    """Read monthly and cumulative USD/token spend for ``budgets`` in one query."""
    if not budgets:
        return {}
    all_pairs = {(row.scope_type, row.scope_id) for row in budgets}
    cumulative_pairs = {
        (row.scope_type, row.scope_id)
        for row in budgets
        if row.period == AgentBudgetPeriod.CUMULATIVE.value
    }
    monthly_only_pairs = all_pairs - cumulative_pairs
    current_month = _current_utc_month_expr()
    is_current_month = AgentUsageCounter.period_start == current_month
    tokens = (
        AgentUsageCounter.input_tokens
        + AgentUsageCounter.output_tokens
        + AgentUsageCounter.cache_read_tokens
        + AgentUsageCounter.cache_write_tokens
    )
    where_clauses: list[sa.ColumnElement[bool]] = [
        AgentUsageCounter.organization_id == organization_id
    ]
    if not cumulative_pairs:
        # Monthly-only budgets hit the 4-column PK directly for the current month.
        where_clauses.append(is_current_month)
        where_clauses.append(
            or_(
                *(
                    and_(
                        AgentUsageCounter.scope_type == scope_type,
                        AgentUsageCounter.scope_id == scope_id,
                    )
                    for scope_type, scope_id in monthly_only_pairs
                )
            )
        )
    else:
        pair_clauses: list[sa.ColumnElement[bool]] = [
            and_(
                AgentUsageCounter.scope_type == scope_type,
                AgentUsageCounter.scope_id == scope_id,
            )
            for scope_type, scope_id in cumulative_pairs
        ]
        pair_clauses.extend(
            and_(
                AgentUsageCounter.scope_type == scope_type,
                AgentUsageCounter.scope_id == scope_id,
                is_current_month,
            )
            for scope_type, scope_id in monthly_only_pairs
        )
        where_clauses.append(or_(*pair_clauses))

    rows = (
        (
            await session.execute(
                select(
                    AgentUsageCounter.scope_type,
                    AgentUsageCounter.scope_id,
                    func.coalesce(
                        func.sum(AgentUsageCounter.cost_usd).filter(is_current_month),
                        Decimal(0),
                    ),
                    func.coalesce(
                        func.sum(tokens).filter(is_current_month),
                        0,
                    ),
                    func.coalesce(func.sum(AgentUsageCounter.cost_usd), Decimal(0)),
                    func.coalesce(func.sum(tokens), 0),
                )
                .where(*where_clauses)
                .group_by(AgentUsageCounter.scope_type, AgentUsageCounter.scope_id)
            )
        )
        .tuples()
        .all()
    )
    spend: dict[SpendKey, tuple[Decimal, int]] = {}
    for scope_type, scope_id, m_cost, m_tokens, c_cost, c_tokens in rows:
        spend[(scope_type, scope_id, AgentBudgetPeriod.MONTHLY.value)] = (
            Decimal(m_cost),
            int(m_tokens),
        )
        if (scope_type, scope_id) in cumulative_pairs:
            spend[(scope_type, scope_id, AgentBudgetPeriod.CUMULATIVE.value)] = (
                Decimal(c_cost),
                int(c_tokens),
            )
    return spend
