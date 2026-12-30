"""Shared entitlement access helpers."""

from __future__ import annotations

from typing import Final

from async_lru import alru_cache
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from tracecat import config
from tracecat.db.engine import (
    AuthSession,
    SupportsExecute,
    get_async_session_auth_context_manager,
)
from tracecat.db.models import OrganizationTier, Tier
from tracecat.exceptions import EntitlementRequired
from tracecat.identifiers import OrganizationID
from tracecat.tiers import defaults as tier_defaults
from tracecat.tiers.enums import Entitlement
from tracecat.tiers.exceptions import DefaultTierNotConfiguredError

ENTITLEMENT_CACHE_MAXSIZE: Final = 4096
ENTITLEMENT_CACHE_TTL_SECONDS: Final = 30.0


def invalidate_org_entitlement_cache(org_id: OrganizationID | None = None) -> None:
    """Evict cached organization entitlements after tier or override writes.

    Pass ``org_id`` for single-organization updates or ``None`` when a tier or
    default-tier change can affect multiple organizations. An in-flight load for
    an evicted organization still answers its waiters but is not cached.
    """
    if org_id is None:
        _get_org_entitlements.cache_clear()
    else:
        _get_org_entitlements.cache_invalidate(org_id)


async def get_org_tier_and_resolved_tier(
    session: SupportsExecute,
    org_id: OrganizationID,
) -> tuple[OrganizationTier | None, Tier]:
    """Resolve the org tier row (if any) and the effective base tier.

    If an org has an assigned tier, that tier is returned.
    Otherwise, the active default tier is returned.

    Raises:
        DefaultTierNotConfiguredError: If no effective tier can be resolved.
    """
    org_tier_stmt = (
        select(OrganizationTier)
        .options(joinedload(OrganizationTier.tier))
        .where(OrganizationTier.organization_id == org_id)
    )
    org_tier_result = await session.execute(org_tier_stmt)
    org_tier = org_tier_result.scalar_one_or_none()

    if org_tier is not None and org_tier.tier is not None:
        return org_tier, org_tier.tier

    default_tier_stmt = select(Tier).where(
        Tier.is_default.is_(True), Tier.is_active.is_(True)
    )
    default_tier_result = await session.execute(default_tier_stmt)
    default_tier = default_tier_result.scalar_one_or_none()
    if default_tier is None:
        raise DefaultTierNotConfiguredError
    return org_tier, default_tier


async def _resolve_org_entitlements(
    session: SupportsExecute,
    org_id: OrganizationID,
) -> frozenset[str]:
    org_tier, tier = await get_org_tier_and_resolved_tier(session, org_id)
    resolved: dict[str, bool] = {
        key: bool(value) for key, value in (tier.entitlements or {}).items()
    }
    if org_tier is not None and org_tier.entitlement_overrides:
        for key, override in org_tier.entitlement_overrides.items():
            if override is not None:
                resolved[key] = bool(override)
    return frozenset(key for key, enabled in resolved.items() if enabled)


# Per process, and only the API reaches it, from its single event loop.
# alru_cache futures belong to one loop, so it must not be shared across loops.
@alru_cache(maxsize=ENTITLEMENT_CACHE_MAXSIZE, ttl=ENTITLEMENT_CACHE_TTL_SECONDS)
async def _get_org_entitlements(org_id: OrganizationID) -> frozenset[str]:
    """Load one organization's entitlements through the RLS-bypassed auth pool.

    Uses its own session so a request's RLS-restricted view can never populate
    the process-wide cache. Concurrent misses share one load. A caller already
    holding an auth-pool session must read live instead: a cold miss here would
    be a nested auth-pool checkout, which raises.
    """
    async with get_async_session_auth_context_manager() as auth_session:
        return await _resolve_org_entitlements(auth_session, org_id)


def get_default_enabled_entitlements() -> frozenset[str]:
    """Return the static entitlement keys enabled in single-tenant defaults."""
    defaults = tier_defaults.DEFAULT_ENTITLEMENTS.model_dump()
    return frozenset(
        entitlement.value
        for entitlement in Entitlement
        if bool(defaults.get(entitlement.value, False))
    )


async def get_org_enabled_entitlements(
    session: AuthSession,
    org_id: OrganizationID,
) -> frozenset[str]:
    """Return all enabled entitlement keys for an organization (live DB read).

    Requires an RLS-bypassed ``AuthSession`` so an invisible
    ``organization_tier`` row can never silently fall back to the default tier.
    In single-tenant mode, returns ``get_default_enabled_entitlements()``
    without querying the database.
    """
    if not config.TRACECAT__EE_MULTI_TENANT:
        return get_default_enabled_entitlements()
    return await _resolve_org_entitlements(session, org_id)


async def is_org_entitled(
    session: SupportsExecute,
    org_id: OrganizationID,
    entitlement: Entitlement,
    *,
    use_cache: bool = False,
) -> bool:
    """Check if an organization has a specific entitlement.

    Reads live database state by default so credential authentication paths,
    conditional branches in mutations, restrictions that fail open on denial,
    and durable background consumers never act on a stale cross-worker entry.
    Callers of the default live path must supply a session that is either
    RLS-bypassed or scoped to ``org_id`` so ``organization_tier`` is visible.
    Pass ``use_cache=True`` only on fail-closed interactive HTTP router gates
    (such as router ``check_entitlement``) where a bounded 30 s per-worker lag
    is acceptable.
    """
    if not config.TRACECAT__EE_MULTI_TENANT:
        # Single-tenant mode: use static OSS/self-host defaults instead of DB tiers.
        return bool(
            getattr(tier_defaults.DEFAULT_ENTITLEMENTS, entitlement.value, False)
        )

    enabled = (
        await _get_org_entitlements(org_id)
        if use_cache
        else await _resolve_org_entitlements(session, org_id)
    )
    return entitlement.value in enabled


async def require_org_entitlement(
    session: AsyncSession,
    org_id: OrganizationID,
    entitlement: Entitlement,
    *,
    use_cache: bool = False,
) -> None:
    """Require a specific organization entitlement (live by default; opt in via ``use_cache=True``)."""
    if not await is_org_entitled(session, org_id, entitlement, use_cache=use_cache):
        raise EntitlementRequired(entitlement.value)
