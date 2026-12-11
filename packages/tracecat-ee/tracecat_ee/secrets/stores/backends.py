"""Provider-pluggable interface for external secret stores.

Only provider modules know provider-specific configuration fields. Core
(:mod:`tracecat_ee.secrets.resolver`) owns deduplication, key mapping,
sanitized errors and clearing fetched values; a provider only describes its
settings, validates references, and fetches a batch of remote values.

The Azure Key Vault provider module is imported lazily in :func:`get_backend`
(an exception to the backend import rule), so pods that never use Azure do
not load ``azure.identity.aio`` at import time.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Any, Protocol

from tracecat.db.models import OrganizationSecretStore
from tracecat.exceptions import TracecatValidationError
from tracecat.secrets.enums import SecretStoreProvider
from tracecat.secrets.schemas import SecretStoreConfig, parse_secret_store_config
from tracecat.secrets.types import FetchOutcome, StoreContext
from tracecat_ee.secrets.providers.aws_secrets_manager import AwsSecretsManagerBackend
from tracecat_ee.secrets.providers.bitwarden_secrets_manager import (
    BitwardenSecretsManagerBackend,
)

if TYPE_CHECKING:
    from tracecat.secrets.enums import SecretResolutionErrorCode
    from tracecat_ee.secrets.errors import SecretResolutionError


class SecretStoreBackend[ConfigT, CreateT, UpdateT](Protocol):
    """One external secret store provider.

    Generic over the provider's persisted config and its create/update
    parameter models, so each provider is typed against its own models.
    """

    provider: SecretStoreProvider
    display_name: str
    """Short vendor name used in sanitized error messages, e.g. ``"AWS"``."""
    uses_access_token: bool
    """Whether the store reads with its own access token and needs one to enable."""

    def new_config(self, params: CreateT) -> ConfigT:
        """Build a persisted config, generating server-owned fields."""
        ...

    def update_config(self, config: ConfigT, params: UpdateT) -> ConfigT:
        """Apply client-supplied updates, preserving server-owned fields."""
        ...

    def check_change(
        self, old: ConfigT, new: ConfigT, *, references: Collection[str]
    ) -> None:
        """Raise :class:`~tracecat.exceptions.TracecatConflictError` when the
        change would break saved references.

        ``references`` are the distinct remote references saved against the
        store.
        """
        ...

    def resolution_error(
        self,
        code: SecretResolutionErrorCode,
        *,
        alias: str,
        environment: str,
        vendor_code: str | None,
    ) -> SecretResolutionError:
        """Build the sanitized error a run raises when one reference fails.

        The error's type and detail reach the run's error record, so a
        provider keeps its own (AWS keeps ``AwsSecretResolutionError``).
        """
        ...

    def is_ready(self, config: ConfigT) -> bool:
        """Whether the config is complete enough to enable the store."""
        ...

    async def check_config(self, config: ConfigT) -> None:
        """Raise ``ValueError`` when a config is unsafe to save (network checks)."""
        ...

    def validate_reference(self, config: ConfigT, key: str) -> None:
        """Raise ``ValueError`` when a remote reference is malformed for this store.

        Runs when a reference is saved. Checks format only; no remote call.
        """
        ...

    async def fetch(
        self, store: StoreContext, references: Sequence[str]
    ) -> dict[str, FetchOutcome]:
        """Fetch every distinct reference of one store in one call.

        Returns one outcome per reference and never raises for a remote
        failure: failures are :class:`~tracecat.secrets.types.Failure` values.
        """
        ...


type AnyBackend = SecretStoreBackend[Any, Any, Any]

BACKENDS: dict[SecretStoreProvider, AnyBackend] = {
    SecretStoreProvider.AWS_SECRETS_MANAGER: AwsSecretsManagerBackend(),
    SecretStoreProvider.BITWARDEN_SECRETS_MANAGER: BitwardenSecretsManagerBackend(),
}


def get_backend(provider: SecretStoreProvider | str) -> AnyBackend:
    """Look up a backend, rejecting unknown providers with a typed error."""
    try:
        resolved = SecretStoreProvider(provider)
    except ValueError as e:
        raise TracecatValidationError(
            f"Unsupported secret store provider {provider!r}"
        ) from e

    if backend := BACKENDS.get(resolved):
        return backend

    if resolved is SecretStoreProvider.AZURE_KEY_VAULT:
        # Imported lazily on first Azure lookup (exception to the backend import
        # rule) and cached in BACKENDS so non-Azure pods skip azure.identity.aio.
        from tracecat_ee.secrets.providers.azure_key_vault import AzureKeyVaultBackend

        return BACKENDS.setdefault(resolved, AzureKeyVaultBackend())

    raise TracecatValidationError(f"Unsupported secret store provider {provider!r}")


def parse_store_config(store: OrganizationSecretStore) -> SecretStoreConfig:
    """Validate a stored config blob into the store's provider's config model."""
    return parse_secret_store_config(store.config, provider=store.provider)


def store_is_ready(
    backend: AnyBackend, config: SecretStoreConfig, *, has_access_token: bool
) -> bool:
    """Whether a store with this config and token state can be enabled."""
    return backend.is_ready(config) and (
        has_access_token or not backend.uses_access_token
    )
