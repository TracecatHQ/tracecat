from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, NamedTuple, TypeGuard

import orjson
import sqlalchemy as sa
from azure.identity.aio import ClientSecretCredential
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.secrets.resolver import resolve_external_references
from tracecat_registry._internal import secrets as registry_secrets

from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.bedrock import (
    BedrockError,
    BedrockSubscription,
    create_bedrock_client,
    get_bedrock_subscriptions,
    list_bedrock_models,
    resolve_foundation_model_id,
    resolve_profile_foundation_model_id,
    subscribe_bedrock_model,
)
from tracecat.agent.catalog.schemas import AgentCatalogRead
from tracecat.agent.catalog.service import AgentCatalogService
from tracecat.agent.config import (
    MODEL_CONFIGS,
    PROVIDER_CREDENTIAL_CONFIGS,
    provider_display_rank,
)
from tracecat.agent.default_model import (
    read_default_model_catalog_id,
    read_default_model_name,
    resolve_legacy_default_model,
    resolve_org_default_model,
)
from tracecat.agent.gateway_providers import (
    GATEWAY_PROVIDER_SPECS,
    is_builtin_gateway_provider,
    is_gateway_provider,
    resolve_gateway_provider_config,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.provider.service import (
    check_provider_key,
    discover_openai_compatible_models,
)
from tracecat.agent.schemas import (
    DefaultModelSelection,
    ModelConfig,
    ModelCredentialCreate,
    ModelCredentialUpdate,
    ProviderCredentialConfig,
)
from tracecat.agent.types import AgentConfig
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.db.models import (
    AgentCatalog,
    AgentCustomProvider,
    AgentModelAccess,
    OrganizationSecret,
    Secret,
    Workspace,
)
from tracecat.exceptions import (
    AgentModelNotEnabledError,
    AgentProviderCredentialsNotFoundError,
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.integrations.aws_assume_role import build_workspace_external_id
from tracecat.logger import logger
from tracecat.secrets import secrets_manager
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.encryption import decrypt_keyvalues, decrypt_value
from tracecat.secrets.enums import SecretType
from tracecat.secrets.schemas import (
    SecretCreate,
    SecretKeyValue,
    SecretSearch,
    SecretUpdate,
)
from tracecat.secrets.service import (
    SecretsService,
    build_external_secret_reference,
    is_external_reference,
)
from tracecat.service import BaseOrgService
from tracecat.settings.schemas import SettingCreate, SettingUpdate, ValueType
from tracecat.settings.service import SettingsService
from tracecat.tiers.entitlements import check_entitlement
from tracecat.tiers.enums import Entitlement

if TYPE_CHECKING:
    from types_boto3_bedrock.client import BedrockClient

_AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY = "TRACECAT_AWS_EXTERNAL_ID"
_BEDROCK_ROLE_WORKSPACE_LIMIT = 25
_VERTEX_BEARER_TOKEN_KEY = "VERTEX_AI_BEARER_TOKEN"
_GOOGLE_CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_AZURE_COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"
_DEFAULT_MODEL_SETTING_KEY = "agent_default_model"
_DEFAULT_MODEL_CATALOG_ID_SETTING_KEY = "agent_default_model_catalog_id"
CloudProviderSlug = Literal["bedrock", "azure_openai", "azure_ai", "vertex_ai"]


class CloudTargetKey(NamedTuple):
    metadata_key: str
    credential_key: str


_CLOUD_PROVIDER_TARGET_KEYS: dict[CloudProviderSlug, tuple[CloudTargetKey, ...]] = {
    "bedrock": (
        CloudTargetKey("inference_profile_id", "AWS_INFERENCE_PROFILE_ID"),
        CloudTargetKey("model_id", "AWS_MODEL_ID"),
        CloudTargetKey("use_converse", "AWS_BEDROCK_USE_CONVERSE"),
    ),
    "azure_openai": (CloudTargetKey("deployment_name", "AZURE_DEPLOYMENT_NAME"),),
    "azure_ai": (CloudTargetKey("azure_ai_model_name", "AZURE_AI_MODEL_NAME"),),
    "vertex_ai": (CloudTargetKey("vertex_model", "VERTEX_AI_MODEL"),),
}
_LEGACY_CUSTOM_PROVIDER_CONFIG_KEYS = frozenset(
    {
        "CUSTOM_MODEL_PROVIDER_API_KEY",
        "CUSTOM_MODEL_PROVIDER_BASE_URL",
        "CUSTOM_MODEL_PROVIDER_MODEL_NAME",
        "CUSTOM_MODEL_PROVIDER_PASSTHROUGH",
    }
)
# Placeholder ``model_name`` the v2 backfill writes on the single legacy
# custom-provider catalog row (see
# ``96470fdcc686_v2_backfill_catalog_and_access`` / ``CUSTOM_PROVIDER_MODEL_NAME``).
# The row is a stand-in for the migrated provider, so its real upstream model
# name lives in the provider blob, not on the row.
_LEGACY_CUSTOM_PROVIDER_PLACEHOLDER_MODEL_NAME = "custom"


def _is_cloud_provider(slug: str) -> TypeGuard[CloudProviderSlug]:
    return slug in _CLOUD_PROVIDER_TARGET_KEYS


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

    Handles the two on-disk formats the column may carry:

    - **CRUD-path.** ``encrypt_value(orjson.dumps({"api_key": ..., "custom_headers": ...}))``
      — written by ``AgentCustomProviderService.create_provider`` /
      ``update_provider``.
    - **Migration-path.** Raw ``encrypt_keyvalues(list[SecretKeyValue])`` blob
      copied byte-for-byte from the legacy
      ``agent-custom-model-provider-credentials`` org secret by the v2
      backfill.

    Returns ``{}`` on decrypt failure rather than raising so callers can
    still surface plaintext columns. Errors are logged so operators can
    spot rotation drift.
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
    """Synchronous helper that refreshes a Vertex AI SA token.

    Isolated so it can be called via ``asyncio.to_thread``.
    """
    try:
        info = orjson.loads(credentials_blob)
        if not isinstance(info, dict):
            raise TracecatValidationError(
                "Invalid Vertex AI service account credentials JSON."
            )
        creds = service_account.Credentials.from_service_account_info(
            info,
            scopes=[_GOOGLE_CLOUD_SCOPE],
        )
    except (TypeError, ValueError) as exc:
        raise TracecatValidationError(
            "Invalid Vertex AI service account credentials JSON."
        ) from exc
    creds.refresh(GoogleAuthRequest())
    return creds.token


async def _resolve_vertex_bearer_token(
    credentials: dict[str, str],
) -> dict[str, str]:
    """Resolve the Vertex AI bearer token off-thread and inject it into the credentials dict.

    The result is cached by the upstream ``aiocache`` TTL cache in
    ``credentials.py``, so the blocking ``refresh()`` round-trip only
    happens once per cache window (~60 s by default).
    """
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
        raise TracecatValidationError(
            "Azure Entra client credentials require AZURE_TENANT_ID, "
            "AZURE_CLIENT_ID, and AZURE_CLIENT_SECRET."
        )
    assert tenant_id is not None
    assert client_id is not None
    assert client_secret is not None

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


class AgentManagementService(BaseOrgService):
    """Service for managing agent configuration at the organization level."""

    service_name = "agent-management"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role=role)
        self.secrets_service = SecretsService(session, role=role)
        self.settings_service = SettingsService(session, role=role)
        try:
            # This is a workspace scoped service
            self.presets = AgentPresetService(
                session=self.session,
                role=self.role,
            )
        except TracecatAuthorizationError:
            self.presets = None

    def _get_credential_secret_name(self, provider: str) -> str:
        """Get the standardized secret name for a provider's credentials."""
        return f"agent-{provider}-credentials"

    def _get_workspace_credential_secret_name(self, provider: str) -> str:
        """Get the workspace secret name for a provider's credentials.

        Maps agent provider names to workspace secret names used by the registry.
        """
        provider_to_secret = {
            "bedrock": "amazon_bedrock",
        }
        return provider_to_secret.get(provider, provider)

    async def _stage_org_setting_value(self, *, key: str, value: str) -> None:
        """Stage a create-or-update for an org setting without committing.

        The caller is responsible for the ``session.commit()`` that flushes
        all staged changes atomically.
        """
        setting = await self.settings_service.get_org_setting(key)
        if setting:
            await self.settings_service._update_setting(
                setting, SettingUpdate(value=value)
            )
            return

        logger.warning("Organization setting not found, creating it", key=key)
        await self.settings_service._create_org_setting(
            SettingCreate(
                key=key,
                value=value,
                value_type=ValueType.JSON,
                is_sensitive=False,
            )
        )

    async def _set_org_setting_value(self, *, key: str, value: str) -> None:
        """Create or update an organization setting with a JSON string value."""
        await self._stage_org_setting_value(key=key, value=value)
        await self.session.commit()

    async def _get_default_model_name_setting(self) -> str | None:
        return await read_default_model_name(self.session, self.organization_id)

    async def _get_default_model_catalog_id_setting(self) -> uuid.UUID | None:
        return await read_default_model_catalog_id(self.session, self.organization_id)

    def _to_default_model_selection(
        self, catalog_entry: AgentCatalogRead
    ) -> DefaultModelSelection:
        """Project a catalog row into the public default-model schema."""
        return DefaultModelSelection(
            catalog_id=catalog_entry.id,
            model_name=catalog_entry.model_name,
            model_provider=catalog_entry.model_provider,
            custom_provider_id=catalog_entry.custom_provider_id,
        )

    async def list_providers(self) -> list[str]:
        """List all available AI model providers in display order."""
        return sorted(PROVIDER_CREDENTIAL_CONFIGS.keys(), key=provider_display_rank)

    async def list_models(self) -> dict[str, ModelConfig]:
        """List all available AI models."""
        return MODEL_CONFIGS

    async def get_model_config(self, model_name: str) -> ModelConfig:
        """Get configuration for a specific model."""
        if model_name not in MODEL_CONFIGS:
            raise TracecatNotFoundError(f"Model {model_name} not found")
        return MODEL_CONFIGS[model_name]

    async def list_provider_credential_configs(
        self,
    ) -> list[ProviderCredentialConfig]:
        """List all provider credential configurations in display order."""
        return sorted(
            PROVIDER_CREDENTIAL_CONFIGS.values(),
            key=lambda config: provider_display_rank(config.provider),
        )

    async def get_provider_credential_config(
        self, provider: str
    ) -> ProviderCredentialConfig:
        """Get credential configuration for a specific provider."""
        if provider not in PROVIDER_CREDENTIAL_CONFIGS:
            raise TracecatNotFoundError(f"Provider {provider} not found")
        return PROVIDER_CREDENTIAL_CONFIGS[provider]

    @require_scope("agent:update")
    async def create_provider_credentials(
        self, params: ModelCredentialCreate
    ) -> OrganizationSecret:
        """Create or update credentials for an AI provider."""
        secret_name = self._get_credential_secret_name(params.provider)
        try:
            await self.secrets_service.get_org_secret_by_name(secret_name)
        except TracecatNotFoundError:
            pass
        else:
            return await self.update_provider_credentials(
                params.provider, ModelCredentialUpdate(credentials=params.credentials)
            )

        await check_provider_key(params.provider, params.credentials)
        keys = [
            SecretKeyValue(key=k, value=SecretStr(v))
            for k, v in params.credentials.items()
        ]
        create_params = SecretCreate(
            name=secret_name,
            type=SecretType.CUSTOM,
            description=f"Credentials for {params.provider} AI provider",
            keys=keys,
            tags={"provider": params.provider, "type": "agent-credentials"},
        )
        await self.secrets_service.create_org_secret(create_params)
        await self._refresh_gateway_provider_catalog_best_effort(params.provider)
        await self._auto_grant_provider_access(params.provider)
        return await self.secrets_service.get_org_secret_by_name(secret_name)

    @require_scope("agent:update")
    async def update_provider_credentials(
        self, provider: str, params: ModelCredentialUpdate
    ) -> OrganizationSecret:
        """Update existing credentials for an AI provider."""
        secret_name = self._get_credential_secret_name(provider)
        secret = await self.secrets_service.get_org_secret_by_name(secret_name)
        keys = self.secrets_service.merge_key_values(
            secret,
            [
                SecretKeyValue(key=k, value=SecretStr(v))
                for k, v in params.credentials.items()
            ],
        )
        await check_provider_key(
            provider, {kv.key: kv.value.get_secret_value() for kv in keys}
        )
        await self.secrets_service.update_org_secret(secret, SecretUpdate(keys=keys))
        await self._refresh_gateway_provider_catalog_best_effort(provider)
        await self._auto_grant_provider_access(provider)
        return secret

    async def _refresh_gateway_provider_catalog_best_effort(
        self, provider: str
    ) -> None:
        """Refresh the model catalog after saving gateway provider credentials.

        Discovery failures (unreachable host, bad key) must not block saving
        credentials, so they are logged and swallowed here. Admins can retry
        with :meth:`refresh_gateway_provider_catalog`.
        """
        if not is_builtin_gateway_provider(provider):
            return
        try:
            await self.refresh_gateway_provider_catalog(provider)
        except (ValueError, TracecatNotFoundError) as exc:
            self.logger.warning(
                "Gateway provider model discovery failed",
                provider=provider,
                error=str(exc),
            )

    @require_scope("agent:update")
    async def refresh_gateway_provider_catalog(self, provider: str) -> int:
        """Discover models from a built-in gateway provider and upsert catalog rows.

        Built-in gateway providers (Ollama, vLLM, LiteLLM, OpenRouter) expose an
        OpenAI-compatible ``GET /models`` endpoint. Discovered models are stored
        as org-owned catalog rows keyed by ``model_provider`` with no linked
        ``AgentCustomProvider``, so they resolve credentials from the org
        provider secret at runtime.

        Args:
            provider: Built-in gateway provider slug.

        Returns:
            Number of models discovered.

        Raises:
            TracecatNotFoundError: If the provider is not a built-in gateway
                provider or has no stored credentials.
            ValueError: If the base URL is missing or discovery fails.
        """
        org_id = self.role.organization_id
        if org_id is None or not is_builtin_gateway_provider(provider):
            raise TracecatNotFoundError(
                f"{provider} is not a built-in gateway provider"
            )
        creds = await self.get_provider_credentials(provider)
        if creds is None:
            raise TracecatNotFoundError(f"No credentials configured for {provider}")
        runtime = resolve_gateway_provider_config(provider, creds)
        if runtime is None or not runtime.base_url:
            raise ValueError(f"{provider} base URL is not configured")

        models = await discover_openai_compatible_models(
            runtime.base_url,
            api_key=runtime.api_key,
        )
        catalog_service = AgentCatalogService(session=self.session)
        count = await catalog_service.upsert_discovered_models(
            org_id=org_id,
            custom_provider_id=None,
            model_provider=provider,
            models=models,
        )
        await self._auto_grant_provider_access(provider)
        return count

    async def _bedrock_role_external_ids(self) -> list[str]:
        """Workspace External IDs to try for org-level Bedrock role calls."""
        org_id = self.role.organization_id
        workspace_ids: list[uuid.UUID] = []
        if self.role.workspace_id is not None:
            workspace_ids.append(self.role.workspace_id)
        if org_id is not None:
            result = await self.session.execute(
                select(Workspace.id)
                .where(Workspace.organization_id == org_id)
                .order_by(Workspace.created_at)
                .limit(_BEDROCK_ROLE_WORKSPACE_LIMIT)
            )
            workspace_ids.extend(
                ws_id for ws_id in result.scalars().all() if ws_id not in workspace_ids
            )
        return [build_workspace_external_id(ws_id) for ws_id in workspace_ids]

    async def _get_bedrock_client(self) -> BedrockClient:
        credentials = await self.get_provider_credentials("bedrock")
        if credentials is None:
            raise TracecatNotFoundError("No credentials configured for bedrock")
        external_ids = (
            await self._bedrock_role_external_ids()
            if credentials.get("AWS_ROLE_ARN")
            else []
        )
        try:
            return await asyncio.to_thread(
                create_bedrock_client, credentials, external_ids=external_ids
            )
        except BedrockError as exc:
            raise ValueError(str(exc)) from exc

    @require_scope("agent:update")
    async def refresh_bedrock_catalog(self) -> int:
        """Discover Bedrock chat models and their AWS subscription status.

        Raises:
            TracecatNotFoundError: If Bedrock credentials are not configured.
            ValueError: If AWS authentication or model listing fails.
        """
        org_id = self.role.organization_id
        if org_id is None:
            raise TracecatNotFoundError("Organization not found")
        client = await self._get_bedrock_client()
        try:
            models = await asyncio.to_thread(list_bedrock_models, client)
        except BedrockError as exc:
            raise ValueError(str(exc)) from exc
        catalog_service = AgentCatalogService(session=self.session)
        rows = await catalog_service.list_bedrock_rows(org_id=org_id)
        foundation_ids = {model.foundation_model_id for model in models}
        foundation_ids.update(
            fm_id
            for row in rows
            if (fm_id := resolve_foundation_model_id(row.model_metadata or {}))
        )
        subscriptions = await asyncio.to_thread(
            get_bedrock_subscriptions, client, foundation_ids
        )
        count = await catalog_service.sync_bedrock_models(
            org_id=org_id,
            models=models,
            subscriptions=subscriptions,
        )
        await self._auto_grant_provider_access("bedrock")
        return count

    @require_scope("agent:update")
    async def subscribe_bedrock_model(
        self, catalog_id: uuid.UUID
    ) -> BedrockSubscription:
        """Accept the AWS Marketplace offer for a Bedrock catalog row's model.

        Raises:
            TracecatNotFoundError: If the row or Bedrock credentials are missing.
            ValueError: If the model cannot be resolved or AWS rejects the request.
        """
        org_id = self.role.organization_id
        if org_id is None:
            raise TracecatNotFoundError("Organization not found")
        catalog_service = AgentCatalogService(session=self.session)
        row = await catalog_service.get_catalog_entry(
            org_id=org_id, catalog_id=catalog_id
        )
        if row.model_provider != "bedrock" or row.organization_id != org_id:
            raise TracecatNotFoundError(f"Bedrock catalog entry {catalog_id} not found")
        metadata = row.model_metadata or {}
        client = await self._get_bedrock_client()
        try:
            foundation_id = resolve_foundation_model_id(metadata)
            profile_id = metadata.get("inference_profile_id")
            if foundation_id is None and isinstance(profile_id, str) and profile_id:
                foundation_id = await asyncio.to_thread(
                    resolve_profile_foundation_model_id, client, profile_id
                )
            if foundation_id is None:
                raise ValueError(
                    f"Unable to resolve the Bedrock foundation model for {row.model_name}"
                )
            subscription = await asyncio.to_thread(
                subscribe_bedrock_model, client, foundation_id
            )
        except BedrockError as exc:
            raise ValueError(str(exc)) from exc
        await catalog_service.set_bedrock_subscription(
            org_id=org_id,
            catalog_id=row.id,
            foundation_model_id=foundation_id,
            subscription=subscription,
        )
        return subscription

    @require_scope("agent:read")
    async def get_provider_credentials(self, provider: str) -> dict[str, str] | None:
        """Get decrypted credentials for an AI provider at organization level."""
        secret_name = self._get_credential_secret_name(provider)
        try:
            secret = await self.secrets_service.get_org_secret_by_name(secret_name)
            decrypted_keys = self.secrets_service.decrypt_keys(secret.encrypted_keys)
            return {kv.key: kv.value.get_secret_value() for kv in decrypted_keys}
        except TracecatNotFoundError:
            return None

    @require_scope("agent:read")
    async def get_workspace_provider_credentials(
        self,
        provider: str,
    ) -> dict[str, str] | None:
        """Resolve local or externally backed workspace credentials for a provider.

        Commits the caller's session before resolving an external reference.
        """
        secret_name = self._get_workspace_credential_secret_name(provider)
        secrets = await self.secrets_service.search_secrets(
            SecretSearch(names={secret_name}, environment=DEFAULT_SECRETS_ENVIRONMENT)
        )
        if not secrets:
            return None
        secret = secrets[0]
        if is_external_reference(secret):
            await check_entitlement(
                self.session,
                self.role,
                Entitlement.EXTERNAL_SECRET_STORES,
                use_cache=False,
            )
            reference = build_external_secret_reference(secret)
            # Release the DB connection before the remote call.
            await self.session.commit()
            values = await resolve_external_references([reference])
            return values.get(secret_name)
        decrypted_keys = self.secrets_service.decrypt_keys(secret.encrypted_keys)
        return {kv.key: kv.value.get_secret_value() for kv in decrypted_keys}

    async def _augment_runtime_provider_credentials(
        self, provider: str, credentials: dict[str, str]
    ) -> dict[str, str]:
        """Augment provider credentials with runtime-only values when required."""
        match provider:
            case "bedrock" if (
                "AWS_ROLE_ARN" in credentials
                and self.role.workspace_id is not None
                and _AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY not in credentials
            ):
                runtime_credentials = credentials.copy()
                runtime_credentials[_AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY] = (
                    build_workspace_external_id(self.role.workspace_id)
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

    async def get_runtime_provider_credentials(
        self, provider: str
    ) -> dict[str, str] | None:
        """Get org-scoped provider credentials augmented for runtime consumers."""
        credentials = await self.get_provider_credentials(provider)
        if credentials is None:
            return None
        return await self._augment_runtime_provider_credentials(provider, credentials)

    async def get_workspace_runtime_provider_credentials(
        self, provider: str
    ) -> dict[str, str] | None:
        """Get workspace-scoped provider credentials augmented for runtime consumers."""
        credentials = await self.get_workspace_provider_credentials(provider)
        if credentials is None:
            return None
        return await self._augment_runtime_provider_credentials(provider, credentials)

    def _catalog_target_credentials(self, row: AgentCatalog) -> dict[str, str]:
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

    def _catalog_encrypted_target_credentials(
        self,
        row: AgentCatalog,
    ) -> dict[str, str]:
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

    async def _get_cloud_catalog_credentials(
        self,
        row: AgentCatalog,
    ) -> dict[str, str] | None:
        """Merge live provider secrets with catalog target metadata."""
        credentials = await self.get_provider_credentials(row.model_provider)
        if credentials is None:
            return None

        target_credentials = self._resolve_cloud_target_values(row)
        runtime_credentials = credentials | target_credentials
        return await self._augment_runtime_provider_credentials(
            row.model_provider,
            runtime_credentials,
        )

    async def get_catalog_credentials(
        self, catalog_id: uuid.UUID
    ) -> dict[str, str] | None:
        """Load credentials for a catalog row, augmented for runtime consumers.

        Dispatches on the row shape:

        - **Custom-model-provider rows** (``custom_provider_id`` set): read
          from the linked ``AgentCustomProvider`` row. Plaintext columns
          (``base_url``, ``passthrough``) are the source of truth; the
          row's ``encrypted_config`` carries the API key. A real per-model
          catalog row's ``model_name`` is authoritative and overrides any
          model name the provider blob carries (legacy backfill blobs share
          one model name across every row pointing at the provider, which
          would otherwise collapse all selections to a single model). The one
          exception is the legacy backfill row, whose ``model_name`` is the
          ``"custom"`` placeholder — for it the blob's model name stays
          authoritative. The v2 backfill also writes a legacy-format copy of
          the blob onto the catalog row itself, but we intentionally ignore
          that here so post-CRUD rotations aren't shadowed by stale migration
          state.

        - **Cloud rows** (Bedrock / Azure / Vertex): use the live
          ``agent-{provider}-credentials`` secret as the credential source of
          truth. Catalog metadata supplies invocation target keys; migrated
          ``encrypted_config`` is only a fallback for those target keys.

        - **Platform rows** or any row without ``encrypted_config`` fall
          back to ``get_runtime_provider_credentials(provider)`` so direct
          providers (OpenAI / Anthropic / Gemini) keep working.
        """
        stmt = select(AgentCatalog).where(
            AgentCatalog.id == catalog_id,
            sa.or_(
                AgentCatalog.organization_id.is_(None),
                AgentCatalog.organization_id == self.organization_id,
            ),
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None

        access_svc = AgentModelAccessService(session=self.session, role=self.role)
        if not await access_svc.is_catalog_enabled(
            catalog_id,
            workspace_id=self.role.workspace_id,
        ):
            raise AgentModelNotEnabledError(
                f"Catalog row {catalog_id!s} is not enabled for this workspace"
            )

        if row.custom_provider_id is not None:
            provider_row = (
                await self.session.execute(
                    select(AgentCustomProvider).where(
                        AgentCustomProvider.id == row.custom_provider_id,
                        AgentCustomProvider.organization_id == self.organization_id,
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
            # Pin the selected row's model_name so the shared provider blob
            # can't override it. The legacy backfill row is the exception: its
            # "custom" placeholder isn't a real model, so leave the blob's
            # model name in place for that row.
            if row.model_name != _LEGACY_CUSTOM_PROVIDER_PLACEHOLDER_MODEL_NAME:
                credentials["CUSTOM_MODEL_PROVIDER_MODEL_NAME"] = row.model_name
            return credentials or None

        if _is_cloud_provider(row.model_provider):
            return await self._get_cloud_catalog_credentials(row)

        if row.encrypted_config is None:
            # Direct-provider platform row — delegate to legacy secret lookup.
            return await self.get_runtime_provider_credentials(row.model_provider)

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
        return await self._augment_runtime_provider_credentials(
            row.model_provider, credentials
        )

    @staticmethod
    def _resolve_custom_provider_config(
        config: AgentConfig,
        credentials: dict[str, str],
    ) -> AgentConfig:
        """Populate derived runtime settings for OpenAI-compatible providers."""
        runtime = resolve_gateway_provider_config(config.model_provider, credentials)
        if runtime is None:
            return config
        if not runtime.passthrough:
            return replace(config, passthrough=False)
        if not runtime.base_url:
            spec = GATEWAY_PROVIDER_SPECS[config.model_provider]
            raise TracecatNotFoundError(
                f"{config.model_provider} passthrough requires "
                f"{spec.base_url_key} in provider credentials."
            )
        updates: dict[str, str | bool] = {
            "base_url": runtime.base_url,
            "passthrough": True,
        }
        if runtime.model_name:
            updates["model_name"] = runtime.model_name
        return replace(config, **updates)

    @require_scope("agent:update")
    async def delete_provider_credentials(self, provider: str) -> None:
        """Delete credentials for an AI provider."""
        secret_name = self._get_credential_secret_name(provider)
        try:
            secret = await self.secrets_service.get_org_secret_by_name(secret_name)
            await self.secrets_service.delete_org_secret(secret)
            await self._auto_revoke_provider_access(provider)
        except TracecatNotFoundError:
            logger.warning(
                "Attempted to delete non-existent credentials",
                provider=provider,
                secret_name=secret_name,
            )

    async def _auto_grant_provider_access(self, provider: str) -> None:
        """Grant org-wide ``AgentModelAccess`` for every catalog row that
        matches ``provider``.

        Configuring credentials for a provider implicitly enables every
        catalog row that provider exposes. This runs unconditionally —
        entitled orgs can then toggle individual models off, while
        un-entitled orgs get a working default without the per-model
        picker.

        Idempotent via the unique index with ``NULLS NOT DISTINCT`` on
        ``(organization_id, workspace_id, catalog_id)``.
        """
        org_id = self.role.organization_id
        if org_id is None:
            return

        catalog_ids = (
            (
                await self.session.execute(
                    sa.select(AgentCatalog.id).where(
                        AgentCatalog.model_provider == provider,
                        sa.or_(
                            AgentCatalog.organization_id.is_(None),
                            AgentCatalog.organization_id == org_id,
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        if not catalog_ids:
            return

        now = datetime.now(UTC)
        values = [
            {
                "id": uuid.uuid4(),
                "organization_id": org_id,
                "workspace_id": None,
                "catalog_id": catalog_id,
                "created_at": now,
                "updated_at": now,
            }
            for catalog_id in catalog_ids
        ]
        stmt = (
            pg_insert(AgentModelAccess)
            .values(values)
            .on_conflict_do_nothing(
                index_elements=["organization_id", "workspace_id", "catalog_id"],
            )
        )
        await self.session.execute(stmt)
        await self.session.commit()

    async def _auto_revoke_provider_access(self, provider: str) -> None:
        """Delete org-wide ``AgentModelAccess`` rows for every catalog entry
        belonging to ``provider`` for this org.

        The symmetric counterpart of :meth:`_auto_grant_provider_access`:
        removing provider credentials revokes access to every model that
        provider exposed. Workspace-scoped access rows (``workspace_id``
        non-null) are intentionally left alone — they represent explicit
        subset overrides that the admin may want to keep for when creds are
        reattached.

        ``custom-model-provider`` is special after the v2 catalog migration:
        linked custom-provider catalog rows store their credentials on
        ``AgentCustomProvider``. Deleting the legacy org secret must not
        disable those rows.
        """
        org_id = self.role.organization_id
        if org_id is None:
            return

        catalog_id_select = sa.select(AgentCatalog.id).where(
            AgentCatalog.model_provider == provider,
            sa.or_(
                AgentCatalog.organization_id.is_(None),
                AgentCatalog.organization_id == org_id,
            ),
        )
        if provider == "custom-model-provider":
            catalog_id_select = catalog_id_select.where(
                AgentCatalog.custom_provider_id.is_(None)
            )
        await self.session.execute(
            sa.delete(AgentModelAccess).where(
                AgentModelAccess.organization_id == org_id,
                AgentModelAccess.workspace_id.is_(None),
                AgentModelAccess.catalog_id.in_(catalog_id_select),
            )
        )
        await self.session.commit()

    async def check_provider_credentials(self, provider: str) -> bool:
        """Check if credentials exist for a provider at organization level.

        For the ``custom-model-provider`` slug, v2 moves the configuration
        out of the legacy ``agent-custom-model-provider-credentials`` secret
        into the ``AgentCustomProvider`` table. Check both so orgs that
        only have the v2 row still show as "configured".

        Uses a direct DB query to avoid requiring org:secret:read scope,
        since this is an internal check gated by agent:read at the router level.
        """
        if provider == "custom-model-provider":
            v2_result = await self.session.execute(
                select(AgentCustomProvider.id)
                .where(AgentCustomProvider.organization_id == self.organization_id)
                .limit(1)
            )
            if v2_result.first() is not None:
                return True

        secret_name = self._get_credential_secret_name(provider)
        result = await self.session.execute(
            select(OrganizationSecret.id).where(
                OrganizationSecret.organization_id == self.organization_id,
                OrganizationSecret.name == secret_name,
                OrganizationSecret.environment == DEFAULT_SECRETS_ENVIRONMENT,
            )
        )
        return result.scalar_one_or_none() is not None

    async def get_providers_status(self) -> dict[str, bool]:
        """Get credential status for all providers at organization level."""
        status = {}
        for provider in PROVIDER_CREDENTIAL_CONFIGS:
            status[provider] = await self.check_provider_credentials(provider)
        return status

    async def check_workspace_provider_credentials(self, provider: str) -> bool:
        """Check if credentials exist for a provider at workspace level.

        Uses a direct DB query to avoid requiring secret:read scope,
        since this is an internal check gated by agent:read at the router level.
        """
        secret_name = self._get_workspace_credential_secret_name(provider)
        workspace_id = self.role.workspace_id
        if workspace_id is None:
            return False
        result = await self.session.execute(
            select(Secret.id).where(
                Secret.workspace_id == workspace_id,
                Secret.name == secret_name,
                Secret.environment == DEFAULT_SECRETS_ENVIRONMENT,
            )
        )
        return result.scalar_one_or_none() is not None

    async def get_workspace_providers_status(self) -> dict[str, bool]:
        """Get credential status for all providers at workspace level."""
        status = {}
        for provider in PROVIDER_CREDENTIAL_CONFIGS:
            status[provider] = await self.check_workspace_provider_credentials(provider)
        return status

    @require_scope("agent:update")
    async def set_default_model(self, catalog_id: uuid.UUID) -> DefaultModelSelection:
        """Set the organization's default AI model by catalog id.

        Model names aren't unique across providers (e.g. ``gpt-4o`` on
        both ``openai`` and ``azure_openai``), so the default is keyed by
        catalog row id. The legacy ``agent_default_model`` name setting
        is written alongside the canonical catalog-id setting for
        backwards compatibility with readers that haven't migrated.
        """
        catalog_row = await self.session.scalar(
            select(AgentCatalog)
            .join(AgentModelAccess, AgentModelAccess.catalog_id == AgentCatalog.id)
            .where(
                AgentCatalog.id == catalog_id,
                AgentModelAccess.organization_id == self.organization_id,
                AgentModelAccess.workspace_id.is_(None),
                sa.or_(
                    AgentCatalog.organization_id == self.organization_id,
                    AgentCatalog.organization_id.is_(None),
                ),
            )
        )
        if catalog_row is None:
            raise TracecatNotFoundError(
                f"Catalog row {catalog_id!s} is not enabled for this organization"
            )
        catalog_entry = AgentCatalogRead.model_validate(catalog_row)

        await self._stage_org_setting_value(
            key=_DEFAULT_MODEL_SETTING_KEY,
            value=catalog_entry.model_name,
        )
        await self._stage_org_setting_value(
            key=_DEFAULT_MODEL_CATALOG_ID_SETTING_KEY,
            value=str(catalog_entry.id),
        )
        await self.session.commit()
        return self._to_default_model_selection(catalog_entry)

    async def get_default_model(self) -> str | None:
        """Get the organization's default AI model."""
        setting = await self.settings_service.get_org_setting("agent_default_model")
        if setting:
            return self.settings_service.get_value(setting)
        return None

    @require_scope("agent:read")
    async def get_default_model_selection(self) -> DefaultModelSelection | None:
        """Get the canonical default model selection, if it resolves cleanly."""
        entry = await resolve_org_default_model(self.session, self.organization_id)
        return self._to_default_model_selection(entry) if entry else None

    @contextlib.contextmanager
    def _credentials_sandbox(self, credentials: dict[str, str]) -> Iterator[None]:
        """Expose provider credentials to both Tracecat and registry contexts."""
        secrets_token = registry_secrets.set_context(credentials)
        try:
            with secrets_manager.env_sandbox(credentials):
                yield
        finally:
            registry_secrets.reset_context(secrets_token)

    @staticmethod
    def _has_cloud_model_target(
        provider: str, target_values: Mapping[str, str]
    ) -> bool:
        """Whether ``target_values`` carries the invocation target for ``provider``."""
        if provider == "bedrock":
            return bool(
                target_values.get("AWS_INFERENCE_PROFILE_ID")
                or target_values.get("AWS_MODEL_ID")
            )
        if provider == "azure_openai":
            return bool(target_values.get("AZURE_DEPLOYMENT_NAME"))
        if provider == "azure_ai":
            return bool(target_values.get("AZURE_AI_MODEL_NAME"))
        if provider == "vertex_ai":
            return bool(target_values.get("VERTEX_AI_MODEL"))
        return True

    def _resolve_cloud_target_values(self, row: AgentCatalog) -> dict[str, str]:
        """Resolve cloud invocation targets from plaintext metadata, falling back to
        migrated encrypted config whenever the invocation target key itself is absent
        (for example after a Converse-only metadata update).
        """
        targets = self._catalog_target_credentials(row)
        if not self._has_cloud_model_target(row.model_provider, targets):
            targets = self._catalog_encrypted_target_credentials(row) | targets
        return targets

    @staticmethod
    def _apply_cloud_model_target(
        model_config: ModelConfig,
        *,
        provider: str,
        catalog_id: uuid.UUID,
        target_values: Mapping[str, str],
    ) -> ModelConfig:
        """Apply cloud invocation target overrides onto ``model_config``."""
        if provider == "bedrock":
            target = target_values.get("AWS_INFERENCE_PROFILE_ID") or target_values.get(
                "AWS_MODEL_ID"
            )
            if not target:
                raise TracecatNotFoundError(
                    "No Bedrock invocation target configured on catalog row "
                    f"{catalog_id}. Add AWS_INFERENCE_PROFILE_ID or "
                    "AWS_MODEL_ID via organization settings."
                )
            return model_config.model_copy(update={"name": target})
        if provider == "azure_openai":
            deployment = target_values.get("AZURE_DEPLOYMENT_NAME")
            if not deployment:
                raise TracecatNotFoundError(
                    f"No Azure OpenAI deployment configured on catalog row "
                    f"{catalog_id}."
                )
            return model_config.model_copy(update={"name": deployment})
        if provider == "azure_ai":
            azure_model = target_values.get("AZURE_AI_MODEL_NAME")
            if not azure_model:
                raise TracecatNotFoundError(
                    f"No Azure AI model configured on catalog row {catalog_id}."
                )
            return model_config.model_copy(update={"name": azure_model})
        if provider == "vertex_ai":
            vertex_model = target_values.get("VERTEX_AI_MODEL")
            if not vertex_model:
                raise TracecatNotFoundError(
                    f"No Vertex AI model configured on catalog row {catalog_id}."
                )
            return model_config.model_copy(update={"name": vertex_model})
        return model_config

    async def _fetch_enabled_catalog_row(
        self, catalog_id: uuid.UUID
    ) -> AgentCatalog | None:
        """Load an org/platform catalog row and enforce workspace model access."""
        stmt = select(AgentCatalog).where(
            AgentCatalog.id == catalog_id,
            sa.or_(
                AgentCatalog.organization_id.is_(None),
                AgentCatalog.organization_id == self.organization_id,
            ),
        )
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        access_svc = AgentModelAccessService(session=self.session, role=self.role)
        if not await access_svc.is_catalog_enabled(
            catalog_id,
            workspace_id=self.role.workspace_id,
        ):
            raise AgentModelNotEnabledError(
                f"Catalog row {catalog_id!s} is not enabled for this workspace"
            )
        return row

    @contextlib.asynccontextmanager
    async def with_model_config(
        self, *, load_credentials: bool = True
    ) -> AsyncIterator[ModelConfig]:
        """Yield the org's default model, optionally installing its credentials.

        Prefers the v2 catalog-backed path: if ``agent_default_model_catalog_id``
        is set, loads the catalog row and decrypts ``encrypted_config`` (for
        cloud + custom rows) or falls back to ``agent-{provider}-credentials``
        (direct-provider platform rows). If only the legacy
        ``agent_default_model`` name is set, matches it against the org's
        enabled catalog rows.

        When ``load_credentials`` is False (workflow dispatch), resolves model
        metadata and enforces workspace catalog access without fetching or
        decrypting provider secrets.

        The returned ``ModelConfig`` carries ``catalog_id`` so downstream
        ``AgentConfig`` constructors can thread it into the LLM token.
        """
        catalog_id = await self._get_default_model_catalog_id_setting()
        legacy_name: str | None = None
        catalog_entry: AgentCatalogRead | None = None

        if catalog_id is None:
            legacy_name = await self._get_default_model_name_setting()
            if not legacy_name:
                raise TracecatNotFoundError("No default model set")

            access_svc = AgentModelAccessService(session=self.session, role=self.role)
            enabled_models = await access_svc.get_org_models()
            catalog_entry = resolve_legacy_default_model(
                enabled_models, model_name=legacy_name
            )
            if catalog_entry is None:
                raise TracecatNotFoundError(
                    f"Default model {legacy_name!r} is not enabled for this "
                    "organization"
                )
            catalog_id = catalog_entry.id

        if not load_credentials:
            row = await self._fetch_enabled_catalog_row(catalog_id)
            if row is None:
                raise TracecatNotFoundError(
                    "The default model is no longer available. Choose another "
                    "default model in organization settings."
                )
            # Legacy backfill placeholder row carries its real model name inside
            # the encrypted custom-provider blob; fall through to decrypt it.
            needs_legacy_blob = (
                row.custom_provider_id is not None
                and row.model_name == _LEGACY_CUSTOM_PROVIDER_PLACEHOLDER_MODEL_NAME
            )
            if not needs_legacy_blob:
                model_config = ModelConfig.model_construct(
                    name=row.model_name,
                    provider=row.model_provider,
                    catalog_id=catalog_id,
                )
                if _is_cloud_provider(row.model_provider):
                    targets = self._resolve_cloud_target_values(row)
                    if self._has_cloud_model_target(row.model_provider, targets):
                        yield self._apply_cloud_model_target(
                            model_config,
                            provider=row.model_provider,
                            catalog_id=catalog_id,
                            target_values=targets,
                        )
                        return
                else:
                    yield model_config
                    return

        model_config = ModelConfig.model_construct(
            name=catalog_entry.model_name if catalog_entry else "",
            provider=catalog_entry.model_provider if catalog_entry else "",
            catalog_id=catalog_id,
        )
        logger.info(
            "Loading secrets for model",
            catalog_id=str(catalog_id),
            model=model_config.name or legacy_name,
        )

        credentials = await self.get_catalog_credentials(catalog_id)
        if not credentials:
            # A stale default can point at a deleted catalog row, which also
            # resolves no credentials; that is a missing model, not missing setup.
            catalog_row_id = await self.session.scalar(
                select(AgentCatalog.id).where(
                    AgentCatalog.id == catalog_id,
                    sa.or_(
                        AgentCatalog.organization_id.is_(None),
                        AgentCatalog.organization_id == self.organization_id,
                    ),
                )
            )
            if catalog_row_id is None:
                raise TracecatNotFoundError(
                    "The default model is no longer available. Choose another "
                    "default model in organization settings."
                )
            raise AgentProviderCredentialsNotFoundError(
                "No organization credentials found for the default model. "
                "An organization admin can add them in organization settings under "
                "Agent > Configuration."
            )

        # Cloud catalog rows store the invocation target inside the encrypted
        # blob (same shape as the legacy org-secret). Extract it so the
        # returned ``ModelConfig.name`` matches what runtime callers expect:
        # the string sent to the provider.
        provider = model_config.provider
        if not provider:
            # Re-fetch the catalog row when we didn't have a pydantic
            # projection in hand (legacy-name path filled catalog_entry above).
            stmt = select(AgentCatalog).where(AgentCatalog.id == catalog_id)
            row = (await self.session.execute(stmt)).scalar_one()
            provider = row.model_provider
            model_config = model_config.model_copy(
                update={"provider": provider, "name": row.model_name}
            )

        model_config = self._apply_cloud_model_target(
            model_config,
            provider=provider,
            catalog_id=catalog_id,
            target_values=credentials,
        )

        # Expose credentials in both environment and registry secret contexts
        # for callers that use either credential source.
        with self._credentials_sandbox(credentials):
            yield model_config

    @contextlib.asynccontextmanager
    async def with_preset_config(
        self,
        *,
        preset_id: uuid.UUID | None = None,
        slug: str | None = None,
        preset_version_id: uuid.UUID | None = None,
        preset_version: int | None = None,
        prune_tool_tunnels: bool = True,
        environment: str = DEFAULT_SECRETS_ENVIRONMENT,
        resolve_subagents: bool = True,
        load_credentials: bool = True,
    ) -> AsyncIterator[AgentConfig]:
        """Yield an agent preset configuration, optionally with credentials loaded.

        Prefers the v2 catalog-backed path via ``preset_config.catalog_id``.
        If the preset is not catalog-linked, or the linked catalog row is no
        longer usable, falls back to legacy workspace-scoped provider
        credentials while keeping the preset's stored model fields.

        When ``load_credentials`` is False (workflow dispatch), skips fetching
        and decrypting provider secrets whenever model routing metadata
        (``model_name``, ``base_url``, ``passthrough``) can be resolved from
        plaintext catalog/custom-provider columns, while still enforcing
        workspace catalog access.

        Args:
            preset_id: Agent preset ID to load
            slug: Agent preset slug to load (alternative to preset_id)
            preset_version_id: Optional preset version ID to pin
            preset_version: Deprecated compatibility input; current head is used
            prune_tool_tunnels: Drop tool tunnels for tools the version no
                longer grants. Pass False when the caller overrides actions
                and prunes afterwards.
            environment: Secrets/variables environment used by run-time gates.
            resolve_subagents: Resolve attached subagent refs against child
                heads. Pass False when the caller immediately resolves subagents
                in its own preparation step.
            load_credentials: Whether to fetch, decrypt, and sandbox provider
                credentials. Pass False for dispatch paths that never read the
                credential sandbox.
        """
        if self.presets is None:
            raise TracecatAuthorizationError(
                "Agent presets require a workspace role",
            )

        preset_config = await self.presets.resolve_agent_preset_config(
            preset_id=preset_id,
            slug=slug,
            preset_version_id=preset_version_id,
            preset_version=preset_version,
            prune_tool_tunnels=prune_tool_tunnels,
            environment=environment,
            resolve_subagents=resolve_subagents,
        )

        if not load_credentials:
            if catalog_id := preset_config.catalog_id:
                row = await self._fetch_enabled_catalog_row(catalog_id)
                if row is not None:
                    if row.custom_provider_id is not None:
                        provider_row = (
                            await self.session.execute(
                                select(AgentCustomProvider).where(
                                    AgentCustomProvider.id == row.custom_provider_id,
                                    AgentCustomProvider.organization_id
                                    == self.organization_id,
                                )
                            )
                        ).scalar_one_or_none()
                        if (
                            provider_row is not None
                            and row.model_name
                            != _LEGACY_CUSTOM_PROVIDER_PLACEHOLDER_MODEL_NAME
                        ):
                            plaintext_settings: dict[str, str] = {
                                "CUSTOM_MODEL_PROVIDER_PASSTHROUGH": (
                                    "true" if provider_row.passthrough else "false"
                                ),
                                "CUSTOM_MODEL_PROVIDER_MODEL_NAME": row.model_name,
                            }
                            if provider_row.base_url:
                                plaintext_settings["CUSTOM_MODEL_PROVIDER_BASE_URL"] = (
                                    provider_row.base_url
                                )
                            yield self._resolve_custom_provider_config(
                                preset_config,
                                plaintext_settings,
                            )
                            return
                    elif not is_gateway_provider(preset_config.model_provider):
                        if _is_cloud_provider(row.model_provider):
                            targets = self._resolve_cloud_target_values(row)
                            if self._has_cloud_model_target(
                                row.model_provider, targets
                            ):
                                target_config = self._apply_cloud_model_target(
                                    ModelConfig.model_construct(
                                        name=preset_config.model_name,
                                        provider=row.model_provider,
                                        catalog_id=catalog_id,
                                    ),
                                    provider=row.model_provider,
                                    catalog_id=catalog_id,
                                    target_values=targets,
                                )
                                yield replace(
                                    preset_config, model_name=target_config.name
                                )
                                return
                        else:
                            yield preset_config
                            return

        credentials: dict[str, str] | None = None
        workspace_credentials_checked = False
        if catalog_id := preset_config.catalog_id:
            credentials = await self.get_catalog_credentials(catalog_id)
            logger.info(
                "with_preset_config: catalog path",
                catalog_id=str(catalog_id),
                model_provider=preset_config.model_provider,
                resolved=bool(credentials),
                cred_keys=sorted(credentials.keys()) if credentials else None,
            )
            if credentials is None:
                credentials = await self.get_workspace_runtime_provider_credentials(
                    preset_config.model_provider,
                )
                workspace_credentials_checked = True
                if credentials is not None:
                    preset_config = replace(preset_config, catalog_id=None)
                logger.info(
                    "with_preset_config: workspace fallback for catalog preset",
                    catalog_id=str(catalog_id),
                    model_provider=preset_config.model_provider,
                    resolved=bool(credentials),
                )

        if credentials is None and not workspace_credentials_checked:
            credentials = await self.get_workspace_runtime_provider_credentials(
                preset_config.model_provider,
            )
            logger.info(
                "with_preset_config: legacy workspace path",
                model_provider=preset_config.model_provider,
                resolved=bool(credentials),
            )
        if credentials is None:
            credentials = await self.get_runtime_provider_credentials(
                preset_config.model_provider,
            )
            logger.info(
                "with_preset_config: legacy organization path",
                model_provider=preset_config.model_provider,
                resolved=bool(credentials),
            )

        if not credentials:
            raise AgentProviderCredentialsNotFoundError(
                f"No credentials found for provider '{preset_config.model_provider}'. "
                "An organization admin can add them in organization settings under "
                "Agent > Configuration."
            )

        if (
            preset_config.catalog_id is not None
            and _is_cloud_provider(preset_config.model_provider)
            and self._has_cloud_model_target(preset_config.model_provider, credentials)
        ):
            target_config = self._apply_cloud_model_target(
                ModelConfig.model_construct(
                    name=preset_config.model_name,
                    provider=preset_config.model_provider,
                    catalog_id=preset_config.catalog_id,
                ),
                provider=preset_config.model_provider,
                catalog_id=preset_config.catalog_id,
                target_values=credentials,
            )
            preset_config = replace(preset_config, model_name=target_config.name)

        preset_config = self._resolve_custom_provider_config(
            preset_config,
            credentials,
        )

        with self._credentials_sandbox(credentials):
            yield preset_config
