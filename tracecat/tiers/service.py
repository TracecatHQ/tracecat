"""Tier management service."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from tracecat import config
from tracecat.authz.controls import require_scope
from tracecat.db.models import Organization, OrganizationTier, Tier
from tracecat.service import BaseOrgService, BaseService
from tracecat.tiers import defaults as tier_defaults
from tracecat.tiers.access import (
    get_org_tier_and_resolved_tier,
    invalidate_org_entitlement_cache,
)
from tracecat.tiers.enums import ConcurrencyLimitName
from tracecat.tiers.exceptions import (
    DefaultTierNotConfiguredError,
    OrganizationNotFoundError,
)
from tracecat.tiers.schemas import (
    ConcurrencyLimitRead,
    EffectiveEntitlements,
    EffectiveLimits,
    OrganizationLimitsRead,
)
from tracecat.tiers.usage import read_concurrency_usage

if TYPE_CHECKING:
    from tracecat.identifiers import OrganizationID


class TierService(BaseService):
    """Manages organization tiers."""

    service_name = "tier"

    async def get_tier(self, tier_id: uuid.UUID) -> Tier | None:
        """Get tier by ID."""
        stmt = select(Tier).where(Tier.id == tier_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_default_tier(self) -> Tier | None:
        """Get the default tier for new organizations.

        Returns None if no default tier exists (migration hasn't run yet).
        """
        stmt = select(Tier).where(Tier.is_default.is_(True), Tier.is_active.is_(True))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_org_tier(self, org_id: OrganizationID) -> OrganizationTier | None:
        """Get tier assignment for an organization."""
        stmt = (
            select(OrganizationTier)
            .options(selectinload(OrganizationTier.tier))
            .where(OrganizationTier.organization_id == org_id)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_or_create_org_tier(self, org_id: OrganizationID) -> OrganizationTier:
        """Get existing org tier or create with default tier.

        If no OrganizationTier exists for the org, creates one with the default tier.
        """
        org_tier = await self.get_org_tier(org_id)
        if org_tier is not None:
            return org_tier

        # Get default tier - required for creating new org tiers
        default_tier = await self.get_default_tier()
        if default_tier is None:
            raise DefaultTierNotConfiguredError

        # Verify org exists
        org_stmt = select(Organization).where(Organization.id == org_id)
        result = await self.session.execute(org_stmt)
        org = result.scalar_one_or_none()
        if org is None:
            raise OrganizationNotFoundError(org_id)

        org_tier = OrganizationTier(organization_id=org_id, tier_id=default_tier.id)
        self.session.add(org_tier)
        await self.session.commit()
        invalidate_org_entitlement_cache(org_id)
        await self.session.refresh(org_tier)

        # Load the tier relationship
        stmt = (
            select(OrganizationTier)
            .options(selectinload(OrganizationTier.tier))
            .where(OrganizationTier.id == org_tier.id)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def get_effective_limits(self, org_id: OrganizationID) -> EffectiveLimits:
        """Get effective limits (org override or tier default).

        In single-tenant mode, returns static OSS/self-host defaults.
        In multi-tenant mode, uses the org-assigned tier if present,
        otherwise falls back to the active default tier.

        Raises:
            DefaultTierNotConfiguredError: If no active default tier exists
                and the organization has no assigned tier.
        """
        if not config.TRACECAT__EE_MULTI_TENANT:
            return tier_defaults.DEFAULT_LIMITS.model_copy()

        org_tier, tier = await get_org_tier_and_resolved_tier(self.session, org_id)

        org_api_rate_limit = org_tier.api_rate_limit if org_tier is not None else None
        org_api_burst_capacity = (
            org_tier.api_burst_capacity if org_tier is not None else None
        )
        org_max_concurrent_workflows = (
            org_tier.max_concurrent_workflows if org_tier is not None else None
        )
        org_max_actions_per_workflow = (
            org_tier.max_action_executions_per_workflow
            if org_tier is not None
            else None
        )
        org_max_concurrent_actions = (
            org_tier.max_concurrent_actions if org_tier is not None else None
        )
        org_max_concurrent_tool_calls = (
            org_tier.max_concurrent_tool_calls if org_tier is not None else None
        )
        org_max_concurrent_agent_turns = (
            org_tier.max_concurrent_agent_turns if org_tier is not None else None
        )

        def resolve(org_value: int | None, tier_value: int | None) -> int | None:
            """Resolve value: org override takes precedence, then tier default."""
            return org_value if org_value is not None else tier_value

        return EffectiveLimits(
            api_rate_limit=resolve(org_api_rate_limit, tier.api_rate_limit),
            api_burst_capacity=resolve(org_api_burst_capacity, tier.api_burst_capacity),
            max_concurrent_workflows=resolve(
                org_max_concurrent_workflows,
                tier.max_concurrent_workflows,
            ),
            max_action_executions_per_workflow=resolve(
                org_max_actions_per_workflow,
                tier.max_action_executions_per_workflow,
            ),
            max_concurrent_actions=resolve(
                org_max_concurrent_actions,
                tier.max_concurrent_actions,
            ),
            max_concurrent_tool_calls=resolve(
                org_max_concurrent_tool_calls,
                tier.max_concurrent_tool_calls,
            ),
            max_concurrent_agent_turns=resolve(
                org_max_concurrent_agent_turns,
                tier.max_concurrent_agent_turns,
            ),
        )

    async def get_effective_entitlements(
        self, org_id: OrganizationID
    ) -> EffectiveEntitlements:
        """Get effective entitlements (org override or tier default).

        In single-tenant mode, returns static OSS/self-host defaults.
        In multi-tenant mode, uses the org-assigned tier if present,
        otherwise falls back to the active default tier.

        Raises:
            DefaultTierNotConfiguredError: If no active default tier exists
                and the organization has no assigned tier.
        """
        if not config.TRACECAT__EE_MULTI_TENANT:
            return tier_defaults.DEFAULT_ENTITLEMENTS.model_copy()

        org_tier, tier = await get_org_tier_and_resolved_tier(self.session, org_id)
        tier_entitlements = tier.entitlements or {}
        overrides = org_tier.entitlement_overrides or {} if org_tier is not None else {}

        def resolve_entitlement(key: str, default: bool = False) -> bool:
            """Resolve entitlement: org override takes precedence, then tier default."""
            if key in overrides:
                return overrides[key]  # ty: ignore[non-literal-typed-dict-key]
            return tier_entitlements.get(key, default)

        return EffectiveEntitlements(
            custom_registry=resolve_entitlement("custom_registry"),
            git_sync=resolve_entitlement("git_sync"),
            agent_addons=resolve_entitlement("agent_addons"),
            case_addons=resolve_entitlement("case_addons"),
            rbac_addons=resolve_entitlement("rbac_addons"),
            service_accounts=resolve_entitlement("service_accounts"),
            workspace_chat=resolve_entitlement("workspace_chat"),
            multi_workspace=resolve_entitlement("multi_workspace"),
            external_secret_stores=resolve_entitlement("external_secret_stores"),
            agent_channels=resolve_entitlement("agent_channels"),
            semantic_search=resolve_entitlement("semantic_search"),
            forms=resolve_entitlement("forms"),
            tunnels=resolve_entitlement("tunnels"),
            agent_runtime_preview=resolve_entitlement("agent_runtime_preview"),
            agent_runtime_workflows=resolve_entitlement("agent_runtime_workflows"),
            agent_channels_preview=resolve_entitlement("agent_channels_preview"),
            object_triggers=resolve_entitlement("object_triggers"),
            trigger_targets=resolve_entitlement("trigger_targets"),
            event_queue=resolve_entitlement("event_queue"),
            table_triggers=resolve_entitlement("table_triggers"),
            custom_branding=resolve_entitlement("custom_branding"),
            custom_views=resolve_entitlement("custom_views"),
            case_import_export=resolve_entitlement("case_import_export"),
        )


class OrgLimitsService(BaseOrgService):
    """Reads the current organization's limits for its members."""

    service_name = "org_limits"

    @require_scope("org:read")
    async def get_limits(self) -> OrganizationLimitsRead:
        """Get each concurrency limit with its observed usage.

        Usage that can't be read is reported as unknown, never as zero.
        """
        limits = await TierService(self.session).get_effective_limits(
            self.organization_id
        )
        usage = await read_concurrency_usage(self.organization_id, limits)
        values = {
            ConcurrencyLimitName.MAX_CONCURRENT_WORKFLOWS: limits.max_concurrent_workflows,
            ConcurrencyLimitName.MAX_CONCURRENT_ACTIONS: limits.max_concurrent_actions,
            ConcurrencyLimitName.MAX_CONCURRENT_TOOL_CALLS: limits.max_concurrent_tool_calls,
            ConcurrencyLimitName.MAX_CONCURRENT_AGENT_TURNS: limits.max_concurrent_agent_turns,
        }
        concurrency: list[ConcurrencyLimitRead] = []
        for name in ConcurrencyLimitName:
            observed = usage.get(name)
            concurrency.append(
                ConcurrencyLimitRead(
                    name=name,
                    limit=values[name],
                    in_use=observed.in_use if observed else None,
                    observed_at=observed.observed_at if observed else None,
                )
            )
        return OrganizationLimitsRead(concurrency=concurrency)
