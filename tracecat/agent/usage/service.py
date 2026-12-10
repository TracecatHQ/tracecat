"""Record LLM calls in the agent usage ledger."""

import uuid
from decimal import Decimal

from opentelemetry import metrics
from sqlalchemy import insert

from tracecat.agent.catalog.pricing import price_usage
from tracecat.agent.catalog.pricing_service import AgentCatalogPricingService
from tracecat.agent.gateway_providers import reports_billed_cost
from tracecat.agent.usage.enums import AgentUsageKind
from tracecat.agent.usage.types import LLMCallTarget, LLMUsage, LLMUsageAttribution
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import AgentUsage
from tracecat.identifiers import InternalServiceID
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService

_RECORD_FAILURES = metrics.get_meter("tracecat.agent.usage").create_counter(
    "agent.usage.record_failures",
    description="LLM calls whose usage could not be recorded, by recording service.",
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
        """Insert one ledger row for a completed call.

        Cost is the reported cost for providers that report their bill, else
        the catalog row's rates. With neither, ``cost_usd`` is null.
        """
        cost = (
            usage.reported_cost_usd
            if reports_billed_cost(target.model_provider)
            else None
        )
        if cost is None and target.catalog_id is not None:
            cost = await self._catalog_cost(target.catalog_id, usage)
        preset = target.subagent_preset
        await self.session.execute(
            insert(AgentUsage).values(
                kind=AgentUsageKind.LLM_CALL,
                organization_id=self.organization_id,
                workspace_id=self.workspace_id,
                session_id=attribution.session_id,
                run_id=attribution.run_id,
                user_id=attribution.user_id,
                agent_preset_id=preset.preset_id
                if preset
                else attribution.agent_preset_id,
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
            await service.add_llm_call(
                attribution, service_id=service_id, target=target, usage=usage
            )
            await service.session.commit()
    except Exception as exc:
        _RECORD_FAILURES.add(1, {"service_id": service_id})
        logger.warning(
            "Failed to record LLM usage",
            session_id=str(attribution.session_id),
            catalog_id=str(target.catalog_id) if target.catalog_id else None,
            workspace_id=str(attribution.workspace_id),
            service_id=service_id,
            error_type=type(exc).__name__,
        )
