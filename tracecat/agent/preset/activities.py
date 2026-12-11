from __future__ import annotations

import uuid
from typing import NoReturn, assert_never

import sqlalchemy as sa
from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity
from tracecat_ee.secrets.errors import SecretResolutionError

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
    ResolvedSubagentConfig,
    resolve_agents_config,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.service import AgentManagementService
from tracecat.agent.session.activities import (
    LoadSessionResult,
    load_session_metadata,
)
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.subagents import AgentSubagentsConfig, ResolvedAgentsConfig
from tracecat.agent.workflow_config import agent_config_to_payload
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.types import Role
from tracecat.db.models import AgentCatalog
from tracecat.exceptions import (
    AgentProviderCredentialsNotFoundError,
    EntitlementRequired,
    PresetDefaultModelUnavailableError,
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
)
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.enums import (
    SecretResolutionRetryClass,
    classify_secret_resolution_retry,
)
from tracecat.temporal.errors import (
    activity_error_boundary,
    raise_application_error_from_classification,
    raise_wrapped_application_error,
)

# Cap for ambiguous secret-store transport/child failures (e.g., connection
# refused/timeout, child non-zero exit/panic) under uncapped prep retry
# policies. Rides out brief transient glitches (~15s total backoff at 1s->30s)
# without looping forever on a broken firewall or crashing binary.
MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS = 5


def _current_activity_attempt() -> int:
    """Return the current Temporal activity attempt, or 1 outside an activity."""
    return activity.info().attempt if activity.in_activity() else 1


def _raise_secret_resolution_error(exc: SecretResolutionError) -> NoReturn:
    """Classify external secret resolution errors by code and vendor code."""
    retry_class = classify_secret_resolution_retry(exc.code, exc.vendor_code)
    match retry_class:
        case SecretResolutionRetryClass.USER_PERMANENT:
            raise_application_error_from_classification(
                invalid_agent_configuration(exc)
            )
        case SecretResolutionRetryClass.PLATFORM_PERMANENT:
            raise_application_error_from_classification(
                agent_preparation_failed(exc, retryable=False)
            )
        case SecretResolutionRetryClass.BOUNDED_TRANSIENT:
            attempt = _current_activity_attempt()
            if attempt >= MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS:
                activity.logger.warning(
                    "Bounded secret resolution retry cap reached",
                    extra={
                        "error_code": exc.code.value,
                        "vendor_code": exc.vendor_code,
                        "attempt": attempt,
                    },
                )
                raise_application_error_from_classification(
                    agent_preparation_failed(exc, retryable=False)
                )
            raise_application_error_from_classification(
                agent_preparation_failed(exc, retryable=True)
            )
        case SecretResolutionRetryClass.TRANSIENT:
            raise_application_error_from_classification(
                agent_preparation_failed(exc, retryable=True)
            )
        case unreachable:
            assert_never(unreachable)


def _agent_prep_platform_error(error: Exception) -> RuntimeErrorClassification:
    """Classify unexpected platform I/O failures during agent prep as retryable."""
    return agent_preparation_failed(error, retryable=True)


def _agent_prep_compute_error(error: Exception) -> RuntimeErrorClassification:
    """Classify deterministic in-memory conversion failures during prep as non-retryable."""
    return agent_preparation_failed(error, retryable=False)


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


class PrepareAgentRunActivityInput(BaseModel):
    role: Role
    source: AgentPresetRef | AgentConfigPayload
    session_id: uuid.UUID
    parent_preset_id: uuid.UUID | None = None
    parent_slug: str | None = None
    environment: str = DEFAULT_SECRETS_ENVIRONMENT


class PrepareAgentRunResult(BaseModel):
    config: AgentConfigPayload
    session: LoadSessionResult
    agents: ResolvedAgentsRuntimeConfig = Field(
        default_factory=ResolvedAgentsRuntimeConfig
    )


class CustomModelProviderConfigResult(BaseModel):
    model_name: str | None = None
    base_url: str
    passthrough: bool = False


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


def _apply_gateway_provider_to_payload(
    config: AgentConfigPayload,
    resolved: CustomModelProviderConfigResult,
) -> AgentConfigPayload:
    updates: dict[str, object] = {
        "base_url": resolved.base_url,
        "passthrough": resolved.passthrough,
    }
    if resolved.model_name:
        updates["model_name"] = resolved.model_name
    return config.model_copy(update=updates)


async def _resolve_gateway_provider_runtime_config(
    svc: AgentManagementService,
    *,
    catalog_id: uuid.UUID | None,
    model_provider: str,
) -> CustomModelProviderConfigResult:
    """Resolve gateway provider base URL, passthrough, and model override on an open service."""
    activity.logger.info(
        "Resolving gateway provider config", extra={"provider": model_provider}
    )
    if not is_gateway_provider(model_provider):
        activity.logger.error(
            "Provider does not support passthrough configuration",
            extra={"provider": model_provider},
        )
        raise_application_error_from_classification(invalid_agent_configuration())

    try:
        creds = await _load_custom_model_provider_creds(
            svc,
            catalog_id=catalog_id,
            model_provider=model_provider,
        )
    except TracecatAuthorizationError as exc:
        raise_application_error_from_classification(invalid_agent_configuration(exc))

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


async def _apply_gateway_provider_configs_to_subagents(
    svc: AgentManagementService,
    runtime_config: ResolvedAgentsRuntimeConfig,
    *,
    resolved_by_key: dict[tuple[str, uuid.UUID | None], CustomModelProviderConfigResult]
    | None = None,
) -> ResolvedAgentsRuntimeConfig:
    """Populate gateway provider runtime settings for subagents, deduplicated per key."""
    if not any(
        is_gateway_provider(subagent.config.model_provider)
        for subagent in runtime_config.subagents
    ):
        return runtime_config

    cache = resolved_by_key if resolved_by_key is not None else {}
    updated_subagents: list[ResolvedSubagentConfig] = []
    for subagent in runtime_config.subagents:
        cfg = subagent.config
        if not is_gateway_provider(cfg.model_provider):
            updated_subagents.append(subagent)
            continue
        key = (cfg.model_provider, cfg.catalog_id)
        resolved = cache.get(key)
        if resolved is None:
            resolved = await _resolve_gateway_provider_runtime_config(
                svc,
                catalog_id=cfg.catalog_id,
                model_provider=cfg.model_provider,
            )
            cache[key] = resolved
        updated_subagents.append(
            subagent.model_copy(
                update={"config": _apply_gateway_provider_to_payload(cfg, resolved)}
            )
        )
    return runtime_config.model_copy(update={"subagents": updated_subagents})


def _preserved_agents_binding(
    load_result: LoadSessionResult,
) -> ResolvedAgentsConfig | None:
    if not load_result.found:
        return None
    if load_result.agents_binding is not None:
        return load_result.agents_binding
    if load_result.has_resume_state:
        return ResolvedAgentsConfig()
    return None


async def _resolve_root_agent_config(
    service: AgentManagementService,
    *,
    role: Role,
    source: AgentPresetRef | AgentConfigPayload,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    gateway_cache: dict[tuple[str, uuid.UUID | None], CustomModelProviderConfigResult]
    | None = None,
) -> AgentConfigPayload:
    """Resolve root agent config (preset or inline + gateway) on an open service."""
    match source:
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
                environment=environment,
                # DurableAgentWorkflow resolves subagents immediately
                # after this step; avoid repeating child policy checks.
                resolve_subagents=False,
            ) as preset_config:
                payload = agent_config_to_payload(preset_config)
        case AgentConfigPayload() as config:
            payload = await _apply_model_replacement(service.session, role, config)
        case unreachable:
            assert_never(unreachable)

    if is_gateway_provider(payload.model_provider):
        key = (payload.model_provider, payload.catalog_id)
        resolved = gateway_cache.get(key) if gateway_cache is not None else None
        if resolved is None:
            resolved = await _resolve_gateway_provider_runtime_config(
                service,
                catalog_id=payload.catalog_id,
                model_provider=payload.model_provider,
            )
            if gateway_cache is not None:
                gateway_cache[key] = resolved
        payload = _apply_gateway_provider_to_payload(payload, resolved)
    return payload


@activity.defn
async def resolve_agent_config_activity(
    args: ResolveAgentConfigActivityInput,
) -> AgentConfigPayload:
    """Resolve the config a durable run executes, including its model."""
    with activity_error_boundary(_agent_prep_platform_error):
        try:
            async with AgentManagementService.with_session(role=args.role) as service:
                return await _resolve_root_agent_config(
                    service,
                    role=args.role,
                    source=args.source,
                    environment=args.environment,
                )
        except AgentProviderCredentialsNotFoundError as exc:
            raise_application_error_from_classification(
                agent_provider_credentials_missing(exc)
            )
        except PresetDefaultModelUnavailableError as exc:
            raise_application_error_from_classification(
                agent_default_model_unavailable(exc)
            )
        except ValidationError as exc:
            raise_wrapped_application_error(
                exc,
                fallback_classification=agent_preparation_failed(exc, retryable=False),
                include_implicit_context=False,
            )
        except SecretResolutionError as exc:
            _raise_secret_resolution_error(exc)
        except (
            EntitlementRequired,
            TracecatAuthorizationError,
            TracecatNotFoundError,
            TracecatValidationError,
        ) as exc:
            raise_application_error_from_classification(
                invalid_agent_configuration(exc)
            )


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
    with activity_error_boundary(_agent_prep_platform_error):
        try:
            async with AgentPresetService.with_session(role=args.role) as service:
                version = await service.resolve_agent_preset_version(
                    slug=args.preset_slug,
                )
                return AgentPresetVersionRef(
                    preset_id=version.preset_id,
                    preset_version_id=version.id,
                )
        except ValidationError as exc:
            raise_wrapped_application_error(
                exc,
                fallback_classification=agent_preparation_failed(exc, retryable=False),
                include_implicit_context=False,
            )
        except TracecatNotFoundError as exc:
            slug = (
                args.preset_slug
                if len(args.preset_slug) <= 100
                else f"{args.preset_slug[:97]}..."
            )
            raise_application_error_from_classification(
                RuntimeErrorClassification.user(
                    kind=RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
                    message=f"Agent preset '{slug}' not found",
                    retry_disposition=RetryDisposition.NON_RETRYABLE,
                    cause=exc,
                )
            )
        except (TracecatAuthorizationError, TracecatValidationError) as exc:
            raise_application_error_from_classification(
                invalid_agent_configuration(exc)
            )


@activity.defn
async def resolve_agents_config_activity(
    args: ResolveAgentsConfigActivityInput,
) -> ResolvedAgentsRuntimeConfig:
    with activity_error_boundary(_agent_prep_platform_error):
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
                with activity_error_boundary(_agent_prep_compute_error):
                    runtime_config = resolved.to_runtime_config()
                if any(
                    is_gateway_provider(subagent.config.model_provider)
                    for subagent in runtime_config.subagents
                ):
                    mgmt_service = AgentManagementService(
                        service.session, role=args.role
                    )
                    runtime_config = await _apply_gateway_provider_configs_to_subagents(
                        mgmt_service, runtime_config
                    )
                return runtime_config
        except ValidationError as exc:
            raise_wrapped_application_error(
                exc,
                fallback_classification=agent_preparation_failed(exc, retryable=False),
                include_implicit_context=False,
            )
        except PresetDefaultModelUnavailableError as exc:
            raise_application_error_from_classification(
                agent_default_model_unavailable(exc)
            )
        except SecretResolutionError as exc:
            _raise_secret_resolution_error(exc)
        except (
            EntitlementRequired,
            TracecatAuthorizationError,
            TracecatNotFoundError,
            TracecatValidationError,
        ) as exc:
            raise_application_error_from_classification(
                invalid_agent_configuration(exc)
            )


@activity.defn
async def prepare_agent_run_activity(
    args: PrepareAgentRunActivityInput,
) -> PrepareAgentRunResult:
    """Resolve root config, load session metadata, and resolve subagents in one DB session."""
    with activity_error_boundary(_agent_prep_platform_error):
        try:
            async with AgentManagementService.with_session(role=args.role) as service:
                gateway_cache: dict[
                    tuple[str, uuid.UUID | None], CustomModelProviderConfigResult
                ] = {}
                root_config = await _resolve_root_agent_config(
                    service,
                    role=args.role,
                    source=args.source,
                    environment=args.environment,
                    gateway_cache=gateway_cache,
                )

                session_service = AgentSessionService(service.session, role=args.role)
                session_result = await load_session_metadata(
                    session_service, args.session_id
                )
                if (
                    preserved_binding := _preserved_agents_binding(session_result)
                ) is not None:
                    effective_agents = AgentSubagentsConfig.model_validate(
                        preserved_binding.model_dump(mode="json")
                    )
                    follow_latest_versions = False
                else:
                    effective_agents = root_config.agents
                    follow_latest_versions = True

                if not effective_agents.subagents:
                    return PrepareAgentRunResult(
                        config=root_config,
                        session=session_result,
                    )

                preset_service = AgentPresetService(
                    session=service.session, role=args.role
                )
                resolved = await resolve_agents_config(
                    preset_service,
                    agents=effective_agents,
                    parent_preset_id=args.parent_preset_id,
                    parent_slug=args.parent_slug,
                    include_runtime_config=True,
                    follow_latest_versions=follow_latest_versions,
                    environment=args.environment,
                )
                with activity_error_boundary(_agent_prep_compute_error):
                    runtime_config = resolved.to_runtime_config()
                runtime_config = await _apply_gateway_provider_configs_to_subagents(
                    service,
                    runtime_config,
                    resolved_by_key=gateway_cache,
                )
                return PrepareAgentRunResult(
                    config=root_config,
                    session=session_result,
                    agents=runtime_config,
                )
        except AgentProviderCredentialsNotFoundError as exc:
            raise_application_error_from_classification(
                agent_provider_credentials_missing(exc)
            )
        except PresetDefaultModelUnavailableError as exc:
            raise_application_error_from_classification(
                agent_default_model_unavailable(exc)
            )
        except ValidationError as exc:
            raise_wrapped_application_error(
                exc,
                fallback_classification=agent_preparation_failed(exc, retryable=False),
                include_implicit_context=False,
            )
        except SecretResolutionError as exc:
            _raise_secret_resolution_error(exc)
        except (
            EntitlementRequired,
            TracecatAuthorizationError,
            TracecatNotFoundError,
            TracecatValidationError,
        ) as exc:
            raise_application_error_from_classification(
                invalid_agent_configuration(exc)
            )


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
    role = role if isinstance(role, Role) else Role.model_validate(role)
    async with AgentManagementService.with_session(role) as svc:
        return await _resolve_gateway_provider_runtime_config(
            svc,
            catalog_id=catalog_id,
            model_provider=model_provider,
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
