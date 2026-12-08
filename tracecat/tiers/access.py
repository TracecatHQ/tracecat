"""Shared entitlement access helpers."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from tracecat import config
from tracecat.db.engine import (
    SupportsExecute,
    get_async_session_auth_context_manager,
    is_auth_pool_session,
)
from tracecat.db.models import OrganizationTier, Tier
from tracecat.exceptions import EntitlementRequired
from tracecat.identifiers import OrganizationID
from tracecat.tiers import defaults as tier_defaults
from tracecat.tiers.enums import Entitlement
from tracecat.tiers.exceptions import DefaultTierNotConfiguredError

ENTITLEMENT_CACHE_MAXSIZE: Final = 4096
ENTITLEMENT_CACHE_TTL_SECONDS: Final = 30.0

_entitlement_cache_lock = threading.Lock()
_entitlement_cache: OrderedDict[OrganizationID, tuple[float, frozenset[str]]] = (
    OrderedDict()
)
_in_flight_entitlement_loads: dict[
    OrganizationID, tuple[int, asyncio.Task[frozenset[str]]]
] = {}
_entitlement_cache_generation: int = 0


def invalidate_org_entitlement_cache(org_id: OrganizationID | None = None) -> None:
    """Evict cached organization entitlements after tier or override writes.

    Pass ``org_id`` for single-organization updates or ``None`` when a tier or
    default-tier change can affect multiple organizations.
    """
    global _entitlement_cache_generation
    with _entitlement_cache_lock:
        _entitlement_cache_generation += 1
        if org_id is None:
            _entitlement_cache.clear()
            _in_flight_entitlement_loads.clear()
            return
        _entitlement_cache.pop(org_id, None)
        _in_flight_entitlement_loads.pop(org_id, None)


def _get_cached_org_entitlements(org_id: OrganizationID) -> frozenset[str] | None:
    with _entitlement_cache_lock:
        entry = _entitlement_cache.get(org_id)
        if entry is None:
            return None
        expires_at, enabled = entry
        if time.monotonic() >= expires_at:
            _entitlement_cache.pop(org_id, None)
            return None
        _entitlement_cache.move_to_end(org_id)
        return enabled


def _store_cached_org_entitlements(
    org_id: OrganizationID,
    enabled: frozenset[str],
    *,
    generation: int,
) -> None:
    with _entitlement_cache_lock:
        if _entitlement_cache_generation != generation:
            return
        _entitlement_cache[org_id] = (
            time.monotonic() + ENTITLEMENT_CACHE_TTL_SECONDS,
            enabled,
        )
        _entitlement_cache.move_to_end(org_id)
        while len(_entitlement_cache) > ENTITLEMENT_CACHE_MAXSIZE:
            _entitlement_cache.popitem(last=False)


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


async def _load_org_entitlements_via_auth_pool(
    org_id: OrganizationID,
    *,
    generation: int,
) -> frozenset[str]:
    async with get_async_session_auth_context_manager() as auth_session:
        enabled = await _resolve_org_entitlements(auth_session, org_id)
    _store_cached_org_entitlements(org_id, enabled, generation=generation)
    return enabled


async def _get_org_entitlements(
    session: SupportsExecute,
    org_id: OrganizationID,
) -> frozenset[str]:
    if (cached := _get_cached_org_entitlements(org_id)) is not None:
        return cached

    # Callers passing their active RLS-bypassed auth-bulkhead handle (e.g. API
    # key / SCIM auth) reuse it directly on a cold cache miss so they never
    # attempt a nested auth-pool checkout, while non-auth sessions can never
    # populate the process-wide cache from an RLS-restricted view.
    if is_auth_pool_session(session):
        with _entitlement_cache_lock:
            generation = _entitlement_cache_generation
        enabled = await _resolve_org_entitlements(session, org_id)
        _store_cached_org_entitlements(org_id, enabled, generation=generation)
        return enabled

    loop = asyncio.get_running_loop()
    with _entitlement_cache_lock:
        in_flight = _in_flight_entitlement_loads.get(org_id)
        if (
            in_flight is not None
            and in_flight[0] == _entitlement_cache_generation
            and in_flight[1].get_loop() is loop
        ):
            existing_task = in_flight[1]
        else:
            existing_task = None
            generation = _entitlement_cache_generation
            task = loop.create_task(
                _load_org_entitlements_via_auth_pool(org_id, generation=generation)
            )
            entry = (generation, task)
            _in_flight_entitlement_loads[org_id] = entry

    if existing_task is not None:
        return await asyncio.shield(existing_task)

    def _cleanup(done: asyncio.Task[frozenset[str]]) -> None:
        with _entitlement_cache_lock:
            if _in_flight_entitlement_loads.get(org_id) is entry:
                _in_flight_entitlement_loads.pop(org_id, None)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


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
        await _get_org_entitlements(session, org_id)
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
