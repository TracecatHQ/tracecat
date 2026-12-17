"""Domain types for LLM provider management."""

import uuid
from dataclasses import dataclass, field
from enum import StrEnum


@dataclass(kw_only=True, slots=True)
class ResolvedCustomProviderCredentials:
    """Decrypted credentials for a custom LLM provider."""

    api_key: str | None = None
    custom_headers: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class ProviderKeyCheck:
    """How to check a first-class provider API key with ``GET /models``."""

    api_key_field: str
    base_url_field: str | None
    models_base_url: str
    api_key_header: str | None = None
    extra_headers: tuple[tuple[str, str], ...] = ()
    # Base URL hosts the provider runs, e.g. regional endpoints; "*." matches subdomains.
    official_hosts: frozenset[str] = frozenset()
    invalid_key_status_codes: frozenset[int] = frozenset({401})
    # Required for an invalid_key_status_codes rejection; 403 still denies.
    invalid_key_error_codes: frozenset[str] | None = None
    # Required for any rejection, 403 included; restricted keys may lack model read.
    rejected_error_codes: frozenset[str] | None = None


class ProviderCredentialSource(StrEnum):
    """Where an agent run's provider credentials resolved from."""

    PRESET_KEY = "preset_key"
    """The provider key bound to the run's agent preset."""
    WORKSPACE_KEY = "workspace_key"
    """The provider key bound to the run's workspace."""
    WORKSPACE_SECRET = "workspace_secret"
    """The legacy workspace secret named after the provider."""
    ORG_DEFAULT = "org_default"
    """The organization's default credentials, or the catalog row's migrated config."""
    CUSTOM_PROVIDER = "custom_provider"
    """The custom model provider the catalog row links to."""


@dataclass(frozen=True, slots=True)
class ResolvedProviderCredentials:
    """A provider's credential values and where they resolved from."""

    source: ProviderCredentialSource
    provider: str
    """The provider the values are for; a catalog row's wins over the run's."""
    values: dict[str, str] = field(repr=False)
    key_id: uuid.UUID | None = None
    """The named key that supplied the values; None for other sources."""
    catalog_id: uuid.UUID | None = None
    """The catalog row the run uses; None when it runs without one."""
