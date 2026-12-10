"""Record LLM calls in the agent usage ledger and their sessions' totals."""

import uuid
from decimal import Decimal

from sqlalchemy import Insert, and_, case, func, insert, literal, select, text
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.exc import IntegrityError

from tracecat.agent.catalog.pricing import price_usage
from tracecat.agent.catalog.pricing_service import AgentCatalogPricingService
from tracecat.agent.gateway_providers import reports_billed_cost
from tracecat.agent.metrics import record_usage_record_failure
from tracecat.agent.usage.types import LLMCallTarget, LLMUsage, LLMUsageAttribution
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.errors import is_foreign_key_violation
from tracecat.db.models import AgentSession, AgentSessionUsage, AgentUsage
from tracecat.identifiers import InternalServiceID
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService

_STATEMENT_TIMEOUT = text("SET LOCAL statement_timeout = '10s'")
_SESSION_USAGE_SESSION_FOREIGN_KEY = (
    "fk_agent_session_usage_session_id_workspace_id_agent_session"
)
_TOTAL_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
    "unpriced_calls",
)


def _add_to_session_usage(ledger_insert: Insert) -> Insert:
    """Wrap a ledger insert so the same statement adds it to its session's totals.

    A session that does not exist, or is in another workspace, gets no totals.
    """
    call = ledger_insert.returning(
        AgentUsage.session_id,
        AgentUsage.workspace_id,
        AgentUsage.input_tokens,
        AgentUsage.output_tokens,
        AgentUsage.cache_read_tokens,
        AgentUsage.cache_write_tokens,
        AgentUsage.cost_usd,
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
            func.coalesce(call.c.cost_usd, 0),
            case((call.c.cost_usd.is_(None), literal(1)), else_=literal(0)),
        ).join(
            AgentSession,
            and_(
                AgentSession.id == call.c.session_id,
                AgentSession.workspace_id == call.c.workspace_id,
            ),
        ),
    )
    return totals.on_conflict_do_update(
        index_elements=[AgentSessionUsage.session_id],
        set_={
            name: getattr(AgentSessionUsage, name) + getattr(totals.excluded, name)
            for name in _TOTAL_COLUMNS
        },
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
        add_to_session_usage: bool = True,
    ) -> None:
        """Insert one ledger row for a completed call.

        Cost is the reported cost for providers that report their bill, else
        the catalog row's rates. With neither, ``cost_usd`` is null. With
        ``add_to_session_usage``, the same statement adds the call to its
        session's totals.
        """
        cost = (
            usage.reported_cost_usd
            if reports_billed_cost(target.model_provider)
            else None
        )
        if cost is None and target.catalog_id is not None:
            cost = await self._catalog_cost(target.catalog_id, usage)
        preset = target.subagent_preset
        ledger_insert = insert(AgentUsage).values(
            organization_id=self.organization_id,
            workspace_id=self.workspace_id,
            session_id=attribution.session_id,
            run_id=attribution.run_id,
            user_id=attribution.user_id,
            agent_preset_id=preset.preset_id if preset else attribution.agent_preset_id,
            agent_preset_version_id=preset.preset_version_id
            if preset
            else attribution.agent_preset_version_id,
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
        await self.session.execute(
            _add_to_session_usage(ledger_insert)
            if add_to_session_usage
            else ledger_insert
        )

    async def _catalog_cost(
        self, catalog_id: uuid.UUID, usage: LLMUsage
    ) -> Decimal | None:
        """Price ``usage`` at a catalog row's rates."""
        pricing = await AgentCatalogPricingService(self.session).get_call_rates(
            org_id=self.organization_id, catalog_id=catalog_id
        )
        if pricing is None:
            return None
        return price_usage(
            usage,
            customer_rates=pricing.customer_rates,
            list_rates=pricing.list_rates,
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
        async with AgentUsageService.with_session(role=role) as service:
            await service.session.execute(_STATEMENT_TIMEOUT)
            try:
                await service.add_llm_call(
                    attribution, service_id=service_id, target=target, usage=usage
                )
            except IntegrityError as exc:
                if not is_foreign_key_violation(
                    exc, _SESSION_USAGE_SESSION_FOREIGN_KEY
                ):
                    raise
                # The session was deleted mid-write; keep the ledger row alone.
                await service.session.rollback()
                await service.session.execute(_STATEMENT_TIMEOUT)
                await service.add_llm_call(
                    attribution,
                    service_id=service_id,
                    target=target,
                    usage=usage,
                    add_to_session_usage=False,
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
