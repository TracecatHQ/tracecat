"""Registry resolver for versioned action resolution from manifests.

Provides O(1) action resolution using registry locks with action-level bindings.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Coroutine, Hashable
from dataclasses import dataclass, field
from typing import Any

from aiocache import Cache, cached
from async_lru import alru_cache
from sqlalchemy import Text, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_registry._internal.models import RegistrySecretType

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
from tracecat.executor.platform_errors import raise_if_transient_db_error
from tracecat.executor.schemas import ActionImplementation
from tracecat.identifiers import OrganizationID
from tracecat.logger import logger
from tracecat.registry.actions.schemas import RegistryActionImplValidator
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.versions.schemas import (
    RegistryVersionManifest,
    RegistryVersionManifestAction,
    parse_registry_manifest_json,
)
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement

PLATFORM_MANIFEST_CACHE_SIZE = 4
ORG_MANIFEST_CACHE_SIZE = 32
MANIFEST_CACHE_TTL_SECONDS = 60


@dataclass(frozen=True, slots=True)
class ManifestCacheEntry:
    """Cached registry manifest with lazily populated action implementations."""

    manifest: RegistryVersionManifest
    impl_index: dict[str, ActionImplementation] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _CachedVersionId:
    version_id: uuid.UUID
    refresh_at: float
    """Monotonic time after which the next read starts a background refresh."""


class _VersionIdCache[K: Hashable]:
    """Bounded version-ID cache that refreshes expired IDs in the background.

    A miss waits for one shared lookup. Once an entry is older than ``ttl``,
    reads still return it at once and start a single background lookup, so no
    caller queues behind the periodic re-check. A failed lookup drops the
    entry, so the next caller looks the ID up again and sees the error.
    """

    def __init__(self, *, maxsize: int, ttl: float) -> None:
        self._maxsize = maxsize
        self._ttl = ttl
        self._entries: OrderedDict[K, _CachedVersionId] = OrderedDict()
        self._lookups: dict[K, asyncio.Task[uuid.UUID]] = {}

    async def get(
        self,
        key: K,
        lookup: Callable[[], Coroutine[Any, Any, uuid.UUID]],
    ) -> uuid.UUID:
        """Return the cached ID for ``key``, looking it up on a miss."""
        if (entry := self._entries.get(key)) is not None:
            self._entries.move_to_end(key)
            if time.monotonic() >= entry.refresh_at and key not in self._lookups:
                self._start_lookup(key, lookup)
            return entry.version_id
        task = self._lookups.get(key) or self._start_lookup(key, lookup)
        return await asyncio.shield(task)

    def clear(self) -> None:
        """Forget every entry and in-flight lookup."""
        self._entries.clear()
        self._lookups.clear()

    def _start_lookup(
        self,
        key: K,
        lookup: Callable[[], Coroutine[Any, Any, uuid.UUID]],
    ) -> asyncio.Task[uuid.UUID]:
        task = asyncio.create_task(lookup())
        self._lookups[key] = task
        task.add_done_callback(lambda done: self._finish_lookup(key, done))
        return task

    def _finish_lookup(self, key: K, task: asyncio.Task[uuid.UUID]) -> None:
        # Reading the exception marks it retrieved for background refreshes.
        failed = task.cancelled() or task.exception() is not None
        if self._lookups.get(key) is not task:
            # Cleared while in flight; a newer lookup owns the key.
            return
        del self._lookups[key]
        if failed:
            if self._entries.pop(key, None) is not None:
                # A background refresh: its caller already got the stale ID,
                # so nothing else reports the failure.
                logger.warning(
                    "Registry version ID refresh failed; the next read retries",
                    key=key,
                    error=None if task.cancelled() else repr(task.exception()),
                )
            return
        self._entries[key] = _CachedVersionId(
            version_id=task.result(),
            refresh_at=time.monotonic() + self._ttl,
        )
        self._entries.move_to_end(key)
        while len(self._entries) > self._maxsize:
            self._entries.popitem(last=False)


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
            requires_network=manifest_action.options.requires_network,
        )
    if impl.type == "template":
        definition = impl.template_action.definition
        action_impl = ActionImplementation(
            type="template",
            action_name=action_name,
            template_definition=definition.model_dump(mode="json"),
            origin=origin,
        )
        action_impl.cache_template_action(definition)
        return action_impl
    raise ValueError(f"Unknown implementation type: {impl}")


async def _fetch_version_id(
    session: AsyncSession,
    origin: str,
    version: str,
    organization_id: OrganizationID | None,
) -> uuid.UUID:
    """Resolve the immutable version row ID for an origin and version string."""
    # Invariant: DEFAULT_REGISTRY_ORIGIN only ever resolves to platform-shipped
    # code (PlatformRegistryVersion / PlatformRegistryRepository); org repos
    # cannot claim it, so action_runner trusts this origin for requires_network=False.
    is_platform = origin == DEFAULT_REGISTRY_ORIGIN

    if is_platform:
        version_model = PlatformRegistryVersion
        repo_model = PlatformRegistryRepository
    else:
        version_model = RegistryVersion
        repo_model = RegistryRepository

    statement = (
        select(version_model.id)
        .join(
            repo_model,
            version_model.repository_id == repo_model.id,
        )
        .where(
            repo_model.origin == origin,
            version_model.version == version,
        )
    )

    if not is_platform:
        if organization_id is None:
            raise ValueError("organization_id is required for org registry manifests")
        statement = statement.where(
            RegistryRepository.organization_id == organization_id,
            RegistryVersion.organization_id == organization_id,
        )

    result = await session.execute(statement)
    version_id = result.scalar_one_or_none()

    if version_id is None:
        table_type = "Platform registry" if is_platform else "Registry"
        raise RegistryError(
            f"{table_type} version not found: origin={origin!r}, version={version!r}"
        )

    return version_id


async def _resolve_version_id(
    origin: str,
    version: str,
    organization_id: OrganizationID | None,
) -> uuid.UUID:
    """Look up a registry version row ID using the appropriate RLS session."""
    session_cm = (
        get_async_session_context_manager()
        if organization_id is None
        else get_async_session_tenant_context_manager(organization_id=organization_id)
    )
    try:
        async with session_cm as session:
            return await _fetch_version_id(session, origin, version, organization_id)
    except Exception as exc:
        raise_if_transient_db_error(exc)
        raise


async def _fetch_manifest_json(
    session: AsyncSession,
    version_id: uuid.UUID,
    organization_id: OrganizationID | None,
) -> str:
    """Fetch raw manifest JSON text by immutable version row ID."""
    if organization_id is None:
        statement = select(cast(PlatformRegistryVersion.manifest, Text)).where(
            PlatformRegistryVersion.id == version_id
        )
    else:
        statement = select(cast(RegistryVersion.manifest, Text)).where(
            RegistryVersion.id == version_id,
            RegistryVersion.organization_id == organization_id,
        )

    result = await session.execute(statement)
    manifest_json = result.scalar_one_or_none()

    if manifest_json is None:
        table_type = "Platform registry" if organization_id is None else "Registry"
        raise RegistryError(f"{table_type} version not found: version_id={version_id}")

    return manifest_json


async def _load_manifest_entry(
    version_id: uuid.UUID,
    organization_id: OrganizationID | None,
) -> ManifestCacheEntry:
    """Fetch one manifest by row ID, close the DB session, and parse off-loop."""
    # Platform registry tables carry no RLS; org registries need the org's scope.
    session_cm = (
        get_async_session_context_manager()
        if organization_id is None
        else get_async_session_tenant_context_manager(organization_id=organization_id)
    )
    try:
        async with session_cm as session:
            manifest_json = await _fetch_manifest_json(
                session, version_id, organization_id
            )
    except Exception as exc:
        raise_if_transient_db_error(exc)
        raise

    manifest = await asyncio.to_thread(parse_registry_manifest_json, manifest_json)

    logger.debug(
        "Cached manifest",
        version_id=str(version_id),
        num_actions=len(manifest.actions),
    )

    return ManifestCacheEntry(manifest=manifest)


_platform_version_ids: _VersionIdCache[tuple[str, str]] = _VersionIdCache(
    maxsize=PLATFORM_MANIFEST_CACHE_SIZE,
    ttl=MANIFEST_CACHE_TTL_SECONDS,
)
_org_version_ids: _VersionIdCache[tuple[str, str, OrganizationID]] = _VersionIdCache(
    maxsize=ORG_MANIFEST_CACHE_SIZE,
    ttl=MANIFEST_CACHE_TTL_SECONDS,
)


async def _get_platform_version_id(
    origin: str,
    version: str,
) -> uuid.UUID:
    """Resolve platform `(origin, version)` to its row ID (re-checked every 60 s)."""
    return await _platform_version_ids.get(
        (origin, version),
        lambda: _resolve_version_id(origin, version, None),
    )


async def _get_org_version_id(
    origin: str,
    version: str,
    organization_id: OrganizationID,
) -> uuid.UUID:
    """Resolve org `(origin, version, organization_id)` to its row ID (re-checked every 60 s)."""
    return await _org_version_ids.get(
        (origin, version, organization_id),
        lambda: _resolve_version_id(origin, version, organization_id),
    )


@alru_cache(maxsize=PLATFORM_MANIFEST_CACHE_SIZE)
async def _get_platform_manifest_entry(
    version_id: uuid.UUID,
) -> ManifestCacheEntry:
    """Load an immutable platform manifest by row ID (no TTL)."""
    return await _load_manifest_entry(version_id, None)


@alru_cache(maxsize=ORG_MANIFEST_CACHE_SIZE)
async def _get_org_manifest_entry(
    version_id: uuid.UUID,
    organization_id: OrganizationID,
) -> ManifestCacheEntry:
    """Load an immutable org-scoped manifest by row ID (no TTL)."""
    return await _load_manifest_entry(version_id, organization_id)


async def _get_manifest_entry(
    origin: str,
    version: str,
    organization_id: OrganizationID,
) -> ManifestCacheEntry:
    """Route manifest loads through the version-ID cache and permanent manifest cache."""
    if origin == DEFAULT_REGISTRY_ORIGIN:
        version_id = await _get_platform_version_id(origin, version)
        return await _get_platform_manifest_entry(version_id)
    version_id = await _get_org_version_id(origin, version, organization_id)
    return await _get_org_manifest_entry(version_id, organization_id)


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
    try:
        async with get_async_session_context_manager() as session:
            return await is_org_entitled(
                session,
                organization_id,
                Entitlement.CUSTOM_REGISTRY,
            )
    except Exception as exc:
        raise_if_transient_db_error(exc)
        raise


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
        _get_manifest_entry(origin, version, organization_id)
        for origin, version in lock.origins.items()
    ]
    if tasks:
        await asyncio.gather(*tasks)

    logger.debug(
        "Prefetched registry lock",
        num_origins=len(lock.origins),
        num_actions=len(lock.actions),
    )


def _get_locked_origin(
    action_name: str, lock: RegistryLock, *, template_origin: str | None = None
) -> str | None:
    """Return the origin that serves an action, or None if the lock has none.

    Steps of a built-in template always run built-in actions, even when the lock
    binds the same name to a custom registry for other uses in the run.
    """
    if template_origin == DEFAULT_REGISTRY_ORIGIN:
        return DEFAULT_REGISTRY_ORIGIN
    return lock.actions.get(action_name)


async def resolve_action(
    action_name: str,
    lock: RegistryLock,
    organization_id: OrganizationID,
    *,
    template_origin: str | None = None,
) -> ActionImplementation:
    """Resolve action implementation from registry lock.

    O(1) lookup using action-level bindings in the lock.
    Returns the process-local cached value on hit and fetches on miss.

    Args:
        action_name: Full action name (e.g., "core.transform.reshape")
        lock: Registry lock with origins and action bindings
        template_origin: Origin of the template whose step this is, if any

    Returns:
        ActionImplementation for the resolved action

    Raises:
        RegistryError: If action not bound in lock
    """
    # O(1) lookup: action_name -> origin
    origin = _get_locked_origin(action_name, lock, template_origin=template_origin)
    if origin is None:
        raise RegistryError(
            f"Action '{action_name}' not bound in registry_lock. "
            f"Available actions: {list(lock.actions.keys())}"
        )

    # O(1) lookup: origin -> version
    if origin not in lock.origins:
        raise RegistryError(
            f"Origin '{origin}' not found in registry_lock. "
            f"Available origins: {list(lock.origins.keys())}"
        )

    version = lock.origins[origin]

    # Get from cache (or fetch if miss)
    entry = await _get_manifest_entry(origin, version, organization_id)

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

    entry = await _get_manifest_entry(origin, version, organization_id)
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
    entry = await _get_manifest_entry(origin, version, organization_id)

    manifest_action = entry.manifest.actions.get(action_name)
    if manifest_action is None:
        raise RegistryError(
            f"Action '{action_name}' not found in manifest for "
            f"origin={origin!r}, version={version!r}"
        )

    # Collect secrets from this action
    await _collect_secrets_recursive(
        manifest_action, origin, lock, secrets, organization_id
    )

    return secrets


async def _collect_secrets_recursive(
    manifest_action: RegistryVersionManifestAction,
    origin: str,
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
            step_origin = _get_locked_origin(
                step_action_name, lock, template_origin=origin
            )
            if step_origin is None:
                # Step action not bound - skip (will error at execution time)
                continue

            step_version = lock.origins.get(step_origin)
            if step_version is None:
                continue

            # Get from cache (will be a cache hit if prefetch was called)
            try:
                entry = await _get_manifest_entry(
                    step_origin, step_version, organization_id
                )
            except RegistryError:
                # Step manifest not available - skip
                continue

            step_manifest_action = entry.manifest.actions.get(step_action_name)
            if step_manifest_action is None:
                continue

            await _collect_secrets_recursive(
                step_manifest_action, step_origin, lock, secrets, organization_id
            )


async def clear_cache() -> None:
    """Clear the version-ID and manifest caches. Useful for testing."""
    _platform_version_ids.clear()
    _org_version_ids.clear()
    _get_platform_manifest_entry.cache_clear()
    _get_org_manifest_entry.cache_clear()
    await _has_custom_registry_entitlement.cache.clear()
