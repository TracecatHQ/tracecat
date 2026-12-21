"""Which provider credentials an agent run's LLM calls use."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.config import PROVIDER_CREDENTIAL_CONFIGS
from tracecat.agent.gateway_credentials import (
    augment_runtime_provider_credentials,
    catalog_runtime_target_credentials,
    get_workspace_provider_credentials,
    is_catalog_enabled,
    read_catalog_row_credentials,
    without_external_id,
)
from tracecat.agent.gateway_providers import (
    is_gateway_provider,
    resolve_gateway_provider_config,
)
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.provider_key.service import (
    UNDECRYPTABLE_ERRORS,
    AgentProviderKeyService,
    decrypt_provider_key_values,
)
from tracecat.agent.provider_key.types import (
    BoundKeyLookup,
    CredentialChecks,
    GatewayEndpoint,
)
from tracecat.agent.types import AgentConfig
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import AgentCatalog, AgentProviderKey
from tracecat.exceptions import (
    AgentCatalogRowNotFoundError,
    AgentModelNotEnabledError,
    AgentProviderCredentialsNotConfiguredError,
    AgentProviderCredentialsNotFoundError,
    AgentProviderCredentialsWorkspaceRequiredError,
    AgentProviderKeyRequiredError,
    TracecatValidationError,
)
from tracecat.identifiers import OrganizationID, WorkspaceID
from tracecat.logger import logger


def provider_credentials_role(
    *, workspace_id: WorkspaceID | None, organization_id: OrganizationID | None
) -> Role:
    """Return the LLM gateway's role, which resolves a run's provider credentials.

    Only for routes the run's LLM token already authorized.
    """
    return Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=workspace_id,
        organization_id=organization_id,
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-llm-gateway"],
    )


async def resolve_provider_credentials(
    session: AsyncSession,
    *,
    role: Role,
    provider: str | None,
    preset_id: uuid.UUID | None,
    checks: CredentialChecks,
    catalog_id: uuid.UUID | None = None,
    preset_run: bool = False,
) -> ResolvedProviderCredentials:
    """Return the credentials a run's LLM calls use, with runtime-only values added.

    A custom provider row resolves its own config. Otherwise, in order:

    1. The preset's binding, then the workspace's; the first found decides. A
       bound key that cannot be read never falls back.
    2. With a catalog row: the row's config or the organization's default
       credentials, unless the binding found has no key, which blocks them.
    3. Without one: the legacy workspace secret, never the organization's.

    A preset run whose catalog row is missing or has no credentials runs
    without the row, as before named keys.

    Args:
        session: Database session.
        role: Role to resolve for, whose scopes are checked. Must carry a workspace.
        provider: The run's provider. None takes the catalog row's.
        preset_id: Preset whose bound key comes first.
        checks: Reads shared with the preparation's other checks.
        catalog_id: Catalog row the run selected.
        preset_run: The run's config was built from a preset.

    Raises:
        AgentModelNotEnabledError: The catalog row is not enabled for the workspace.
        AgentCatalogRowNotFoundError: The catalog row no longer exists.
        AgentProviderCredentialsNotConfiguredError: Nothing configures the credentials.
        AgentProviderKeyRequiredError: The binding found has no key, which
            blocks the default credentials.
        AgentProviderCredentialsNotFoundError: A bound key or stored secret
            cannot be read.
        AgentProviderCredentialsWorkspaceRequiredError: The role has no workspace.
        ValueError: Runtime-only values cannot be derived.
    """
    workspace_id = role.workspace_id
    if workspace_id is None:
        raise AgentProviderCredentialsWorkspaceRequiredError(
            "Provider credentials resolve only for a workspace."
        )
    if catalog_id is None:
        return await _resolve_without_row(
            session,
            role=role,
            workspace_id=workspace_id,
            provider=provider,
            preset_id=preset_id,
            checks=checks,
        )
    try:
        row = checks.rows.get(catalog_id) or await _enabled_catalog_row(
            session, role, catalog_id
        )
    except AgentCatalogRowNotFoundError:
        if not preset_run:
            raise
        row = None
    if row is not None:
        checks.rows[catalog_id] = row
        resolved = await _resolve_with_row(
            session,
            role=role,
            workspace_id=workspace_id,
            row=row,
            provider=provider,
            preset_id=preset_id,
            checks=checks,
        )
        if resolved is not None:
            return resolved
        if not preset_run:
            raise _not_configured(row.model_provider)
    logger.info(
        "Preset catalog row is missing or has no credentials; running without it",
        provider=provider,
        catalog_id=str(catalog_id),
    )
    return await _resolve_without_row(
        session,
        role=role,
        workspace_id=workspace_id,
        provider=provider,
        preset_id=preset_id,
        checks=checks,
    )


async def _resolve_with_row(
    session: AsyncSession,
    *,
    role: Role,
    workspace_id: uuid.UUID,
    row: AgentCatalog,
    provider: str | None,
    preset_id: uuid.UUID | None,
    checks: CredentialChecks,
) -> ResolvedProviderCredentials | None:
    """Resolve a catalog run's credentials; None when its row's source has none."""
    provider = _use_row_provider(row, provider)
    if row.custom_provider_id is not None:
        return await _load_runtime_credentials(
            ProviderCredentialSource.CUSTOM_PROVIDER,
            read=lambda: read_catalog_row_credentials(session, role=role, row=row),
            provider=provider,
            role=role,
            row=row,
            checks=checks,
        )
    # 1. The preset's binding, then the workspace's.
    bound = await _bound_key(
        session,
        role,
        checks,
        workspace_id=workspace_id,
        preset_id=preset_id,
        provider=provider,
    )
    if bound.key is not None:
        return await _load_bound_key(
            bound, provider=provider, role=role, row=row, checks=checks
        )
    # 2. The row's config or the organization's default credentials.
    if bound.blocks_default_credentials:
        raise _blocked(bound, provider)
    return await _load_runtime_credentials(
        ProviderCredentialSource.ORG_DEFAULT,
        read=lambda: read_catalog_row_credentials(session, role=role, row=row),
        provider=provider,
        role=role,
        row=row,
        checks=checks,
    )


async def _resolve_without_row(
    session: AsyncSession,
    *,
    role: Role,
    workspace_id: uuid.UUID,
    provider: str | None,
    preset_id: uuid.UUID | None,
    checks: CredentialChecks,
) -> ResolvedProviderCredentials:
    """Resolve a run's credentials without a catalog row."""
    if provider is None:
        raise ValueError("A provider is required without a catalog row")
    # 1. The preset's key, then the workspace's. Blocks only guard the
    # organization's default credentials, which this path never uses.
    bound = await _bound_key(
        session,
        role,
        checks,
        workspace_id=workspace_id,
        preset_id=preset_id,
        provider=provider,
        skip_blocks=True,
    )
    if bound.key is not None:
        return await _load_bound_key(
            bound, provider=provider, role=role, row=None, checks=checks
        )
    # 3. The legacy workspace secret.
    resolved = await _load_runtime_credentials(
        ProviderCredentialSource.WORKSPACE_SECRET,
        read=lambda: get_workspace_provider_credentials(
            session, role=role, provider=provider
        ),
        provider=provider,
        role=role,
        row=None,
        checks=checks,
    )
    if resolved is None:
        raise _not_configured(provider)
    return resolved


def _blocked(bound: BoundKeyLookup, provider: str) -> AgentProviderKeyRequiredError:
    # A preset's block also hides the workspace's key.
    target, hidden = (
        ("agent preset", "workspace's and the organization's")
        if bound.bound_to_preset
        else ("workspace", "organization's default")
    )
    config = PROVIDER_CREDENTIAL_CONFIGS.get(provider)
    label = config.label if config is not None else provider
    return AgentProviderKeyRequiredError(
        f"This {target} blocks the {hidden} {label} credentials. Ask an "
        f"organization admin to bind a key for {label} to this {target}."
    )


def _not_configured(provider: str) -> AgentProviderCredentialsNotConfiguredError:
    return AgentProviderCredentialsNotConfiguredError(
        f"No credentials found for provider '{provider}'. An organization "
        "admin can add them in organization settings under Agent > Configuration."
    )


async def _bound_key(
    session: AsyncSession,
    role: Role,
    checks: CredentialChecks,
    *,
    workspace_id: uuid.UUID,
    preset_id: uuid.UUID | None,
    provider: str,
    skip_blocks: bool = False,
) -> BoundKeyLookup:
    """Return the run's bound key, widening the shared read when it misses the run."""
    preset_ids = checks.preset_ids | {preset_id} if preset_id else checks.preset_ids
    providers = checks.providers | {provider}
    if (
        checks.bound_keys is None
        or preset_ids != checks.preset_ids
        or providers != checks.providers
    ):
        checks.preset_ids, checks.providers = preset_ids, providers
        checks.bound_keys = await AgentProviderKeyService(
            session, role=role
        ).get_bound_keys(
            workspace_id=workspace_id,
            preset_ids=preset_ids,
            providers=providers,
        )
    return checks.bound_keys.lookup(
        preset_id=preset_id, provider=provider, skip_blocks=skip_blocks
    )


async def _load_bound_key(
    bound: BoundKeyLookup,
    *,
    provider: str,
    role: Role,
    row: AgentCatalog | None,
    checks: CredentialChecks,
) -> ResolvedProviderCredentials:
    resolved = await _load_runtime_credentials(
        ProviderCredentialSource.PRESET_KEY
        if bound.bound_to_preset
        else ProviderCredentialSource.WORKSPACE_KEY,
        provider=provider,
        role=role,
        row=row,
        checks=checks,
        key=bound.key,
    )
    if resolved is None:
        raise ValueError("A bound key loads values or raises")
    return resolved


async def _enabled_catalog_row(
    session: AsyncSession, role: Role, catalog_id: uuid.UUID
) -> AgentCatalog:
    organization_id = role.organization_id
    row = await session.scalar(
        sa.select(AgentCatalog).where(
            AgentCatalog.id == catalog_id,
            sa.or_(
                AgentCatalog.organization_id.is_(None),
                AgentCatalog.organization_id == organization_id,
            ),
        )
    )
    if row is None or organization_id is None:
        raise AgentCatalogRowNotFoundError(
            f"Catalog row {catalog_id!s} is not available to this workspace."
        )
    if not await is_catalog_enabled(
        session,
        organization_id=organization_id,
        catalog_id=catalog_id,
        workspace_id=role.workspace_id,
    ):
        raise AgentModelNotEnabledError(
            f"Catalog row {catalog_id!s} is not enabled for this workspace"
        )
    return row


def _use_row_provider(row: AgentCatalog, provider: str | None) -> str:
    """Return the row's provider, which wins over the run's; warn when they differ.

    Callers that act on the provider compare it with ``ResolvedProviderCredentials.provider``.
    """
    if provider and row.custom_provider_id is None and row.model_provider != provider:
        # Older releases ignored the provider on the catalog path; their tokens still do.
        logger.warning(
            "Run provider differs from its catalog row's; using the row's",
            provider=provider,
            catalog_provider=row.model_provider,
            catalog_id=str(row.id),
        )
    return row.model_provider


_BOUND_TO = {
    ProviderCredentialSource.PRESET_KEY: "agent preset",
    ProviderCredentialSource.WORKSPACE_KEY: "workspace",
}
"""What each bound-key source is bound to, for its error messages."""


async def _load_runtime_credentials(
    source: ProviderCredentialSource,
    *,
    provider: str,
    role: Role,
    row: AgentCatalog | None,
    checks: CredentialChecks,
    read: Callable[[], Awaitable[dict[str, str] | None]] | None = None,
    key: AgentProviderKey | None = None,
) -> ResolvedProviderCredentials | None:
    """Read a bound ``key`` or another source, and add the runtime-only values the run needs.

    A source already loaded for these checks is not read again.

    Returns:
        None when a source other than a bound key has no values.

    Raises:
        AgentProviderCredentialsNotFoundError: The stored values cannot be
            decrypted, or a bound key has none.
    """
    key_id = key.id if key is not None else None
    loaded_source = (source, provider, row.id if row else None, key_id)
    if loaded := checks.loaded.get(loaded_source):
        return loaded
    bound_to = _BOUND_TO.get(source)
    try:
        if key is not None:
            values = decrypt_provider_key_values(key)
        elif read is not None:
            values = await read()
        else:
            raise ValueError("Loading credentials needs a key or a read")
    except UNDECRYPTABLE_ERRORS as e:
        logger.warning(
            "Failed to read stored provider credentials",
            provider=provider,
            source=source.value,
            error_type=type(e).__name__,
        )
        if bound_to is not None:
            message = f"The {provider} key bound to this {bound_to} cannot be read."
        else:
            message = f"The stored {provider} credentials cannot be read."
        raise AgentProviderCredentialsNotFoundError(
            f"{message} Ask an organization admin to re-enter them."
        ) from e
    if not values and bound_to is not None:
        # A bound key never falls back, so it is not a missing source.
        raise AgentProviderCredentialsNotFoundError(
            f"The {provider} key bound to this {bound_to} has no values. "
            "Ask an organization admin to re-enter them."
        )
    if values is not None and source is ProviderCredentialSource.WORKSPACE_SECRET:
        # Workspace members can edit this secret, so its external ID never wins.
        values = without_external_id(values)
    if values is not None and row is not None:
        values = values | catalog_runtime_target_credentials(row)
    if not values:
        return None
    values = await augment_runtime_provider_credentials(
        provider, values, workspace_id=role.workspace_id
    )
    resolved = ResolvedProviderCredentials(
        source=source,
        provider=provider,
        values=values,
        key_id=key_id,
        catalog_id=row.id if row is not None else None,
    )
    logger.info(
        "Resolved provider credentials",
        provider=provider,
        source=source.value,
        catalog_id=str(resolved.catalog_id) if resolved.catalog_id else None,
        workspace_id=str(role.workspace_id),
    )
    checks.loaded[loaded_source] = resolved
    return resolved


async def check_run_credentials[ConfigT: (AgentConfig, AgentConfigPayload)](
    session: AsyncSession,
    *,
    role: Role,
    config: ConfigT,
    preset_run: bool,
    checks: CredentialChecks,
) -> tuple[ConfigT, ResolvedProviderCredentials]:
    """Resolve a config's run credentials and point the config at what they resolved.

    The config takes the catalog row the credentials resolved with. A gateway
    provider's config also takes their endpoint, replacing any base URL it had.

    Args:
        config: The run's config, whose preset's bound key comes first.
        preset_run: The config was built from a preset.
        checks: Reads shared with the preparation's other checks.
    """
    resolved = await resolve_provider_credentials(
        session,
        role=role,
        provider=config.model_provider,
        preset_id=config.preset_id,
        catalog_id=config.catalog_id,
        checks=checks,
        preset_run=preset_run,
    )
    return _apply_run_credentials(config, resolved), resolved


def gateway_endpoint(
    model_provider: str, credentials: dict[str, str]
) -> GatewayEndpoint:
    """Return the endpoint a gateway provider's credentials name.

    Raises:
        TracecatValidationError: The credentials name no base URL.
    """
    runtime = resolve_gateway_provider_config(model_provider, credentials)
    if runtime is None or not runtime.base_url:
        raise TracecatValidationError(
            f"The {model_provider} credentials have no base URL."
        )
    return GatewayEndpoint(
        base_url=runtime.base_url,
        passthrough=runtime.passthrough,
        model_name=runtime.model_name,
    )


def _apply_run_credentials[ConfigT: (AgentConfig, AgentConfigPayload)](
    config: ConfigT, resolved: ResolvedProviderCredentials
) -> ConfigT:
    """Point a config at the catalog row and gateway endpoint its credentials resolved."""
    updates: dict[str, object] = {"catalog_id": resolved.catalog_id}
    if is_gateway_provider(config.model_provider):
        endpoint = gateway_endpoint(config.model_provider, resolved.values)
        updates["base_url"] = endpoint.base_url
        updates["passthrough"] = endpoint.passthrough
        if endpoint.model_name:
            updates["model_name"] = endpoint.model_name
    if isinstance(config, AgentConfigPayload):
        return config.model_copy(update=updates)
    return replace(config, **updates)
