"""Registry resolver for versioned action resolution from manifests.

Provides O(1) action resolution using registry locks with action-level bindings.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

from aiocache import Cache, cached
from async_lru import alru_cache
from pydantic import ValidationError
from sqlalchemy import Text, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_registry import RegistrySecretType

from tracecat.db.engine import (
    get_async_session_context_manager,
    get_async_session_tenant_context_manager,
)
from tracecat.db.models import (
    PlatformRegistryRepository,
    PlatformRegistryVersion,
    RegistryRepository,
    RegistryVersion,
)
from tracecat.exceptions import EntitlementRequired, RegistryError
from tracecat.executor.schemas import ActionImplementation
from tracecat.identifiers import OrganizationID
from tracecat.logger import logger
from tracecat.registry.actions.schemas import RegistryActionImplValidator
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.versions.schemas import (
    RegistryVersionManifest,
    RegistryVersionManifestAction,
)
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement

PLATFORM_MANIFEST_CACHE_SIZE = 8
ORG_MANIFEST_CACHE_SIZE = 32
MANIFEST_CACHE_TTL_SECONDS = 60


@dataclass(frozen=True, slots=True)
class ManifestCacheEntry:
    """Cached registry manifest with lazily populated action implementations."""

    manifest: RegistryVersionManifest
    impl_index: dict[str, ActionImplementation] = field(default_factory=dict)


def _parse_manifest(manifest_json: str) -> RegistryVersionManifest:
    """Validate a registry version manifest from its JSONB text.

    Pydantic's JSON parser caps nesting depth, which JSONB does not, so text it
    rejects is validated again from ``json.loads``. ``orjson`` is not used
    because it turns integers beyond 64 bits into floats.
    """
    try:
        return RegistryVersionManifest.model_validate_json(manifest_json)
    except ValidationError:
        return RegistryVersionManifest.model_validate(json.loads(manifest_json))


def _build_action_impl(
    action_name: str,
    manifest_action: RegistryVersionManifestAction,
    origin: str,
) -> ActionImplementation:
    """Build an ActionImplementation for a single manifest action."""
    impl = RegistryActionImplValidator.validate_python(manifest_action.implementation)

    if impl.type == "udf":
        return ActionImplementation(
            type="udf",
            action_name=action_name,
            module=impl.module,
            name=impl.name,
            origin=origin,
        )
    if impl.type == "template":
        return ActionImplementation(
            type="template",
            action_name=action_name,
            template_definition=impl.template_action.definition.model_dump(mode="json"),
            origin=origin,
        )
    raise ValueError(f"Unknown implementation type: {impl}")


async def _fetch_manifest_json(
    session: AsyncSession,
    origin: str,
    version: str,
    organization_id: OrganizationID | None,
) -> str:
    """Fetch raw manifest JSON text from database for a specific origin and version.

    Routes to platform tables for the base registry (tracecat-registry),
    otherwise queries org-scoped tables.

    Both table hierarchies share the same structure via BaseRegistryVersion/BaseRegistryRepository,
    differing only in org-scoping.
    """
    is_platform = origin == DEFAULT_REGISTRY_ORIGIN

    # Select models based on whether this is platform or org-scoped
    if is_platform:
        version_model = PlatformRegistryVersion
        repo_model = PlatformRegistryRepository
    else:
        version_model = RegistryVersion
        repo_model = RegistryRepository

    statement = (
        select(cast(version_model.manifest, Text))
        .join(
            repo_model,
            version_model.repository_id == repo_model.id,
        )
        .where(
            repo_model.origin == origin,
            version_model.version == version,
        )
    )

    # Add org filter only for org-scoped tables
    if not is_platform:
        if organization_id is None:
            raise ValueError("organization_id is required for org registry manifests")
        statement = statement.where(
            RegistryRepository.organization_id == organization_id,
            RegistryVersion.organization_id == organization_id,
        )

    result = await session.execute(statement)
    manifest_json = result.scalar_one_or_none()

    if manifest_json is None:
        table_type = "Platform registry" if is_platform else "Registry"
        raise RegistryError(
            f"{table_type} version not found: origin={origin!r}, version={version!r}"
        )

    return manifest_json


async def _load_manifest_entry(
    origin: str,
    version: str,
    organization_id: OrganizationID | None,
) -> ManifestCacheEntry:
    """Fetch one manifest, close the DB session, and parse off the event loop."""
    # Platform registry tables carry no RLS; org registries need the org's scope.
    session_cm = (
        get_async_session_context_manager()
        if organization_id is None
        else get_async_session_tenant_context_manager(organization_id=organization_id)
    )
    async with session_cm as session:
        manifest_json = await _fetch_manifest_json(
            session, origin, version, organization_id
        )

    manifest = await asyncio.to_thread(_parse_manifest, manifest_json)

    logger.debug(
        "Cached manifest",
        origin=origin,
        version=version,
        num_actions=len(manifest.actions),
    )

    return ManifestCacheEntry(manifest=manifest)


@alru_cache(maxsize=PLATFORM_MANIFEST_CACHE_SIZE)
async def _get_platform_manifest_entry(
    origin: str,
    version: str,
    fingerprint: str,
) -> ManifestCacheEntry:
    """Load a fingerprinted platform manifest shared across organizations (no TTL)."""
    del fingerprint
    return await _load_manifest_entry(origin, version, None)


@alru_cache(
    maxsize=PLATFORM_MANIFEST_CACHE_SIZE,
    ttl=MANIFEST_CACHE_TTL_SECONDS,
)
async def _get_unfingerprinted_platform_manifest_entry(
    origin: str,
    version: str,
) -> ManifestCacheEntry:
    """Load a legacy platform manifest without a fingerprint (60 s TTL)."""
    return await _load_manifest_entry(origin, version, None)


@alru_cache(maxsize=ORG_MANIFEST_CACHE_SIZE)
async def _get_org_manifest_entry(
    origin: str,
    version: str,
    organization_id: OrganizationID,
    fingerprint: str,
) -> ManifestCacheEntry:
    """Load a fingerprinted organization-scoped manifest (no TTL)."""
    del fingerprint
    return await _load_manifest_entry(origin, version, organization_id)


@alru_cache(
    maxsize=ORG_MANIFEST_CACHE_SIZE,
    ttl=MANIFEST_CACHE_TTL_SECONDS,
)
async def _get_unfingerprinted_org_manifest_entry(
    origin: str,
    version: str,
    organization_id: OrganizationID,
) -> ManifestCacheEntry:
    """Load a legacy organization-scoped manifest without a fingerprint (60 s TTL)."""
    return await _load_manifest_entry(origin, version, organization_id)


async def _get_manifest_entry(
    origin: str,
    version: str,
    organization_id: OrganizationID,
    fingerprint: str | None = None,
) -> ManifestCacheEntry:
    """Route manifest loads through the correctly scoped single-flight cache."""
    if origin == DEFAULT_REGISTRY_ORIGIN:
        if fingerprint is not None:
            return await _get_platform_manifest_entry(origin, version, fingerprint)
        return await _get_unfingerprinted_platform_manifest_entry(origin, version)
    if fingerprint is not None:
        return await _get_org_manifest_entry(
            origin, version, organization_id, fingerprint
        )
    return await _get_unfingerprinted_org_manifest_entry(
        origin, version, organization_id
    )


def _custom_registry_entitlement_key_builder(
    fn: object,
    organization_id: OrganizationID,
) -> str:
    """Build cache key for custom registry entitlement checks."""
    return f"custom_registry_entitlement:{organization_id}"


@cached(
    ttl=60,
    cache=Cache.MEMORY,
    key_builder=_custom_registry_entitlement_key_builder,
)
async def _has_custom_registry_entitlement(organization_id: OrganizationID) -> bool:
    """Check whether an organization can execute custom registry actions."""
    async with get_async_session_context_manager() as session:
        return await is_org_entitled(
            session,
            organization_id,
            Entitlement.CUSTOM_REGISTRY,
        )


async def _require_custom_registry_entitlement_if_needed(
    lock: RegistryLock, organization_id: OrganizationID
) -> None:
    """Require custom registry entitlement for locks with custom origins."""
    custom_origins = {
        origin for origin in lock.origins if origin != DEFAULT_REGISTRY_ORIGIN
    }
    if not custom_origins:
        return
    if not await _has_custom_registry_entitlement(organization_id):
        unavailable_actions = sorted(
            action_name
            for action_name, action_origin in lock.actions.items()
            if action_origin in custom_origins
        )
        raise EntitlementRequired(
            Entitlement.CUSTOM_REGISTRY.value,
            unavailable_actions=unavailable_actions,
            unavailable_origins=sorted(custom_origins),
        )


async def prefetch_lock(lock: RegistryLock, organization_id: OrganizationID) -> None:
    """Prefetch all manifests for a registry lock into cache.

    Call this once at the start of action execution to warm the cache.
    Uses bounded process-local async LRU caches; no caller session is needed.
    """
    await _require_custom_registry_entitlement_if_needed(lock, organization_id)

    tasks = [
        _get_manifest_entry(
            origin,
            version,
            organization_id,
            lock.origin_fingerprints.get(origin),
        )
        for origin, version in lock.origins.items()
    ]
    if tasks:
        await asyncio.gather(*tasks)

    logger.debug(
        "Prefetched registry lock",
        num_origins=len(lock.origins),
        num_actions=len(lock.actions),
    )


async def resolve_action(
    action_name: str,
    lock: RegistryLock,
    organization_id: OrganizationID,
) -> ActionImplementation:
    """Resolve action implementation from registry lock.

    O(1) lookup using action-level bindings in the lock.
    Returns the process-local cached value on hit and fetches on miss.

    Args:
        action_name: Full action name (e.g., "core.transform.reshape")
        lock: Registry lock with origins and action bindings

    Returns:
        ActionImplementation for the resolved action

    Raises:
        RegistryError: If action not bound in lock
    """
    # O(1) lookup: action_name -> origin
    if action_name not in lock.actions:
        raise RegistryError(
            f"Action '{action_name}' not bound in registry_lock. "
            f"Available actions: {list(lock.actions.keys())}"
        )

    origin = lock.actions[action_name]

    # O(1) lookup: origin -> version
    if origin not in lock.origins:
        raise RegistryError(
            f"Origin '{origin}' not found in registry_lock. "
            f"Available origins: {list(lock.origins.keys())}"
        )

    version = lock.origins[origin]

    # Get from cache (or fetch if miss)
    entry = await _get_manifest_entry(
        origin,
        version,
        organization_id,
        lock.origin_fingerprints.get(origin),
    )

    if (cached_impl := entry.impl_index.get(action_name)) is not None:
        return cached_impl

    manifest_action = entry.manifest.actions.get(action_name)
    if manifest_action is None:
        raise RegistryError(
            f"Action '{action_name}' not found in manifest for "
            f"origin={origin!r}, version={version!r}"
        )

    action_impl = _build_action_impl(action_name, manifest_action, origin)
    entry.impl_index[action_name] = action_impl
    return action_impl


async def resolve_manifest_action(
    action_name: str,
    lock: RegistryLock,
    organization_id: OrganizationID,
) -> RegistryVersionManifestAction:
    """Resolve an action's frozen manifest entry from a registry lock."""
    origin = lock.actions.get(action_name)
    if origin is None:
        raise RegistryError(f"Action '{action_name}' not bound in registry_lock")

    version = lock.origins.get(origin)
    if version is None:
        raise RegistryError(f"Origin '{origin}' not found in registry_lock")

    entry = await _get_manifest_entry(
        origin,
        version,
        organization_id,
        lock.origin_fingerprints.get(origin),
    )
    manifest_action = entry.manifest.actions.get(action_name)
    if manifest_action is None:
        raise RegistryError(
            f"Action '{action_name}' not found in manifest for "
            f"origin={origin!r}, version={version!r}"
        )
    return manifest_action


async def collect_action_secrets_from_manifest(
    action_name: str,
    lock: RegistryLock,
    organization_id: OrganizationID,
) -> set[RegistrySecretType]:
    """Collect all secrets required by an action from manifest.

    Recursively collects secrets for template actions by walking their steps.

    Args:
        action_name: Full action name
        lock: Registry lock with origins and action bindings

    Returns:
        Set of RegistrySecretType for all required secrets
    """
    secrets: set[RegistrySecretType] = set()

    origin = lock.actions.get(action_name)
    if origin is None:
        raise RegistryError(f"Action '{action_name}' not bound in registry_lock")

    version = lock.origins.get(origin)
    if version is None:
        raise RegistryError(f"Origin '{origin}' not found in registry_lock")

    # Get from cache (or fetch if miss)
    entry = await _get_manifest_entry(
        origin,
        version,
        organization_id,
        lock.origin_fingerprints.get(origin),
    )

    manifest_action = entry.manifest.actions.get(action_name)
    if manifest_action is None:
        raise RegistryError(
            f"Action '{action_name}' not found in manifest for "
            f"origin={origin!r}, version={version!r}"
        )

    # Collect secrets from this action
    await _collect_secrets_recursive(manifest_action, lock, secrets, organization_id)

    return secrets


async def _collect_secrets_recursive(
    manifest_action: RegistryVersionManifestAction,
    lock: RegistryLock,
    secrets: set[RegistrySecretType],
    organization_id: OrganizationID,
) -> None:
    """Recursively collect secrets from an action and its template steps."""
    impl = RegistryActionImplValidator.validate_python(manifest_action.implementation)

    if impl.type == "udf":
        # UDF: collect declared secrets
        if manifest_action.secrets:
            secrets.update(manifest_action.secrets)
    elif impl.type == "template":
        # Template: collect from definition.secrets and recurse into steps
        if impl.template_action.definition.secrets:
            secrets.update(impl.template_action.definition.secrets)

        # Recurse into template steps
        for step in impl.template_action.definition.steps:
            step_action_name = step.action

            # Get step action from its origin's manifest
            step_origin = lock.actions.get(step_action_name)
            if step_origin is None:
                # Step action not bound - skip (will error at execution time)
                continue

            step_version = lock.origins.get(step_origin)
            if step_version is None:
                continue

            # Get from cache (will be a cache hit if prefetch was called)
            try:
                entry = await _get_manifest_entry(
                    step_origin,
                    step_version,
                    organization_id,
                    lock.origin_fingerprints.get(step_origin),
                )
            except RegistryError:
                # Step manifest not available - skip
                continue

            step_manifest_action = entry.manifest.actions.get(step_action_name)
            if step_manifest_action is None:
                continue

            await _collect_secrets_recursive(
                step_manifest_action, lock, secrets, organization_id
            )


async def clear_cache() -> None:
    """Clear the manifest cache. Useful for testing."""
    _get_platform_manifest_entry.cache_clear()
    _get_unfingerprinted_platform_manifest_entry.cache_clear()
    _get_org_manifest_entry.cache_clear()
    _get_unfingerprinted_org_manifest_entry.cache_clear()
    await _has_custom_registry_entitlement.cache.clear()  # pyright: ignore[reportAttributeAccessIssue]
