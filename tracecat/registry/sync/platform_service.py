"""Platform registry sync service for v2 versioned registry flow."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from tracecat.db.models import (
    PlatformRegistryRepository,
    PlatformRegistryVersion,
)
from tracecat.exceptions import RegistryError
from tracecat.registry.constants import PLATFORM_REGISTRY_NAMESPACE
from tracecat.registry.sync.base_service import BaseRegistrySyncService, BaseSyncResult
from tracecat.registry.versions.service import PlatformRegistryVersionsService


class PlatformRegistrySyncError(RegistryError):
    """Raised when platform registry sync fails."""


@dataclass
class PlatformSyncResult(BaseSyncResult[PlatformRegistryVersion]):  # ty: ignore[invalid-type-arguments]
    """Result of a platform registry sync operation."""


class PlatformRegistrySyncService(
    BaseRegistrySyncService[PlatformRegistryRepository, PlatformRegistryVersion]  # ty: ignore[invalid-type-arguments]
):
    """Service for orchestrating platform registry sync operations.

    Platform actions are stored in platform-scoped tables (platform_registry_*)
    and queried via UNION ALL with org-scoped tables in list_actions_from_index().
    """

    service_name: ClassVar[str] = "platform_registry_sync"

    @classmethod
    def _versions_service_cls(cls) -> type[PlatformRegistryVersionsService]:  # ty: ignore[incompatible-method-override]
        return PlatformRegistryVersionsService

    @classmethod
    def _result_cls(cls) -> type[PlatformSyncResult]:
        return PlatformSyncResult

    @classmethod
    def _sync_error_cls(cls) -> type[Exception]:
        return PlatformRegistrySyncError

    @classmethod
    def _storage_namespace(cls) -> str:
        return PLATFORM_REGISTRY_NAMESPACE
