from __future__ import annotations

import uuid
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
from tracecat.agent.gateway_providers import (
    CUSTOM_MODEL_PROVIDER_SLUG,
    is_gateway_provider,
)
from tracecat.agent.preset.resolver import (
    ResolvedAgentsRuntimeConfig,
    ResolvedSubagentConfig,
    resolve_agents_config,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.provider_key import resolution
from tracecat.agent.provider_key.types import CredentialChecks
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


class _AgentConfigSourceInput(BaseModel):
    role: Role
    source: AgentPresetRef | AgentConfigPayload

    @property
    def preset_run(self) -> bool:
        """The run's config is built from a preset, as ``AgentWorkflowArgs`` chose."""
        return isinstance(self.source, AgentPresetRef)


class ResolveAgentConfigActivityInput(_AgentConfigSourceInput):
    environment: str = Field(default=DEFAULT_SECRETS_ENVIRONMENT)


class PrepareAgentRunActivityInput(_AgentConfigSourceInput):
    session_id: uuid.UUID
    parent_preset_id: uuid.UUID | None = Field(default=None)
    parent_slug: str | None = Field(default=None)
    environment: str = Field(default=DEFAULT_SECRETS_ENVIRONMENT)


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


async def _check_subagent_credentials(
    session: AsyncSession,
    role: Role,
    runtime_config: ResolvedAgentsRuntimeConfig,
    checks: CredentialChecks,
) -> ResolvedAgentsRuntimeConfig:
    """Check each subagent's credentials as the root's are."""
    if not runtime_config.subagents:
        return runtime_config
    updated_subagents: list[ResolvedSubagentConfig] = []
    for subagent in runtime_config.subagents:
        checked, _ = await resolution.check_run_credentials(
            session, role=role, config=subagent.config, preset_run=True, checks=checks
        )
        updated_subagents.append(subagent.model_copy(update={"config": checked}))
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
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
) -> AgentConfigPayload:
    """Resolve the root agent config."""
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
            return agent_config_to_payload(preset_config)
        case AgentConfigPayload() as config:
            return await _apply_model_replacement(service.session, role, config)
        case unreachable:
            assert_never(unreachable)


@activity.defn
async def resolve_agent_config_activity(
    args: ResolveAgentConfigActivityInput,
) -> AgentConfigPayload:
    """Resolve the config a durable run executes, including its model."""
    with activity_error_boundary(_agent_prep_platform_error):
        try:
            async with AgentPresetService.with_session(role=args.role) as service:
                config = await _resolve_root_agent_config(
                    service,
                    role=args.role,
                    source=args.source,
                    environment=args.environment,
                )
                checked, _ = await resolution.check_run_credentials(
                    service.session,
                    role=args.role,
                    config=config,
                    preset_run=args.preset_run,
                    checks=CredentialChecks(),
                )
                return checked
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
                return await _check_subagent_credentials(
                    service.session,
                    args.role,
                    runtime_config,
                    CredentialChecks.covering(
                        s.config for s in runtime_config.subagents
                    ),
                )
        except AgentProviderCredentialsNotFoundError as exc:
            raise_application_error_from_classification(
                agent_provider_credentials_missing(exc)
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
                    root_config, _ = await resolution.check_run_credentials(
                        service.session,
                        role=args.role,
                        config=root_config,
                        preset_run=args.preset_run,
                        checks=CredentialChecks(),
                    )
                    return PrepareAgentRunResult(
                        config=root_config, session=session_result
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
                # One bound key read covers the root and every subagent.
                checks = CredentialChecks.covering(
                    [root_config, *(s.config for s in runtime_config.subagents)]
                )
                root_config, _ = await resolution.check_run_credentials(
                    service.session,
                    role=args.role,
                    config=root_config,
                    preset_run=args.preset_run,
                    checks=checks,
                )
                runtime_config = await _check_subagent_credentials(
                    service.session, args.role, runtime_config, checks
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
    preset_id: uuid.UUID | None = None,
) -> CustomModelProviderConfigResult:
    """Resolve runtime config for an OpenAI-compatible gateway provider.

    Applies to ``custom-model-provider`` and the built-in gateway providers
    (Ollama, vLLM, LiteLLM, OpenRouter). Pre-patch workflow histories schedule
    it. Credentials resolve like every run's, through
    ``resolution.resolve_provider_credentials``, with the catalog row's
    provider winning over ``model_provider``.

    ``use_workspace_credentials`` is retained for activity signature
    compatibility with workflow code that scheduled the third argument before
    the catalog cutover. ``preset_id`` names the subagent preset whose bound
    key is checked first; histories scheduled before it pass none.
    """
    role = role if isinstance(role, Role) else Role.model_validate(role)
    if not is_gateway_provider(model_provider):
        # Only gateway providers have an endpoint to resolve.
        raise_application_error_from_classification(invalid_agent_configuration())
    try:
        async with AgentManagementService.with_session(role) as svc:
            resolved = await resolution.resolve_provider_credentials(
                svc.session,
                role=role,
                provider=model_provider,
                preset_id=preset_id,
                catalog_id=catalog_id,
                checks=CredentialChecks(),
            )
        endpoint = resolution.gateway_endpoint(model_provider, resolved.values)
    except AgentProviderCredentialsNotFoundError as exc:
        raise_application_error_from_classification(
            agent_provider_credentials_missing(exc)
        )
    except (TracecatAuthorizationError, TracecatValidationError) as exc:
        raise_application_error_from_classification(invalid_agent_configuration(exc))
    return CustomModelProviderConfigResult(
        base_url=endpoint.base_url,
        model_name=endpoint.model_name,
        passthrough=endpoint.passthrough,
    )
