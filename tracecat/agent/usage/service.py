"""Record LLM calls in the agent usage ledger and their sessions' totals."""

import asyncio
import uuid
from decimal import Decimal

from sqlalchemy import Insert, and_, func, insert, or_, select, text
from sqlalchemy.dialects.postgresql import insert as postgres_insert

from tracecat.agent.catalog.server_facts import resolve_catalog_row_facts
from tracecat.agent.metrics import record_usage_record_failure
from tracecat.agent.usage.pricing import cost_at_catalog_rates
from tracecat.agent.usage.types import LLMCallTarget, LLMUsage, LLMUsageAttribution
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import (
    AgentCatalog,
    AgentSession,
    AgentSessionUsage,
    AgentUsageEvent,
)
from tracecat.identifiers import InternalServiceID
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

__all__ = [
    "AgentUsageService",
    "record_llm_usage",
]


def _add_to_session_usage(ledger_insert: Insert) -> Insert:
    """Wrap a ledger insert so the same statement adds it to its session's totals.

    A session that does not exist, is in another workspace, or is deleted
    concurrently gets no totals.
    """
    call = ledger_insert.returning(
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
    columns = AgentSessionUsage.__table__.c
    sums = {name: columns[name] + totals.excluded[name] for name in _TOTAL_COLUMNS}
    # Unpriced calls leave cost unchanged, and the first priced call sets it.
    sums["cost_usd"] = func.coalesce(
        sums["cost_usd"], columns.cost_usd, totals.excluded.cost_usd
    )
    return totals.on_conflict_do_update(
        index_elements=[AgentSessionUsage.session_id], set_=sums
    )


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
        """Insert a completed call's ledger row and add it to its session's totals.

        Cost is priced at the catalog row's list rates; without them, or
        without a catalog row, ``cost_usd`` is null.
        """
        cost = await self._catalog_cost(target.catalog_id, usage)
        preset = target.subagent_preset
        preset_id, preset_version_id = (
            (preset.preset_id, preset.preset_version_id)
            if preset
            else (attribution.agent_preset_id, attribution.agent_preset_version_id)
        )
        ledger_insert = insert(AgentUsageEvent).values(
            organization_id=self.organization_id,
            workspace_id=self.workspace_id,
            session_id=attribution.session_id,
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
        await self.session.execute(_add_to_session_usage(ledger_insert))

    async def _catalog_cost(
        self, catalog_id: uuid.UUID | None, usage: LLMUsage
    ) -> Decimal | None:
        """Price ``usage`` at a visible catalog row's resolved list rates."""
        if catalog_id is None:
            return None
        row = (
            await self.session.execute(
                select(
                    AgentCatalog.organization_id,
                    AgentCatalog.model_provider,
                    AgentCatalog.model_name,
                    AgentCatalog.model_metadata,
                    AgentCatalog.matched_model_id,
                    AgentCatalog.match_suggestions_dismissed,
                ).where(
                    AgentCatalog.id == catalog_id,
                    or_(
                        AgentCatalog.organization_id == self.organization_id,
                        AgentCatalog.organization_id.is_(None),
                    ),
                )
            )
        ).one_or_none()
        if row is None:
            return None
        (
            organization_id,
            model_provider,
            model_name,
            metadata,
            matched_model_id,
            match_suggestions_dismissed,
        ) = row
        facts = resolve_catalog_row_facts(
            metadata,
            organization_id=organization_id,
            model_provider=model_provider,
            model_name=model_name,
            matched_model_id=matched_model_id,
            match_suggestions_dismissed=match_suggestions_dismissed,
        )
        return (
            None
            if not facts.price_rates
            else cost_at_catalog_rates(usage, facts.price_rates)
        )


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
