from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple, TypedDict
from typing import cast as typing_cast

from cachetools import LRUCache, TTLCache
from pydantic import TypeAdapter, ValidationError
from pydantic_core import ErrorDetails, to_jsonable_python
from sqlalchemy import (
    Boolean,
    String,
    cast,
    func,
    literal,
    or_,
    select,
    text,
    tuple_,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_registry._internal.models import (
    RegistryOAuthSecret,
    RegistrySecretType,
    RegistrySecretTypeValidator,
)

from tracecat.auth.types import Role
from tracecat.db.models import (
    PlatformRegistryAction,
    PlatformRegistryIndex,
    PlatformRegistryRepository,
    PlatformRegistryVersion,
    RegistryAction,
    RegistryIndex,
    RegistryRepository,
    RegistryVersion,
)
from tracecat.exceptions import (
    RegistryError,
    RegistryValidationError,
)
from tracecat.expressions.eval import extract_expressions, extract_templated_secrets
from tracecat.expressions.expectations import create_expectation_model
from tracecat.expressions.validator.validator import (
    TemplateActionExprValidator,
    TemplateActionValidationContext,
)
from tracecat.logger import logger
from tracecat.registry.actions.bound import BoundRegistryAction
from tracecat.registry.actions.enums import (
    TemplateActionValidationErrorType,
)
from tracecat.registry.actions.schemas import (
    AnnotatedRegistryActionImpl,
    RegistryActionCreate,
    RegistryActionImplValidator,
    RegistryActionInterface,
    RegistryActionOptions,
    RegistryActionRead,
    RegistryActionReadMinimal,
    RegistryActionType,
    RegistryActionUpdate,
    RegistryActionValidationErrorInfo,
    TemplateAction,
)
from tracecat.registry.actions.types import (
    IndexedActionResult,
    IndexEntry,
    MissingActionAttribution,
    RegistrySource,
    RepositorySyncOutcome,
)
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.registry.loaders import (
    LoaderMode,
    get_bound_action_from_manifest,
    get_bound_action_impl,
)
from tracecat.registry.repository import Repository
from tracecat.registry.sync.service import RegistrySyncService
from tracecat.registry.versions.schemas import (
    RegistryVersionManifest,
    parse_registry_manifest_json,
)
from tracecat.secrets.enums import SecretType
from tracecat.secrets.schemas import SecretDefinition
from tracecat.service import BaseOrgService
from tracecat.tiers.enums import Entitlement
from tracecat.tiers.service import TierService

if TYPE_CHECKING:
    from tracecat.ssh import SshEnv

# Parsed manifests by registry version, shared across requests in this process.
# Versions are immutable, so an entry never goes stale; the bounds cap memory.
# A parsed manifest takes about 4x its JSON size (the builtin registry's 7.5 MB
# manifest parses to about 28 MB). Org manifests vary in size, so their bound
# counts JSON bytes, not manifests. Callers must not mutate a cached manifest.
PLATFORM_MANIFEST_CACHE_SIZE = 2
ORG_MANIFEST_CACHE_MAX_JSON_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _CachedOrgManifest:
    manifest: RegistryVersionManifest
    json_size: int


# cachetools' runtime LRUCache/TTLCache classes are unsubscriptable without types-cachetools.
_platform_manifests: LRUCache[uuid.UUID, RegistryVersionManifest] = LRUCache(  # ty: ignore[invalid-type-form]
    maxsize=PLATFORM_MANIFEST_CACHE_SIZE
)
_org_manifests: LRUCache[tuple[uuid.UUID, uuid.UUID], _CachedOrgManifest] = LRUCache(  # ty: ignore[invalid-type-form]
    maxsize=ORG_MANIFEST_CACHE_MAX_JSON_BYTES,
    getsizeof=lambda entry: entry.json_size,
)

# Serialized minimal action lists, shared across requests in this process. The
# key holds everything the list depends on: the organization, the origin and
# current version of every repository it reads, the enabled entitlements
# (custom registry access included) and the locked flag. A sync, origin change
# or entitlement change therefore misses once the registry state below expires.
# The builtin registry's list is about 1 MB.
ACTION_LIST_CACHE_MAX_BYTES = 32 * 1024 * 1024
_MINIMAL_ACTIONS_ADAPTER = TypeAdapter(list[RegistryActionReadMinimal])


@dataclass(frozen=True, slots=True)
class _RepositoryState:
    """Repository identity and active version included in action-list cache keys."""

    id: uuid.UUID
    origin: str
    current_version_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class _ActionListCacheKey:
    organization_id: uuid.UUID
    repositories: tuple[_RepositoryState, ...]
    entitlements: frozenset[str]
    custom_registry_enabled: bool
    include_locked: bool


_action_lists: LRUCache[_ActionListCacheKey, bytes] = LRUCache(  # ty: ignore[invalid-type-form]
    maxsize=ACTION_LIST_CACHE_MAX_BYTES,
    getsizeof=len,
)

# The registry state an action list key is built from, per organization. A
# list cache hit reuses it for a few seconds instead of reading it again, so a
# registry sync or entitlement change reaches the list within this TTL on each
# API process. Fills always read the state fresh.
REGISTRY_STATE_CACHE_TTL_SECONDS = 5
REGISTRY_STATE_CACHE_MAX_ORGS = 4096


@dataclass(frozen=True, slots=True)
class _RegistryState:
    read_started_at: float
    """The cache timer when the reads began; the TTL counts from here."""
    repositories: tuple[_RepositoryState, ...]
    entitlements: frozenset[str]
    custom_registry_enabled: bool


_registry_states: TTLCache[uuid.UUID, _RegistryState] = TTLCache(  # ty: ignore[invalid-type-form]
    maxsize=REGISTRY_STATE_CACHE_MAX_ORGS,
    ttl=REGISTRY_STATE_CACHE_TTL_SECONDS,
)


class _ActionListFill:
    """Serializes the fills for one key; dropped once no caller uses it."""

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


# Concurrent misses for one key wait for the first to fill it.
_action_list_fills: dict[_ActionListCacheKey, _ActionListFill] = {}


def _serialize_minimal_actions_json(
    index_entries: list[tuple[IndexEntry, str]],
) -> bytes:
    """Build minimal action read models and serialize them to JSON bytes."""
    models = [
        RegistryActionReadMinimal.from_index(entry, origin)
        for entry, origin in index_entries
    ]
    return _MINIMAL_ACTIONS_ADAPTER.dump_json(models)


# NamedTuple types for UNION ALL query results.
# Used with typing_cast since SQLAlchemy's Row objects support attribute access.


class _IndexSelectRow(NamedTuple):
    """Minimal index row: list_actions_from_index."""

    id: uuid.UUID
    namespace: str
    name: str
    action_type: str
    description: str
    default_title: str | None
    display_group: str | None
    options: dict
    origin: str
    source: str


class _ActionMetadataRow(NamedTuple):
    """Action metadata row for batched index lookups."""

    id: uuid.UUID
    namespace: str
    name: str
    action_type: str
    description: str
    default_title: str | None
    display_group: str | None
    options: dict[str, object]
    doc_url: str | None
    author: str | None
    deprecated: str | None
    registry_version_id: uuid.UUID
    origin: str
    repo_id: uuid.UUID
    source: RegistrySource


class _VersionManifestRow(NamedTuple):
    """One manifest payload for a selected registry version."""

    registry_version_id: uuid.UUID
    manifest_json: str
    source: str


class _SearchIndexRow(NamedTuple):
    """Search index row: search_actions_from_index (no manifest)."""

    id: uuid.UUID
    namespace: str
    name: str
    action_type: str
    description: str
    default_title: str | None
    display_group: str | None
    options: dict
    doc_url: str | None
    author: str | None
    deprecated: str | None
    origin: str
    source: str


class SecretAggregate(TypedDict):
    keys: set[str]
    optional_keys: set[str]
    optional: bool
    actions: set[str]
    secret_type: str | None


def action_browse_sort_key(action_name: str) -> tuple[int, str, str, str, str]:
    """Stable ordering for browsing action names and seek cursors."""
    namespace, name = action_name.rsplit(".", 1)
    return 0, namespace.casefold(), name.casefold(), namespace, name


def action_search_sort_key(
    action_name: str, query: str
) -> tuple[int, str, str, str, str]:
    """Put exact and prefix matches ahead of broader substring matches."""
    namespace, name = action_name.rsplit(".", 1)
    normalized_query = query.casefold()
    name_parts = (
        action_name.casefold(),
        namespace.casefold(),
        namespace.rsplit(".", 1)[-1].casefold(),
        name.casefold(),
    )
    if normalized_query in name_parts:
        rank = 0
    elif any(part.startswith(normalized_query) for part in name_parts):
        rank = 1
    elif normalized_query in action_name.casefold():
        rank = 2
    else:
        rank = 3
    return rank, action_name.casefold(), action_name, "", ""


def _infer_secret_type_from_keys(keys: list[str]) -> str:
    """Infer registry secret_type from key shape.

    Handles manifests stored before the secret_type field was added.
    """
    key_set = set(keys)
    if key_set == {"PRIVATE_KEY"}:
        return "ssh_key"
    if key_set == {"TLS_CERTIFICATE", "TLS_PRIVATE_KEY"}:
        return "mtls"
    if key_set == {"CA_CERTIFICATE"}:
        return "ca_cert"
    return "custom"


class RegistryActionsService(BaseOrgService):
    """Registry actions service."""

    service_name = "registry_actions"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role=role)
        self._enabled_entitlements_cache: set[str] | None = None
        self._custom_registry_enabled_cache: bool | None = None

    @staticmethod
    def _normalize_required_entitlements(options: dict) -> set[str]:
        required = options.get("required_entitlements")
        if not required:
            return set()
        if isinstance(required, str):
            return {required}
        if isinstance(required, list):
            return {str(item) for item in required if item}
        return set()

    async def _get_enabled_entitlements(self) -> set[str]:
        if self._enabled_entitlements_cache is None:
            tier_service = TierService(self.session)
            effective = await tier_service.get_effective_entitlements(
                self.organization_id
            )
            self._enabled_entitlements_cache = {
                key for key, value in effective.model_dump().items() if value
            }
        return self._enabled_entitlements_cache

    @staticmethod
    def _is_custom_origin(origin: str) -> bool:
        return origin != DEFAULT_REGISTRY_ORIGIN

    async def _is_custom_registry_enabled(self) -> bool:
        if self._custom_registry_enabled_cache is None:
            self._custom_registry_enabled_cache = await self.has_entitlement(
                Entitlement.CUSTOM_REGISTRY
            )
        return self._custom_registry_enabled_cache

    async def _allow_custom_origins_for_rows(self, origins: Iterable[str]) -> bool:
        if not any(self._is_custom_origin(origin) for origin in origins):
            return True
        return await self._is_custom_registry_enabled()

    async def _filter_index_entries_by_entitlements(
        self,
        entries: list[tuple[IndexEntry, str]],
        *,
        include_locked: bool = False,
    ) -> list[tuple[IndexEntry, str]]:
        required_any: set[str] = set()
        for entry, _origin in entries:
            required_any |= self._normalize_required_entitlements(entry.options)
        if not required_any:
            return entries
        enabled = await self._get_enabled_entitlements()
        filtered: list[tuple[IndexEntry, str]] = []
        for entry, origin in entries:
            missing = self._normalize_required_entitlements(entry.options) - enabled
            entry.missing_entitlements = tuple(sorted(missing))
            if missing and not include_locked:
                continue
            filtered.append((entry, origin))
        return filtered

    async def list_minimal_actions_json(self, *, include_locked: bool = False) -> bytes:
        """Return the browse list of actions as JSON, cached per registry state.

        A hit within the registry state TTL reads nothing from the database.
        Otherwise it reads the repository versions and entitlements instead of
        the full index and about 1 MB of serialization.
        """
        # The TTL counts from when the reads began, not from when the state was
        # stored, so a slow read can never extend how long its state is used.
        timer = _registry_states.timer
        state = _registry_states.get(self.organization_id)
        if (
            state is not None
            and timer() - state.read_started_at < REGISTRY_STATE_CACHE_TTL_SECONDS
        ):
            payload = _action_lists.get(self._action_list_key(state, include_locked))
            if payload is not None:
                return payload

        # Read the state fresh, so a list is only cached under the state it is
        # built from: the reads below also set the entitlements the fill uses.
        state = _RegistryState(
            read_started_at=timer(),
            repositories=await self._current_repository_states(),
            entitlements=frozenset(await self._get_enabled_entitlements()),
            custom_registry_enabled=await self._is_custom_registry_enabled(),
        )
        # A slow read that began before a newer one must not replace it.
        cached = _registry_states.get(self.organization_id)
        if cached is None or cached.read_started_at <= state.read_started_at:
            _registry_states[self.organization_id] = state
        key = self._action_list_key(state, include_locked)
        if (payload := _action_lists.get(key)) is not None:
            return payload

        fill = _action_list_fills.setdefault(key, _ActionListFill())
        fill.users += 1
        try:
            async with fill.lock:
                if (payload := _action_lists.get(key)) is not None:
                    return payload
                entries = await self.list_actions_from_index(
                    include_locked=include_locked
                )
                payload = await asyncio.to_thread(
                    _serialize_minimal_actions_json, entries
                )
                # LRUCache rejects an entry larger than its whole bound.
                if len(payload) <= _action_lists.maxsize:
                    _action_lists[key] = payload
                return payload
        finally:
            fill.users -= 1
            if fill.users == 0:
                del _action_list_fills[key]

    def _action_list_key(
        self, state: _RegistryState, include_locked: bool
    ) -> _ActionListCacheKey:
        return _ActionListCacheKey(
            organization_id=self.organization_id,
            repositories=state.repositories,
            entitlements=state.entitlements,
            custom_registry_enabled=state.custom_registry_enabled,
            include_locked=include_locked,
        )

    async def _current_repository_states(
        self,
    ) -> tuple[_RepositoryState, ...]:
        """Return repository state for every listed repository."""
        org_statement = select(
            RegistryRepository.id,
            RegistryRepository.origin,
            RegistryRepository.current_version_id,
        ).where(RegistryRepository.organization_id == self.organization_id)
        platform_statement = select(
            PlatformRegistryRepository.id,
            PlatformRegistryRepository.origin,
            PlatformRegistryRepository.current_version_id,
        )
        result = await self.session.execute(
            union_all(org_statement, platform_statement)
        )
        return tuple(
            _RepositoryState(
                id=repo_id,
                origin=origin,
                current_version_id=current_version_id,
            )
            for repo_id, origin, current_version_id in sorted(result.tuples().all())
        )

    async def list_actions_from_index(
        self,
        *,
        namespace: str | None = None,
        include_marked: bool = False,
        include_keys: set[str] | None = None,
        include_locked: bool = False,
    ) -> list[tuple[IndexEntry, str]]:
        """List actions from registry index for current versions.

        Returns tuples of (index_entry, origin) from both org-scoped and platform registries.
        Uses a single database call with UNION ALL for efficiency.
        """
        # Org-scoped registry query - select explicit columns for UNION ALL compatibility
        # (RegistryIndex has organization_id, PlatformRegistryIndex doesn't)
        org_statement = (
            select(
                RegistryIndex.id,
                RegistryIndex.namespace,
                RegistryIndex.name,
                RegistryIndex.action_type,
                RegistryIndex.description,
                RegistryIndex.default_title,
                RegistryIndex.display_group,
                RegistryIndex.options,
                RegistryRepository.origin,
                literal("org", type_=String).label("source"),
            )
            .join(
                RegistryVersion,
                RegistryIndex.registry_version_id == RegistryVersion.id,
            )
            .join(
                RegistryRepository,
                RegistryVersion.repository_id == RegistryRepository.id,
            )
            .where(
                RegistryRepository.organization_id == self.organization_id,
                RegistryRepository.current_version_id == RegistryVersion.id,
            )
        )

        # Platform registry query - select explicit columns for UNION ALL compatibility
        platform_statement = (
            select(
                PlatformRegistryIndex.id,
                PlatformRegistryIndex.namespace,
                PlatformRegistryIndex.name,
                PlatformRegistryIndex.action_type,
                PlatformRegistryIndex.description,
                PlatformRegistryIndex.default_title,
                PlatformRegistryIndex.display_group,
                PlatformRegistryIndex.options,
                PlatformRegistryRepository.origin,
                literal("platform", type_=String).label("source"),
            )
            .join(
                PlatformRegistryVersion,
                PlatformRegistryIndex.registry_version_id == PlatformRegistryVersion.id,
            )
            .join(
                PlatformRegistryRepository,
                PlatformRegistryVersion.repository_id == PlatformRegistryRepository.id,
            )
            .where(
                PlatformRegistryRepository.current_version_id
                == PlatformRegistryVersion.id,
            )
        )

        # Apply filters to both queries
        if not include_marked:
            org_statement = org_statement.where(
                cast(RegistryIndex.options["include_in_schema"].astext, Boolean).is_(
                    True
                )
            )
            platform_statement = platform_statement.where(
                cast(
                    PlatformRegistryIndex.options["include_in_schema"].astext, Boolean
                ).is_(True)
            )
        if namespace:
            org_statement = org_statement.where(
                RegistryIndex.namespace.startswith(namespace)
            )
            platform_statement = platform_statement.where(
                PlatformRegistryIndex.namespace.startswith(namespace)
            )
        if include_keys:
            org_statement = org_statement.where(
                func.concat(RegistryIndex.namespace, ".", RegistryIndex.name).in_(
                    include_keys
                )
            )
            platform_statement = platform_statement.where(
                func.concat(
                    PlatformRegistryIndex.namespace, ".", PlatformRegistryIndex.name
                ).in_(include_keys)
            )

        # Combine with UNION ALL, ordered so org results come first
        combined = union_all(org_statement, platform_statement).order_by(
            text("source")  # "org" < "platform" alphabetically
        )
        result = await self.session.execute(combined)
        rows = typing_cast(list[_IndexSelectRow], result.all())
        allow_custom_origins = await self._allow_custom_origins_for_rows(
            row.origin for row in rows
        )

        # Convert to index entries, deduplicating (org-scoped takes precedence)
        entries: list[tuple[IndexEntry, str]] = []
        seen_actions: set[str] = set()
        for row in rows:
            if not allow_custom_origins and self._is_custom_origin(row.origin):
                continue
            action_name = f"{row.namespace}.{row.name}"
            # Skip duplicates (org-scoped takes precedence due to ORDER BY)
            if action_name in seen_actions:
                self.logger.warning(
                    "Duplicate action found in registry index. This should not happen.",
                    action_name=action_name,
                )
                continue
            seen_actions.add(action_name)

            entry = IndexEntry(
                id=row.id,
                namespace=row.namespace,
                name=row.name,
                action_type=row.action_type,
                description=row.description,
                default_title=row.default_title,
                display_group=row.display_group,
                options=row.options or {},
            )
            entries.append((entry, row.origin))
        filtered = await self._filter_index_entries_by_entitlements(
            entries, include_locked=include_locked
        )
        # Sort after deduplication and entitlement filtering so org overrides
        # retain precedence while browsing has a stable order across pages.
        return sorted(
            filtered,
            key=lambda item: action_browse_sort_key(
                f"{item[0].namespace}.{item[0].name}"
            ),
        )

    async def list_actions_from_index_by_repository(
        self,
        repository_id: uuid.UUID,
    ) -> list[RegistryActionRead]:
        """List full action details from registry index for a specific repository.

        Queries both org-scoped and platform registry tables using UNION ALL.
        Since repository_id is unique, only one table will have matching results.

        Returns list of RegistryActionRead objects with implementation from manifest.
        """
        # Org-scoped query - filter by org_id for security
        org_statement = (
            select(
                RegistryIndex.id,
                RegistryIndex.namespace,
                RegistryIndex.name,
                RegistryIndex.action_type,
                RegistryIndex.description,
                RegistryIndex.default_title,
                RegistryIndex.display_group,
                RegistryIndex.options,
                RegistryIndex.doc_url,
                RegistryIndex.author,
                RegistryIndex.deprecated,
                RegistryIndex.registry_version_id,
                RegistryRepository.origin,
                RegistryRepository.id.label("repo_id"),
                literal("org", type_=String).label("source"),
            )
            .join(
                RegistryVersion,
                RegistryIndex.registry_version_id == RegistryVersion.id,
            )
            .join(
                RegistryRepository,
                RegistryVersion.repository_id == RegistryRepository.id,
            )
            .where(
                RegistryRepository.id == repository_id,
                RegistryRepository.current_version_id == RegistryVersion.id,
                RegistryRepository.organization_id == self.organization_id,
            )
        )

        # Platform query - no org_id filter (shared across all orgs)
        platform_statement = (
            select(
                PlatformRegistryIndex.id,
                PlatformRegistryIndex.namespace,
                PlatformRegistryIndex.name,
                PlatformRegistryIndex.action_type,
                PlatformRegistryIndex.description,
                PlatformRegistryIndex.default_title,
                PlatformRegistryIndex.display_group,
                PlatformRegistryIndex.options,
                PlatformRegistryIndex.doc_url,
                PlatformRegistryIndex.author,
                PlatformRegistryIndex.deprecated,
                PlatformRegistryIndex.registry_version_id,
                PlatformRegistryRepository.origin,
                PlatformRegistryRepository.id.label("repo_id"),
                literal("platform", type_=String).label("source"),
            )
            .join(
                PlatformRegistryVersion,
                PlatformRegistryIndex.registry_version_id == PlatformRegistryVersion.id,
            )
            .join(
                PlatformRegistryRepository,
                PlatformRegistryVersion.repository_id == PlatformRegistryRepository.id,
            )
            .where(
                PlatformRegistryRepository.id == repository_id,
                PlatformRegistryRepository.current_version_id
                == PlatformRegistryVersion.id,
            )
        )

        # Single query combining both table sets
        combined = union_all(org_statement, platform_statement)
        result = await self.session.execute(combined)
        rows = typing_cast(list[_ActionMetadataRow], result.all())
        allow_custom_origins = await self._allow_custom_origins_for_rows(
            row.origin for row in rows
        )

        required_any: set[str] = set()
        for row in rows:
            if not allow_custom_origins and self._is_custom_origin(row.origin):
                continue
            required_any |= self._normalize_required_entitlements(row.options or {})
        enabled_entitlements: set[str] | None = None
        if required_any:
            enabled_entitlements = await self._get_enabled_entitlements()

        eligible_rows: list[_ActionMetadataRow] = []
        for row in rows:
            if not allow_custom_origins and self._is_custom_origin(row.origin):
                continue
            required = self._normalize_required_entitlements(row.options or {})
            if required and enabled_entitlements is not None:
                if not required.issubset(enabled_entitlements):
                    continue
            eligible_rows.append(row)

        if not eligible_rows:
            return []

        manifests = await self._load_action_manifests(eligible_rows)

        actions: list[RegistryActionRead] = []
        for row in eligible_rows:
            manifest = manifests.get((row.source, row.registry_version_id))
            if manifest is None:
                raise RegistryError(
                    "Manifest missing for a selected registry repository version"
                )
            action_name = f"{row.namespace}.{row.name}"
            manifest_action = manifest.actions.get(action_name)
            if manifest_action:
                index_entry = IndexEntry(
                    id=row.id,
                    namespace=row.namespace,
                    name=row.name,
                    action_type=row.action_type,
                    description=row.description,
                    default_title=row.default_title,
                    display_group=row.display_group,
                    options=row.options or {},
                    doc_url=row.doc_url,
                    author=row.author,
                    deprecated=row.deprecated,
                )
                actions.append(
                    RegistryActionRead.from_index_and_manifest(
                        index_entry,
                        manifest_action,
                        row.origin,
                        row.repo_id,
                    )
                )
        return actions

    async def get_action_from_index(
        self,
        action_name: str,
    ) -> IndexedActionResult | None:
        """Get action from index with manifest from the version.

        Searches both org-scoped and platform registries using a single UNION ALL query.
        Org-scoped results take precedence over platform results.

        Args:
            action_name: Full action name (e.g., "core.http_request")

        Returns:
            IndexedActionResult or None if not found.
        """
        try:
            namespace, name = action_name.rsplit(".", 1)
        except ValueError:
            return None

        # Retry once if the selected version is replaced before its manifest loads.
        for _ in range(2):
            row = await self._select_action_row(namespace, name)
            if row is None:
                return None
            manifests = await self._load_action_manifests([row])
            manifest = manifests.get((row.source, row.registry_version_id))
            if manifest is None:
                continue
            return IndexedActionResult(
                index_entry=IndexEntry(
                    id=row.id,
                    namespace=row.namespace,
                    name=row.name,
                    action_type=row.action_type,
                    description=row.description,
                    default_title=row.default_title,
                    display_group=row.display_group,
                    options=row.options or {},
                    doc_url=row.doc_url,
                    author=row.author,
                    deprecated=row.deprecated,
                ),
                manifest=manifest,
                origin=row.origin,
                repository_id=row.repo_id,
                source=row.source,
            )
        raise RegistryError("Manifest missing for a selected registry action version")

    async def _select_action_row(
        self, namespace: str, name: str
    ) -> _ActionMetadataRow | None:
        """Select the index row that serves an action, org rows first."""
        # Org-scoped query - select explicit columns for UNION ALL compatibility
        org_statement = (
            select(
                RegistryIndex.id,
                RegistryIndex.namespace,
                RegistryIndex.name,
                RegistryIndex.action_type,
                RegistryIndex.description,
                RegistryIndex.default_title,
                RegistryIndex.display_group,
                RegistryIndex.options,
                RegistryIndex.doc_url,
                RegistryIndex.author,
                RegistryIndex.deprecated,
                RegistryIndex.registry_version_id,
                RegistryRepository.origin,
                RegistryRepository.id.label("repo_id"),
                literal("org", type_=String).label("source"),
            )
            .join(
                RegistryVersion,
                RegistryIndex.registry_version_id == RegistryVersion.id,
            )
            .join(
                RegistryRepository,
                RegistryVersion.repository_id == RegistryRepository.id,
            )
            .where(
                RegistryRepository.organization_id == self.organization_id,
                RegistryRepository.current_version_id == RegistryVersion.id,
                RegistryIndex.namespace == namespace,
                RegistryIndex.name == name,
            )
        )

        # Platform query - select explicit columns for UNION ALL compatibility
        platform_statement = (
            select(
                PlatformRegistryIndex.id,
                PlatformRegistryIndex.namespace,
                PlatformRegistryIndex.name,
                PlatformRegistryIndex.action_type,
                PlatformRegistryIndex.description,
                PlatformRegistryIndex.default_title,
                PlatformRegistryIndex.display_group,
                PlatformRegistryIndex.options,
                PlatformRegistryIndex.doc_url,
                PlatformRegistryIndex.author,
                PlatformRegistryIndex.deprecated,
                PlatformRegistryIndex.registry_version_id,
                PlatformRegistryRepository.origin,
                PlatformRegistryRepository.id.label("repo_id"),
                literal("platform", type_=String).label("source"),
            )
            .join(
                PlatformRegistryVersion,
                PlatformRegistryIndex.registry_version_id == PlatformRegistryVersion.id,
            )
            .join(
                PlatformRegistryRepository,
                PlatformRegistryVersion.repository_id == PlatformRegistryRepository.id,
            )
            .where(
                PlatformRegistryRepository.current_version_id
                == PlatformRegistryVersion.id,
                PlatformRegistryIndex.namespace == namespace,
                PlatformRegistryIndex.name == name,
            )
        )

        # Single query with UNION ALL, ordered so org results come first
        combined = union_all(org_statement, platform_statement).order_by(
            text("source")  # "org" < "platform" alphabetically
        )
        result = await self.session.execute(combined)
        rows = typing_cast(list[_ActionMetadataRow], result.all())
        if not rows:
            return None

        allow_custom_origins = await self._allow_custom_origins_for_rows(
            row.origin for row in rows
        )
        enabled_entitlements: set[str] | None = None
        for row in rows:
            if not allow_custom_origins and self._is_custom_origin(row.origin):
                continue
            required = self._normalize_required_entitlements(row.options or {})
            if required:
                if enabled_entitlements is None:
                    enabled_entitlements = await self._get_enabled_entitlements()
                if not required.issubset(enabled_entitlements):
                    continue
            return row
        return None

    async def get_actions_from_index(
        self,
        action_names: list[str],
    ) -> dict[str, IndexedActionResult]:
        """Batch fetch actions from index + manifest.

        Searches both org-scoped and platform registries for actions.

        Args:
            action_names: List of full action names (e.g., ["core.http_request", "tools.slack.post_message"])

        Returns:
            Dict mapping action_name -> IndexedActionResult.
            Actions not found are omitted from the result.
        """
        actions = await self._get_actions_from_index_once(action_names)
        if actions is not None:
            return actions

        actions = await self._get_actions_from_index_once(action_names)
        if actions is None:
            raise RegistryError(
                "Manifest missing for a selected registry action version"
            )
        return actions

    async def classify_missing_actions(
        self, action_names: list[str]
    ) -> MissingActionAttribution:
        """Attribute actions that ``get_actions_from_index`` did not return.

        Following lookup precedence, selectable org rows shadow platform rows.
        An action is entitlement-denied when every selectable row needs a
        disabled entitlement, or when the custom registry entitlement hides
        every row. Any other platform row, including one only in a retired
        version, marks the action as platform-provided.
        """
        action_parts = [
            tuple(action_name.rsplit(".", 1))
            for action_name in action_names
            if "." in action_name
        ]
        if not action_parts:
            return MissingActionAttribution()
        platform_statement = (
            select(
                PlatformRegistryIndex.namespace,
                PlatformRegistryIndex.name,
                PlatformRegistryIndex.options,
                PlatformRegistryRepository.origin,
                (
                    PlatformRegistryRepository.current_version_id
                    == PlatformRegistryIndex.registry_version_id
                ).label("is_current"),
            )
            .join(
                PlatformRegistryVersion,
                PlatformRegistryIndex.registry_version_id == PlatformRegistryVersion.id,
            )
            .join(
                PlatformRegistryRepository,
                PlatformRegistryVersion.repository_id == PlatformRegistryRepository.id,
            )
            .where(
                tuple_(PlatformRegistryIndex.namespace, PlatformRegistryIndex.name).in_(
                    action_parts
                )
            )
        )
        org_statement = (
            select(
                RegistryIndex.namespace,
                RegistryIndex.name,
                RegistryIndex.options,
                RegistryRepository.origin,
            )
            .join(
                RegistryVersion,
                RegistryIndex.registry_version_id == RegistryVersion.id,
            )
            .join(
                RegistryRepository,
                RegistryVersion.repository_id == RegistryRepository.id,
            )
            .where(
                RegistryRepository.organization_id == self.organization_id,
                RegistryRepository.current_version_id == RegistryVersion.id,
                tuple_(RegistryIndex.namespace, RegistryIndex.name).in_(action_parts),
            )
        )
        platform: set[str] = set()
        # (origin, required entitlements) per current row, by action name.
        current_org: dict[str, list[tuple[str, set[str]]]] = {}
        current_platform: dict[str, list[tuple[str, set[str]]]] = {}
        for namespace, name, options, origin, is_current in (
            await self.session.execute(platform_statement)
        ).tuples():
            action_name = f"{namespace}.{name}"
            platform.add(action_name)
            if is_current:
                current_platform.setdefault(action_name, []).append(
                    (origin, self._normalize_required_entitlements(options or {}))
                )
        for namespace, name, options, origin in (
            await self.session.execute(org_statement)
        ).tuples():
            current_org.setdefault(f"{namespace}.{name}", []).append(
                (origin, self._normalize_required_entitlements(options or {}))
            )

        allow_custom_origins = await self._allow_custom_origins_for_rows(
            origin
            for rows_by_action in (current_org, current_platform)
            for rows in rows_by_action.values()
            for origin, _ in rows
        )
        enabled_entitlements: set[str] | None = None
        denied: set[str] = set()
        for action_name in current_org.keys() | current_platform.keys():
            # Mirror lookup precedence: selectable org rows shadow platform rows.
            candidates: list[set[str]] = []
            for rows in (
                current_org.get(action_name, []),
                current_platform.get(action_name, []),
            ):
                candidates = [
                    required
                    for origin, required in rows
                    if allow_custom_origins or not self._is_custom_origin(origin)
                ]
                if candidates:
                    break
            if any(not required for required in candidates):
                continue
            if candidates:
                if enabled_entitlements is None:
                    enabled_entitlements = await self._get_enabled_entitlements()
                if any(required <= enabled_entitlements for required in candidates):
                    continue
            denied.add(action_name)
        entitlement_denied = frozenset(denied)
        return MissingActionAttribution(
            platform=frozenset(platform - entitlement_denied),
            entitlement_denied=entitlement_denied,
        )

    async def _get_actions_from_index_once(
        self,
        action_names: list[str],
    ) -> dict[str, IndexedActionResult] | None:
        """Run one metadata and manifest lookup attempt.

        Returns ``None`` when a selected version disappears between statements.
        """
        if not action_names:
            return {}

        # Parse action names into (namespace, name) pairs for query
        action_parts: list[tuple[str, str]] = []
        for action_name in action_names:
            try:
                namespace, name = action_name.rsplit(".", 1)
                action_parts.append((namespace, name))
            except ValueError:
                self.logger.warning(
                    "Invalid action name format, skipping",
                    action_name=action_name,
                )
                continue

        if not action_parts:
            return {}

        # Build condition for matching any of the (namespace, name) pairs
        org_conditions = tuple_(RegistryIndex.namespace, RegistryIndex.name).in_(
            action_parts
        )
        platform_conditions = tuple_(
            PlatformRegistryIndex.namespace, PlatformRegistryIndex.name
        ).in_(action_parts)

        # Org-scoped query - select explicit columns for UNION ALL compatibility
        org_statement = (
            select(
                RegistryIndex.id,
                RegistryIndex.namespace,
                RegistryIndex.name,
                RegistryIndex.action_type,
                RegistryIndex.description,
                RegistryIndex.default_title,
                RegistryIndex.display_group,
                RegistryIndex.options,
                RegistryIndex.doc_url,
                RegistryIndex.author,
                RegistryIndex.deprecated,
                RegistryIndex.registry_version_id,
                RegistryRepository.origin,
                RegistryRepository.id.label("repo_id"),
                literal("org", type_=String).label("source"),
            )
            .join(
                RegistryVersion,
                RegistryIndex.registry_version_id == RegistryVersion.id,
            )
            .join(
                RegistryRepository,
                RegistryVersion.repository_id == RegistryRepository.id,
            )
            .where(
                RegistryRepository.organization_id == self.organization_id,
                RegistryRepository.current_version_id == RegistryVersion.id,
                org_conditions,
            )
        )

        # Platform query - select explicit columns for UNION ALL compatibility
        platform_statement = (
            select(
                PlatformRegistryIndex.id,
                PlatformRegistryIndex.namespace,
                PlatformRegistryIndex.name,
                PlatformRegistryIndex.action_type,
                PlatformRegistryIndex.description,
                PlatformRegistryIndex.default_title,
                PlatformRegistryIndex.display_group,
                PlatformRegistryIndex.options,
                PlatformRegistryIndex.doc_url,
                PlatformRegistryIndex.author,
                PlatformRegistryIndex.deprecated,
                PlatformRegistryIndex.registry_version_id,
                PlatformRegistryRepository.origin,
                PlatformRegistryRepository.id.label("repo_id"),
                literal("platform", type_=String).label("source"),
            )
            .join(
                PlatformRegistryVersion,
                PlatformRegistryIndex.registry_version_id == PlatformRegistryVersion.id,
            )
            .join(
                PlatformRegistryRepository,
                PlatformRegistryVersion.repository_id == PlatformRegistryRepository.id,
            )
            .where(
                PlatformRegistryRepository.current_version_id
                == PlatformRegistryVersion.id,
                platform_conditions,
            )
        )

        # Combine with UNION ALL, ordered so org results come first
        combined = union_all(org_statement, platform_statement).order_by(
            text("source")  # "org" < "platform" alphabetically
        )
        result = await self.session.execute(combined)
        rows = typing_cast(list[_ActionMetadataRow], result.all())
        allow_custom_origins = await self._allow_custom_origins_for_rows(
            row.origin for row in rows
        )

        selected_rows: dict[str, _ActionMetadataRow] = {}
        for row in rows:
            if not allow_custom_origins and self._is_custom_origin(row.origin):
                continue
            action_name = f"{row.namespace}.{row.name}"
            # Skip if already found (org-scoped takes precedence)
            if action_name in selected_rows:
                continue
            selected_rows[action_name] = row

        required_any: set[str] = set()
        for row in selected_rows.values():
            required_any |= self._normalize_required_entitlements(row.options or {})
        if required_any:
            enabled = await self._get_enabled_entitlements()
            selected_rows = {
                name: row
                for name, row in selected_rows.items()
                if self._normalize_required_entitlements(row.options or {}).issubset(
                    enabled
                )
            }

        manifests = await self._load_action_manifests(list(selected_rows.values()))

        actions: dict[str, IndexedActionResult] = {}
        for action_name, row in selected_rows.items():
            manifest = manifests.get((row.source, row.registry_version_id))
            if manifest is None:
                return None
            actions[action_name] = IndexedActionResult(
                index_entry=IndexEntry(
                    id=row.id,
                    namespace=row.namespace,
                    name=row.name,
                    action_type=row.action_type,
                    description=row.description,
                    default_title=row.default_title,
                    display_group=row.display_group,
                    options=row.options or {},
                    doc_url=row.doc_url,
                    author=row.author,
                    deprecated=row.deprecated,
                ),
                manifest=manifest,
                origin=row.origin,
                repository_id=row.repo_id,
                source=row.source,
            )

        return actions

    async def _load_action_manifests(
        self,
        rows: Sequence[_ActionMetadataRow],
    ) -> dict[tuple[str, uuid.UUID], RegistryVersionManifest]:
        """Load and validate each registry version manifest once per process.

        Only versions missing from the process cache are read, through this
        service's session, and parsed off the event loop. An organization's
        manifests are cached under its ID.
        """
        if not rows:
            return {}

        manifests: dict[tuple[str, uuid.UUID], RegistryVersionManifest] = {}
        org_version_ids: set[uuid.UUID] = set()
        platform_version_ids: set[uuid.UUID] = set()
        for row in rows:
            version_id = row.registry_version_id
            if row.source == "org":
                entry = _org_manifests.get((self.organization_id, version_id))
                cached = entry.manifest if entry is not None else None
                missing = org_version_ids
            else:
                cached = _platform_manifests.get(version_id)
                missing = platform_version_ids
            if cached is not None:
                manifests[(row.source, version_id)] = cached
            else:
                missing.add(version_id)
        if not org_version_ids and not platform_version_ids:
            return manifests

        org_statement = select(
            RegistryVersion.id.label("registry_version_id"),
            cast(RegistryVersion.manifest, String).label("manifest_json"),
            literal("org", type_=String).label("source"),
        ).where(
            RegistryVersion.organization_id == self.organization_id,
            RegistryVersion.id.in_(org_version_ids),
        )
        platform_statement = select(
            PlatformRegistryVersion.id.label("registry_version_id"),
            cast(PlatformRegistryVersion.manifest, String).label("manifest_json"),
            literal("platform", type_=String).label("source"),
        ).where(PlatformRegistryVersion.id.in_(platform_version_ids))

        result = await self.session.execute(
            union_all(org_statement, platform_statement)
        )
        manifest_rows = typing_cast(list[_VersionManifestRow], result.all())
        for row in manifest_rows:
            manifest = await asyncio.to_thread(
                parse_registry_manifest_json, row.manifest_json
            )
            if row.source == "org":
                json_size = len(row.manifest_json)
                # LRUCache rejects an entry larger than its whole bound.
                if json_size <= ORG_MANIFEST_CACHE_MAX_JSON_BYTES:
                    key = (self.organization_id, row.registry_version_id)
                    _org_manifests[key] = _CachedOrgManifest(manifest, json_size)
            else:
                _platform_manifests[row.registry_version_id] = manifest
            manifests[(row.source, row.registry_version_id)] = manifest
        return manifests

    async def search_actions_from_index(
        self,
        query: str,
        *,
        limit: int | None = None,
    ) -> list[tuple[IndexEntry, str]]:
        """Search actions by literal, case-insensitive name or description text.

        Searches both org-scoped and platform registries.

        Args:
            query: Search query string
            limit: Maximum number of results to return (None for no limit)

        Returns:
            List of (index_entry, origin) tuples matching the search.
        """
        if not query:
            return []

        # Org-scoped query - select explicit columns for UNION ALL compatibility
        org_statement = (
            select(
                RegistryIndex.id,
                RegistryIndex.namespace,
                RegistryIndex.name,
                RegistryIndex.action_type,
                RegistryIndex.description,
                RegistryIndex.default_title,
                RegistryIndex.display_group,
                RegistryIndex.options,
                RegistryIndex.doc_url,
                RegistryIndex.author,
                RegistryIndex.deprecated,
                RegistryRepository.origin,
                literal("org", type_=String).label("source"),
            )
            .join(
                RegistryVersion,
                RegistryIndex.registry_version_id == RegistryVersion.id,
            )
            .join(
                RegistryRepository,
                RegistryVersion.repository_id == RegistryRepository.id,
            )
            .where(
                RegistryRepository.organization_id == self.organization_id,
                RegistryRepository.current_version_id == RegistryVersion.id,
                or_(
                    func.concat(
                        RegistryIndex.namespace, ".", RegistryIndex.name
                    ).icontains(query, autoescape=True, escape="\\"),
                    RegistryIndex.description.icontains(
                        query, autoescape=True, escape="\\"
                    ),
                ),
            )
        )

        # Platform query - select explicit columns for UNION ALL compatibility
        platform_statement = (
            select(
                PlatformRegistryIndex.id,
                PlatformRegistryIndex.namespace,
                PlatformRegistryIndex.name,
                PlatformRegistryIndex.action_type,
                PlatformRegistryIndex.description,
                PlatformRegistryIndex.default_title,
                PlatformRegistryIndex.display_group,
                PlatformRegistryIndex.options,
                PlatformRegistryIndex.doc_url,
                PlatformRegistryIndex.author,
                PlatformRegistryIndex.deprecated,
                PlatformRegistryRepository.origin,
                literal("platform", type_=String).label("source"),
            )
            .join(
                PlatformRegistryVersion,
                PlatformRegistryIndex.registry_version_id == PlatformRegistryVersion.id,
            )
            .join(
                PlatformRegistryRepository,
                PlatformRegistryVersion.repository_id == PlatformRegistryRepository.id,
            )
            .where(
                PlatformRegistryRepository.current_version_id
                == PlatformRegistryVersion.id,
                or_(
                    func.concat(
                        PlatformRegistryIndex.namespace, ".", PlatformRegistryIndex.name
                    ).icontains(query, autoescape=True, escape="\\"),
                    PlatformRegistryIndex.description.icontains(
                        query, autoescape=True, escape="\\"
                    ),
                ),
            )
        )

        # Org overrides must be considered first when the same action is indexed
        # in both registries. Limit only after deduplication and relevance ranking.
        combined = union_all(org_statement, platform_statement).order_by(
            text("source"), text("namespace"), text("name"), text("id")
        )
        result = await self.session.execute(combined)
        rows = typing_cast(list[_SearchIndexRow], result.all())
        allow_custom_origins = await self._allow_custom_origins_for_rows(
            row.origin for row in rows
        )

        entries: list[tuple[IndexEntry, str]] = []
        seen_actions: set[str] = set()

        for row in rows:
            if not allow_custom_origins and self._is_custom_origin(row.origin):
                continue
            action_name = f"{row.namespace}.{row.name}"
            # Skip duplicates (org-scoped takes precedence in union order)
            if action_name in seen_actions:
                continue
            seen_actions.add(action_name)

            entries.append(
                (
                    IndexEntry(
                        id=row.id,
                        namespace=row.namespace,
                        name=row.name,
                        action_type=row.action_type,
                        description=row.description,
                        default_title=row.default_title,
                        display_group=row.display_group,
                        options=row.options or {},
                        doc_url=row.doc_url,
                        author=row.author,
                        deprecated=row.deprecated,
                    ),
                    row.origin,
                )
            )

        filtered = await self._filter_index_entries_by_entitlements(entries)
        # Rank only visible, deduplicated actions so the limit selects the most
        # relevant available results rather than whichever rows SQL returned first.
        filtered.sort(
            key=lambda item: action_search_sort_key(
                f"{item[0].namespace}.{item[0].name}", query
            )
        )
        return filtered[:limit] if limit is not None else filtered

    async def get_aggregated_secrets(self) -> list[SecretDefinition]:
        """Aggregate secrets from all actions in both org and platform registries.

        Queries manifests from current versions in both registry tables using
        UNION ALL for efficiency.
        """
        # Org-scoped query - get manifests from current versions
        org_statement = (
            select(
                RegistryVersion.manifest,
                literal("org").label("source"),
            )
            .join(
                RegistryRepository,
                RegistryVersion.repository_id == RegistryRepository.id,
            )
            .where(
                RegistryRepository.organization_id == self.organization_id,
                RegistryRepository.current_version_id == RegistryVersion.id,
            )
        )

        # Platform query - get manifests from current versions
        platform_statement = (
            select(
                PlatformRegistryVersion.manifest,
                literal("platform").label("source"),
            ).join(
                PlatformRegistryRepository,
                PlatformRegistryVersion.repository_id == PlatformRegistryRepository.id,
            )
        ).where(
            PlatformRegistryRepository.current_version_id == PlatformRegistryVersion.id,
        )

        # Combine with UNION ALL, ordered so org results come first
        combined = union_all(org_statement, platform_statement).order_by(
            text("source")  # "org" < "platform" alphabetically
        )
        result = await self.session.execute(combined)
        # Extract just the manifest column from each row (source is only for ordering)
        manifest_rows = [row[0] for row in result.all()]

        aggregated: dict[str, SecretAggregate] = {}
        seen_actions: set[str] = set()
        enabled_entitlements: set[str] | None = None

        for manifest_data in manifest_rows:
            manifest = RegistryVersionManifest.model_validate(manifest_data)
            for action_name, manifest_action in manifest.actions.items():
                # Skip if already processed (org takes precedence)
                if action_name in seen_actions:
                    continue
                seen_actions.add(action_name)

                required_entitlements = (
                    manifest_action.options.required_entitlements or []
                )
                if required_entitlements:
                    if enabled_entitlements is None:
                        enabled_entitlements = await self._get_enabled_entitlements()
                    if not set(required_entitlements).issubset(enabled_entitlements):
                        continue

                if not manifest_action.secrets:
                    continue

                for secret in manifest_action.secrets:
                    if isinstance(secret, RegistryOAuthSecret) or secret.name.endswith(
                        "_oauth"
                    ):
                        continue

                    # Use the declared secret_type, but infer from key shape
                    # when it wasn't explicitly set (old manifests).
                    declared_type = secret.secret_type
                    if "secret_type" not in secret.model_fields_set and secret.keys:
                        declared_type = _infer_secret_type_from_keys(secret.keys)

                    entry = aggregated.setdefault(
                        secret.name,
                        {
                            "keys": set(),
                            "optional_keys": set(),
                            "optional": False,
                            "actions": set(),
                            "secret_type": None,
                        },
                    )
                    if secret.keys:
                        entry["keys"].update(secret.keys)
                    if secret.optional_keys:
                        entry["optional_keys"].update(secret.optional_keys)
                    entry["optional"] = entry["optional"] or secret.optional
                    entry["actions"].add(action_name)

                    # Track declared secret_type; conflict → validation error
                    if entry["secret_type"] is None:
                        entry["secret_type"] = declared_type
                    elif entry["secret_type"] != declared_type:
                        raise RegistryValidationError(
                            f"Conflicting secret_type for secret {secret.name!r}: "
                            f"{entry['secret_type']!r} vs {declared_type!r}"
                        )

        definitions: list[SecretDefinition] = []
        for name, data in aggregated.items():
            required_keys = sorted(data["keys"])
            optional_keys = sorted(set(data["optional_keys"]) - set(required_keys))
            actions = sorted(data["actions"])
            definitions.append(
                SecretDefinition(
                    name=name,
                    keys=required_keys,
                    optional_keys=optional_keys or None,
                    optional=data["optional"],
                    secret_type=SecretType(data["secret_type"] or SecretType.CUSTOM),
                    actions=actions,
                    action_count=len(actions),
                )
            )

        return sorted(
            definitions,
            key=lambda definition: (-definition.action_count, definition.name),
        )

    async def get_action(self, action_name: str) -> RegistryAction:
        """Get action by name from RegistryAction table.

        Note: This method queries RegistryAction directly rather than the index tables
        used by other methods (e.g., get_action_from_index). This inconsistency is
        intentional as the RegistryAction table will be repurposed for other uses
        in the future.
        """
        try:
            namespace, name = action_name.rsplit(".", maxsplit=1)
        except ValueError:
            raise RegistryError(
                f"Action {action_name} is not a valid action name",
                detail={"action_name": action_name},
            ) from None

        statement = select(RegistryAction).where(
            RegistryAction.organization_id == self.organization_id,
            RegistryAction.namespace == namespace,
            RegistryAction.name == name,
        )
        result = await self.session.execute(statement)
        action = result.scalars().one_or_none()
        if not action:
            raise RegistryError(f"Action {namespace}.{name} not found in the registry")
        return action

    async def get_actions(
        self, action_names: list[str]
    ) -> Sequence[RegistryAction | PlatformRegistryAction]:
        """Get actions by name from both org-scoped and platform registries.

        Searches both RegistryAction (org-scoped) and PlatformRegistryAction (platform)
        tables using UNION ALL. Results from both tables are combined.
        """
        # Org-scoped actions
        org_statement = select(RegistryAction).where(
            RegistryAction.organization_id == self.organization_id,
            func.concat(RegistryAction.namespace, ".", RegistryAction.name).in_(
                action_names
            ),
        )

        # Platform actions
        platform_statement = select(PlatformRegistryAction).where(
            func.concat(
                PlatformRegistryAction.namespace, ".", PlatformRegistryAction.name
            ).in_(action_names),
        )

        # Execute both queries and combine results
        org_result = await self.session.execute(org_statement)
        platform_result = await self.session.execute(platform_statement)

        org_actions = list(org_result.scalars().all())
        platform_actions = list(platform_result.scalars().all())

        return org_actions + platform_actions

    async def create_action(
        self,
        params: RegistryActionCreate,
        *,
        commit: bool = True,
    ) -> RegistryAction:
        """
        Create a new registry action.

        Args:
            params (RegistryActionCreate): Parameters for creating the action.

        Returns:
            DBRegistryAction: The created registry action.
        """

        # Interface
        if params.implementation.type == "template":
            interface = _implementation_to_interface(params.implementation)
        else:
            interface = params.interface

        action = RegistryAction(
            organization_id=self.organization_id,
            interface=to_jsonable_python(interface),
            **params.model_dump(exclude={"interface"}),
        )

        self.session.add(action)
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return action

    async def update_action(
        self,
        action: RegistryAction,
        params: RegistryActionUpdate,
        *,
        commit: bool = True,
    ) -> RegistryAction:
        """
        Update an existing registry action.

        Args:
            db_template (DBRegistryAction): The existing registry action to update.
            params (RegistryActionUpdate): Parameters for updating the action.

        Returns:
            DBRegistryAction: The updated registry action.
        """
        set_fields = params.model_dump(exclude_unset=True)
        for key, value in set_fields.items():
            setattr(action, key, value)
        self.session.add(action)
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return action

    async def delete_action(
        self, action: RegistryAction, *, commit: bool = True
    ) -> RegistryAction:
        """
        Delete a registry action.

        Args:
            template (DBRegistryAction): The registry action to delete.

        Returns:
            DBRegistryAction: The deleted registry action.
        """
        await self.session.delete(action)
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return action

    async def sync_actions_from_repository(
        self,
        db_repo: RegistryRepository,
        *,
        target_version: str | None = None,
        target_commit_sha: str | None = None,
        git_repo_package_name: str | None = None,
        ssh_env: SshEnv | None = None,
    ) -> RepositorySyncOutcome:
        """Sync actions from a repository using the versioned flow.

        This creates an immutable RegistryVersion snapshot with:
        - Frozen manifest stored in DB
        - Tarball venv uploaded to S3 (mandatory - sync fails if build fails)
        - RegistryIndex entries for fast lookups

        Note: RegistryAction table is populated by platform registry sync only.
        Use RegistryIndex for UI queries and fetch implementation from manifest.

        Args:
            db_repo: The repository to sync.
            target_version: Version string (auto-generated if not provided).
            target_commit_sha: Optional commit SHA to sync to.
            git_repo_package_name: Optional Python package name override for git repos.
            ssh_env: SSH environment for git operations (required for git+ssh repos).

        Returns:
            The synced repository commit SHA and version.

        Raises:
            RegistryArtifactBuildError: If artifact building fails (no version is created)
        """
        # Use the v2 sync service
        sync_service = RegistrySyncService(self.session, self.role)

        if self.session.in_transaction():
            async with self.session.begin_nested():
                sync_result = await sync_service.sync_repository_v2(
                    db_repo=db_repo,
                    target_version=target_version,
                    target_commit_sha=target_commit_sha,
                    git_repo_package_name=git_repo_package_name,
                    ssh_env=ssh_env,
                    commit=False,
                )
        else:
            async with self.session.begin():
                sync_result = await sync_service.sync_repository_v2(
                    db_repo=db_repo,
                    target_version=target_version,
                    target_commit_sha=target_commit_sha,
                    git_repo_package_name=git_repo_package_name,
                    ssh_env=ssh_env,
                    commit=False,
                )

        self.logger.info(
            "V2 sync completed",
            version=sync_result.version_string,
            commit_sha=sync_result.commit_sha,
            num_actions=sync_result.num_actions,
        )

        return RepositorySyncOutcome(
            commit_sha=sync_result.commit_sha,
            version=sync_result.version_string,
        )

    async def get_action_or_none(self, action_name: str) -> RegistryAction | None:
        """Get an action by name, returning None if it doesn't exist."""
        try:
            return await self.get_action(action_name)
        except RegistryError:
            return None

    async def validate_action_template(
        self, action: BoundRegistryAction, repo: Repository
    ) -> list[RegistryActionValidationErrorInfo]:
        """Validate that a template action is correctly formatted."""
        return await validate_action_template(
            action, repo, check_db=True, ra_service=self
        )

    async def load_action_impl(
        self, action_name: str, mode: LoaderMode = "validation"
    ) -> BoundRegistryAction:
        """Load the implementation for a registry action from index + manifest."""
        indexed_result = await self.get_action_from_index(action_name)
        if indexed_result is None:
            raise RegistryError(f"Action '{action_name}' not found in registry")

        manifest_action = indexed_result.manifest.actions.get(action_name)
        if manifest_action is None:
            raise RegistryError(f"Action '{action_name}' not found in manifest")

        return get_bound_action_from_manifest(
            manifest_action, indexed_result.origin, mode=mode
        )

    async def read_action_with_implicit_secrets(
        self, action: RegistryAction
    ) -> RegistryActionRead:
        extra_secrets = await self.fetch_all_action_secrets(action)
        impl = RegistryActionImplValidator.validate_python(action.implementation)
        secrets = {
            RegistrySecretTypeValidator.validate_python(secret)
            for secret in action.secrets or []
        }
        if extra_secrets:
            secrets.update(extra_secrets)
        return RegistryActionRead(
            id=action.id,
            repository_id=action.repository_id,
            name=action.name,
            description=action.description,
            namespace=action.namespace,
            type=typing_cast(RegistryActionType, action.type),
            doc_url=action.doc_url,
            author=action.author,
            deprecated=action.deprecated,
            interface=_db_to_interface(action),
            implementation=impl,
            default_title=action.default_title,
            display_group=action.display_group,
            origin=action.origin,
            options=RegistryActionOptions(**action.options),
            secrets=sorted(
                secrets,
                key=lambda x: x.provider_id if x.type == "oauth" else x.name,
            ),
        )

    async def fetch_all_action_secrets(
        self, action: RegistryAction | PlatformRegistryAction
    ) -> set[RegistrySecretType]:
        """Recursively fetch all secrets from the action and its template steps.

        Args:
            action: The registry action to fetch secrets from

        Returns:
            set[RegistrySecret]: A set of secret names used by the action and its template steps
        """
        secrets: set[RegistrySecretType] = set()
        impl = RegistryActionImplValidator.validate_python(action.implementation)
        if impl.type == "udf":
            if action.secrets:
                secrets.update(
                    RegistrySecretTypeValidator.validate_python(secret)
                    for secret in action.secrets
                )
        elif impl.type == "template":
            ta = impl.template_action
            # Add secrets from the template action itself
            if template_secrets := ta.definition.secrets:
                secrets.update(template_secrets)
            # Recursively fetch secrets from each step
            step_action_names = [step.action for step in ta.definition.steps]
            step_ras = await self.get_actions(step_action_names)
            for step_ra in step_ras:
                step_secrets = await self.fetch_all_action_secrets(step_ra)
                secrets.update(step_secrets)
        return secrets

    @staticmethod
    def aggregate_secrets_from_manifest(
        manifest: RegistryVersionManifest,
        action_name: str,
        visited: set[str] | None = None,
    ) -> list[RegistrySecretType]:
        """Recursively aggregate secrets from an action and its template steps.

        This method traverses template actions in the manifest to collect all
        secrets required by the action and any nested template steps.

        Args:
            manifest: The registry version manifest containing all actions
            action_name: The full action name (e.g., "core.http_request")
            visited: Set of visited action names to prevent infinite recursion

        Returns:
            List of all secrets required by the action and its template steps
        """
        if visited is None:
            visited = set()

        # Prevent infinite recursion
        if action_name in visited:
            return []
        visited.add(action_name)

        manifest_action = manifest.actions.get(action_name)
        if not manifest_action:
            return []

        secrets: list[RegistrySecretType] = []

        # Add direct secrets from this action
        if manifest_action.secrets:
            secrets.extend(manifest_action.secrets)

        # For template actions, recursively collect secrets from steps
        if manifest_action.action_type == "template":
            impl = manifest_action.implementation
            template_action_data = impl.get("template_action")
            if template_action_data:
                definition = template_action_data.get("definition", {})
                steps = definition.get("steps", [])
                for step in steps:
                    step_action_name = step.get("action")
                    if step_action_name:
                        step_secrets = (
                            RegistryActionsService.aggregate_secrets_from_manifest(
                                manifest, step_action_name, visited
                            )
                        )
                        secrets.extend(step_secrets)

        return secrets

    def get_bound(
        self,
        action: RegistryAction,
        mode: LoaderMode = "execution",
    ) -> BoundRegistryAction:
        """Get the bound action for a registry action."""
        return get_bound_action_impl(action, mode=mode)


def error_details_to_message(err: ErrorDetails) -> str:
    loc = err["loc"]
    if isinstance(loc, tuple):
        loc = ", ".join(f"'{i}'" for i in loc)
    match err.get("type"):
        case "missing":
            msg = f"Missing required field(s): {loc}"
        case "extra_forbidden":
            msg = f"Got unexpected field(s): {loc}"
        case _:
            msg = f"{err['msg']}: {loc}"
    return msg


async def validate_action_template(
    action: BoundRegistryAction,
    repo: Repository,
    *,
    check_db: bool = False,
    ra_service: RegistryActionsService | None = None,
    extra_repos: Sequence[Repository] | None = None,
) -> list[RegistryActionValidationErrorInfo]:
    """Validate that a template action is correctly formatted."""
    if not (action.is_template and action.template_action):
        return []
    if check_db and not ra_service:
        raise ValueError("RegistryActionsService is required if check_db is True")
    val_errs: list[RegistryActionValidationErrorInfo] = []
    log = ra_service.logger if ra_service else logger

    defn = action.template_action.definition

    def lookup_extra_action(action_name: str) -> BoundRegistryAction | None:
        if not extra_repos:
            return None
        for extra_repo in extra_repos:
            if action_name in extra_repo.store:
                return extra_repo.store[action_name]
        return None

    # 1. Validate template steps
    for step in defn.steps:
        # (A) Ensure that the step action type exists
        if step.action in repo.store:
            # If this action is already in the repo, we can just use it
            # We will overwrite the action in the DB anyways
            bound_action = repo.store[step.action]
        elif (extra_action := lookup_extra_action(step.action)) is not None:
            bound_action = extra_action
        elif (
            check_db
            and ra_service
            and (reg_action := await ra_service.get_action_or_none(step.action))
            is not None
        ):
            bound_action = get_bound_action_impl(reg_action, mode="validation")
        else:
            # Action not found in the repo or DB
            val_errs.append(
                RegistryActionValidationErrorInfo(
                    loc_primary=f"steps.{step.ref}",
                    loc_secondary=step.action,
                    type=TemplateActionValidationErrorType.ACTION_NOT_FOUND,
                    details=[f"Action `{step.action}` not found in repository."],
                    is_template=action.is_template,
                )
            )
            log.warning(
                "Step action not found, skipping",
                step_ref=step.ref,
                step_action=step.action,
            )
            continue

        # (B) Validate that the step is correctly formatted
        try:
            bound_action.validate_args(args=step.args)
        except RegistryValidationError as e:
            if isinstance(e.err, ValidationError):
                details = []
                for err in e.err.errors():
                    msg = error_details_to_message(err)
                    details.append(msg)
            else:
                details = [str(e.err)] if e.err else []
            val_errs.append(
                RegistryActionValidationErrorInfo(
                    loc_primary=f"steps.{step.ref}",
                    loc_secondary=step.action,
                    type=TemplateActionValidationErrorType.STEP_VALIDATION_ERROR,
                    details=details,
                    is_template=action.is_template,
                )
            )
    # 2. Validate expressions
    validator = TemplateActionExprValidator(
        validation_context=TemplateActionValidationContext(
            expects=defn.expects,
            step_refs={step.ref for step in defn.steps},
        ),
    )
    for step in defn.steps:
        for field, value in step.args.items():
            for expr in extract_expressions(value):
                expr.validate(validator, loc=("steps", step.ref, "args", field))
    for expr in extract_expressions(defn.returns):
        expr.validate(validator, loc=("returns",))
    expr_errs = set(validator.errors())
    if expr_errs:
        log.warning("Expression validation errors", errors=expr_errs)
    val_errs.extend(
        RegistryActionValidationErrorInfo.from_validation_result(
            e, is_template=action.is_template
        )
        for e in expr_errs
    )
    # 3. Validate that all referenced SECRETS are declared in definition.secrets
    declared_secret_names = {secret.name for secret in defn.secrets or []}
    used_secret_paths = extract_templated_secrets(
        {"steps": [step.args for step in defn.steps], "returns": defn.returns}
    )
    used_secret_names = {path.split(".", maxsplit=1)[0] for path in used_secret_paths}
    undeclared_secret_names = sorted(used_secret_names - declared_secret_names)
    for secret_name in undeclared_secret_names:
        val_errs.append(
            RegistryActionValidationErrorInfo(
                loc_primary="definition.secrets",
                loc_secondary=secret_name,
                type=TemplateActionValidationErrorType.SECRET_NOT_DECLARED,
                details=[
                    "Secret is referenced in template expressions but missing from "
                    "`definition.secrets`."
                ],
                is_template=action.is_template,
            )
        )

    return val_errs


def _implementation_to_interface(
    impl: AnnotatedRegistryActionImpl,
) -> RegistryActionInterface:
    if impl.type == "template":
        expects = create_expectation_model(
            schema=impl.template_action.definition.expects,
            model_name=impl.template_action.definition.action.replace(".", "__"),
        )
        return RegistryActionInterface(
            expects=expects.model_json_schema(),
            returns=impl.template_action.definition.returns,
        )
    else:
        return RegistryActionInterface(expects={}, returns={})


def _db_to_interface(action: RegistryAction) -> RegistryActionInterface:
    match action.implementation:
        case {"type": "template", "template_action": template_action}:
            template = TemplateAction.model_validate(template_action)
            expects = create_expectation_model(
                template.definition.expects,
                template.definition.action.replace(".", "__"),
            )
            intf = RegistryActionInterface(
                expects=expects.model_json_schema(),
                returns=template.definition.returns,
            )
        case {"type": "udf", **_kwargs}:
            intf = RegistryActionInterface(
                expects=action.interface.get("expects", {}),
                returns=action.interface.get("returns", {}),
            )
        case _:
            raise ValueError(f"Unknown implementation type: {action.implementation}")
    return intf
