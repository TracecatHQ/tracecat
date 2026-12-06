from __future__ import annotations

import uuid
from typing import assert_never

import sqlalchemy as sa
from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity

from tracecat.agent.catalog.service import AgentCatalogService
from tracecat.agent.error_policy import (
    agent_default_model_unavailable,
    agent_preparation_failed,
    agent_provider_credentials_missing,
    invalid_agent_configuration,
)
from tracecat.agent.gateway_providers import (
    CUSTOM_MODEL_PROVIDER_SLUG,
    is_builtin_gateway_provider,
    is_gateway_provider,
    resolve_gateway_provider_config,
)
from tracecat.agent.preset.resolver import (
    ResolvedAgentsRuntimeConfig,
    resolve_agents_config,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.service import AgentManagementService
from tracecat.agent.subagents import AgentSubagentsConfig
from tracecat.agent.workflow_config import agent_config_to_payload
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.types import Role
from tracecat.db.models import AgentCatalog
from tracecat.exceptions import (
    AgentProviderCredentialsNotFoundError,
    PresetDefaultModelUnavailableError,
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.temporal.errors import raise_application_error_from_classification


class AgentPresetRef(BaseModel):
    preset_slug: str | None = None
    preset_id: uuid.UUID | None = None
    preset_version_id: uuid.UUID | None = None
    preset_version: int | None = None

    @model_validator(mode="after")
    def ensure_identifier(self) -> AgentPresetRef:
        if (
            self.preset_slug is None
            and self.preset_id is None
            and self.preset_version_id is None
        ):
            raise ValueError(
                "Either preset_slug, preset_id, or preset_version_id must be provided"
            )
        return self


class ResolveAgentPresetConfigActivityInput(AgentPresetRef):
    role: Role


class ResolveAgentPresetVersionRefActivityInput(BaseModel):
    role: Role
    preset_slug: str
    preset_version: int | None = None


class AgentPresetVersionRef(BaseModel):
    preset_id: uuid.UUID
    preset_version_id: uuid.UUID


class ResolveAgentsConfigActivityInput(BaseModel):
    role: Role
    agents: AgentSubagentsConfig = Field(default_factory=AgentSubagentsConfig)
    parent_preset_id: uuid.UUID | None = None
    parent_slug: str | None = None
    follow_latest_versions: bool | None = None
    environment: str = DEFAULT_SECRETS_ENVIRONMENT


class ResolveAgentConfigActivityInput(BaseModel):
    role: Role
    source: AgentPresetRef | AgentConfigPayload
    environment: str = DEFAULT_SECRETS_ENVIRONMENT


async def _apply_model_replacement(
    session: AsyncSession, role: Role, config: AgentConfigPayload
) -> AgentConfigPayload:
    replacement = await AgentCatalogService(session).resolve_model_replacement(
        role=role,
        model_provider=config.model_provider,
        model_name=config.model_name,
        catalog_id=config.catalog_id,
    )
    if replacement is None:
        return config
    return config.model_copy(update=replacement.selection_update())


@activity.defn
async def resolve_agent_config_activity(
    args: ResolveAgentConfigActivityInput,
) -> AgentConfigPayload:
    """Resolve the config a durable run executes, including its model."""
    try:
        async with AgentManagementService.with_session(role=args.role) as service:
            match args.source:
                case AgentPresetRef() as preset:
                    # Preset resolution moves a retired model before credential checks.
                    async with service.with_preset_config(
                        preset_id=preset.preset_id,
                        slug=preset.preset_slug,
                        preset_version_id=preset.preset_version_id,
                        preset_version=preset.preset_version,
                        # The workflow may override actions, then prunes tool
                        # tunnels against the final actions itself.
                        prune_tool_tunnels=False,
                        environment=args.environment,
                    ) as preset_config:
                        return agent_config_to_payload(preset_config)
                case AgentConfigPayload() as config:
                    return await _apply_model_replacement(
                        service.session, args.role, config
                    )
                case unreachable:
                    assert_never(unreachable)
    except AgentProviderCredentialsNotFoundError as exc:
        raise_application_error_from_classification(
            agent_provider_credentials_missing(exc)
        )
    except PresetDefaultModelUnavailableError as exc:
        raise_application_error_from_classification(
            agent_default_model_unavailable(exc)
        )
    except (
        TracecatAuthorizationError,
        TracecatNotFoundError,
        TracecatValidationError,
    ) as exc:
        raise_application_error_from_classification(invalid_agent_configuration(exc))


@activity.defn
async def resolve_agent_preset_config_activity(
    args: ResolveAgentPresetConfigActivityInput,
) -> AgentConfigPayload:
    """Pre-patch histories schedule this; it resolves like the new step."""
    return await resolve_agent_config_activity(
        ResolveAgentConfigActivityInput(role=args.role, source=args)
    )


@activity.defn
async def resolve_agent_preset_version_ref_activity(
    args: ResolveAgentPresetVersionRefActivityInput,
) -> AgentPresetVersionRef:
    async with AgentPresetService.with_session(role=args.role) as service:
        version = await service.resolve_agent_preset_version(
            slug=args.preset_slug,
        )
        return AgentPresetVersionRef(
            preset_id=version.preset_id,
            preset_version_id=version.id,
        )


@activity.defn
async def resolve_agents_config_activity(
    args: ResolveAgentsConfigActivityInput,
) -> ResolvedAgentsRuntimeConfig:
    try:
        async with AgentPresetService.with_session(role=args.role) as service:
            # ``False`` is reserved for rebuilding an already-resolved session
            # binding. Fresh executions (including legacy payloads with ``None``)
            # always follow child heads.
            follow_latest_versions = args.follow_latest_versions is not False
            resolved = await resolve_agents_config(
                service,
                agents=args.agents,
                parent_preset_id=args.parent_preset_id,
                parent_slug=args.parent_slug,
                include_runtime_config=True,
                follow_latest_versions=follow_latest_versions,
                environment=args.environment,
            )
            return resolved.to_runtime_config()
    except ValidationError as exc:
        raise_application_error_from_classification(
            agent_preparation_failed(exc, retryable=False)
        )
    except PresetDefaultModelUnavailableError as exc:
        raise_application_error_from_classification(
            agent_default_model_unavailable(exc)
        )
    except (
        TracecatAuthorizationError,
        TracecatNotFoundError,
        TracecatValidationError,
    ) as exc:
        raise_application_error_from_classification(invalid_agent_configuration(exc))


class CustomModelProviderConfigResult(BaseModel):
    model_name: str | None = None
    base_url: str
    passthrough: bool = False


@activity.defn
async def resolve_custom_model_provider_config_activity(
    role: Role | dict[str, object],
    catalog_id: uuid.UUID | None = None,
    use_workspace_credentials: bool = False,  # noqa: ARG001 - signature compatibility
    model_provider: str = CUSTOM_MODEL_PROVIDER_SLUG,
) -> CustomModelProviderConfigResult:
    """Resolve runtime config for an OpenAI-compatible gateway provider.

    Applies to ``custom-model-provider`` and the built-in gateway providers
    (Ollama, vLLM, LiteLLM, OpenRouter). Two paths:

    1. **v2 (preferred).** When ``catalog_id`` is a UUID, verify the catalog
       row belongs to ``model_provider`` and resolve credentials through the
       catalog credential loader. That keeps org/workspace model-access checks
       and provider config decryption centralized.
    2. **Legacy.** When ``catalog_id`` is ``None`` (pre-v2 workflow history
       replay or DSL AI actions that don't carry a catalog_id yet), resolve
       workspace-scoped ``agent-{model_provider}-credentials``.

    ``catalog_id`` remains nullable for legacy no-catalog executions.
    ``use_workspace_credentials`` is retained for activity signature
    compatibility with workflow code that scheduled the third argument before
    the catalog cutover; credential scope is now resolved by catalog id or the
    legacy runtime provider lookup.
    """
    activity.logger.info(
        "Resolving gateway provider config", extra={"provider": model_provider}
    )
    if not is_gateway_provider(model_provider):
        activity.logger.error(
            "Provider does not support passthrough configuration",
            extra={"provider": model_provider},
        )
        raise_application_error_from_classification(invalid_agent_configuration())

    role = role if isinstance(role, Role) else Role.model_validate(role)
    async with AgentManagementService.with_session(role) as svc:
        try:
            creds = await _load_custom_model_provider_creds(
                svc,
                catalog_id=catalog_id,
                model_provider=model_provider,
            )
        except TracecatAuthorizationError as exc:
            raise_application_error_from_classification(
                invalid_agent_configuration(exc)
            )

    if creds is None:
        activity.logger.error(
            "Gateway provider credentials not found",
            extra={"provider": model_provider},
        )
        raise_application_error_from_classification(invalid_agent_configuration())
    runtime = resolve_gateway_provider_config(model_provider, creds)
    if runtime is None or not runtime.base_url:
        activity.logger.error(
            "Gateway provider base URL missing",
            extra={
                "provider": model_provider,
                "has_model_name_override": bool(runtime and runtime.model_name),
                "has_api_key": bool(runtime and runtime.api_key),
            },
        )
        raise_application_error_from_classification(invalid_agent_configuration())
    activity.logger.info(
        "Resolved gateway provider config",
        extra={
            "provider": model_provider,
            "passthrough": runtime.passthrough,
            "has_model_name_override": bool(runtime.model_name),
            "has_api_key": bool(runtime.api_key),
            "has_base_url": True,
        },
    )
    return CustomModelProviderConfigResult(
        base_url=runtime.base_url,
        model_name=runtime.model_name,
        passthrough=runtime.passthrough,
    )


async def _load_custom_model_provider_creds(
    svc: AgentManagementService,
    *,
    catalog_id: uuid.UUID | None,
    model_provider: str = CUSTOM_MODEL_PROVIDER_SLUG,
) -> dict[str, str] | None:
    """Return the dict shape ``_inject_provider_credentials`` expects.

    v2 path: verify ``catalog_id`` points at a row for ``model_provider`` (a
    custom-provider row, or a built-in gateway provider row), then delegate to
    ``get_catalog_credentials`` so model-access checks and credential
    projection stay centralized.

    Legacy path: no catalog id means workspace-scoped provider credentials.
    """
    if catalog_id is None:
        return await svc.get_workspace_provider_credentials(model_provider)

    catalog_row = (
        await svc.session.execute(
            select(AgentCatalog).where(
                AgentCatalog.id == catalog_id,
                sa.or_(
                    AgentCatalog.organization_id.is_(None),
                    AgentCatalog.organization_id == svc.organization_id,
                ),
            )
        )
    ).scalar_one_or_none()
    if catalog_row is None:
        return None
    is_custom_row = (
        model_provider == CUSTOM_MODEL_PROVIDER_SLUG
        and catalog_row.custom_provider_id is not None
    )
    is_builtin_row = (
        is_builtin_gateway_provider(model_provider)
        and catalog_row.model_provider == model_provider
    )
    if not (is_custom_row or is_builtin_row):
        # The caller passed a catalog_id for a different provider. Don't
        # silently fall back to the legacy secret — that'd bind the wrong
        # provider's config to this workflow. Let the activity raise its
        # standard "credentials not found" error instead.
        return None

    return await svc.get_catalog_credentials(catalog_id)
