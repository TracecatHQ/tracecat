"""Record LLM calls in the agent usage ledger, session totals, and scope counters."""

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy import Insert, and_, func, insert, or_, select, text
from sqlalchemy.dialects.postgresql import insert as postgres_insert

from tracecat.agent.metrics import record_usage_record_failure
from tracecat.agent.usage.enums import AgentBudgetScope
from tracecat.agent.usage.parsers import finite_number
from tracecat.agent.usage.types import LLMCallTarget, LLMUsage, LLMUsageAttribution
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import (
    AgentCatalog,
    AgentSession,
    AgentSessionUsage,
    AgentUsageCounter,
    AgentUsageEvent,
)
from tracecat.identifiers import InternalServiceID, OrganizationID, WorkspaceID
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService

# Bounds the whole write, including pool waits and session open, on the hot path.
_RECORD_TIMEOUT_SECONDS = 10
# Bounds hot-path waits on the totals row lock and the session key-share lock.
_STATEMENT_TIMEOUT = text(f"SET LOCAL statement_timeout = '{_RECORD_TIMEOUT_SECONDS}s'")
_TOTAL_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
)
_COUNTER_SUM_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
    "call_count",
    "unpriced_call_count",
)


def _rate(metadata: Mapping[str, Any], key: str) -> Decimal | None:
    number = finite_number(metadata.get(key))
    return Decimal(str(number)) if number is not None and number >= 0 else None


def cost_at_catalog_rates(
    usage: LLMUsage, model_metadata: Mapping[str, Any]
) -> Decimal | None:
    """Price ``usage`` at a catalog row's per-token list rates.

    None without both input and output rates. A missing cache rate falls back
    to the input rate.
    """
    input_rate = _rate(model_metadata, "input_cost_per_token")
    output_rate = _rate(model_metadata, "output_cost_per_token")
    if input_rate is None or output_rate is None:
        return None
    cache_read_rate = _rate(model_metadata, "cache_read_input_token_cost")
    cache_write_rate = _rate(model_metadata, "cache_creation_input_token_cost")
    return (
        usage.input_tokens * input_rate
        + usage.output_tokens * output_rate
        + usage.cache_read_tokens
        * (input_rate if cache_read_rate is None else cache_read_rate)
        + usage.cache_write_tokens
        * (input_rate if cache_write_rate is None else cache_write_rate)
    )


def _covering_counter_scopes(
    *,
    organization_id: OrganizationID,
    workspace_id: WorkspaceID,
    root_session_id: uuid.UUID,
    root_preset_id: uuid.UUID | None,
    credential_id: uuid.UUID | None,
) -> list[tuple[str, uuid.UUID, uuid.UUID | None]]:
    """Return every counter scope a call increments, sorted for deadlock-free locking."""
    scopes: list[tuple[str, uuid.UUID, uuid.UUID | None]] = [
        (AgentBudgetScope.ORGANIZATION.value, organization_id, None),
        (AgentBudgetScope.WORKSPACE.value, workspace_id, workspace_id),
        (AgentBudgetScope.SESSION.value, root_session_id, workspace_id),
    ]
    if root_preset_id is not None:
        scopes.append(
            (AgentBudgetScope.AGENT_PRESET.value, root_preset_id, workspace_id)
        )
    if credential_id is not None:
        scopes.append((AgentBudgetScope.CREDENTIAL.value, credential_id, None))
    # Canonical lock order prevents circular waits across concurrent calls.
    scopes.sort(key=lambda item: (item[0], str(item[1])))
    return scopes


def _add_to_session_usage_and_counters(
    ledger_insert: Insert,
    *,
    organization_id: OrganizationID,
    scopes: Sequence[tuple[str, uuid.UUID, uuid.UUID | None]],
) -> Insert:
    """Wrap a ledger insert so one statement updates session totals and scope counters.

    A session that does not exist, is in another workspace, or is deleted
    concurrently gets no ``agent_session_usage`` row. Scope counters always
    receive the ledger row's exact counts and DB-clock UTC month.
    """
    call = ledger_insert.returning(
        AgentUsageEvent.created_at,
        AgentUsageEvent.session_id,
        AgentUsageEvent.workspace_id,
        AgentUsageEvent.input_tokens,
        AgentUsageEvent.output_tokens,
        AgentUsageEvent.cache_read_tokens,
        AgentUsageEvent.cache_write_tokens,
        AgentUsageEvent.cost_usd,
    ).cte("call")
    totals = postgres_insert(AgentSessionUsage).from_select(
        ["session_id", "workspace_id", *_TOTAL_COLUMNS],
        select(
            call.c.session_id,
            call.c.workspace_id,
            call.c.input_tokens,
            call.c.output_tokens,
            call.c.cache_read_tokens,
            call.c.cache_write_tokens,
            call.c.cost_usd,
        )
        .join(
            AgentSession,
            and_(
                AgentSession.id == call.c.session_id,
                AgentSession.workspace_id == call.c.workspace_id,
            ),
        )
        # Blocks a concurrent session delete; one that commits first drops the row.
        .with_for_update(read=True, key_share=True, of=AgentSession),
    )
    session_columns = AgentSessionUsage.__table__.c
    session_sums = {
        name: session_columns[name] + totals.excluded[name] for name in _TOTAL_COLUMNS
    }
    # Unpriced calls leave cost unchanged, and the first priced call sets it.
    session_sums["cost_usd"] = func.coalesce(
        session_sums["cost_usd"], session_columns.cost_usd, totals.excluded.cost_usd
    )
    session_totals_cte = (
        totals.on_conflict_do_update(
            index_elements=[AgentSessionUsage.session_id], set_=session_sums
        )
        .returning(AgentSessionUsage.session_id)
        .cte("session_totals")
    )

    scope_values = (
        sa.values(
            sa.column("scope_type", sa.String(32)),
            sa.column("scope_id", sa.UUID),
            sa.column("scope_workspace_id", sa.UUID),
            name="scopes",
        )
        .data(list(scopes))
        .alias("scopes")
    )
    period_start = sa.cast(
        func.date_trunc("month", func.timezone("UTC", call.c.created_at)),
        sa.Date,
    )
    unpriced = sa.case((call.c.cost_usd.is_(None), 1), else_=0)
    counter_insert = postgres_insert(AgentUsageCounter).from_select(
        [
            "organization_id",
            "workspace_id",
            "scope_type",
            "scope_id",
            "period_start",
            *_COUNTER_SUM_COLUMNS,
        ],
        select(
            sa.literal(organization_id, type_=sa.UUID),
            scope_values.c.scope_workspace_id,
            scope_values.c.scope_type,
            scope_values.c.scope_id,
            period_start,
            call.c.input_tokens,
            call.c.output_tokens,
            call.c.cache_read_tokens,
            call.c.cache_write_tokens,
            func.coalesce(call.c.cost_usd, Decimal(0)),
            sa.literal(1),
            unpriced,
        )
        .select_from(call.join(scope_values, sa.true()))
        .order_by(scope_values.c.scope_type, scope_values.c.scope_id),
    )
    counter_columns = AgentUsageCounter.__table__.c
    counter_sums = {
        name: counter_columns[name] + counter_insert.excluded[name]
        for name in _COUNTER_SUM_COLUMNS
    }
    return counter_insert.on_conflict_do_update(
        index_elements=[
            AgentUsageCounter.organization_id,
            AgentUsageCounter.scope_type,
            AgentUsageCounter.scope_id,
            AgentUsageCounter.period_start,
        ],
        set_=counter_sums,
    ).add_cte(session_totals_cte)


class AgentUsageService(BaseWorkspaceService):
    """Append LLM calls to the agent usage ledger."""

    service_name = "agent_usage"

    async def add_llm_call(
        self,
        attribution: LLMUsageAttribution,
        *,
        service_id: InternalServiceID,
        target: LLMCallTarget,
        usage: LLMUsage,
    ) -> None:
        """Insert a completed call's ledger row and update session totals and counters.

        Cost is priced at the catalog row's list rates; without them, or
        without a catalog row, ``cost_usd`` is null on the ledger row.
        Subagent calls keep child attribution on the ledger row while
        counting against the root session and root preset counters only.
        """
        cost = await self._catalog_cost(target.catalog_id, usage)
        preset = target.subagent_preset
        preset_id, preset_version_id = (
            (preset.preset_id, preset.preset_version_id)
            if preset
            else (attribution.agent_preset_id, attribution.agent_preset_version_id)
        )
        effective_root_session_id = (
            attribution.root_session_id or attribution.session_id
        )
        # Subagent spend counts against the root session's preset only.
        budget_preset_id = attribution.root_preset_id or attribution.agent_preset_id
        effective_credential_id = (
            target.credential_id
            if target.credential_id is not None
            else attribution.credential_id
        )
        ledger_insert = insert(AgentUsageEvent).values(
            organization_id=self.organization_id,
            workspace_id=self.workspace_id,
            session_id=attribution.session_id,
            root_session_id=effective_root_session_id,
            credential_id=effective_credential_id,
            run_id=attribution.run_id,
            user_id=attribution.user_id,
            agent_preset_id=preset_id,
            agent_preset_version_id=preset_version_id,
            entity_type=attribution.entity_type,
            entity_id=attribution.entity_id,
            model_provider=target.model_provider,
            model_name=target.model_name,
            catalog_id=target.catalog_id,
            service_id=service_id,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            cost_usd=cost,
        )
        scopes = _covering_counter_scopes(
            organization_id=self.organization_id,
            workspace_id=self.workspace_id,
            root_session_id=effective_root_session_id,
            root_preset_id=budget_preset_id,
            credential_id=effective_credential_id,
        )
        await self.session.execute(
            _add_to_session_usage_and_counters(
                ledger_insert,
                organization_id=self.organization_id,
                scopes=scopes,
            )
        )

    async def _catalog_cost(
        self, catalog_id: uuid.UUID | None, usage: LLMUsage
    ) -> Decimal | None:
        """Price ``usage`` at a visible catalog row's list rates."""
        if catalog_id is None:
            return None
        metadata = await self.session.scalar(
            select(AgentCatalog.model_metadata).where(
                AgentCatalog.id == catalog_id,
                or_(
                    AgentCatalog.organization_id == self.organization_id,
                    AgentCatalog.organization_id.is_(None),
                ),
            )
        )
        return None if metadata is None else cost_at_catalog_rates(usage, metadata)


async def record_llm_usage(
    attribution: LLMUsageAttribution,
    *,
    service_id: InternalServiceID,
    target: LLMCallTarget,
    usage: LLMUsage,
) -> None:
    """Record one LLM call in the usage ledger; failures are logged, never raised."""
    if usage.is_empty:
        # A call that reported no usage is not counted.
        return
    role = Role(
        type="service",
        user_id=None,
        service_id=service_id,
        workspace_id=attribution.workspace_id,
        organization_id=attribution.organization_id,
        scopes=SERVICE_PRINCIPAL_SCOPES[service_id],
    )
    try:
        async with (
            asyncio.timeout(_RECORD_TIMEOUT_SECONDS),
            AgentUsageService.with_session(role=role) as service,
        ):
            await service.session.execute(_STATEMENT_TIMEOUT)
            await service.add_llm_call(
                attribution, service_id=service_id, target=target, usage=usage
            )
            await service.session.commit()
    except Exception as exc:
        record_usage_record_failure(service_id=service_id)
        logger.warning(
            "Failed to record LLM usage",
            session_id=str(attribution.session_id),
            catalog_id=str(target.catalog_id) if target.catalog_id else None,
            workspace_id=str(attribution.workspace_id),
            service_id=service_id,
            error_type=type(exc).__name__,
        )
