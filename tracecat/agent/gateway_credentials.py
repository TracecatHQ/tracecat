"""Lean DB-only credential loader for the managed LLM gateway.

Decouples ``tracecat.agent.gateway`` from ``AgentManagementService`` so each
LiteLLM worker loads only SQLAlchemy models, encryption helpers, and effective
access queries instead of the full agent/preset/executor service graph.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypeGuard

import orjson
import sqlalchemy as sa
from sqlalchemy import exists, select
from sqlalchemy.exc import MultipleResultsFound, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from tracecat.agent.access.effective import effective_catalog_ids
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes
from tracecat.db.models import (
    AgentCatalog,
    AgentCustomProvider,
    OrganizationSecret,
    Secret,
)
from tracecat.exceptions import (
    AgentModelNotEnabledError,
    TracecatAuthorizationError,
    TracecatCredentialsError,
)
from tracecat.integrations.aws_assume_role import build_workspace_external_id
from tracecat.logger import logger
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.encryption import decrypt_keyvalues, decrypt_value
from tracecat.secrets.enums import SecretStoreProvider, is_external_source
from tracecat.secrets.schemas import SecretKeyMapping, parse_secret_store_config
from tracecat.secrets.types import ExternalSecretReference
from tracecat.tiers.entitlements import check_entitlement
from tracecat.tiers.enums import Entitlement

_AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY = "TRACECAT_AWS_EXTERNAL_ID"
_VERTEX_BEARER_TOKEN_KEY = "VERTEX_AI_BEARER_TOKEN"
_GOOGLE_CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_AZURE_COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"
_LEGACY_CUSTOM_PROVIDER_PLACEHOLDER_MODEL_NAME = "custom"

type CloudProviderSlug = Literal["bedrock", "azure_openai", "azure_ai", "vertex_ai"]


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


def _workspace_credential_secret_name(provider: str) -> str:
    provider_to_secret = {
        "bedrock": "amazon_bedrock",
    }
    return provider_to_secret.get(provider, provider)


def _is_legacy_custom_provider_config(payload: Mapping[object, object]) -> bool:
    return any(key in payload for key in _LEGACY_CUSTOM_PROVIDER_CONFIG_KEYS)


def _legacy_custom_provider_credentials(
    payload: Mapping[object, object],
) -> dict[str, str]:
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

    Supports both the CRUD JSON blob format and the legacy migrated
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


def _refresh_vertex_token(credentials_blob: str) -> str:
    """Synchronously refresh a Vertex AI service-account bearer token."""
    # Lazy: keeps google-auth (~36 MiB) out of gateway workers that never use Vertex AI.
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_info(
        orjson.loads(credentials_blob),
        scopes=[_GOOGLE_CLOUD_SCOPE],
    )
    creds.refresh(GoogleAuthRequest())
    return creds.token


async def _resolve_vertex_bearer_token(
    credentials: dict[str, str],
) -> dict[str, str]:
    blob = credentials["GOOGLE_API_CREDENTIALS"]
    token = await asyncio.to_thread(_refresh_vertex_token, blob)
    augmented = credentials.copy()
    augmented[_VERTEX_BEARER_TOKEN_KEY] = token
    return augmented


async def _resolve_azure_ad_token(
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
        raise ValueError(
            "Azure Entra client credentials require AZURE_TENANT_ID, "
            "AZURE_CLIENT_ID, and AZURE_CLIENT_SECRET."
        )
    assert tenant_id is not None
    assert client_id is not None
    assert client_secret is not None

    # Lazy: keeps azure.identity.aio (~59 MiB) out of gateway workers that never use Azure Entra.
    from azure.identity.aio import ClientSecretCredential

    credential = ClientSecretCredential(
        tenant_id=tenant_id,
        client_id=client_id,
        client_secret=client_secret,
    )
    try:
        token = await credential.get_token(_AZURE_COGNITIVE_SCOPE)
    except Exception as exc:
        raise ValueError(
            "Failed to acquire Azure Entra token from client credentials."
        ) from exc
    finally:
        with contextlib.suppress(Exception):
            await credential.close()

    augmented = credentials.copy()
    augmented["AZURE_AD_TOKEN"] = token.token
    return augmented


async def _augment_runtime_provider_credentials(
    provider: str,
    credentials: dict[str, str],
    *,
    workspace_id: uuid.UUID | None,
) -> dict[str, str]:
    """Augment provider credentials with runtime-only values when required."""
    match provider:
        case "bedrock" if (
            "AWS_ROLE_ARN" in credentials
            and workspace_id is not None
            and _AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY not in credentials
        ):
            runtime_credentials = credentials.copy()
            runtime_credentials[_AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY] = (
                build_workspace_external_id(workspace_id)
            )
            return runtime_credentials
        case "vertex_ai" if "GOOGLE_API_CREDENTIALS" in credentials:
            return await _resolve_vertex_bearer_token(credentials)
        case "azure_openai" | "azure_ai" if not credentials.get(
            "AZURE_API_KEY"
        ) and not credentials.get("AZURE_AD_TOKEN"):
            return await _resolve_azure_ad_token(credentials)
        case _:
            return credentials


def _catalog_target_credentials(row: AgentCatalog) -> dict[str, str]:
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


async def _get_org_provider_credentials(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
) -> dict[str, str] | None:
    """Fetch and decrypt organization-scoped provider credentials."""
    secret_name = f"agent-{provider}-credentials"
    stmt = select(OrganizationSecret).where(
        OrganizationSecret.organization_id == organization_id,
        OrganizationSecret.name == secret_name,
        OrganizationSecret.environment == DEFAULT_SECRETS_ENVIRONMENT,
    )
    result = await session.execute(stmt)
    try:
        secret = result.scalar_one()
    except (MultipleResultsFound, NoResultFound):
        return None
    decrypted_keys = decrypt_keyvalues(
        secret.encrypted_keys,
        key=get_db_encryption_key(),
    )
    return {kv.key: kv.value.get_secret_value() for kv in decrypted_keys}


def _build_external_secret_reference(secret: Secret) -> ExternalSecretReference:
    if secret.store is None or secret.remote_reference is None:
        raise TracecatCredentialsError(
            f"Externally backed secret {secret.name!r} is missing its store or reference"
        )
    return ExternalSecretReference(
        secret_id=secret.id,
        alias=secret.name,
        environment=secret.environment,
        store_id=secret.store.id,
        provider=SecretStoreProvider(secret.store.provider),
        store_enabled=secret.store.enabled,
        store_config=parse_secret_store_config(
            secret.store.config, provider=secret.store.provider
        ),
        encrypted_access_token=secret.store.encrypted_access_token,
        key=secret.remote_reference,
        mapping=SecretKeyMapping.model_validate(secret.remote_key_mapping or {}),
    )


async def get_catalog_credentials(
    session: AsyncSession,
    *,
    role: Role,
    catalog_id: uuid.UUID,
) -> dict[str, str] | None:
    """Load runtime credentials for a catalog row without ``AgentManagementService``.

    Enforces the ``agent:read`` scope and effective workspace/org catalog access,
    then decrypts and augments credentials using the same rules as
    ``AgentManagementService.get_catalog_credentials``.
    """
    check_scopes(role, "agent:read")
    organization_id = _require_organization_id(role)

    stmt = select(AgentCatalog).where(
        AgentCatalog.id == catalog_id,
        sa.or_(
            AgentCatalog.organization_id.is_(None),
            AgentCatalog.organization_id == organization_id,
        ),
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        return None

    enabled = await session.scalar(
        select(
            exists().where(
                AgentCatalog.id == catalog_id,
                AgentCatalog.id.in_(
                    effective_catalog_ids(organization_id, role.workspace_id)
                ),
                sa.or_(
                    AgentCatalog.organization_id.is_(None),
                    AgentCatalog.organization_id == organization_id,
                ),
            )
        )
    )
    if not enabled:
        raise AgentModelNotEnabledError(
            f"Catalog row {catalog_id!s} is not enabled for this workspace"
        )

    if row.custom_provider_id is not None:
        provider_row = (
            await session.execute(
                select(AgentCustomProvider).where(
                    AgentCustomProvider.id == row.custom_provider_id,
                    AgentCustomProvider.organization_id == organization_id,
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
        if row.model_name != _LEGACY_CUSTOM_PROVIDER_PLACEHOLDER_MODEL_NAME:
            credentials["CUSTOM_MODEL_PROVIDER_MODEL_NAME"] = row.model_name
        return credentials or None

    if _is_cloud_provider(row.model_provider):
        credentials = await _get_org_provider_credentials(
            session,
            organization_id=organization_id,
            provider=row.model_provider,
        )
        if credentials is None:
            return None
        target_credentials = _catalog_target_credentials(row)
        if not target_credentials:
            target_credentials = _catalog_encrypted_target_credentials(row)
        runtime_credentials = credentials | target_credentials
        return await _augment_runtime_provider_credentials(
            row.model_provider,
            runtime_credentials,
            workspace_id=role.workspace_id,
        )

    if row.encrypted_config is None:
        credentials = await _get_org_provider_credentials(
            session,
            organization_id=organization_id,
            provider=row.model_provider,
        )
        if credentials is None:
            return None
        return await _augment_runtime_provider_credentials(
            row.model_provider,
            credentials,
            workspace_id=role.workspace_id,
        )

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

    credentials = {kv.key: kv.value.get_secret_value() for kv in decrypted}
    return await _augment_runtime_provider_credentials(
        row.model_provider,
        credentials,
        workspace_id=role.workspace_id,
    )


async def get_workspace_runtime_provider_credentials(
    session: AsyncSession,
    *,
    role: Role,
    provider: str,
) -> dict[str, str] | None:
    """Resolve and augment workspace-scoped credentials for legacy gateway tokens.

    Commits the caller's session before resolving an externally backed secret.
    """
    check_scopes(role, "agent:read")
    _require_organization_id(role)
    if role.workspace_id is None:
        raise TracecatAuthorizationError(
            "Workspace context required for this operation"
        )

    secret_name = _workspace_credential_secret_name(provider)
    stmt = (
        select(Secret)
        .where(
            Secret.workspace_id == role.workspace_id,
            Secret.name == secret_name,
            Secret.environment == DEFAULT_SECRETS_ENVIRONMENT,
        )
        .options(selectinload(Secret.store))
    )
    secrets = (await session.execute(stmt)).scalars().all()
    if not secrets:
        return None

    secret = secrets[0]
    if is_external_source(secret.source):
        await check_entitlement(
            session,
            role,
            Entitlement.EXTERNAL_SECRET_STORES,
            use_cache=False,
        )
        reference = _build_external_secret_reference(secret)
        # Release the DB connection before the remote call.
        await session.commit()
        # Lazy: keeps external secret-store backends (+13.8 MiB, aioboto3/temporalio) out of workers without external secrets.
        from tracecat_ee.secrets.resolver import resolve_external_references

        values = await resolve_external_references([reference])
        creds = values.get(secret_name)
    else:
        decrypted_keys = decrypt_keyvalues(
            secret.encrypted_keys,
            key=get_db_encryption_key(),
        )
        creds = {kv.key: kv.value.get_secret_value() for kv in decrypted_keys}

    if creds is None:
        return None
    return await _augment_runtime_provider_credentials(
        provider,
        creds,
        workspace_id=role.workspace_id,
    )
