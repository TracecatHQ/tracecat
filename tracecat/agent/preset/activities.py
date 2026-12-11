from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import NoReturn, assert_never

from pydantic import BaseModel, Field, ValidationError, model_validator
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
from tracecat.agent.gateway_credentials import provider_credentials_role
from tracecat.agent.gateway_providers import (
    CUSTOM_MODEL_PROVIDER_SLUG,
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
    # The preset whose bound provider key the run uses; payloads drop it.
    preset_id: uuid.UUID | None = Field(default=None)


class PrepareAgentRunActivityInput(BaseModel):
    role: Role
    source: AgentPresetRef | AgentConfigPayload
    session_id: uuid.UUID
    parent_preset_id: uuid.UUID | None = None
    parent_slug: str | None = None
    environment: str = DEFAULT_SECRETS_ENVIRONMENT
    # The preset whose bound provider key the run uses; payloads drop it.
    preset_id: uuid.UUID | None = Field(default=None)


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


@dataclass(frozen=True, slots=True)
class ProviderRuntimeConfig:
    """A config's checked provider credentials, as its run uses them."""

    catalog_id: uuid.UUID | None
    """The catalog row the run keeps."""
    endpoint: CustomModelProviderConfigResult | None
    """A gateway provider's endpoint; None for other providers."""


def _apply_provider_runtime_config(
    config: AgentConfigPayload, resolved: ProviderRuntimeConfig
) -> AgentConfigPayload:
    updates: dict[str, object] = {"catalog_id": resolved.catalog_id}
    if (endpoint := resolved.endpoint) is not None:
        updates["base_url"] = endpoint.base_url
        updates["passthrough"] = endpoint.passthrough
        if endpoint.model_name:
            updates["model_name"] = endpoint.model_name
    return config.model_copy(update=updates)


async def resolve_provider_runtime_config(
    session: AsyncSession,
    role: Role,
    *,
    catalog_id: uuid.UUID | None,
    model_provider: str,
    preset_id: uuid.UUID | None,
    from_preset: bool = False,
) -> ProviderRuntimeConfig:
    """Check a config's provider credentials and resolve a gateway provider's endpoint.

    Resolves as the run's LLM requests will, with the gateway's credential scopes.

    Args:
        from_preset: The config is a preset's, so a catalog preset missing its
            credentials resolves without its catalog row, and its credentials
            are checked as ``AgentManagementService.with_preset_config`` does.
    """
    svc = AgentManagementService(
        session,
        role=provider_credentials_role(
            workspace_id=role.workspace_id, organization_id=role.organization_id
        ),
    )
    try:
        if from_preset:
            resolved, catalog_id = await svc.resolve_preset_provider_credentials(
                model_provider,
                preset_id=preset_id,
                catalog_id=catalog_id,
            )
        else:
            resolved = await svc.resolve_provider_credentials(
                model_provider,
                preset_id=preset_id,
                catalog_id=catalog_id,
                augment_for_runtime=False,
            )
    except AgentProviderCredentialsNotFoundError as exc:
        raise_application_error_from_classification(
            agent_provider_credentials_missing(exc)
        )
    except (TracecatAuthorizationError, TracecatValidationError) as exc:
        raise_application_error_from_classification(invalid_agent_configuration(exc))

    if not is_gateway_provider(model_provider):
        return ProviderRuntimeConfig(catalog_id=catalog_id, endpoint=None)
    runtime = resolve_gateway_provider_config(model_provider, resolved.values)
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
    return ProviderRuntimeConfig(
        catalog_id=catalog_id,
        endpoint=CustomModelProviderConfigResult(
            base_url=runtime.base_url,
            model_name=runtime.model_name,
            passthrough=runtime.passthrough,
        ),
    )


async def _resolve_subagent_providers(
    session: AsyncSession,
    role: Role,
    runtime_config: ResolvedAgentsRuntimeConfig,
) -> ResolvedAgentsRuntimeConfig:
    """Set gateway provider subagents' endpoints; other subagents resolve when called.

    Raises:
        ApplicationError: A gateway provider subagent's credentials do not resolve.
    """
    resolved_by_key: dict[
        tuple[str, uuid.UUID | None, uuid.UUID], ProviderRuntimeConfig
    ] = {}
    updated_subagents: list[ResolvedSubagentConfig] = []
    for subagent in runtime_config.subagents:
        cfg = subagent.config
        if not is_gateway_provider(cfg.model_provider):
            updated_subagents.append(subagent)
            continue
        # A subagent resolves its own preset's provider key, not the parent's.
        key = (cfg.model_provider, cfg.catalog_id, subagent.binding.preset_id)
        if key not in resolved_by_key:
            resolved_by_key[key] = await resolve_provider_runtime_config(
                session,
                role,
                catalog_id=cfg.catalog_id,
                model_provider=cfg.model_provider,
                preset_id=subagent.binding.preset_id,
            )
        updated_subagents.append(
            subagent.model_copy(
                update={
                    "config": _apply_provider_runtime_config(cfg, resolved_by_key[key])
                }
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
    service: AgentPresetService,
    *,
    role: Role,
    source: AgentPresetRef | AgentConfigPayload,
    preset_id: uuid.UUID | None,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> AgentConfigPayload:
    """Resolve the root agent config and check its provider credentials."""
    match source:
        case AgentPresetRef() as preset:
            # Preset resolution moves a retired model before credential checks.
            preset_config = await service.resolve_agent_preset_config(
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
            )
            payload = agent_config_to_payload(preset_config)
            # Older histories name the preset by slug only.
            if preset_id is None:
                preset_id = preset_config.preset_id
        case AgentConfigPayload() as config:
            payload = await _apply_model_replacement(service.session, role, config)
        case unreachable:
            assert_never(unreachable)
    resolved = await resolve_provider_runtime_config(
        service.session,
        role,
        catalog_id=payload.catalog_id,
        model_provider=payload.model_provider,
        # The token carries this same preset id, so both resolve one key.
        preset_id=preset_id,
        from_preset=isinstance(source, AgentPresetRef),
    )
    return _apply_provider_runtime_config(payload, resolved)


@activity.defn
async def resolve_agent_config_activity(
    args: ResolveAgentConfigActivityInput,
) -> AgentConfigPayload:
    """Resolve the config a durable run executes, including its model."""
    with activity_error_boundary(_agent_prep_platform_error):
        try:
            async with AgentPresetService.with_session(role=args.role) as service:
                return await _resolve_root_agent_config(
                    service,
                    role=args.role,
                    source=args.source,
                    preset_id=args.preset_id,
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
        ResolveAgentConfigActivityInput(
            role=args.role, source=args, preset_id=args.preset_id
        )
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
                return await _resolve_subagent_providers(
                    service.session, args.role, runtime_config
                )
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
            async with AgentPresetService.with_session(role=args.role) as service:
                root_config = await _resolve_root_agent_config(
                    service,
                    role=args.role,
                    source=args.source,
                    preset_id=args.preset_id,
                    environment=args.environment,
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

                resolved = await resolve_agents_config(
                    service,
                    agents=effective_agents,
                    parent_preset_id=args.parent_preset_id,
                    parent_slug=args.parent_slug,
                    include_runtime_config=True,
                    follow_latest_versions=follow_latest_versions,
                    environment=args.environment,
                )
                with activity_error_boundary(_agent_prep_compute_error):
                    runtime_config = resolved.to_runtime_config()
                runtime_config = await _resolve_subagent_providers(
                    service.session, args.role, runtime_config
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
    (Ollama, vLLM, LiteLLM, OpenRouter). Pre-patch workflow histories schedule
    it. With a ``catalog_id``, the catalog row must belong to
    ``model_provider``; credentials then resolve like every run's, through
    ``resolve_provider_runtime_config``.

    ``use_workspace_credentials`` is retained for activity signature
    compatibility with workflow code that scheduled the third argument before
    the catalog cutover.
    """
    role = role if isinstance(role, Role) else Role.model_validate(role)
    async with AgentManagementService.with_session(role) as svc:
        resolved = await resolve_provider_runtime_config(
            svc.session,
            role,
            catalog_id=catalog_id,
            model_provider=model_provider,
            preset_id=None,
        )
    if resolved.endpoint is None:
        # Only gateway providers have an endpoint to resolve.
        raise_application_error_from_classification(invalid_agent_configuration())
    return resolved.endpoint
