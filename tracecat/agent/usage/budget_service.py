"""Budget configuration, unpriced-model warnings, and durable spend resolution."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.access.effective import effective_catalog_ids
from tracecat.agent.common.config import TRACECAT__AGENT_BUDGET_GRACE_RATIO
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
    AgentModelUnpricedError,
)
from tracecat.agent.default_model import resolve_org_default_model
from tracecat.agent.usage.enums import AgentBudgetPeriod, AgentBudgetScope
from tracecat.agent.usage.pricing import (
    load_catalog_model_prices,
    token_rates_from_metadata,
)
from tracecat.agent.usage.schemas import (
    AgentBudgetListResponse,
    AgentBudgetMutationResponse,
    AgentBudgetRead,
    AgentBudgetUpsert,
    UnpricedModelWarning,
)
from tracecat.agent.usage.types import ResolvedScopeBudget
from tracecat.authz.controls import check_scopes, has_scope
from tracecat.db.models import (
    AgentBudget,
    AgentCatalog,
    AgentModelAccess,
    AgentPreset,
    AgentSession,
    AgentUsageCounter,
    Workspace,
)
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers import OrganizationID, WorkspaceID
from tracecat.pagination import PageParams, paginate
from tracecat.service import BaseOrgService

_ORG_ONLY_SCOPES = frozenset(
    {AgentBudgetScope.ORGANIZATION, AgentBudgetScope.CREDENTIAL}
)
_ORG_WRITE_SCOPES = frozenset(
    {
        AgentBudgetScope.ORGANIZATION,
        AgentBudgetScope.CREDENTIAL,
        AgentBudgetScope.WORKSPACE,
    }
)


async def _current_utc_month(session: AsyncSession) -> date:
    """Return the first day of the current UTC month from the database clock."""
    result = await session.scalar(
        select(
            sa.cast(
                func.date_trunc("month", func.timezone("UTC", func.now())),
                sa.Date,
            )
        )
    )
    if result is None:
        raise RuntimeError("Database failed to return current UTC month")
    return result


async def _load_scope_spend(
    session: AsyncSession,
    *,
    organization_id: UUID,
    budgets: Sequence[AgentBudget],
    month_start: date | None = None,
) -> dict[tuple[str, UUID, str], tuple[Decimal, int]]:
    """Read current-period USD and token spend for each budget from counters."""
    if not budgets:
        return {}
    resolved_month = (
        month_start if month_start is not None else await _current_utc_month(session)
    )
    monthly_keys = {
        (b.scope_type, b.scope_id)
        for b in budgets
        if b.period == AgentBudgetPeriod.MONTHLY.value
    }
    cumulative_keys = {
        (b.scope_type, b.scope_id)
        for b in budgets
        if b.period == AgentBudgetPeriod.CUMULATIVE.value
    }
    spend: dict[tuple[str, UUID, str], tuple[Decimal, int]] = {}
    token_sum = (
        func.coalesce(func.sum(AgentUsageCounter.input_tokens), 0)
        + func.coalesce(func.sum(AgentUsageCounter.output_tokens), 0)
        + func.coalesce(func.sum(AgentUsageCounter.cache_read_tokens), 0)
        + func.coalesce(func.sum(AgentUsageCounter.cache_write_tokens), 0)
    )
    cost_sum = func.coalesce(func.sum(AgentUsageCounter.cost_usd), Decimal(0))

    if monthly_keys:
        monthly_filter = or_(
            *(
                and_(
                    AgentUsageCounter.scope_type == scope_type,
                    AgentUsageCounter.scope_id == scope_id,
                )
                for scope_type, scope_id in monthly_keys
            )
        )
        rows = (
            (
                await session.execute(
                    select(
                        AgentUsageCounter.scope_type,
                        AgentUsageCounter.scope_id,
                        cost_sum,
                        token_sum,
                    )
                    .where(
                        AgentUsageCounter.organization_id == organization_id,
                        AgentUsageCounter.period_start == resolved_month,
                        monthly_filter,
                    )
                    .group_by(AgentUsageCounter.scope_type, AgentUsageCounter.scope_id)
                )
            )
            .tuples()
            .all()
        )
        for scope_type, scope_id, cost_usd, total_tokens in rows:
            spend[(scope_type, scope_id, AgentBudgetPeriod.MONTHLY.value)] = (
                Decimal(cost_usd),
                int(total_tokens),
            )

    if cumulative_keys:
        cumulative_filter = or_(
            *(
                and_(
                    AgentUsageCounter.scope_type == scope_type,
                    AgentUsageCounter.scope_id == scope_id,
                )
                for scope_type, scope_id in cumulative_keys
            )
        )
        rows = (
            (
                await session.execute(
                    select(
                        AgentUsageCounter.scope_type,
                        AgentUsageCounter.scope_id,
                        cost_sum,
                        token_sum,
                    )
                    .where(
                        AgentUsageCounter.organization_id == organization_id,
                        cumulative_filter,
                    )
                    .group_by(AgentUsageCounter.scope_type, AgentUsageCounter.scope_id)
                )
            )
            .tuples()
            .all()
        )
        for scope_type, scope_id, cost_usd, total_tokens in rows:
            spend[(scope_type, scope_id, AgentBudgetPeriod.CUMULATIVE.value)] = (
                Decimal(cost_usd),
                int(total_tokens),
            )

    return spend


def _to_budget_read(
    row: AgentBudget,
    *,
    spent_usd: Decimal,
    spent_tokens: int,
) -> AgentBudgetRead:
    remaining_usd = (
        max(row.cap_usd - spent_usd, Decimal(0)) if row.cap_usd is not None else None
    )
    remaining_tokens = (
        max(row.cap_tokens - spent_tokens, 0) if row.cap_tokens is not None else None
    )
    return AgentBudgetRead(
        id=row.id,
        organization_id=row.organization_id,
        workspace_id=row.workspace_id,
        scope_type=AgentBudgetScope(row.scope_type),
        scope_id=row.scope_id,
        period=AgentBudgetPeriod(row.period),
        cap_usd=row.cap_usd,
        cap_tokens=row.cap_tokens,
        enabled=row.enabled,
        spent_usd=spent_usd,
        spent_tokens=spent_tokens,
        remaining_usd=remaining_usd,
        remaining_tokens=remaining_tokens,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def resolve_effective_budgets(
    session: AsyncSession,
    *,
    organization_id: OrganizationID,
    workspace_id: WorkspaceID,
    root_session_id: UUID | None,
    root_preset_id: UUID | None = None,
    credential_id: UUID | None = None,
) -> list[ResolvedScopeBudget]:
    """Load every enabled budget covering a run together with its durable spend."""
    scope_clauses = [
        and_(
            AgentBudget.scope_type == AgentBudgetScope.ORGANIZATION.value,
            AgentBudget.scope_id == organization_id,
        ),
        and_(
            AgentBudget.scope_type == AgentBudgetScope.WORKSPACE.value,
            AgentBudget.scope_id == workspace_id,
        ),
    ]
    if root_session_id is not None:
        scope_clauses.append(
            and_(
                AgentBudget.scope_type == AgentBudgetScope.SESSION.value,
                AgentBudget.scope_id == root_session_id,
            )
        )
    if root_preset_id is not None:
        scope_clauses.append(
            and_(
                AgentBudget.scope_type == AgentBudgetScope.AGENT_PRESET.value,
                AgentBudget.scope_id == root_preset_id,
            )
        )
    if credential_id is not None:
        scope_clauses.append(
            and_(
                AgentBudget.scope_type == AgentBudgetScope.CREDENTIAL.value,
                AgentBudget.scope_id == credential_id,
            )
        )

    budgets = (
        await session.scalars(
            select(AgentBudget).where(
                AgentBudget.organization_id == organization_id,
                AgentBudget.enabled.is_(True),
                or_(*scope_clauses),
            )
        )
    ).all()
    if not budgets:
        return []

    month_start = await _current_utc_month(session)
    spend = await _load_scope_spend(
        session,
        organization_id=organization_id,
        budgets=budgets,
        month_start=month_start,
    )
    return [
        ResolvedScopeBudget(
            scope_type=AgentBudgetScope(row.scope_type),
            scope_id=row.scope_id,
            period=AgentBudgetPeriod(row.period),
            cap_usd=row.cap_usd,
            cap_tokens=row.cap_tokens,
            spent_usd=spend.get(
                (row.scope_type, row.scope_id, row.period), (Decimal(0), 0)
            )[0],
            spent_tokens=spend.get(
                (row.scope_type, row.scope_id, row.period), (Decimal(0), 0)
            )[1],
            period_start=(
                month_start if row.period == AgentBudgetPeriod.MONTHLY.value else None
            ),
        )
        for row in budgets
    ]


async def read_session_cumulative_spend(
    session: AsyncSession,
    *,
    organization_id: OrganizationID,
    root_session_id: UUID,
) -> tuple[Decimal, int]:
    """Read durable cumulative USD and token spend for a root session."""
    token_sum = (
        func.coalesce(func.sum(AgentUsageCounter.input_tokens), 0)
        + func.coalesce(func.sum(AgentUsageCounter.output_tokens), 0)
        + func.coalesce(func.sum(AgentUsageCounter.cache_read_tokens), 0)
        + func.coalesce(func.sum(AgentUsageCounter.cache_write_tokens), 0)
    )
    row = (
        (
            await session.execute(
                select(
                    func.coalesce(func.sum(AgentUsageCounter.cost_usd), Decimal(0)),
                    token_sum,
                ).where(
                    AgentUsageCounter.organization_id == organization_id,
                    AgentUsageCounter.scope_type == AgentBudgetScope.SESSION.value,
                    AgentUsageCounter.scope_id == root_session_id,
                )
            )
        )
        .tuples()
        .one()
    )
    return Decimal(row[0]), int(row[1])


async def check_hard_budget_before_call(
    session: AsyncSession,
    *,
    organization_id: OrganizationID,
    workspace_id: WorkspaceID,
    root_session_id: UUID | None,
    root_preset_id: UUID | None = None,
    credential_id: UUID | None = None,
    catalog_id: UUID | None = None,
    grace_ratio: Decimal | None = None,
) -> None:
    """Defense-in-depth hard cap and unpriced-model check for gateway and direct calls.

    Raises:
        AgentModelUnpricedError: An active USD budget covers a call whose model
            has no catalog pricing.
        AgentBudgetExceededError: Any covering budget has reached cap * (1 + grace).
    """
    scopes = await resolve_effective_budgets(
        session,
        organization_id=organization_id,
        workspace_id=workspace_id,
        root_session_id=root_session_id,
        root_preset_id=root_preset_id,
        credential_id=credential_id,
    )
    if not scopes:
        return

    margin = (
        Decimal(str(TRACECAT__AGENT_BUDGET_GRACE_RATIO))
        if grace_ratio is None
        else grace_ratio
    )
    has_usd_cap = any(scope.cap_usd is not None for scope in scopes)
    if has_usd_cap:
        prices = (
            await load_catalog_model_prices(
                session, org_id=organization_id, catalog_ids=[catalog_id]
            )
            if catalog_id is not None
            else {}
        )
        price = prices.get(catalog_id) if catalog_id is not None else None
        if price is None or not price.is_priced:
            raise AgentModelUnpricedError(
                "Call blocked: active USD budget requires a priced catalog model."
            )

    for scope in scopes:
        if scope.cap_usd is not None:
            hard_cap_usd = scope.cap_usd * (Decimal(1) + margin)
            if scope.spent_usd >= hard_cap_usd:
                raise AgentBudgetExceededError(
                    "LLM USD budget exhausted; hard spend limit reached."
                )
        if scope.cap_tokens is not None:
            hard_cap_tokens = int(Decimal(scope.cap_tokens) * (Decimal(1) + margin))
            if scope.spent_tokens >= hard_cap_tokens:
                raise AgentBudgetExceededError(
                    "LLM token budget exhausted; hard token limit reached."
                )


class AgentBudgetService(BaseOrgService):
    """Manage LLM budgets and compute config-time unpriced-model warnings."""

    service_name = "agent_budget"

    def _require_budget_scope(
        self,
        *,
        scope_type: AgentBudgetScope | None,
        workspace_id: UUID | None,
        action: str,
    ) -> None:
        if action in {"update", "delete"} and scope_type in _ORG_WRITE_SCOPES:
            check_scopes(self.role, f"org:settings:{action}")
            return
        if scope_type in _ORG_ONLY_SCOPES or workspace_id is None:
            check_scopes(self.role, f"org:settings:{action}")
            return
        check_scopes(
            self.role, f"org:settings:{action}", f"agent:{action}", require_all=False
        )

    async def _resolve_target_workspace(
        self,
        params: AgentBudgetUpsert,
        *,
        restricted_workspace_id: UUID | None,
    ) -> WorkspaceID | None:
        """Verify the target exists in this tenant and return its workspace_id."""
        if params.scope_type is AgentBudgetScope.ORGANIZATION:
            if restricted_workspace_id is not None:
                raise TracecatAuthorizationError(
                    "Organization budgets cannot be modified from a workspace endpoint"
                )
            if params.scope_id != self.organization_id:
                raise TracecatValidationError(
                    "Organization budget scope_id must match the current organization"
                )
            return None

        if params.scope_type is AgentBudgetScope.CREDENTIAL:
            if restricted_workspace_id is not None:
                raise TracecatAuthorizationError(
                    "Credential budgets cannot be modified from a workspace endpoint"
                )
            # Provider key existence check is wired once named provider keys land.
            return None

        if params.scope_type is AgentBudgetScope.WORKSPACE:
            if (
                restricted_workspace_id is not None
                and params.scope_id != restricted_workspace_id
            ):
                raise TracecatAuthorizationError(
                    "Cannot configure a budget for another workspace"
                )
            exists = await self.session.scalar(
                select(Workspace.id).where(
                    Workspace.id == params.scope_id,
                    Workspace.organization_id == self.organization_id,
                )
            )
            if exists is None:
                raise TracecatNotFoundError(f"Workspace {params.scope_id} not found")
            return WorkspaceID(str(params.scope_id))

        if params.scope_type is AgentBudgetScope.AGENT_PRESET:
            preset_ws = await self.session.scalar(
                select(AgentPreset.workspace_id)
                .join(Workspace, Workspace.id == AgentPreset.workspace_id)
                .where(
                    AgentPreset.id == params.scope_id,
                    Workspace.organization_id == self.organization_id,
                )
            )
            if preset_ws is None:
                raise TracecatNotFoundError(f"Agent preset {params.scope_id} not found")
            if (
                restricted_workspace_id is not None
                and preset_ws != restricted_workspace_id
            ):
                raise TracecatAuthorizationError(
                    "Agent preset does not belong to this workspace"
                )
            return preset_ws

        # AgentBudgetScope.SESSION
        session_ws = await self.session.scalar(
            select(AgentSession.workspace_id)
            .join(Workspace, Workspace.id == AgentSession.workspace_id)
            .where(
                AgentSession.id == params.scope_id,
                Workspace.organization_id == self.organization_id,
            )
        )
        if session_ws is None:
            raise TracecatNotFoundError(f"Agent session {params.scope_id} not found")
        if (
            restricted_workspace_id is not None
            and session_ws != restricted_workspace_id
        ):
            raise TracecatAuthorizationError(
                "Agent session does not belong to this workspace"
            )
        return session_ws

    async def upsert_budget(
        self,
        params: AgentBudgetUpsert,
        *,
        workspace_id: UUID | None = None,
    ) -> AgentBudgetMutationResponse:
        """Create or update a budget and report unpriced enabled models in scope."""
        self._require_budget_scope(
            scope_type=params.scope_type, workspace_id=workspace_id, action="update"
        )
        target_ws = await self._resolve_target_workspace(
            params, restricted_workspace_id=workspace_id
        )
        now = func.now()
        stmt = (
            postgres_insert(AgentBudget)
            .values(
                id=uuid4(),
                organization_id=self.organization_id,
                workspace_id=target_ws,
                scope_type=params.scope_type.value,
                scope_id=params.scope_id,
                period=params.period.value,
                cap_usd=params.cap_usd,
                cap_tokens=params.cap_tokens,
                enabled=params.enabled,
            )
            .on_conflict_do_update(
                constraint="uq_agent_budget_org_scope_period",
                set_={
                    "workspace_id": target_ws,
                    "cap_usd": params.cap_usd,
                    "cap_tokens": params.cap_tokens,
                    "enabled": params.enabled,
                    "updated_at": now,
                },
            )
            .returning(AgentBudget)
        )
        row = (await self.session.execute(stmt)).scalar_one()
        spend = await _load_scope_spend(
            self.session, organization_id=self.organization_id, budgets=[row]
        )
        spent_usd, spent_tokens = spend.get(
            (row.scope_type, row.scope_id, row.period), (Decimal(0), 0)
        )
        warnings: list[UnpricedModelWarning] = []
        if row.enabled and row.cap_usd is not None:
            warnings = await self._unpriced_models_in_scope(
                scope_type=params.scope_type,
                scope_id=params.scope_id,
                workspace_id=target_ws,
            )
        return AgentBudgetMutationResponse(
            budget=_to_budget_read(row, spent_usd=spent_usd, spent_tokens=spent_tokens),
            unpriced_models=warnings,
        )

    async def get_budget(
        self,
        budget_id: UUID,
        *,
        workspace_id: UUID | None = None,
    ) -> AgentBudgetRead:
        """Read one budget with its current-period spend."""
        self._require_budget_scope(
            scope_type=None, workspace_id=workspace_id, action="read"
        )
        conditions = [
            AgentBudget.id == budget_id,
            AgentBudget.organization_id == self.organization_id,
        ]
        if workspace_id is not None:
            conditions.append(AgentBudget.workspace_id == workspace_id)
        row = await self.session.scalar(select(AgentBudget).where(*conditions))
        if row is None:
            raise TracecatNotFoundError(f"Budget {budget_id} not found")
        spend = await _load_scope_spend(
            self.session, organization_id=self.organization_id, budgets=[row]
        )
        spent_usd, spent_tokens = spend.get(
            (row.scope_type, row.scope_id, row.period), (Decimal(0), 0)
        )
        return _to_budget_read(row, spent_usd=spent_usd, spent_tokens=spent_tokens)

    async def list_budgets(
        self,
        *,
        workspace_id: UUID | None = None,
        scope_type: AgentBudgetScope | None = None,
        scope_id: UUID | None = None,
        period: AgentBudgetPeriod | None = None,
        include_disabled: bool = False,
        page: PageParams | None = None,
    ) -> AgentBudgetListResponse:
        """List budgets with current-period spend using cursor pagination."""
        self._require_budget_scope(
            scope_type=scope_type, workspace_id=workspace_id, action="read"
        )
        page_params = page or PageParams(limit=50)
        conditions = [AgentBudget.organization_id == self.organization_id]
        if workspace_id is not None:
            conditions.append(AgentBudget.workspace_id == workspace_id)
        if scope_type is not None:
            conditions.append(AgentBudget.scope_type == scope_type.value)
        if scope_id is not None:
            conditions.append(AgentBudget.scope_id == scope_id)
        if period is not None:
            conditions.append(AgentBudget.period == period.value)
        if not include_disabled:
            conditions.append(AgentBudget.enabled.is_(True))

        stmt = select(AgentBudget).where(*conditions)
        result = await paginate(
            self.session,
            stmt,
            page=page_params,
            order_by=(AgentBudget.created_at.desc(), AgentBudget.id.desc()),
        )
        rows = result.items
        spend = await _load_scope_spend(
            self.session, organization_id=self.organization_id, budgets=rows
        )
        items = [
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
        return AgentBudgetListResponse(
            items=items,
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
        )

    async def delete_budget(
        self,
        budget_id: UUID,
        *,
        workspace_id: UUID | None = None,
    ) -> None:
        """Delete a budget configuration row."""
        conditions = [
            AgentBudget.id == budget_id,
            AgentBudget.organization_id == self.organization_id,
        ]
        if workspace_id is not None:
            conditions.append(AgentBudget.workspace_id == workspace_id)
        row = await self.session.scalar(select(AgentBudget).where(*conditions))
        if row is None:
            raise TracecatNotFoundError(f"Budget {budget_id} not found")
        self._require_budget_scope(
            scope_type=AgentBudgetScope(row.scope_type),
            workspace_id=workspace_id,
            action="delete",
        )
        await self.session.delete(row)
        await self.session.flush()

    async def _unpriced_catalog_rows(
        self, catalog_ids: Collection[UUID]
    ) -> list[UnpricedModelWarning]:
        ids = set(catalog_ids)
        if not ids:
            return []
        rows = (
            (
                await self.session.execute(
                    select(
                        AgentCatalog.id,
                        AgentCatalog.model_provider,
                        AgentCatalog.model_name,
                        AgentCatalog.model_metadata,
                    )
                    .where(
                        AgentCatalog.id.in_(ids),
                        or_(
                            AgentCatalog.organization_id == self.organization_id,
                            AgentCatalog.organization_id.is_(None),
                        ),
                    )
                    .order_by(
                        AgentCatalog.model_provider.asc(), AgentCatalog.model_name.asc()
                    )
                )
            )
            .tuples()
            .all()
        )
        return [
            UnpricedModelWarning(
                catalog_id=catalog_id,
                model_provider=provider,
                model_name=model_name,
            )
            for catalog_id, provider, model_name, metadata in rows
            if token_rates_from_metadata(metadata) is None
        ]

    async def _unpriced_models_in_scope(
        self,
        *,
        scope_type: AgentBudgetScope,
        scope_id: UUID,
        workspace_id: UUID | None,
    ) -> list[UnpricedModelWarning]:
        if scope_type in _ORG_ONLY_SCOPES:
            catalog_ids = list(
                await self.session.scalars(
                    select(AgentModelAccess.catalog_id).where(
                        AgentModelAccess.organization_id == self.organization_id,
                        AgentModelAccess.workspace_id.is_(None),
                    )
                )
            )
            return await self._unpriced_catalog_rows(catalog_ids)

        if scope_type is AgentBudgetScope.WORKSPACE:
            catalog_ids = list(
                await self.session.scalars(
                    effective_catalog_ids(self.organization_id, scope_id)
                )
            )
            return await self._unpriced_catalog_rows(catalog_ids)

        if scope_type is AgentBudgetScope.AGENT_PRESET:
            preset_catalog_id = await self.session.scalar(
                select(AgentPreset.catalog_id).where(AgentPreset.id == scope_id)
            )
            if preset_catalog_id is not None:
                return await self._unpriced_catalog_rows([preset_catalog_id])
            default_model = await resolve_org_default_model(
                self.session, self.organization_id
            )
            if default_model is not None:
                return await self._unpriced_catalog_rows([default_model.id])
            return []

        # Session scope: check effective models for its workspace if known.
        if workspace_id is not None:
            catalog_ids = list(
                await self.session.scalars(
                    effective_catalog_ids(self.organization_id, workspace_id)
                )
            )
            return await self._unpriced_catalog_rows(catalog_ids)
        return []

    async def find_unpriced_models_for_enable(
        self,
        catalog_ids: Collection[UUID],
        *,
        workspace_id: UUID | None = None,
    ) -> list[UnpricedModelWarning]:
        """Return warnings for unpriced models enabled inside an active USD budget."""
        if not catalog_ids:
            return []
        budget_conditions = [
            AgentBudget.organization_id == self.organization_id,
            AgentBudget.enabled.is_(True),
            AgentBudget.cap_usd.is_not(None),
        ]
        if workspace_id is not None:
            # Only inspect org/credential-level USD caps when the caller may read org settings.
            scopes = self.role.scopes
            can_read_org = scopes is not None and (
                "*" in scopes or has_scope(scopes, "org:settings:read")
            )
            if can_read_org:
                budget_conditions.append(
                    or_(
                        AgentBudget.workspace_id.is_(None),
                        AgentBudget.workspace_id == workspace_id,
                    )
                )
            else:
                budget_conditions.append(AgentBudget.workspace_id == workspace_id)
        has_usd_budget = await self.session.scalar(
            select(sa.exists().where(*budget_conditions))
        )
        if not has_usd_budget:
            return []
        return await self._unpriced_catalog_rows(catalog_ids)
