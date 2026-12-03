"""Process-wide caches for immutable registry manifests and action listings.

Shared between the API registry services and the workflow executor resolver so
each ``(origin, version)`` manifest is fetched and parsed at most once per
process instead of reloading every 60 seconds or parsing once per index row.

Platform manifests (from ``platform_registry_version``) and organization
manifests (from ``registry_version``) are kept in strictly separate bounded LRU
caches. Organization cache keys always include ``organization_id`` so tenants
can never read each other's cached manifests.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from cachetools import LRUCache
from pydantic import ValidationError

from tracecat.identifiers import OrganizationID
from tracecat.registry.versions.schemas import RegistryVersionManifest

# Parsed manifests take ~4x their raw JSON size (the ~9.1 MB builtin manifest
# parses to ~36 MB). Platform versions are bounded by count; organization
# manifests vary widely in size, so they are bounded by both raw JSON bytes and
# entry count. Entries carry no TTL; API callers verify ``version_id`` so force
# syncs or version replacements immediately supersede stale entries.
PLATFORM_MANIFEST_CACHE_SIZE = 4
ORG_MANIFEST_CACHE_MAX_JSON_BYTES = 16 * 1024 * 1024
ORG_MANIFEST_CACHE_MAX_ENTRIES = 128

type PlatformManifestKey = tuple[str, str]
type OrgManifestKey = tuple[OrganizationID, str, str]
type ManifestLoader = Callable[[], Awaitable[CachedManifest]]


@dataclass(frozen=True, slots=True, weakref_slot=True, eq=False)
class CachedManifest:
    """Immutable cached registry version manifest.

    Uses identity equality/hashing and a weakref slot so callers (such as the
    executor resolver's lazy action implementation cache) can attach weak-keyed
    derived caches that are released automatically on LRU eviction.
    """

    manifest: RegistryVersionManifest
    json_size: int
    version_id: uuid.UUID | None = None


class BoundedLRUCache[K, V]:
    """LRU cache bounded by both total byte size and maximum entry count."""

    def __init__(
        self,
        *,
        max_bytes: int,
        max_entries: int,
        getsizeof: Callable[[V], int],
    ) -> None:
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self._getsizeof = getsizeof
        self._cache: LRUCache[K, V] = LRUCache(
            maxsize=max(max_bytes, 1),
            getsizeof=getsizeof,
        )

    def get(self, key: K) -> V | None:
        """Return the cached value for ``key``, or ``None`` on miss."""
        return self._cache.get(key)

    def put(self, key: K, value: V) -> bool:
        """Store ``value`` if it fits within both cache bounds."""
        if (
            self.max_entries <= 0
            or self.max_bytes <= 0
            or self._getsizeof(value) > self.max_bytes
        ):
            return False
        while (
            self._cache
            and len(self._cache) >= self.max_entries
            and key not in self._cache
        ):
            self._cache.popitem()
        self._cache[key] = value
        return True

    def clear(self) -> None:
        """Remove all cached entries."""
        self._cache.clear()

    def __len__(self) -> int:
        return len(self._cache)


def parse_manifest_json(manifest_json: str) -> RegistryVersionManifest:
    """Validate a registry version manifest from its JSONB text.

    Pydantic's JSON parser caps nesting depth, which JSONB does not, so text it
    rejects is validated again from ``json.loads`` (the driver's former path).
    Real validation errors raise from there. ``orjson`` is not used because it
    turns integers beyond 64 bits into floats.
    """
    try:
        return RegistryVersionManifest.model_validate_json(manifest_json)
    except ValidationError:
        return RegistryVersionManifest.model_validate(json.loads(manifest_json))


async def parse_manifest_json_async(manifest_json: str) -> RegistryVersionManifest:
    """Parse and validate a manifest JSON payload off the event loop."""
    return await asyncio.to_thread(parse_manifest_json, manifest_json)


def _consume_task_exception(task: asyncio.Task[CachedManifest]) -> None:
    """Retrieve exceptions from abandoned background single-flight tasks."""
    if not task.cancelled():
        task.exception()


def _matches_version(
    existing: CachedManifest | None,
    version_id: uuid.UUID | None,
) -> bool:
    """Return True when ``existing`` matches the requested ``version_id``."""
    if existing is None:
        return False
    if version_id is None:
        return True
    return existing.version_id == version_id


class RegistryManifestCache:
    """Bounded, tenant-isolated cache for immutable registry manifests."""

    def __init__(
        self,
        *,
        platform_max_entries: int = PLATFORM_MANIFEST_CACHE_SIZE,
        org_max_json_bytes: int = ORG_MANIFEST_CACHE_MAX_JSON_BYTES,
        org_max_entries: int = ORG_MANIFEST_CACHE_MAX_ENTRIES,
    ) -> None:
        self.platform_max_entries = platform_max_entries
        self.org_max_json_bytes = org_max_json_bytes
        self.org_max_entries = org_max_entries
        self._platform: LRUCache[PlatformManifestKey, CachedManifest] = LRUCache(
            maxsize=max(platform_max_entries, 1)
        )
        self._org: BoundedLRUCache[OrgManifestKey, CachedManifest] = BoundedLRUCache(
            max_bytes=org_max_json_bytes,
            max_entries=org_max_entries,
            getsizeof=lambda entry: entry.json_size,
        )
        self._inflight_platform: dict[
            PlatformManifestKey, asyncio.Task[CachedManifest]
        ] = {}
        self._inflight_org: dict[OrgManifestKey, asyncio.Task[CachedManifest]] = {}
        self._generation = 0

    def get_platform(
        self,
        origin: str,
        version: str,
        *,
        version_id: uuid.UUID | None = None,
    ) -> CachedManifest | None:
        """Return a cached platform manifest matching ``version_id`` if given."""
        existing = self._platform.get((origin, version))
        return existing if _matches_version(existing, version_id) else None

    def put_platform(
        self,
        origin: str,
        version: str,
        entry: CachedManifest,
    ) -> CachedManifest:
        """Insert a platform manifest, preserving object identity for the same version."""
        if self.platform_max_entries <= 0:
            return entry
        key: PlatformManifestKey = (origin, version)
        existing = self._platform.get(key)
        if (
            existing is not None
            and entry.version_id is not None
            and existing.version_id == entry.version_id
        ):
            return existing
        self._platform[key] = entry
        return entry

    def get_org(
        self,
        organization_id: OrganizationID,
        origin: str,
        version: str,
        *,
        version_id: uuid.UUID | None = None,
    ) -> CachedManifest | None:
        """Return a cached org manifest matching ``version_id`` if given."""
        existing = self._org.get((organization_id, origin, version))
        return existing if _matches_version(existing, version_id) else None

    def put_org(
        self,
        organization_id: OrganizationID,
        origin: str,
        version: str,
        entry: CachedManifest,
    ) -> CachedManifest:
        """Insert an org manifest if it fits within bounds, preserving same-version identity."""
        key: OrgManifestKey = (organization_id, origin, version)
        existing = self._org.get(key)
        if (
            existing is not None
            and entry.version_id is not None
            and existing.version_id == entry.version_id
        ):
            return existing
        self._org.put(key, entry)
        return entry

    async def get_or_load_platform(
        self,
        origin: str,
        version: str,
        loader: ManifestLoader,
    ) -> CachedManifest:
        """Return a cached platform manifest or coalesce a single-flight load."""
        key: PlatformManifestKey = (origin, version)
        if (cached := self._platform.get(key)) is not None:
            return cached
        return await self._coalesced_load(
            key=key,
            inflight=self._inflight_platform,
            loader=loader,
            store=lambda entry: self.put_platform(origin, version, entry),
        )

    async def get_or_load_org(
        self,
        organization_id: OrganizationID,
        origin: str,
        version: str,
        loader: ManifestLoader,
    ) -> CachedManifest:
        """Return a cached org manifest or coalesce a single-flight load."""
        key: OrgManifestKey = (organization_id, origin, version)
        if (cached := self._org.get(key)) is not None:
            return cached
        return await self._coalesced_load(
            key=key,
            inflight=self._inflight_org,
            loader=loader,
            store=lambda entry: self.put_org(organization_id, origin, version, entry),
        )

    async def _coalesced_load[K](
        self,
        *,
        key: K,
        inflight: dict[K, asyncio.Task[CachedManifest]],
        loader: ManifestLoader,
        store: Callable[[CachedManifest], CachedManifest],
    ) -> CachedManifest:
        """Coalesce concurrent cache misses onto one in-flight task.

        Safe under ``asyncio.eager_task_factory`` (where ``create_task`` may
        complete before returning) and ``clear()`` (generation check prevents
        pre-clear tasks from repopulating a cleared cache).
        """
        loop = asyncio.get_running_loop()
        task = inflight.get(key)
        if task is None or task.done() or task.get_loop() is not loop:
            generation = self._generation

            async def _load_and_store() -> CachedManifest:
                entry = await loader()
                if self._generation == generation:
                    entry = store(entry)
                return entry

            created_task = asyncio.create_task(_load_and_store())
            created_task.add_done_callback(_consume_task_exception)
            if not created_task.done():
                inflight[key] = created_task

                def _cleanup(done_task: asyncio.Task[CachedManifest]) -> None:
                    if inflight.get(key) is done_task:
                        inflight.pop(key, None)

                created_task.add_done_callback(_cleanup)
            task = created_task

        return await asyncio.shield(task)

    def clear(self) -> None:
        """Clear all cached manifests and invalidate in-flight store writes."""
        self._generation += 1
        self._platform.clear()
        self._org.clear()
        self._inflight_platform.clear()
        self._inflight_org.clear()


manifest_cache = RegistryManifestCache()
