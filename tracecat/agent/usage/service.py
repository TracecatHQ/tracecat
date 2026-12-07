"""Add LLM call usage to agent session running totals."""

import uuid
from decimal import Decimal

from sqlalchemy import update

from tracecat.agent.catalog.pricing import lookup_list_rates, price_usage
from tracecat.agent.catalog.pricing_service import AgentCatalogPricingService
from tracecat.agent.gateway_providers import reports_billed_cost
from tracecat.agent.usage.types import LLMUsage, LLMUsageAttribution
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import AgentSession
from tracecat.identifiers import InternalServiceID
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService


class AgentSessionUsageService(BaseWorkspaceService):
    """Increment a session's LLM usage totals."""

    service_name = "agent_session_usage"

    async def add_llm_call(
        self,
        *,
        session_id: uuid.UUID,
        model_provider: str,
        catalog_id: uuid.UUID | None,
        usage: LLMUsage,
    ) -> None:
        """Add one call's tokens and cost in a single atomic UPDATE.

        Cost is the reported cost for providers that report their bill, else
        the catalog row's rates. With neither, the call only counts toward
        ``unpriced_call_count``.
        """
        cost = usage.reported_cost_usd if reports_billed_cost(model_provider) else None
        if cost is None and catalog_id is not None:
            cost = await self._catalog_cost(catalog_id, usage)
        priced_total = (
            {"unpriced_call_count": AgentSession.unpriced_call_count + 1}
            if cost is None
            else {"cost_usd": AgentSession.cost_usd + cost}
        )
        await self.session.execute(
            update(AgentSession)
            .where(
                AgentSession.id == session_id,
                AgentSession.workspace_id == self.workspace_id,
            )
            .values(
                input_tokens=AgentSession.input_tokens + usage.input_tokens,
                output_tokens=AgentSession.output_tokens + usage.output_tokens,
                cache_read_tokens=AgentSession.cache_read_tokens
                + usage.cache_read_tokens,
                cache_write_tokens=AgentSession.cache_write_tokens
                + usage.cache_write_tokens,
                # Usage is not session activity; keep the onupdate timestamp.
                updated_at=AgentSession.updated_at,
                **priced_total,
            )
            .execution_options(synchronize_session=False)
        )

    async def _catalog_cost(
        self, catalog_id: uuid.UUID, usage: LLMUsage
    ) -> Decimal | None:
        """Price ``usage`` at a catalog row's rates, writing back list rates it lacks."""
        pricing_service = AgentCatalogPricingService(self.session)
        pricing = await pricing_service.get_call_pricing(
            org_id=self.organization_id, catalog_id=catalog_id
        )
        if pricing is None:
            return None
        list_rates = pricing.list_rates
        if list_rates is None:
            list_rates = lookup_list_rates(
                pricing.model_provider, pricing.model_metadata
            )
            if list_rates is not None:
                await pricing_service.write_back_list_rates(pricing, list_rates)
        return price_usage(
            usage,
            customer_rates=pricing.customer_rates,
            list_rates=list_rates,
        )


async def record_llm_usage(
    attribution: LLMUsageAttribution,
    *,
    service_id: InternalServiceID,
    model_provider: str,
    catalog_id: uuid.UUID | None,
    usage: LLMUsage,
) -> None:
    """Record one LLM call against its session; failures are logged, never raised."""
    if usage == LLMUsage():
        # LiteLLM logs calls without usage, such as unbilled ones, as all zeros.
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
        async with AgentSessionUsageService.with_session(role=role) as service:
            await service.add_llm_call(
                session_id=attribution.session_id,
                model_provider=model_provider,
                catalog_id=catalog_id,
                usage=usage,
            )
            await service.session.commit()
    except Exception as exc:
        logger.warning(
            "Failed to record LLM usage",
            session_id=str(attribution.session_id),
            catalog_id=str(catalog_id) if catalog_id else None,
            workspace_id=str(attribution.workspace_id),
            error_type=type(exc).__name__,
        )
