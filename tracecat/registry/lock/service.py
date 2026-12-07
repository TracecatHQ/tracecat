"""Service for resolving and managing registry version locks."""

from __future__ import annotations

import asyncio
import threading
import uuid
import weakref
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Hashable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import String, Text, cast, literal, select, union_all

from tracecat.db.models import (
    PlatformRegistryRepository,
    PlatformRegistryVersion,
    RegistryRepository,
    RegistryVersion,
)
from tracecat.dsl.enums import PlatformAction
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    EntitlementRequired,
    RegistryError,
    RegistryLockActionNotFoundError,
    RegistryLockAmbiguousActionError,
    RegistryLockInvalidDataError,
    TracecatValidationError,
)
from tracecat.identifiers import OrganizationID
from tracecat.registry.actions.schemas import RegistryActionImplValidator
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.versions.schemas import (
    parse_registry_manifest_json,
    registry_manifest_fingerprint,
)
from tracecat.service import BaseOrgService
from tracecat.tiers.enums import Entitlement

PLATFORM_LOCK_INDEX_CACHE_SIZE = 4
ORG_LOCK_INDEX_CACHE_SIZE = 32
RESOLVE_ATTEMPTS = 3


class _RegistryVersionReplaced(RegistryError):
    """A selected registry version row was deleted before its manifest was read."""


@dataclass(frozen=True, slots=True)
class _TemplateStep:
    ref: str
    action: str


@dataclass(frozen=True, slots=True)
class _LockIndex:
    """What lock resolution needs from one immutable registry version.

    A parsed platform manifest takes ~60 MB, so the cache keeps this compact
    index instead of the manifest.
    """

    fingerprint: str | None
    """None when the manifest can't be fingerprinted; see fingerprint_error."""
    fingerprint_error: str | None
    """Why fingerprinting failed, e.g. an integer default beyond 64 bits.

    Only versions the lock considers (platform, plus org when the custom
    registry entitlement is on) are fingerprinted, as before. The error is
    raised there, so an excluded org registry can't break resolution.
    """
    action_names: frozenset[str]
    template_steps: Mapping[str, tuple[_TemplateStep, ...]]
    invalid_implementations: Mapping[str, dict[str, Any]]
    """Raw implementations that fail validation, keyed by action name.

    Kept as the manifest stores them (an untyped dict) so resolving one of
    these actions raises the original validation error, while actions nobody
    uses don't break lock resolution for the whole registry.
    """

    def require_fingerprint(self) -> str:
        """Return the fingerprint, or raise the error that prevented it."""
        if self.fingerprint is None:
            raise TypeError(self.fingerprint_error)
        return self.fingerprint


@dataclass(frozen=True, slots=True)
class _LockRow:
    origin: str
    version: str
    index: _LockIndex


class _LockIndexCache[K: Hashable]:
    """Bounded LRU of lock indexes keyed by immutable registry version row ID.

    Sound because a version's manifest is written once, when the row is
    created; a new manifest always gets a new row ID.
    """

    def __init__(self, *, maxsize: int) -> None:
        self._maxsize = maxsize
        self._entries: OrderedDict[K, _LockIndex] = OrderedDict()
        # Process-wide: guards against event loops running in other threads.
        self._lock = threading.Lock()

    def get(self, key: K) -> _LockIndex | None:
        with self._lock:
            if (entry := self._entries.get(key)) is not None:
                self._entries.move_to_end(key)
            return entry

    def put(self, key: K, entry: _LockIndex) -> None:
        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_platform_lock_indexes: _LockIndexCache[uuid.UUID] = _LockIndexCache(
    maxsize=PLATFORM_LOCK_INDEX_CACHE_SIZE
)
# Org entries are keyed by organization too, so one org's entry never serves another.
_org_lock_indexes: _LockIndexCache[tuple[OrganizationID, uuid.UUID]] = _LockIndexCache(
    maxsize=ORG_LOCK_INDEX_CACHE_SIZE
)


def _is_valid_udf_implementation(implementation: dict[str, Any]) -> bool:
    """Whether this is a UDF implementation that would pass validation.

    Mirrors ``RegistryActionUDFImpl``: ``type == "udf"`` with string ``url``,
    ``module`` and ``name`` (extra keys are ignored by the model).
    """
    return (
        implementation.get("type") == "udf"
        and isinstance(implementation.get("url"), str)
        and isinstance(implementation.get("module"), str)
        and isinstance(implementation.get("name"), str)
    )


def _build_lock_index(manifest_json: str) -> _LockIndex:
    """Parse a manifest and keep only what lock resolution reads (CPU-bound)."""
    manifest = parse_registry_manifest_json(manifest_json)
    template_steps: dict[str, tuple[_TemplateStep, ...]] = {}
    invalid_implementations: dict[str, dict[str, Any]] = {}
    for action_name, manifest_action in manifest.actions.items():
        if _is_valid_udf_implementation(manifest_action.implementation):
            # Nothing to index for a UDF; full validation is the slow part of a
            # build, so only templates and unusual entries pay for it.
            continue
        try:
            impl = RegistryActionImplValidator.validate_python(
                manifest_action.implementation
            )
        except (ValidationError, TracecatValidationError):
            invalid_implementations[action_name] = manifest_action.implementation
            continue
        if impl.type == "template":
            template_steps[action_name] = tuple(
                _TemplateStep(ref=step.ref, action=step.action)
                for step in impl.template_action.definition.steps
            )
    fingerprint: str | None = None
    fingerprint_error: str | None = None
    try:
        fingerprint = registry_manifest_fingerprint(manifest)
    except TypeError as e:
        fingerprint_error = str(e)
    return _LockIndex(
        fingerprint=fingerprint,
        fingerprint_error=fingerprint_error,
        action_names=frozenset(manifest.actions),
        template_steps=template_steps,
        invalid_implementations=invalid_implementations,
    )


# asyncio locks belong to one event loop, so both kinds are per running loop.
# Callers that miss on the same version wait on its key lock, then find the
# index in the cache, or join the running build, instead of fetching and
# parsing the manifest again.
@dataclass(slots=True)
class _KeyLock:
    lock: asyncio.Lock
    # Holders and waiters, plus one for a running build.
    users: int = 0
    build: asyncio.Task[_LockIndex] | None = None


type _KeyLockKey = tuple[asyncio.AbstractEventLoop, Hashable]

_index_key_locks: dict[_KeyLockKey, _KeyLock] = {}
# One build at a time: a build holds a whole parsed manifest (~60 MB for the
# platform registry).
_index_build_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()


def _release_key_lock(lock_key: _KeyLockKey, key_lock: _KeyLock) -> None:
    """Drop the key lock once nobody holds, waits on or builds under it."""
    key_lock.users -= 1
    if key_lock.users == 0:
        del _index_key_locks[lock_key]


async def _build_and_cache[K: Hashable](
    cache: _LockIndexCache[K],
    key: K,
    manifest_json: str,
    lock_key: _KeyLockKey,
    key_lock: _KeyLock,
) -> _LockIndex:
    """Build an index under the build lock and cache it.

    Runs as its own task, so cancelling a caller doesn't release the build lock
    while the parse thread is still running.
    """
    build_lock = _index_build_locks.setdefault(
        asyncio.get_running_loop(), asyncio.Lock()
    )
    try:
        async with build_lock:
            index = await asyncio.to_thread(_build_lock_index, manifest_json)
        cache.put(key, index)
        return index
    finally:
        key_lock.build = None
        _release_key_lock(lock_key, key_lock)


def _retrieve_build_error(task: asyncio.Task[_LockIndex]) -> None:
    # Every caller may have been cancelled: don't log the error as unretrieved.
    if not task.cancelled():
        task.exception()


async def _get_or_load_lock_index[K: Hashable](
    cache: _LockIndexCache[K],
    key: K,
    fetch_manifest_json: Callable[[], Awaitable[str | None]],
    missing_message: str,
) -> _LockIndex:
    """Return the cached index for a version, fetching and building it once."""
    if (index := cache.get(key)) is not None:
        return index
    lock_key = (asyncio.get_running_loop(), key)
    key_lock = _index_key_locks.setdefault(lock_key, _KeyLock(asyncio.Lock()))
    key_lock.users += 1
    try:
        async with key_lock.lock:
            if (index := cache.get(key)) is not None:
                return index
            if key_lock.build is None:
                manifest_json = await fetch_manifest_json()
                if manifest_json is None:
                    raise _RegistryVersionReplaced(missing_message)
                key_lock.users += 1
                key_lock.build = asyncio.create_task(
                    _build_and_cache(cache, key, manifest_json, lock_key, key_lock)
                )
                key_lock.build.add_done_callback(_retrieve_build_error)
            build = key_lock.build
        return await asyncio.shield(build)
    finally:
        _release_key_lock(lock_key, key_lock)


class RegistryLockService(BaseOrgService):
    """Service for resolving and managing registry version locks.

    Registry locks map repository origins to specific version strings,
    allowing workflows to pin their dependent registry versions for
    reproducible execution.
    """

    service_name = "registry_lock"

    async def resolve_lock_with_bindings(
        self,
        action_names: set[str],
    ) -> RegistryLock:
        """Resolve registry lock with action-level bindings.

        For each action in the workflow, determines which registry origin
        contains it and builds a mapping for O(1) resolution at execution time.

        This method recursively discovers template step actions, ensuring all
        actions needed for execution (including nested template steps) are
        included in the lock.

        Actions are resolved from both platform registries (globally shared)
        and organization registries. Organization registries take precedence
        when the same origin exists in both.

        Args:
            action_names: Top-level action names used in the workflow

        Returns:
            RegistryLock with origins and action bindings for all actions

        Raises:
            RegistryLockInvalidDataError: If an action is missing, ambiguous, or
                unsupported in a template.
            RegistryError: If registry versions keep being replaced mid-resolution.
        """
        for _ in range(RESOLVE_ATTEMPTS - 1):
            try:
                return await self._resolve_lock_once(action_names)
            except _RegistryVersionReplaced:
                # Version IDs and manifests are read in separate statements; a
                # sync or delete in between removes the row. Re-read the IDs.
                self.logger.info(
                    "Registry version replaced during lock resolution; retrying"
                )
        return await self._resolve_lock_once(action_names)

    async def _resolve_lock_once(self, action_names: set[str]) -> RegistryLock:
        """Resolve the lock from the registry versions current right now."""
        # Current platform and org versions in one round trip, via current_version_id.
        platform_statement = (
            select(
                PlatformRegistryRepository.origin,
                PlatformRegistryVersion.version,
                PlatformRegistryVersion.id,
                literal("platform", type_=String).label("source"),
            )
            .join(
                PlatformRegistryVersion,
                PlatformRegistryRepository.current_version_id
                == PlatformRegistryVersion.id,
            )
            .where(
                PlatformRegistryRepository.current_version_id.is_not(None),
            )
        )
        org_statement = (
            select(
                RegistryRepository.origin,
                RegistryVersion.version,
                RegistryVersion.id,
                literal("org", type_=String).label("source"),
            )
            .join(
                RegistryVersion,
                RegistryRepository.current_version_id == RegistryVersion.id,
            )
            .where(
                RegistryRepository.organization_id == self.organization_id,
                RegistryRepository.current_version_id.is_not(None),
            )
        )
        result = await self.session.execute(
            union_all(platform_statement, org_statement)
        )
        platform_version_rows: list[tuple[str, str, uuid.UUID]] = []
        org_version_rows: list[tuple[str, str, uuid.UUID]] = []
        for origin, version, version_id, source in result.tuples():
            rows_for_source = (
                platform_version_rows if source == "platform" else org_version_rows
            )
            rows_for_source.append((origin, version, version_id))

        builtin_version = next(
            (
                str(version)
                for origin, version, _ in platform_version_rows
                if origin == DEFAULT_REGISTRY_ORIGIN
            ),
            None,
        )
        if builtin_version is None:
            self.logger.info(
                "Platform registry has no selected version; builtin lock resolution is pending sync",
                origin=DEFAULT_REGISTRY_ORIGIN,
            )
            raise BuiltinRegistryHasNoSelectionError(
                "Builtin registry sync is still in progress. Please retry shortly.",
                detail={"origin": DEFAULT_REGISTRY_ORIGIN},
            )

        # Only an org with its own registries needs the entitlement check.
        custom_registry_enabled = bool(org_version_rows) and await self.has_entitlement(
            Entitlement.CUSTOM_REGISTRY
        )
        if not custom_registry_enabled and org_version_rows:
            self.logger.info(
                "Custom registry entitlement disabled; excluding org registry manifests from lock resolution",
                organization_id=str(self.organization_id),
                org_registry_count=len(org_version_rows),
            )

        platform_rows = [
            _LockRow(
                origin=str(origin),
                version=str(version),
                index=await self._get_platform_lock_index(version_id),
            )
            for origin, version, version_id in platform_version_rows
        ]
        # Combine: platform first, then org (org overrides for same origin).
        # When custom registry entitlement is disabled, only platform registries
        # are considered for lock resolution.
        rows = list(platform_rows)
        if custom_registry_enabled:
            rows.extend(
                [
                    _LockRow(
                        origin=str(origin),
                        version=str(version),
                        index=await self._get_org_lock_index(version_id),
                    )
                    for origin, version, version_id in org_version_rows
                ]
            )

        origins: dict[str, str] = {}
        origin_fingerprints: dict[str, str] = {}
        builtin_fingerprint: str | None = None
        origin_indexes: dict[str, _LockIndex] = {}

        for row in rows:
            origins[row.origin] = row.version
            origin_indexes[row.origin] = row.index
            fingerprint = row.index.require_fingerprint()
            origin_fingerprints[row.origin] = fingerprint
            if row.origin == DEFAULT_REGISTRY_ORIGIN and builtin_fingerprint is None:
                builtin_fingerprint = fingerprint

        # Build action -> origin mapping using BFS to include template step actions.
        actions: dict[str, str] = {}
        queue: deque[str] = deque(sorted(action_names))

        while queue:
            action_name = queue.popleft()

            # Skip if already resolved
            if action_name in actions:
                continue

            matching_origins: list[str] = []
            for origin_str, index in origin_indexes.items():
                if action_name in index.action_names:
                    matching_origins.append(origin_str)

            if len(matching_origins) == 0:
                if not custom_registry_enabled:
                    # Excluded org registries are only read to explain the error.
                    excluded_custom_origin_indexes = [
                        await self._get_org_lock_index(version_id)
                        for _, _, version_id in org_version_rows
                    ]
                    if any(
                        action_name in index.action_names
                        for index in excluded_custom_origin_indexes
                    ):
                        raise EntitlementRequired(
                            Entitlement.CUSTOM_REGISTRY.value,
                            unavailable_actions=[action_name],
                        )
                raise RegistryLockActionNotFoundError(action_name, list(origins.keys()))
            if len(matching_origins) > 1:
                raise RegistryLockAmbiguousActionError(action_name, matching_origins)

            resolved_origin = matching_origins[0]
            actions[action_name] = resolved_origin

            resolved_index = origin_indexes[resolved_origin]
            if (
                invalid := resolved_index.invalid_implementations.get(action_name)
            ) is not None:
                # Raises the same validation error as validating it here directly.
                RegistryActionImplValidator.validate_python(invalid)

            # If this is a template action, add its step actions to the queue
            steps = resolved_index.template_steps.get(action_name, ())
            for step in steps:
                if not PlatformAction.is_template_step_supported(step.action):
                    raise RegistryLockInvalidDataError(
                        f"Template action '{action_name}' contains step '{step.ref}' using "
                        f"platform action '{step.action}'. Platform actions cannot be used "
                        f"inside templates - use them directly in workflows instead."
                    )
                if step.action not in actions:
                    queue.append(step.action)

        # Only keep origins needed for resolved actions. Always include the
        # builtin platform registry — tracecat_registry is a runtime dependency
        # for every action (decorators, secrets, context, SDK helpers imported
        # from it), so its tarball must always be mounted in the ephemeral
        # nsjail sandbox. Use the platform version because artifact lookup
        # treats tracecat_registry as platform-scoped; an org override would miss.
        used_origins = set(actions.values())
        origins = {o: v for o, v in origins.items() if o in used_origins}
        origins[DEFAULT_REGISTRY_ORIGIN] = builtin_version
        if builtin_fingerprint is not None:
            origin_fingerprints[DEFAULT_REGISTRY_ORIGIN] = builtin_fingerprint
        origin_fingerprints = {
            o: fingerprint
            for o, fingerprint in origin_fingerprints.items()
            if o in origins
        }

        self.logger.debug(
            "Resolved lock with bindings",
            num_origins=len(origins),
            num_actions=len(actions),
        )

        return RegistryLock(
            origins=origins,
            actions=actions,
            origin_fingerprints=origin_fingerprints,
        )

    async def _get_platform_lock_index(self, version_id: uuid.UUID) -> _LockIndex:
        """Return the lock index for a platform version, loading it on a miss."""

        async def fetch() -> str | None:
            statement = select(cast(PlatformRegistryVersion.manifest, Text)).where(
                PlatformRegistryVersion.id == version_id
            )
            return (await self.session.execute(statement)).scalar_one_or_none()

        return await _get_or_load_lock_index(
            _platform_lock_indexes,
            version_id,
            fetch,
            f"Platform registry version {version_id} no longer exists",
        )

    async def _get_org_lock_index(self, version_id: uuid.UUID) -> _LockIndex:
        """Return the lock index for this org's version, loading it on a miss."""

        async def fetch() -> str | None:
            statement = select(cast(RegistryVersion.manifest, Text)).where(
                RegistryVersion.id == version_id,
                RegistryVersion.organization_id == self.organization_id,
            )
            return (await self.session.execute(statement)).scalar_one_or_none()

        return await _get_or_load_lock_index(
            _org_lock_indexes,
            (self.organization_id, version_id),
            fetch,
            f"Registry version {version_id} no longer exists",
        )
