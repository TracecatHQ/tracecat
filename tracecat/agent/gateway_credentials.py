"""Single home for LLM provider and catalog credential resolution.

Shared by both ``tracecat.agent.gateway`` (the managed LiteLLM proxy) and
``AgentManagementService`` so credential decryption, scope checks, and runtime
augmentation stay single-sourced while allowing ``tracecat.agent.gateway`` to
import without loading ``AgentManagementService`` or its heavy service graph.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Literal, TypeGuard
from urllib.parse import urlparse

import orjson
import sqlalchemy as sa
from cryptography.fernet import InvalidToken
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.access.effective import effective_catalog_ids
from tracecat.agent.gateway_providers import CUSTOM_MODEL_PROVIDER_SLUG
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.provider_key.service import AgentProviderKeyService
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes
from tracecat.db.models import AgentCatalog, AgentCustomProvider
from tracecat.exceptions import (
    AgentModelNotEnabledError,
    AgentProviderCredentialsNotFoundError,
    AgentProviderCredentialsWorkspaceRequiredError,
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers import OrganizationID, WorkspaceID
from tracecat.integrations.aws_assume_role import build_workspace_external_id
from tracecat.logger import logger
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.encryption import decrypt_keyvalues, decrypt_value
from tracecat.secrets.schemas import SecretSearch
from tracecat.secrets.service import (
    SecretsService,
    build_external_secret_reference,
    is_external_reference,
)
from tracecat.tiers.entitlements import check_entitlement
from tracecat.tiers.enums import Entitlement

_AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY = "TRACECAT_AWS_EXTERNAL_ID"
_VERTEX_BEARER_TOKEN_KEY = "VERTEX_AI_BEARER_TOKEN"
_GOOGLE_CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_AZURE_COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"
_AZURE_PERMANENT_AUTH_STATUS_CODES = frozenset({400, 401, 403})
_LEGACY_CUSTOM_PROVIDER_PLACEHOLDER_MODEL_NAME = "custom"
# The scopes provider credential resolution needs: bound keys and org secrets.
PROVIDER_CREDENTIAL_SCOPES = frozenset({"agent:read", "org:secret:read"})
# Decrypting a stored secret raises these when its ciphertext or shape is bad.
_UNREADABLE_SECRET_ERRORS = (InvalidToken, ValueError)

type CloudProviderSlug = Literal["bedrock", "azure_openai", "azure_ai", "vertex_ai"]
type AzureTokenResolver = Callable[[dict[str, str]], Awaitable[dict[str, str]]]
type EntitlementChecker = Callable[..., Awaitable[None]]
type CatalogEnabledChecker = Callable[[uuid.UUID, uuid.UUID | None], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class _CloudTargetKey:
    metadata_key: str
    credential_key: str


_CLOUD_PROVIDER_TARGET_KEYS: dict[CloudProviderSlug, tuple[_CloudTargetKey, ...]] = {
    "bedrock": (
        _CloudTargetKey("inference_profile_id", "AWS_INFERENCE_PROFILE_ID"),
        _CloudTargetKey("model_id", "AWS_MODEL_ID"),
        _CloudTargetKey("use_converse", "AWS_BEDROCK_USE_CONVERSE"),
    ),
    "azure_openai": (_CloudTargetKey("deployment_name", "AZURE_DEPLOYMENT_NAME"),),
    "azure_ai": (_CloudTargetKey("azure_ai_model_name", "AZURE_AI_MODEL_NAME"),),
    "vertex_ai": (_CloudTargetKey("vertex_model", "VERTEX_AI_MODEL"),),
}

_LEGACY_CUSTOM_PROVIDER_CONFIG_KEYS = frozenset(
    {
        "CUSTOM_MODEL_PROVIDER_API_KEY",
        "CUSTOM_MODEL_PROVIDER_BASE_URL",
        "CUSTOM_MODEL_PROVIDER_MODEL_NAME",
        "CUSTOM_MODEL_PROVIDER_PASSTHROUGH",
    }
)


def _is_cloud_provider(slug: str) -> TypeGuard[CloudProviderSlug]:
    return slug in _CLOUD_PROVIDER_TARGET_KEYS


def _require_organization_id(role: Role) -> uuid.UUID:
    if role.organization_id is None:
        raise TracecatAuthorizationError(
            "gateway-credentials requires organization_id in role"
        )
    return role.organization_id


def org_credential_secret_name(provider: str) -> str:
    """Return the standardized organization secret name for a provider."""
    return f"agent-{provider}-credentials"


def workspace_credential_secret_name(provider: str) -> str:
    """Return the workspace secret name for a provider's credentials.

    Maps agent provider names to workspace secret names used by the registry.
    """
    provider_to_secret = {
        "bedrock": "amazon_bedrock",
    }
    return provider_to_secret.get(provider, provider)


def _is_legacy_custom_provider_config(payload: Mapping[object, object]) -> bool:
    """Return true for migrated env-var-shaped custom provider config."""
    return any(key in payload for key in _LEGACY_CUSTOM_PROVIDER_CONFIG_KEYS)


def _legacy_custom_provider_credentials(
    payload: Mapping[object, object],
) -> dict[str, str]:
    """Extract runtime credential keys from migrated custom provider config."""
    credentials: dict[str, str] = {}
    for key in _LEGACY_CUSTOM_PROVIDER_CONFIG_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value:
            credentials[key] = value
    return credentials


def _decrypt_custom_provider_config(
    provider_row: AgentCustomProvider,
) -> dict[str, str]:
    """Decrypt an ``AgentCustomProvider.encrypted_config`` blob.

    Handles both the CRUD JSON blob format and the legacy migrated
    ``SecretKeyValue`` list format, returning ``{}`` on decryption failure so
    plaintext columns remain readable.
    """
    if provider_row.encrypted_config is None:
        return {}

    key = get_db_encryption_key()
    credentials: dict[str, str] = {}

    try:
        plain = decrypt_value(provider_row.encrypted_config, key=key)
        payload = orjson.loads(plain)
        if isinstance(payload, dict):
            if _is_legacy_custom_provider_config(payload):
                return _legacy_custom_provider_credentials(payload)
            api_key = payload.get("api_key")
            if isinstance(api_key, str) and api_key:
                credentials["CUSTOM_MODEL_PROVIDER_API_KEY"] = api_key
            base_url = payload.get("base_url")
            if isinstance(base_url, str) and base_url:
                credentials["CUSTOM_MODEL_PROVIDER_BASE_URL"] = base_url
            model_name = payload.get("model_name")
            if isinstance(model_name, str) and model_name:
                credentials["CUSTOM_MODEL_PROVIDER_MODEL_NAME"] = model_name
            passthrough = payload.get("passthrough")
            if isinstance(passthrough, bool):
                credentials["CUSTOM_MODEL_PROVIDER_PASSTHROUGH"] = (
                    "true" if passthrough else "false"
                )
            elif isinstance(passthrough, str) and passthrough:
                credentials["CUSTOM_MODEL_PROVIDER_PASSTHROUGH"] = passthrough
            return credentials
    except Exception:
        pass

    try:
        decrypted = decrypt_keyvalues(provider_row.encrypted_config, key=key)
        for kv in decrypted:
            credentials[kv.key] = kv.value.get_secret_value()
    except Exception:
        logger.exception(
            "Failed to decrypt custom provider encrypted_config",
            custom_provider_id=str(provider_row.id),
        )
        return {}
    return credentials


_ALLOWED_VERTEX_TOKEN_HOSTS = frozenset({"accounts.google.com", "googleapis.com"})
_VERTEX_TOKEN_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


def _validate_vertex_token_uri(token_uri: object) -> None:
    """Require Vertex AI token_uri to be an unambiguous HTTPS Google OAuth endpoint."""
    invalid_msg = "Invalid Vertex AI service account credentials JSON."
    if not isinstance(token_uri, str) or not token_uri or not token_uri.isascii():
        raise TracecatValidationError(invalid_msg)
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in token_uri):
        raise TracecatValidationError(invalid_msg)
    parsed = None
    port = None
    malformed = False
    try:
        parsed = urlparse(token_uri)
        port = parsed.port
    except ValueError:
        malformed = True
    if malformed or parsed is None:
        raise TracecatValidationError(invalid_msg)
    if (
        parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.params
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/")
    ):
        raise TracecatValidationError(invalid_msg)
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.netloc.lower() != hostname
        or not _VERTEX_TOKEN_HOST_RE.fullmatch(hostname)
        or not (
            hostname in _ALLOWED_VERTEX_TOKEN_HOSTS
            or hostname.endswith(".googleapis.com")
        )
    ):
        raise TracecatValidationError(invalid_msg)


def _refresh_vertex_token(credentials_blob: str) -> str:
    """Synchronously refresh a Vertex AI service-account bearer token."""
    invalid_msg = "Invalid Vertex AI service account credentials JSON."
    info: object = None
    malformed = False
    try:
        info = orjson.loads(credentials_blob)
    except (TypeError, ValueError):
        malformed = True
    if malformed or not isinstance(info, dict):
        raise TracecatValidationError(invalid_msg)
    if "token_uri" in info:
        _validate_vertex_token_uri(info["token_uri"])

    # Lazy: keeps google-auth (~36 MiB) out of gateway workers that never use Vertex AI.
    from google.auth.exceptions import MalformedError, RefreshError
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import service_account

    creds = None
    malformed = False
    try:
        creds = service_account.Credentials.from_service_account_info(
            info,
            scopes=[_GOOGLE_CLOUD_SCOPE],
        )
    except (TypeError, ValueError):
        malformed = True
    if malformed or creds is None:
        raise TracecatValidationError(invalid_msg)

    malformed_response = False
    rejected = False
    try:
        creds.refresh(GoogleAuthRequest())
    except MalformedError:
        malformed_response = True
    except RefreshError as exc:
        if not exc.retryable:
            rejected = True
        else:
            raise
    if malformed_response:
        raise TracecatValidationError(invalid_msg)
    if rejected:
        raise TracecatValidationError(
            "Vertex AI service account credentials were rejected."
        )
    return creds.token


async def resolve_vertex_bearer_token(
    credentials: dict[str, str],
) -> dict[str, str]:
    """Resolve the Vertex AI bearer token off-thread and inject it."""
    blob = credentials["GOOGLE_API_CREDENTIALS"]
    token = await asyncio.to_thread(_refresh_vertex_token, blob)
    augmented = credentials.copy()
    augmented[_VERTEX_BEARER_TOKEN_KEY] = token
    return augmented


async def resolve_azure_ad_token(
    credentials: dict[str, str],
) -> dict[str, str]:
    """Resolve an Azure Entra bearer token from client credentials."""
    tenant_id = credentials.get("AZURE_TENANT_ID")
    client_id = credentials.get("AZURE_CLIENT_ID")
    client_secret = credentials.get("AZURE_CLIENT_SECRET")
    configured = {
        "AZURE_TENANT_ID": tenant_id,
        "AZURE_CLIENT_ID": client_id,
        "AZURE_CLIENT_SECRET": client_secret,
    }
    present_keys = [key for key, value in configured.items() if value]
    if not present_keys:
        return credentials
    if len(present_keys) != len(configured):
        raise TracecatValidationError(
            "Azure Entra client credentials require AZURE_TENANT_ID, "
            "AZURE_CLIENT_ID, and AZURE_CLIENT_SECRET."
        )
    assert tenant_id is not None
    assert client_id is not None
    assert client_secret is not None

    # Lazy: keeps azure.identity.aio (~59 MiB) out of gateway workers that never use Azure Entra.
    from azure.core.exceptions import ClientAuthenticationError
    from azure.identity.aio import ClientSecretCredential

    credential = None
    invalid_config = False
    try:
        credential = ClientSecretCredential(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
        )
    except ValueError:
        invalid_config = True
    if invalid_config or credential is None:
        raise TracecatValidationError(
            "Invalid Azure Entra client credentials configuration."
        )

    token = None
    permanent_auth_rejection = False
    transient_auth_failure = False
    try:
        token = await credential.get_token(_AZURE_COGNITIVE_SCOPE)
    except Exception as exc:
        if (
            isinstance(exc, ClientAuthenticationError)
            and exc.status_code in _AZURE_PERMANENT_AUTH_STATUS_CODES
        ):
            permanent_auth_rejection = True
        else:
            transient_auth_failure = True
    finally:
        with contextlib.suppress(Exception):
            await credential.close()
    if permanent_auth_rejection:
        raise TracecatValidationError(
            "Azure Entra rejected the configured client credentials."
        )
    if transient_auth_failure or token is None:
        raise ValueError("Failed to acquire Azure Entra token from client credentials.")

    augmented = credentials.copy()
    augmented["AZURE_AD_TOKEN"] = token.token
    return augmented


async def augment_runtime_provider_credentials(
    provider: str,
    credentials: dict[str, str],
    *,
    workspace_id: uuid.UUID | None,
    source: ProviderCredentialSource,
    resolve_azure_ad_token_fn: AzureTokenResolver = resolve_azure_ad_token,
) -> dict[str, str]:
    """Augment provider credentials with runtime-only values when required."""
    match provider:
        case "bedrock" if (
            "AWS_ROLE_ARN" in credentials
            and workspace_id is not None
            and (
                # Workspace members can edit the legacy secret, so its external ID never wins.
                source is ProviderCredentialSource.WORKSPACE_SECRET
                or _AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY not in credentials
            )
        ):
            runtime_credentials = credentials.copy()
            runtime_credentials[_AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY] = (
                build_workspace_external_id(workspace_id)
            )
            return runtime_credentials
        case "vertex_ai" if "GOOGLE_API_CREDENTIALS" in credentials:
            return await resolve_vertex_bearer_token(credentials)
        case "azure_openai" | "azure_ai" if not credentials.get(
            "AZURE_API_KEY"
        ) and not credentials.get("AZURE_AD_TOKEN"):
            return await resolve_azure_ad_token_fn(credentials)
        case _:
            return credentials


def catalog_target_credentials(row: AgentCatalog) -> dict[str, str]:
    """Project cloud catalog target metadata into runtime credential keys."""
    if not _is_cloud_provider(row.model_provider):
        return {}
    target_keys = _CLOUD_PROVIDER_TARGET_KEYS[row.model_provider]
    metadata = row.model_metadata if isinstance(row.model_metadata, dict) else {}
    credentials: dict[str, str] = {}
    for spec in target_keys:
        value = metadata.get(spec.metadata_key)
        if isinstance(value, bool):
            credentials[spec.credential_key] = "true" if value else "false"
        elif isinstance(value, str) and value:
            credentials[spec.credential_key] = value
    return credentials


def _catalog_encrypted_target_credentials(row: AgentCatalog) -> dict[str, str]:
    """Decrypt migrated catalog config for cloud target keys only."""
    if not _is_cloud_provider(row.model_provider) or row.encrypted_config is None:
        return {}
    target_keys = _CLOUD_PROVIDER_TARGET_KEYS[row.model_provider]
    allowed_keys = {spec.credential_key for spec in target_keys}
    try:
        decrypted = decrypt_keyvalues(
            row.encrypted_config,
            key=get_db_encryption_key(),
        )
    except Exception:
        logger.exception(
            "Failed to decrypt catalog target fallback",
            catalog_id=str(row.id),
            model_provider=row.model_provider,
        )
        return {}
    return {
        kv.key: kv.value.get_secret_value()
        for kv in decrypted
        if kv.key in allowed_keys and kv.value.get_secret_value()
    }


async def is_catalog_enabled(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    catalog_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
) -> bool:
    """Return whether a catalog row is enabled under effective access rules."""
    enabled = await session.scalar(
        select(
            exists().where(
                AgentCatalog.id == catalog_id,
                AgentCatalog.id.in_(
                    effective_catalog_ids(organization_id, workspace_id)
                ),
                sa.or_(
                    AgentCatalog.organization_id.is_(None),
                    AgentCatalog.organization_id == organization_id,
                ),
            )
        )
    )
    return bool(enabled)


async def get_org_provider_credentials(
    session: AsyncSession,
    *,
    role: Role,
    provider: str,
    secrets_service: SecretsService | None = None,
) -> dict[str, str] | None:
    """Fetch and decrypt organization-scoped provider credentials.

    Enforces ``agent:read`` here and ``org:secret:read`` via
    ``SecretsService.get_org_secret_by_name``.
    """
    check_scopes(role, "agent:read")
    svc = secrets_service or SecretsService(session, role=role)
    secret_name = org_credential_secret_name(provider)
    try:
        secret = await svc.get_org_secret_by_name(secret_name)
        decrypted_keys = svc.decrypt_keys(secret.encrypted_keys)
        return {kv.key: kv.value.get_secret_value() for kv in decrypted_keys}
    except TracecatNotFoundError:
        return None


async def get_workspace_provider_credentials(
    session: AsyncSession,
    *,
    role: Role,
    provider: str,
    secrets_service: SecretsService | None = None,
    check_entitlement_fn: EntitlementChecker = check_entitlement,
) -> dict[str, str] | None:
    """Resolve local or externally backed workspace credentials for a provider.

    Commits the caller's session before resolving an external reference.
    """
    check_scopes(role, "agent:read")
    svc = secrets_service or SecretsService(session, role=role)
    secret_name = workspace_credential_secret_name(provider)
    secrets = await svc.search_secrets(
        SecretSearch(names={secret_name}, environment=DEFAULT_SECRETS_ENVIRONMENT)
    )
    if not secrets:
        return None
    secret = secrets[0]
    if is_external_reference(secret):
        await check_entitlement_fn(
            session,
            role,
            Entitlement.EXTERNAL_SECRET_STORES,
            use_cache=False,
        )
        reference = build_external_secret_reference(secret)
        # Release the DB connection before the remote call.
        await session.commit()
        # Lazy: keeps external secret-store backends (+13.8 MiB, aioboto3/temporalio) out of workers without external secrets.
        from tracecat_ee.secrets.resolver import resolve_external_references

        values = await resolve_external_references([reference])
        return values.get(secret_name)
    decrypted_keys = svc.decrypt_keys(secret.encrypted_keys)
    return {kv.key: kv.value.get_secret_value() for kv in decrypted_keys}


def provider_credentials_role(
    *, workspace_id: WorkspaceID | None, organization_id: OrganizationID | None
) -> Role:
    """Return the LLM gateway's role, which resolves provider credentials.

    Only for the gateway and trusted run preparation, which must resolve what the
    gateway will. Carries only the scopes resolution needs.
    """
    return Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=workspace_id,
        organization_id=organization_id,
        scopes=PROVIDER_CREDENTIAL_SCOPES,
    )


@dataclass(frozen=True, slots=True)
class _ResolutionContext:
    """What one provider credential resolution reads with."""

    session: AsyncSession
    role: Role
    secrets_service: SecretsService | None
    is_catalog_enabled_fn: CatalogEnabledChecker | None
    check_entitlement_fn: EntitlementChecker
    resolve_azure_ad_token_fn: AzureTokenResolver


async def resolve_provider_credentials(
    session: AsyncSession,
    *,
    role: Role,
    provider: str,
    preset_id: uuid.UUID | None,
    catalog_id: uuid.UUID | None = None,
    augment_for_runtime: bool = True,
    secrets_service: SecretsService | None = None,
    is_catalog_enabled_fn: CatalogEnabledChecker | None = None,
    check_entitlement_fn: EntitlementChecker = check_entitlement,
    resolve_azure_ad_token_fn: AzureTokenResolver = resolve_azure_ad_token,
) -> ResolvedProviderCredentials:
    """Return a provider's credentials, from its catalog row when given.

    With a catalog row: the preset's bound key, the workspace's bound key,
    then the organization's credentials or the row's config if the
    workspace allows them. Without one: the preset's bound key, the
    workspace's bound key, then the legacy workspace secret; never the
    organization's. A custom provider row resolves its own config. A bound
    key that cannot be used never falls back.

    Args:
        session: Database session.
        role: Role to resolve for. Must carry a workspace.
        provider: The provider to resolve. A catalog row must be a model of
            it, unless it is empty or the row is a custom provider's.
        preset_id: Preset whose bound key comes first.
        catalog_id: Catalog row the run selected, checked for enablement.
        augment_for_runtime: Add runtime-only values, such as cloud bearer
            tokens. Checks that credentials exist can skip them.
        secrets_service: Secrets service to read stored secrets with.
        is_catalog_enabled_fn: Overrides the catalog enablement check.
        check_entitlement_fn: Checks the external secret store entitlement.
        resolve_azure_ad_token_fn: Exchanges Azure client credentials for a token.

    Returns:
        The credentials and their source.

    Raises:
        AgentModelNotEnabledError: The catalog row is missing, not enabled
            for the workspace, or a model of another provider.
        AgentProviderCredentialsNotFoundError: Nothing resolves, the bound
            key or a stored secret cannot be read, or the workspace does
            not allow the organization's credentials.
        AgentProviderCredentialsWorkspaceRequiredError: The role has no workspace.
        ValueError: Runtime-only values cannot be derived.
    """
    context = _ResolutionContext(
        session=session,
        role=role,
        secrets_service=secrets_service,
        is_catalog_enabled_fn=is_catalog_enabled_fn,
        check_entitlement_fn=check_entitlement_fn,
        resolve_azure_ad_token_fn=resolve_azure_ad_token_fn,
    )
    row: AgentCatalog | None = None
    if catalog_id is not None:
        row = await _catalog_row_for_provider(context, provider, catalog_id)
        if row is None:
            raise AgentModelNotEnabledError(
                f"Catalog row {catalog_id!s} is not available to this workspace"
            )
        provider = row.model_provider
    resolved = await _configured_provider_credentials(
        context,
        provider,
        preset_id=preset_id,
        catalog=row,
        augment_for_runtime=augment_for_runtime,
    )
    if resolved is None:
        raise AgentProviderCredentialsNotFoundError(
            f"No credentials found for provider '{provider}'. An organization "
            "admin can add them in organization settings under Agent > Configuration."
        )
    return resolved


async def resolve_preset_provider_credentials(
    session: AsyncSession,
    *,
    role: Role,
    provider: str,
    preset_id: uuid.UUID | None,
    catalog_id: uuid.UUID | None,
    augment_for_runtime: bool = True,
    secrets_service: SecretsService | None = None,
    is_catalog_enabled_fn: CatalogEnabledChecker | None = None,
    check_entitlement_fn: EntitlementChecker = check_entitlement,
    resolve_azure_ad_token_fn: AzureTokenResolver = resolve_azure_ad_token,
) -> tuple[ResolvedProviderCredentials, uuid.UUID | None]:
    """Return a preset run's credentials and the catalog row the run keeps.

    Resolves like ``resolve_provider_credentials``. A catalog preset whose
    row or organization credentials are missing resolves without the row
    instead, which drops the row from the run.

    Raises:
        The errors ``resolve_provider_credentials`` raises.
    """
    context = _ResolutionContext(
        session=session,
        role=role,
        secrets_service=secrets_service,
        is_catalog_enabled_fn=is_catalog_enabled_fn,
        check_entitlement_fn=check_entitlement_fn,
        resolve_azure_ad_token_fn=resolve_azure_ad_token_fn,
    )
    if catalog_id is not None:
        row = await _catalog_row_for_provider(context, provider, catalog_id)
        if row is not None:
            resolved = await _configured_provider_credentials(
                context,
                row.model_provider,
                preset_id=preset_id,
                catalog=row,
                augment_for_runtime=augment_for_runtime,
            )
            if resolved is not None:
                return resolved, catalog_id
        # Kept from before named keys; the breaking cutover drops it (ENG-2918).
        logger.info(
            "Catalog preset credentials missing; resolving without the catalog row",
            provider=provider,
            catalog_id=str(catalog_id),
        )
    resolved = await resolve_provider_credentials(
        session,
        role=role,
        provider=provider,
        preset_id=preset_id,
        augment_for_runtime=augment_for_runtime,
        secrets_service=secrets_service,
        is_catalog_enabled_fn=is_catalog_enabled_fn,
        check_entitlement_fn=check_entitlement_fn,
        resolve_azure_ad_token_fn=resolve_azure_ad_token_fn,
    )
    return resolved, None


async def _enabled_catalog_row(
    context: _ResolutionContext, catalog_id: uuid.UUID
) -> AgentCatalog | None:
    """Load a catalog row the workspace may use.

    Raises:
        AgentModelNotEnabledError: The row is not enabled for the workspace.
    """
    organization_id = _require_organization_id(context.role)
    row = (
        await context.session.execute(
            select(AgentCatalog).where(
                AgentCatalog.id == catalog_id,
                sa.or_(
                    AgentCatalog.organization_id.is_(None),
                    AgentCatalog.organization_id == organization_id,
                ),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    if context.is_catalog_enabled_fn is not None:
        enabled = await context.is_catalog_enabled_fn(
            catalog_id, context.role.workspace_id
        )
    else:
        enabled = await is_catalog_enabled(
            context.session,
            organization_id=organization_id,
            catalog_id=catalog_id,
            workspace_id=context.role.workspace_id,
        )
    if not enabled:
        raise AgentModelNotEnabledError(
            f"Catalog row {catalog_id!s} is not enabled for this workspace"
        )
    return row


async def _catalog_row_for_provider(
    context: _ResolutionContext, provider: str, catalog_id: uuid.UUID
) -> AgentCatalog | None:
    """Load an enabled catalog row, which must be a model of ``provider``.

    Raises:
        AgentModelNotEnabledError: The row is not enabled for the workspace,
            or is a model of another provider.
    """
    row = await _enabled_catalog_row(context, catalog_id)
    if (
        row is not None
        and provider
        and row.custom_provider_id is None
        and row.model_provider != provider
    ):
        raise AgentModelNotEnabledError(
            f"Catalog row {catalog_id!s} is not a model of provider {provider}"
        )
    return row


async def _configured_provider_credentials(
    context: _ResolutionContext,
    provider: str,
    *,
    preset_id: uuid.UUID | None,
    catalog: AgentCatalog | None,
    augment_for_runtime: bool,
) -> ResolvedProviderCredentials | None:
    """Return a provider's shaped credentials, or None when none are configured."""
    if catalog is not None and catalog.custom_provider_id is not None:
        values = await _custom_provider_credentials(context, catalog)
        if values is None:
            return None
        resolved = ResolvedProviderCredentials(
            source=ProviderCredentialSource.CUSTOM_PROVIDER, values=values
        )
        _log_resolved_credentials(context, resolved, provider, catalog.id)
        return resolved

    resolved = await _provider_credential_values(
        context, provider, preset_id=preset_id, catalog=catalog
    )
    if resolved is None:
        return None
    values = resolved.values
    if catalog is not None and _is_cloud_provider(provider):
        target_credentials = catalog_target_credentials(catalog)
        if not target_credentials:
            target_credentials = _catalog_encrypted_target_credentials(catalog)
        values = values | target_credentials
    if augment_for_runtime:
        values = await augment_runtime_provider_credentials(
            provider,
            values,
            workspace_id=context.role.workspace_id,
            source=resolved.source,
            resolve_azure_ad_token_fn=context.resolve_azure_ad_token_fn,
        )
    resolved = replace(resolved, values=values)
    _log_resolved_credentials(
        context, resolved, provider, catalog.id if catalog is not None else None
    )
    return resolved


async def _provider_credential_values(
    context: _ResolutionContext,
    provider: str,
    *,
    preset_id: uuid.UUID | None,
    catalog: AgentCatalog | None,
) -> ResolvedProviderCredentials | None:
    """Return a provider's credential values, before catalog row shaping.

    Raises:
        AgentProviderCredentialsWorkspaceRequiredError: The role has no workspace.
    """
    workspace_id = context.role.workspace_id
    if workspace_id is None:
        raise AgentProviderCredentialsWorkspaceRequiredError(
            f"Credentials for {provider} resolve only for a workspace."
        )
    provider_keys = AgentProviderKeyService(context.session, role=context.role)
    bound = await provider_keys.resolve_bound_credentials(
        workspace_id=workspace_id, preset_id=preset_id, provider=provider
    )
    if bound is not None:
        return bound
    if catalog is None:
        # Model access gates organization credentials, and only a catalog row carries it.
        values = await _read_provider_secret(
            provider,
            get_workspace_provider_credentials(
                context.session,
                role=context.role,
                provider=provider,
                secrets_service=context.secrets_service,
                check_entitlement_fn=context.check_entitlement_fn,
            ),
        )
        return (
            ResolvedProviderCredentials(
                source=ProviderCredentialSource.WORKSPACE_SECRET, values=values
            )
            if values
            else None
        )
    # Custom providers have no provider keys, so the fallback setting does not apply.
    if (
        provider != CUSTOM_MODEL_PROVIDER_SLUG
        and not await provider_keys.allows_default_provider_credentials(workspace_id)
    ):
        raise AgentProviderCredentialsNotFoundError(
            f"No key is bound for {provider} and this workspace does not "
            "allow the organization's default credentials."
        )
    if catalog.encrypted_config is not None and not _is_cloud_provider(provider):
        source = ProviderCredentialSource.CATALOG_CONFIG
        values = _catalog_config_credentials(catalog)
    else:
        source = ProviderCredentialSource.ORG_DEFAULT
        values = await _read_provider_secret(
            provider,
            get_org_provider_credentials(
                context.session,
                role=context.role,
                provider=provider,
                secrets_service=context.secrets_service,
            ),
        )
    return ResolvedProviderCredentials(source=source, values=values) if values else None


async def _read_provider_secret(
    provider: str, read: Awaitable[dict[str, str] | None]
) -> dict[str, str] | None:
    """Read a stored provider secret, failing typed when it cannot be decrypted."""
    try:
        return await read
    except _UNREADABLE_SECRET_ERRORS as e:
        logger.warning(
            "Failed to read stored provider credentials",
            provider=provider,
            error_type=type(e).__name__,
        )
        raise AgentProviderCredentialsNotFoundError(
            f"The stored {provider} credentials cannot be read. "
            "An admin can re-enter them."
        ) from e


def _catalog_config_credentials(row: AgentCatalog) -> dict[str, str] | None:
    """Decrypt a migrated catalog row's provider config."""
    if row.encrypted_config is None:
        return None
    try:
        decrypted = decrypt_keyvalues(
            row.encrypted_config,
            key=get_db_encryption_key(),
        )
    except Exception:
        logger.exception(
            "Failed to decrypt catalog encrypted_config",
            catalog_id=str(row.id),
            model_provider=row.model_provider,
        )
        return None
    return {kv.key: kv.value.get_secret_value() for kv in decrypted}


async def _custom_provider_credentials(
    context: _ResolutionContext, row: AgentCatalog
) -> dict[str, str] | None:
    """Project a custom-provider row's config; plaintext columns win."""
    provider_row = (
        await context.session.execute(
            select(AgentCustomProvider).where(
                AgentCustomProvider.id == row.custom_provider_id,
                AgentCustomProvider.organization_id
                == _require_organization_id(context.role),
            )
        )
    ).scalar_one_or_none()
    if provider_row is None:
        return None
    credentials = _decrypt_custom_provider_config(provider_row)
    if provider_row.base_url:
        credentials["CUSTOM_MODEL_PROVIDER_BASE_URL"] = provider_row.base_url
    credentials["CUSTOM_MODEL_PROVIDER_PASSTHROUGH"] = (
        "true" if provider_row.passthrough else "false"
    )
    # The legacy backfill row's "custom" placeholder is not a real model, so
    # the blob's model name stays for it; real rows pin their own.
    if row.model_name != _LEGACY_CUSTOM_PROVIDER_PLACEHOLDER_MODEL_NAME:
        credentials["CUSTOM_MODEL_PROVIDER_MODEL_NAME"] = row.model_name
    return credentials or None


def _log_resolved_credentials(
    context: _ResolutionContext,
    resolved: ResolvedProviderCredentials,
    provider: str,
    catalog_id: uuid.UUID | None,
) -> None:
    logger.info(
        "Resolved provider credentials",
        provider=provider,
        source=resolved.source.value,
        catalog_id=str(catalog_id) if catalog_id is not None else None,
        workspace_id=str(context.role.workspace_id),
    )
