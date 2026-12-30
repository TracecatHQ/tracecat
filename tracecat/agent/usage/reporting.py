"""Read org, workspace, and session LLM usage from counters and the ledger."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import MAXYEAR, UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import func, or_, select
from sqlalchemy.sql.base import ReadOnlyColumnCollection

from tracecat.agent.usage.enums import AgentUsagePeriod, AgentUsageScope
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
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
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


def _usage_sums(
    columns: ReadOnlyColumnCollection[str, Any],
    *,
    where: sa.ColumnElement[bool] | None = None,
    label_prefix: str = "",
) -> tuple[sa.Label[Any], ...]:
    """Labelled token and cost sums, optionally filtered, defaulting to zero."""
    sums: list[sa.Label[Any]] = []
    for field, default in _USAGE_SUM_FIELDS:
        column_sum = func.sum(columns[field])
        total = column_sum if where is None else column_sum.filter(where)
        sums.append(func.coalesce(total, default).label(f"{label_prefix}{field}"))
    return tuple(sums)


def _sum_columns(
    model: type[AgentUsageCounter] | type[AgentUsageEvent],
) -> tuple[sa.Label[Any], ...]:
    """Labelled 7-column totals aggregation for counter or ledger tables."""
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
        *_usage_sums(model.__table__.c),
        calls.label("call_count"),
        unpriced.label("unpriced_call_count"),
    )


def _totals_from_tuple(values: Sequence[object]) -> AgentUsageTotals:
    return AgentUsageTotals.model_validate(
        dict(zip(_TOTAL_FIELD_NAMES, values, strict=True))
    )


def _totals_from_row(row: object) -> AgentUsageTotals:
    """Read totals from a result row whose labels match the totals' field names."""
    return AgentUsageTotals.model_validate(row, from_attributes=True)


@dataclass(frozen=True, slots=True)
class _SessionLedgerUsage:
    """Retained ledger usage of one session subtree, split by who made each call."""

    by_model: list[AgentUsageModelBreakdown]
    own_calls: int
    own_unpriced_calls: int
    child_calls: int
    child_unpriced_calls: int
    in_session_subagent: AgentUsageTotals
    """Tokens and cost only; session totals hold these under the session itself."""


class AgentUsageReportingService(BaseOrgService):
    """Polling read service for org, workspace, and session LLM usage."""

    service_name = "agent_usage_reporting"

    def _resolve_period_start(
        self, period: AgentUsagePeriod, month: date | None
    ) -> date | None:
        if period is AgentUsagePeriod.CUMULATIVE:
            return None
        if month is not None:
            if (month.year, month.month) == (MAXYEAR, 12):
                # The ledger range ends at the next month, which date cannot hold.
                raise TracecatValidationError("month is out of range")
            return date(month.year, month.month, 1)
        # App clock: writers stamp created_at with it and the rollup buckets on that.
        return datetime.now(UTC).date().replace(day=1)

    async def _read_counter_totals(
        self,
        *,
        scope_type: AgentUsageScope,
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
        scope_type: AgentUsageScope,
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
                    .order_by(sa.desc("cost_usd"), AgentUsageCounter.scope_id.asc())
                )
            )
            .tuples()
            .all()
        )
        if not rows:
            return []

        ids = [row[0] for row in rows]
        names: dict[UUID, str] = {}
        if scope_type is AgentUsageScope.WORKSPACE:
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
        elif scope_type is AgentUsageScope.CREDENTIAL:
            names = await self._credential_names(ids)
        elif scope_type is AgentUsageScope.AGENT_PRESET:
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
                    .order_by(sa.desc("cost_usd"), *order_by_cols)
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
    ) -> list[AgentUsageModelBreakdown]:
        """Aggregate per-model usage from retained ``agent_usage_event`` partitions."""
        rows = await self._read_ledger_breakdown(
            (
                AgentUsageEvent.model_provider,
                AgentUsageEvent.model_name,
                AgentUsageEvent.catalog_id,
            ),
            period_start=period_start,
            workspace_id=workspace_id,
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
        period: AgentUsagePeriod = AgentUsagePeriod.MONTHLY,
        month: date | None = None,
    ) -> OrganizationAgentUsageRead:
        """Read org totals and breakdowns by workspace, key, preset, and model."""
        check_scopes(self.role, "org:settings:read")
        period_start = self._resolve_period_start(period, month)
        totals = await self._read_counter_totals(
            scope_type=AgentUsageScope.ORGANIZATION,
            scope_id=self.organization_id,
            period_start=period_start,
        )
        by_workspace = await self._read_counter_breakdown(
            scope_type=AgentUsageScope.WORKSPACE,
            period_start=period_start,
        )
        by_credential = await self._read_counter_breakdown(
            scope_type=AgentUsageScope.CREDENTIAL,
            period_start=period_start,
        )
        by_preset = await self._read_counter_breakdown(
            scope_type=AgentUsageScope.AGENT_PRESET,
            period_start=period_start,
        )
        by_model = await self._read_model_breakdown(period_start=period_start)
        return OrganizationAgentUsageRead(
            organization_id=self.organization_id,
            period=period,
            period_start=period_start,
            observed_at=datetime.now(UTC),
            totals=totals,
            by_workspace=by_workspace,
            by_credential=by_credential,
            by_preset=by_preset,
            by_model=by_model,
        )

    async def get_workspace_usage(
        self,
        workspace_id: UUID,
        *,
        period: AgentUsagePeriod = AgentUsagePeriod.MONTHLY,
        month: date | None = None,
    ) -> WorkspaceAgentUsageRead:
        """Read workspace totals and breakdowns by key, preset, and model."""
        check_scopes(self.role, "agent:read", "org:settings:read", require_all=False)
        exists = await self.session.scalar(
            select(Workspace.id).where(
                Workspace.id == workspace_id,
                Workspace.organization_id == self.organization_id,
            )
        )
        if exists is None:
            raise TracecatNotFoundError(f"Workspace {workspace_id} not found")
        period_start = self._resolve_period_start(period, month)
        totals = await self._read_counter_totals(
            scope_type=AgentUsageScope.WORKSPACE,
            scope_id=workspace_id,
            period_start=period_start,
        )
        by_credential = await self._read_workspace_credential_breakdown(
            workspace_id=workspace_id,
            period_start=period_start,
        )
        by_preset = await self._read_counter_breakdown(
            scope_type=AgentUsageScope.AGENT_PRESET,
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
            by_credential=by_credential,
            by_preset=by_preset,
            by_model=by_model,
        )

    async def _is_root_session(self, workspace_id: UUID, session_id: UUID) -> bool:
        """Whether the session is a root; raises when it is not in this workspace."""
        row = (
            (
                await self.session.execute(
                    select(AgentSession.spawned_by_session_id)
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
        if row is None:
            raise TracecatNotFoundError(f"Agent session {session_id} not found")
        (spawned_by_session_id,) = row
        return spawned_by_session_id is None

    async def _read_session_totals(
        self, *, workspace_id: UUID, session_id: UUID, subtree_ids: Sequence[UUID]
    ) -> tuple[AgentUsageTotals, AgentUsageTotals]:
        """Read the session's own and its spawned children's session totals, without calls."""
        is_own = (AgentSessionUsage.session_id == session_id).label("is_own")
        rows = (
            (
                await self.session.execute(
                    select(is_own, *_usage_sums(AgentSessionUsage.__table__.c))
                    .where(
                        AgentSessionUsage.workspace_id == workspace_id,
                        AgentSessionUsage.session_id.in_(subtree_ids),
                    )
                    .group_by(is_own)
                )
            )
            # Rows are read by label, so keep them as Row objects.
            .all()
        )
        totals = {row.is_own: _totals_from_row(row) for row in rows}
        return (
            totals.get(True, AgentUsageTotals()),
            totals.get(False, AgentUsageTotals()),
        )

    async def _read_session_ledger(
        self, *, workspace_id: UUID, session_id: UUID, subtree_ids: Sequence[UUID]
    ) -> _SessionLedgerUsage:
        """Read the subtree's retained ledger rows by model, with own and child call counts."""
        is_session_event = AgentUsageEvent.session_id == session_id
        # In-session subagent calls keep the root session but carry their own preset.
        is_in_session_subagent = sa.and_(
            is_session_event,
            # Never NULL: legacy rows have no root, and NOT NULL would drop them.
            AgentUsageEvent.root_session_id.is_not_distinct_from(session_id),
            AgentUsageEvent.agent_preset_id.is_not(None),
            AgentUsageEvent.agent_preset_id.is_distinct_from(
                AgentUsageEvent.root_preset_id
            ),
        )
        # Every subtree row is either own or child, so child counts are total minus own.
        is_own_event = sa.and_(is_session_event, sa.not_(is_in_session_subagent))
        unpriced_event = sa.case((AgentUsageEvent.cost_usd.is_(None), 1), else_=0)
        rows = (
            (
                await self.session.execute(
                    select(
                        AgentUsageEvent.model_provider,
                        AgentUsageEvent.model_name,
                        AgentUsageEvent.catalog_id,
                        *_sum_columns(AgentUsageEvent),
                        func.count().filter(is_own_event).label("own_calls"),
                        func.coalesce(
                            func.sum(unpriced_event).filter(is_own_event), 0
                        ).label("own_unpriced_calls"),
                        *_usage_sums(
                            AgentUsageEvent.__table__.c,
                            where=is_in_session_subagent,
                            label_prefix="subagent_",
                        ),
                    )
                    .where(
                        AgentUsageEvent.organization_id == self.organization_id,
                        AgentUsageEvent.workspace_id == workspace_id,
                        or_(
                            AgentUsageEvent.session_id.in_(subtree_ids),
                            AgentUsageEvent.root_session_id == session_id,
                        ),
                    )
                    .group_by(
                        AgentUsageEvent.model_provider,
                        AgentUsageEvent.model_name,
                        AgentUsageEvent.catalog_id,
                    )
                    .order_by(
                        sa.desc("cost_usd"),
                        AgentUsageEvent.model_provider.asc(),
                        AgentUsageEvent.model_name.asc(),
                    )
                )
            )
            # Rows are read by label, so keep them as Row objects.
            .all()
        )
        in_session_subagent = AgentUsageTotals()
        for row in rows:
            in_session_subagent += AgentUsageTotals(
                input_tokens=row.subagent_input_tokens,
                output_tokens=row.subagent_output_tokens,
                cache_read_tokens=row.subagent_cache_read_tokens,
                cache_write_tokens=row.subagent_cache_write_tokens,
                cost_usd=row.subagent_cost_usd,
            )
        own_calls = sum(int(row.own_calls) for row in rows)
        own_unpriced_calls = sum(int(row.own_unpriced_calls) for row in rows)
        return _SessionLedgerUsage(
            by_model=[
                AgentUsageModelBreakdown(
                    model_provider=row.model_provider,
                    model_name=row.model_name,
                    catalog_id=row.catalog_id,
                    totals=_totals_from_row(row),
                )
                for row in rows
            ],
            own_calls=own_calls,
            own_unpriced_calls=own_unpriced_calls,
            child_calls=sum(int(row.call_count) for row in rows) - own_calls,
            child_unpriced_calls=sum(int(row.unpriced_call_count) for row in rows)
            - own_unpriced_calls,
            in_session_subagent=in_session_subagent,
        )

    async def get_session_usage(
        self,
        workspace_id: UUID,
        session_id: UUID,
    ) -> SessionAgentUsageRead:
        """Read a session's cumulative LLM usage including all spawned subagents."""
        check_scopes(self.role, "agent:read")
        is_root = await self._is_root_session(workspace_id, session_id)
        descendant_ids = await self._descendant_session_ids(
            workspace_id=workspace_id, root_session_id=session_id
        )
        subtree_ids = [session_id, *descendant_ids]
        own_session, child_sessions = await self._read_session_totals(
            workspace_id=workspace_id, session_id=session_id, subtree_ids=subtree_ids
        )
        ledger = await self._read_session_ledger(
            workspace_id=workspace_id, session_id=session_id, subtree_ids=subtree_ids
        )
        own_totals = own_session.subtract_clamped(
            ledger.in_session_subagent,
            call_count=ledger.own_calls,
            unpriced_call_count=ledger.own_unpriced_calls,
        )
        child_totals = (
            child_sessions.model_copy(
                update={
                    "call_count": ledger.child_calls,
                    "unpriced_call_count": ledger.child_unpriced_calls,
                }
            )
            + ledger.in_session_subagent
        )
        totals = own_totals + child_totals
        subagent_totals = child_totals
        if is_root:
            counter_totals = await self._read_counter_totals(
                scope_type=AgentUsageScope.SESSION,
                scope_id=session_id,
                period_start=None,
            )
            # An orphaned child's history stays in its deleted parent's counter, so it undercounts.
            if counter_totals.call_count >= ledger.own_calls + ledger.child_calls:
                totals = counter_totals
                subagent_totals = totals.subtract_clamped(
                    own_totals,
                    call_count=ledger.child_calls,
                    unpriced_call_count=ledger.child_unpriced_calls,
                )
        return SessionAgentUsageRead(
            session_id=session_id,
            workspace_id=workspace_id,
            observed_at=datetime.now(UTC),
            totals=totals,
            own_totals=own_totals,
            subagent_totals=subagent_totals,
            by_model=ledger.by_model,
        )
