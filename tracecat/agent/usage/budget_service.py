"""Budget configuration, unpriced-model warnings, and durable spend resolution."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.access.effective import effective_catalog_ids
from tracecat.agent.catalog.server_facts import resolve_catalog_row_facts
from tracecat.agent.default_model import resolve_org_default_model
from tracecat.agent.usage.budget import (
    BudgetedAgent,
    RunBudget,
    build_run_budget,
    check_hard_caps,
)
from tracecat.agent.usage.counters import (
    SpendKey,
    load_budget_spend,
)
from tracecat.agent.usage.enums import (
    AgentBudgetAuthorLevel,
    AgentBudgetPeriod,
    AgentBudgetScope,
)
from tracecat.agent.usage.pricing import (
    is_priceable_rates,
    model_price_from_metadata,
)
from tracecat.agent.usage.rls import org_rls_read_scope
from tracecat.agent.usage.schemas import (
    AgentBudgetListResponse,
    AgentBudgetMutationResponse,
    AgentBudgetRead,
    AgentBudgetUpsert,
    UnpricedModelWarning,
)
from tracecat.agent.usage.types import BudgetCap, BudgetScopes, ModelPrice
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes, has_scope
from tracecat.db.models import (
    AgentBudget,
    AgentCatalog,
    AgentModelAccess,
    AgentPreset,
    AgentProviderKey,
    AgentSession,
    Workspace,
)
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers import WorkspaceID
from tracecat.pagination import PageParams, paginate
from tracecat.service import BaseOrgService

type BudgetAction = Literal["read", "update", "delete"]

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
# Single source of truth for budget action scopes (org-level, workspace-level).
BUDGET_ACTION_SCOPES: dict[BudgetAction, tuple[str, str]] = {
    "read": ("org:settings:read", "agent:read"),
    "update": ("org:settings:update", "agent:update"),
    "delete": ("org:settings:delete", "agent:delete"),
}


def budget_read_from_row(
    row: AgentBudget,
    spend: Mapping[SpendKey, tuple[Decimal, int]],
) -> AgentBudgetRead:
    """Assemble ``AgentBudgetRead`` with current-period spend and remaining headroom."""
    spent_usd, spent_tokens = spend.get(
        (row.scope_type, row.scope_id, row.period), (Decimal(0), 0)
    )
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
        author_level=AgentBudgetAuthorLevel(row.author_level),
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


@dataclass(frozen=True, slots=True)
class _BudgetTarget:
    workspace_id: WorkspaceID | None = None
    preset_catalog_id: UUID | None = None
    credential_provider: str | None = None


_EMPTY_CREDENTIALS: Mapping[str, UUID | None] = MappingProxyType({})


async def _load_catalog_model_prices(
    session: AsyncSession,
    *,
    org_id: UUID,
    catalog_ids: Collection[UUID],
) -> dict[UUID, ModelPrice]:
    """Load resolved catalog prices visible to ``org_id`` keyed by catalog ID."""
    ids = set(catalog_ids)
    if not ids:
        return {}
    rows = (
        (
            await session.execute(
                select(
                    AgentCatalog.id,
                    AgentCatalog.organization_id,
                    AgentCatalog.model_provider,
                    AgentCatalog.model_metadata,
                    AgentCatalog.matched_model_id,
                    AgentCatalog.match_source,
                ).where(
                    AgentCatalog.id.in_(ids),
                    or_(
                        AgentCatalog.organization_id == org_id,
                        AgentCatalog.organization_id.is_(None),
                    ),
                )
            )
        )
        .tuples()
        .all()
    )
    prices: dict[UUID, ModelPrice] = {}
    for (
        catalog_id,
        row_org_id,
        model_provider,
        metadata,
        matched_model_id,
        match_source,
    ) in rows:
        facts = resolve_catalog_row_facts(
            metadata,
            organization_id=row_org_id,
            model_provider=model_provider,
            matched_model_id=matched_model_id,
            match_source=match_source,
        )
        prices[catalog_id] = model_price_from_metadata(
            model_provider, facts.price_rates
        )
    return prices


async def load_run_budget(
    *,
    role: Role,
    scopes: BudgetScopes,
    root_model: str,
    agents: Mapping[str, BudgetedAgent],
    materialized_credentials: Mapping[str, UUID | None] = _EMPTY_CREDENTIALS,
    allow_empty: bool = False,
) -> RunBudget | None:
    """Load active budgets, durable spend, and catalog prices for one run.

    Only materialized direct routes carry a pinned credential in the local
    ``RunBudget``. Managed routes leave per-key enforcement and attribution to
    the gateway on each call so mid-activity key rebindings cannot over-block
    on the old key.
    """
    credential_by_model: dict[str, UUID | None] = {
        model: materialized_credentials.get(model) for model in agents
    }
    fixed_credential_ids = frozenset(
        cid for cid in credential_by_model.values() if cid is not None
    )
    async with AgentBudgetService.with_session(role=role) as service:
        caps = await service.resolve_effective_budgets(
            scopes, extra_credential_ids=fixed_credential_ids
        )
        if not caps and not allow_empty:
            return None
        catalog_ids = {
            agent.catalog_id for agent in agents.values() if agent.catalog_id
        }
        prices = (
            await _load_catalog_model_prices(
                service.session,
                org_id=scopes.organization_id,
                catalog_ids=catalog_ids,
            )
            if catalog_ids
            else {}
        )

    async def refresh_caps() -> list[BudgetCap]:
        async with AgentBudgetService.with_session(role=role) as service:
            return await service.resolve_effective_budgets(
                scopes, extra_credential_ids=fixed_credential_ids
            )

    return build_run_budget(
        caps,
        root_model=root_model,
        agents=agents,
        prices=prices,
        credential_by_model=credential_by_model,
        refresh=refresh_caps,
        allow_empty=allow_empty,
    )


class AgentBudgetService(BaseOrgService):
    """Manage LLM budgets and compute config-time unpriced-model warnings."""

    service_name = "agent_budget"

    async def has_enabled_budget(self, *, workspace_id: UUID | None = None) -> bool:
        """Return whether an enabled budget applies to this org or workspace."""
        conditions = [
            AgentBudget.organization_id == self.organization_id,
            AgentBudget.enabled.is_(True),
        ]
        if workspace_id is not None:
            conditions.append(
                or_(
                    AgentBudget.workspace_id.is_(None),
                    AgentBudget.workspace_id == workspace_id,
                )
            )
        return bool(await self.session.scalar(select(sa.exists().where(*conditions))))

    async def resolve_effective_budgets(
        self,
        scopes: BudgetScopes,
        *,
        extra_credential_ids: Collection[UUID] = (),
    ) -> list[BudgetCap]:
        """Load every enabled USD/token cap covering ``scopes`` with its durable spend."""
        scope_keys = list(scopes.scope_keys())
        seen = set(scope_keys)
        for cred_id in extra_credential_ids:
            key = (AgentBudgetScope.CREDENTIAL, cred_id)
            if key not in seen:
                seen.add(key)
                scope_keys.append(key)
        scope_clauses = [
            and_(
                AgentBudget.scope_type == scope_type.value,
                AgentBudget.scope_id == scope_id,
            )
            for scope_type, scope_id in scope_keys
        ]
        budgets = (
            await self.session.scalars(
                select(AgentBudget).where(
                    AgentBudget.organization_id == scopes.organization_id,
                    AgentBudget.enabled.is_(True),
                    or_(*scope_clauses),
                )
            )
        ).all()
        if not budgets:
            return []

        spend = await load_budget_spend(
            self.session,
            organization_id=scopes.organization_id,
            budgets=budgets,
        )
        caps: list[BudgetCap] = []
        for row in budgets:
            spent_usd, spent_tokens = spend.get(
                (row.scope_type, row.scope_id, row.period), (Decimal(0), 0)
            )
            cred_id = (
                row.scope_id
                if row.scope_type == AgentBudgetScope.CREDENTIAL.value
                else None
            )
            if row.cap_usd is not None:
                caps.append(
                    BudgetCap(
                        unit="usd",
                        cap=row.cap_usd,
                        spent=spent_usd,
                        credential_id=cred_id,
                    )
                )
            if row.cap_tokens is not None:
                caps.append(
                    BudgetCap(
                        unit="tokens",
                        cap=Decimal(row.cap_tokens),
                        spent=Decimal(spent_tokens),
                        credential_id=cred_id,
                    )
                )
        return caps

    async def check_hard_budget_before_call(
        self,
        scopes: BudgetScopes,
        *,
        catalog_id: UUID | None = None,
    ) -> None:
        """Defense-in-depth hard cap and unpriced-model check for gateway and direct calls.

        Raises:
            AgentModelUnpricedError: An active USD budget covers a call whose model
                has no catalog pricing.
            AgentBudgetExceededError: Any covering budget has reached cap * (1 + grace).
        """
        caps = await self.resolve_effective_budgets(scopes)
        if not caps:
            return

        needs_price = catalog_id is not None and any(cap.unit == "usd" for cap in caps)
        prices = (
            await _load_catalog_model_prices(
                self.session, org_id=scopes.organization_id, catalog_ids=[catalog_id]
            )
            if needs_price and catalog_id is not None
            else {}
        )
        price = prices.get(catalog_id) if catalog_id is not None else None
        check_hard_caps(caps, price=price)

    async def active_budgets_for_scope(
        self,
        *,
        scope_type: AgentBudgetScope,
        scope_id: UUID,
        precomputed_spend: Mapping[SpendKey, tuple[Decimal, int]] | None = None,
    ) -> list[AgentBudgetRead]:
        """Read enabled budgets for one scope hydrated with current-period spend."""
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
                    .order_by(AgentBudget.period.asc(), AgentBudget.author_level.asc())
                )
            ).all()
        )
        if not rows:
            return []
        spend = (
            precomputed_spend
            if precomputed_spend is not None
            else await load_budget_spend(
                self.session, organization_id=self.organization_id, budgets=rows
            )
        )
        return [budget_read_from_row(row, spend) for row in rows]

    def _require_budget_scope(
        self,
        *,
        scope_type: AgentBudgetScope | None,
        workspace_id: UUID | None,
        action: BudgetAction,
    ) -> None:
        org_scope, workspace_scope = BUDGET_ACTION_SCOPES[action]
        if scope_type in _ORG_ONLY_SCOPES or workspace_id is None:
            check_scopes(self.role, org_scope)
            return
        check_scopes(self.role, org_scope, workspace_scope, require_all=False)

    def _resolve_write_author_level(
        self,
        *,
        scope_type: AgentBudgetScope | None,
        workspace_id: UUID | None,
        action: Literal["update", "delete"],
    ) -> AgentBudgetAuthorLevel:
        """Enforce write RBAC and return the single author level the call targets."""
        self._require_budget_scope(
            scope_type=scope_type, workspace_id=workspace_id, action=action
        )
        if workspace_id is None:
            return AgentBudgetAuthorLevel.ORG
        if scope_type in _ORG_WRITE_SCOPES:
            raise TracecatAuthorizationError(
                "Organization, credential, and workspace budgets can only be modified "
                "from organization endpoints"
            )
        return AgentBudgetAuthorLevel.WORKSPACE

    async def _resolve_target_workspace(
        self,
        params: AgentBudgetUpsert,
        *,
        restricted_workspace_id: UUID | None,
    ) -> _BudgetTarget:
        """Verify the target exists in this tenant and return its resolved scope metadata."""
        if params.scope_type is AgentBudgetScope.ORGANIZATION:
            if params.scope_id != self.organization_id:
                raise TracecatValidationError(
                    "Organization budget scope_id must match the current organization"
                )
            return _BudgetTarget()

        if params.scope_type is AgentBudgetScope.CREDENTIAL:
            provider = await self.session.scalar(
                select(AgentProviderKey.provider).where(
                    AgentProviderKey.id == params.scope_id,
                    AgentProviderKey.organization_id == self.organization_id,
                )
            )
            if provider is None:
                raise TracecatNotFoundError(
                    f"Provider credential {params.scope_id} not found"
                )
            return _BudgetTarget(credential_provider=provider)

        if params.scope_type is AgentBudgetScope.WORKSPACE:
            exists = await self.session.scalar(
                select(Workspace.id).where(
                    Workspace.id == params.scope_id,
                    Workspace.organization_id == self.organization_id,
                )
            )
            if exists is None:
                raise TracecatNotFoundError(f"Workspace {params.scope_id} not found")
            return _BudgetTarget(workspace_id=WorkspaceID(str(params.scope_id)))

        if params.scope_type is AgentBudgetScope.AGENT_PRESET:
            async with org_rls_read_scope(self.session, self.role):
                preset_row = (
                    (
                        await self.session.execute(
                            select(AgentPreset.workspace_id, AgentPreset.catalog_id)
                            .join(Workspace, Workspace.id == AgentPreset.workspace_id)
                            .where(
                                AgentPreset.id == params.scope_id,
                                Workspace.organization_id == self.organization_id,
                            )
                        )
                    )
                    .tuples()
                    .one_or_none()
                )
            if preset_row is None:
                raise TracecatNotFoundError(f"Agent preset {params.scope_id} not found")
            preset_ws, preset_catalog_id = preset_row
            if (
                restricted_workspace_id is not None
                and preset_ws != restricted_workspace_id
            ):
                raise TracecatAuthorizationError(
                    "Agent preset does not belong to this workspace"
                )
            return _BudgetTarget(
                workspace_id=preset_ws,
                preset_catalog_id=preset_catalog_id,
            )

        # AgentBudgetScope.SESSION
        async with org_rls_read_scope(self.session, self.role):
            session_row = (
                await self.session.execute(
                    select(
                        AgentSession.workspace_id,
                        AgentSession.spawned_by_session_id,
                    )
                    .join(Workspace, Workspace.id == AgentSession.workspace_id)
                    .where(
                        AgentSession.id == params.scope_id,
                        Workspace.organization_id == self.organization_id,
                    )
                )
            ).one_or_none()
        if session_row is None:
            raise TracecatNotFoundError(f"Agent session {params.scope_id} not found")
        session_ws, spawned_by_session_id = session_row
        if spawned_by_session_id is not None:
            raise TracecatValidationError(
                "Session budgets can only be set on root sessions; "
                "subagent spend counts against the root session."
            )
        if (
            restricted_workspace_id is not None
            and session_ws != restricted_workspace_id
        ):
            raise TracecatAuthorizationError(
                "Agent session does not belong to this workspace"
            )
        return _BudgetTarget(workspace_id=session_ws)

    async def upsert_budget(
        self,
        params: AgentBudgetUpsert,
        *,
        workspace_id: UUID | None = None,
    ) -> AgentBudgetMutationResponse:
        """Create or update a budget and report unpriced enabled models in scope.

        Organization paths (``workspace_id=None``) write ``org``-level rows across
        all scopes; workspace paths (``workspace_id`` set) write ``workspace``-level
        rows for ``agent_preset`` and ``session`` scopes only.
        """
        author_level = self._resolve_write_author_level(
            scope_type=params.scope_type, workspace_id=workspace_id, action="update"
        )
        target = await self._resolve_target_workspace(
            params, restricted_workspace_id=workspace_id
        )
        target_ws = target.workspace_id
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
                author_level=author_level.value,
                cap_usd=params.cap_usd,
                cap_tokens=params.cap_tokens,
                enabled=params.enabled,
            )
            .on_conflict_do_update(
                constraint="uq_agent_budget_org_scope_period_author",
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
        spend = await load_budget_spend(
            self.session, organization_id=self.organization_id, budgets=[row]
        )
        warnings: list[UnpricedModelWarning] = []
        if row.enabled and row.cap_usd is not None:
            warnings = await self._unpriced_models_in_scope(
                scope_type=params.scope_type,
                scope_id=params.scope_id,
                workspace_id=target_ws,
                preset_catalog_id=target.preset_catalog_id,
                credential_provider=target.credential_provider,
            )
        return AgentBudgetMutationResponse(
            budget=budget_read_from_row(row, spend),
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
        spend = await load_budget_spend(
            self.session, organization_id=self.organization_id, budgets=[row]
        )
        return budget_read_from_row(row, spend)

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
        spend = await load_budget_spend(
            self.session, organization_id=self.organization_id, budgets=rows
        )
        items = [budget_read_from_row(row, spend) for row in rows]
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
        """Delete a budget configuration row owned by the caller's authority level."""
        expected_author = self._resolve_write_author_level(
            scope_type=None,
            workspace_id=workspace_id,
            action="delete",
        )
        conditions = [
            AgentBudget.id == budget_id,
            AgentBudget.organization_id == self.organization_id,
            AgentBudget.author_level == expected_author.value,
        ]
        if workspace_id is not None:
            conditions.append(AgentBudget.workspace_id == workspace_id)
        row = await self.session.scalar(select(AgentBudget).where(*conditions))
        if row is None:
            raise TracecatNotFoundError(f"Budget {budget_id} not found")
        await self.session.delete(row)
        await self.session.flush()

    async def _unpriced_catalog_rows(
        self,
        catalog_ids: Collection[UUID] | sa.Select[tuple[UUID]],
        *,
        model_provider: str | None = None,
    ) -> list[UnpricedModelWarning]:
        if isinstance(catalog_ids, sa.Select):
            id_filter = AgentCatalog.id.in_(catalog_ids)
        else:
            ids = set(catalog_ids)
            if not ids:
                return []
            id_filter = AgentCatalog.id.in_(ids)
        conditions = [
            id_filter,
            or_(
                AgentCatalog.organization_id == self.organization_id,
                AgentCatalog.organization_id.is_(None),
            ),
        ]
        if model_provider is not None:
            conditions.append(AgentCatalog.model_provider == model_provider)
        rows = (
            (
                await self.session.execute(
                    select(
                        AgentCatalog.id,
                        AgentCatalog.organization_id,
                        AgentCatalog.model_provider,
                        AgentCatalog.model_name,
                        AgentCatalog.model_metadata,
                        AgentCatalog.matched_model_id,
                        AgentCatalog.match_source,
                    )
                    .where(*conditions)
                    .order_by(
                        AgentCatalog.model_provider.asc(), AgentCatalog.model_name.asc()
                    )
                )
            )
            .tuples()
            .all()
        )
        unpriced: list[UnpricedModelWarning] = []
        for (
            catalog_id,
            row_org_id,
            provider,
            model_name,
            metadata,
            matched_model_id,
            match_source,
        ) in rows:
            facts = resolve_catalog_row_facts(
                metadata,
                organization_id=row_org_id,
                model_provider=provider,
                matched_model_id=matched_model_id,
                match_source=match_source,
            )
            if not is_priceable_rates(facts.price_rates):
                unpriced.append(
                    UnpricedModelWarning(
                        catalog_id=catalog_id,
                        model_provider=provider,
                        model_name=model_name,
                    )
                )
        return unpriced

    async def _unpriced_models_in_scope(
        self,
        *,
        scope_type: AgentBudgetScope,
        scope_id: UUID,
        workspace_id: UUID | None,
        preset_catalog_id: UUID | None = None,
        credential_provider: str | None = None,
    ) -> list[UnpricedModelWarning]:
        if scope_type in _ORG_ONLY_SCOPES:
            access_conds = [AgentModelAccess.organization_id == self.organization_id]
            if scope_type is AgentBudgetScope.ORGANIZATION:
                access_conds.append(AgentModelAccess.workspace_id.is_(None))
            return await self._unpriced_catalog_rows(
                select(AgentModelAccess.catalog_id).where(*access_conds),
                model_provider=credential_provider,
            )

        if scope_type is AgentBudgetScope.AGENT_PRESET:
            if preset_catalog_id is not None:
                return await self._unpriced_catalog_rows([preset_catalog_id])
            default_model = await resolve_org_default_model(
                self.session, self.organization_id
            )
            if default_model is not None:
                facts = resolve_catalog_row_facts(
                    default_model.model_metadata,
                    organization_id=default_model.organization_id,
                    model_provider=default_model.model_provider,
                    matched_model_id=default_model.matched_model_id,
                    match_source=default_model.match_source,
                )
                if not is_priceable_rates(facts.price_rates):
                    return [
                        UnpricedModelWarning(
                            catalog_id=default_model.id,
                            model_provider=default_model.model_provider,
                            model_name=default_model.model_name,
                        )
                    ]
            return []

        # Workspace and session scopes both evaluate the workspace's effective catalog.
        effective_ws = (
            scope_id if scope_type is AgentBudgetScope.WORKSPACE else workspace_id
        )
        if effective_ws is not None:
            return await self._unpriced_catalog_rows(
                effective_catalog_ids(self.organization_id, effective_ws)
            )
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
            can_read_org = self.role.scopes is not None and has_scope(
                self.role.scopes, "org:settings:read"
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
