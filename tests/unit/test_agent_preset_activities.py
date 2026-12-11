from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError, ProgrammingError
from temporalio.api.failure.v1 import Failure
from temporalio.exceptions import ActivityError, ApplicationError
from tracecat_ee.agent.workflows.durable import _agent_activity_classification
from tracecat_ee.secrets.errors import SecretResolutionError

from tracecat.agent import gateway_credentials
from tracecat.agent.backends import registry
from tracecat.agent.backends.default import DefaultBackend
from tracecat.agent.catalog.service import AgentCatalogService
from tracecat.agent.catalog.types import ModelReplacement
from tracecat.agent.preset.activities import (
    MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS,
    AgentPresetRef,
    PrepareAgentRunActivityInput,
    ResolveAgentConfigActivityInput,
    ResolveAgentPresetConfigActivityInput,
    ResolveAgentPresetVersionRefActivityInput,
    ResolveAgentsConfigActivityInput,
    prepare_agent_run_activity,
    resolve_agent_config_activity,
    resolve_agent_preset_config_activity,
    resolve_agent_preset_version_ref_activity,
    resolve_agents_config_activity,
    resolve_custom_model_provider_config_activity,
)
from tracecat.agent.preset.resolver import (
    AgentPresetResolutionService,
    ResolvedAgentsConfigResult,
    ResolvedAgentsRuntimeConfig,
    ResolvedSubagentConfig,
    ResolvedSubagentResolution,
    resolve_agents_config,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.service import AgentManagementService
from tracecat.agent.session.activities import LoadSessionResult
from tracecat.agent.subagents import (
    AgentSubagentsConfig,
    ResolvedAgentsConfig,
    ResolvedAttachedSubagentRef,
)
from tracecat.agent.types import AgentConfig
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.types import Role
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.error_policy import (
    adapt_error_handler_details,
    build_terminal_application_error,
)
from tracecat.dsl.types import ActionErrorInfo, TaskExceptionInfo
from tracecat.exceptions import (
    AgentProviderCredentialsNotFoundError,
    EntitlementRequired,
    PresetDefaultModelUnavailableError,
    ScopeDeniedError,
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.observability.types import PlatformErrorCapture
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.secrets.enums import SecretResolutionErrorCode
from tracecat.temporal.errors import (
    ErrorTransportDetail,
    extract_error_capture,
    extract_error_classification,
    parse_classified_error_payload,
)


def _role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )


def _patch_provider_credentials(
    monkeypatch: pytest.MonkeyPatch, resolve: AsyncMock | None = None
) -> AsyncMock:
    """Stub credential resolution with a mock returning values; presets keep their row."""
    resolve = resolve or AsyncMock(return_value={"OPENAI_API_KEY": "synthetic"})

    async def method(_self: object, *args: Any, **kwargs: Any) -> Any:
        return ResolvedProviderCredentials(
            source=ProviderCredentialSource.WORKSPACE_SECRET,
            values=await resolve(*args, **kwargs),
        )

    async def preset_method(_self: object, *args: Any, **kwargs: Any) -> Any:
        return await method(_self, *args, **kwargs), kwargs["catalog_id"]

    monkeypatch.setattr(AgentManagementService, "resolve_provider_credentials", method)
    monkeypatch.setattr(
        AgentManagementService, "resolve_preset_provider_credentials", preset_method
    )
    return resolve


def _patch_preset_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session: object = None,
    resolve_agent_preset_config: AsyncMock | None = None,
) -> SimpleNamespace:
    service = SimpleNamespace(
        session=session,
        resolve_agent_preset_config=resolve_agent_preset_config or AsyncMock(),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(service),
    )
    return service


def _resolved_for(
    resolve: AsyncMock,
) -> list[tuple[str, uuid.UUID | None, uuid.UUID | None]]:
    """The provider, preset and catalog row each credential check resolved."""
    return [
        (call.args[0], call.kwargs["preset_id"], call.kwargs.get("catalog_id"))
        for call in resolve.await_args_list
    ]


class _AsyncContext:
    def __init__(self, value: object) -> None:
        self._value = value

    async def __aenter__(self) -> object:
        return self._value

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _FailingAsyncContext:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def __aenter__(self) -> None:
        raise self._error

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


@pytest.fixture(scope="session")
def minio_server() -> Iterator[None]:
    yield


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    yield


@pytest.fixture(scope="session", autouse=True)
def default_org() -> Iterator[None]:
    """Storage is stubbed throughout this activity unit-test module."""
    yield


@pytest.fixture(autouse=True)
def clean_redis_db() -> Iterator[None]:
    """These activity unit tests do not use Redis."""
    yield


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        TracecatNotFoundError("Agent preset not found"),
        TracecatValidationError("Preset version does not belong to preset"),
        ScopeDeniedError(required_scopes=["agent:read"], missing_scopes=["agent:read"]),
        TracecatAuthorizationError("Synthetic model access denial"),
    ],
)
async def test_resolve_agent_preset_config_classifies_user_input_errors(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    _patch_preset_service(
        monkeypatch, resolve_agent_preset_config=AsyncMock(side_effect=error)
    )
    role = _role()

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agent_preset_config_activity(
            ResolveAgentPresetConfigActivityInput(
                role=role,
                preset_slug="missing-preset",
            )
        )

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert exc_info.value.non_retryable is True


@pytest.mark.anyio
async def test_resolve_agent_preset_config_classifies_missing_provider_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing provider credentials are the org's to fix and never retried."""
    message = (
        "No credentials found for provider 'example'. "
        "An organization admin can add them in organization settings under "
        "Agent > Configuration."
    )
    _patch_preset_service(
        monkeypatch,
        resolve_agent_preset_config=AsyncMock(
            return_value=AgentConfig(model_name="m", model_provider="example")
        ),
    )
    _patch_provider_credentials(
        monkeypatch,
        AsyncMock(side_effect=AgentProviderCredentialsNotFoundError(message)),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agent_preset_config_activity(
            ResolveAgentPresetConfigActivityInput(
                role=_role(),
                preset_slug="example-preset",
            )
        )

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_PROVIDER_CREDENTIALS_MISSING
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.message == message
    assert exc_info.value.non_retryable is True
    assert exc_info.value.message == message


@pytest.mark.anyio
async def test_resolve_agent_preset_config_activity_preserves_default_model_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = (
        "This agent uses the workspace default model, but your organization "
        "has no default model set. Choose a default model in organization "
        "agent settings."
    )
    _patch_preset_service(
        monkeypatch,
        resolve_agent_preset_config=AsyncMock(
            side_effect=PresetDefaultModelUnavailableError(
                message, detail={"code": "default_model_not_set"}
            )
        ),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agent_preset_config_activity(
            ResolveAgentPresetConfigActivityInput(
                role=_role(),
                preset_slug="tc-identity-agent",
            )
        )

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.message == message
    assert exc_info.value.non_retryable is True
    assert exc_info.value.message == message


@pytest.mark.anyio
async def test_legacy_slug_only_preset_resolution_checks_the_preset_bound_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Older histories name the preset by slug only; the check still uses its key."""
    preset_id = uuid.uuid4()
    _patch_preset_service(
        monkeypatch,
        resolve_agent_preset_config=AsyncMock(
            return_value=AgentConfig(
                model_name="gpt-4o", model_provider="openai", preset_id=preset_id
            )
        ),
    )
    resolve = _patch_provider_credentials(monkeypatch)

    await resolve_agent_preset_config_activity(
        ResolveAgentPresetConfigActivityInput(role=_role(), preset_slug="triage")
    )

    assert _resolved_for(resolve) == [("openai", preset_id, None)]


@pytest.mark.anyio
async def test_resolve_agent_preset_config_keeps_whole_tool_tunnel_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The workflow may override actions before pruning tool tunnels, so the
    root preset config arrives with the version's whole map."""
    calls: list[dict[str, Any]] = []
    config = AgentConfig(model_name="claude", model_provider="anthropic")

    async def resolve_agent_preset_config(**kwargs: Any) -> AgentConfig:
        calls.append(kwargs)
        return config

    _patch_preset_service(
        monkeypatch,
        resolve_agent_preset_config=AsyncMock(side_effect=resolve_agent_preset_config),
    )
    _patch_provider_credentials(
        monkeypatch, AsyncMock(return_value={"ANTHROPIC_API_KEY": "synthetic"})
    )

    await resolve_agent_preset_config_activity(
        ResolveAgentPresetConfigActivityInput(role=_role(), preset_slug="triage")
    )

    assert [call["prune_tool_tunnels"] for call in calls] == [False]


@pytest.mark.anyio
@pytest.mark.parametrize("subagents", [False, True])
@pytest.mark.parametrize(
    "error",
    [
        ScopeDeniedError(required_scopes=["agent:read"], missing_scopes=["agent:read"]),
        TracecatAuthorizationError("Synthetic private resource"),
        ConnectionError("Synthetic database unavailable"),
    ],
)
async def test_preparation_boundary_distinguishes_denials_from_platform_errors(
    monkeypatch: pytest.MonkeyPatch,
    subagents: bool,
    error: Exception,
) -> None:
    role = _role()
    monkeypatch.setattr(
        AgentPresetService, "with_session", lambda **_: _FailingAsyncContext(error)
    )
    with pytest.raises(Exception) as raised:
        if subagents:
            await resolve_agents_config_activity(
                ResolveAgentsConfigActivityInput(role=role)
            )
        else:
            await resolve_agent_preset_config_activity(
                ResolveAgentPresetConfigActivityInput(
                    role=role, preset_slug="test-agent"
                )
            )

    failure = Failure()
    converter = get_data_converter()
    await converter.encode_failure(raised.value, failure)
    restored = await converter.decode_failure(failure)
    activity_error = ActivityError(
        "Activity failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="test-worker",
        activity_type="test-preparation",
        activity_id="test-activity",
        retry_state=None,
    )
    activity_error.__cause__ = restored
    classification = _agent_activity_classification(activity_error)
    if isinstance(error, TracecatAuthorizationError):
        assert isinstance(restored, ApplicationError)
        assert restored.non_retryable
        assert classification.owner is RuntimeErrorOwner.USER
        assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        assert str(error).encode() not in failure.SerializeToString()
    else:
        assert isinstance(restored, ApplicationError)
        assert not restored.non_retryable
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
        assert classification.retry_disposition is RetryDisposition.RETRYABLE
        assert classification.cause_type == type(error).__name__
        assert str(error).encode() not in failure.SerializeToString()


def test_resolve_agents_config_result_derives_session_binding() -> None:
    binding = ResolvedAttachedSubagentRef(
        preset="analyst",
        preset_version=3,
        name=None,
        description=None,
        max_turns=5,
        preset_id=uuid.uuid4(),
        preset_version_id=uuid.uuid4(),
    )
    result = ResolvedAgentsRuntimeConfig(
        subagents=[
            ResolvedSubagentConfig(
                binding=binding,
                description="Runtime fallback description",
                prompt="Subagent prompt",
                config=AgentConfigPayload(
                    model_name="gpt-4o-mini",
                    model_provider="openai",
                    retries=3,
                ),
            )
        ],
    )

    assert result.subagents[0].alias == "analyst"
    assert result.subagents[0].max_turns == 5
    agents_binding = result.to_agents_binding()
    assert agents_binding.subagents == [binding]


@pytest.mark.anyio
async def test_resolve_preset_subagent_allows_no_attached_children() -> None:
    role = _role()
    service = AgentPresetService(cast(Any, SimpleNamespace()), role)
    preset_id = uuid.uuid4()
    preset_version_id = uuid.uuid4()
    version = SimpleNamespace(
        id=preset_version_id,
        preset_id=preset_id,
        version=8,
        agents={"subagents": []},
        tool_approvals={},
    )
    service.resolve_agent_preset_version = AsyncMock(return_value=version)
    service.resolve_preset_tool_policy = AsyncMock(
        return_value=SimpleNamespace(tool_approvals=version.tool_approvals)
    )
    service._lock_active_subagent_presets = AsyncMock()  # type: ignore[method-assign]

    result = await service._resolve_preset_subagent_configs(
        AgentSubagentsConfig(
            subagents=[
                ResolvedAttachedSubagentRef(
                    preset="old-analyst-slug",
                    preset_version=2,
                    name="analyst",
                    description=None,
                    max_turns=3,
                    preset_id=preset_id,
                    preset_version_id=preset_version_id,
                )
            ],
        ),
        parent_preset_id=uuid.uuid4(),
        parent_slug="parent",
    )

    service.resolve_agent_preset_version.assert_awaited_once_with(
        preset_id=preset_id,
        include_deleted=True,
    )
    assert result["subagents"][0]["preset_version_id"] == str(preset_version_id)
    assert result["subagents"][0]["preset_version"] == 8


@pytest.mark.anyio
async def test_resolve_agents_config_follows_current_preset_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preset_id = uuid.uuid4()
    attached_version_id = uuid.uuid4()
    current_version_id = uuid.uuid4()
    version = SimpleNamespace(
        id=current_version_id,
        preset_id=preset_id,
        version=4,
        agents={},
        tool_approvals={},
    )
    service = SimpleNamespace(
        session=None,
        resolve_agent_preset_version=AsyncMock(return_value=version),
        resolve_preset_tool_policy=AsyncMock(
            return_value=SimpleNamespace(tool_approvals=version.tool_approvals)
        ),
        get_preset=AsyncMock(return_value=SimpleNamespace(description="Child preset")),
        resolve_agent_preset_config=AsyncMock(
            return_value=AgentConfig(
                model_name="gpt-4o-mini",
                model_provider="openai",
                retries=3,
            )
        ),
    )
    role = _role()

    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(service),
    )
    _patch_provider_credentials(monkeypatch)

    result = await resolve_agents_config_activity(
        ResolveAgentsConfigActivityInput(
            role=role,
            agents=AgentSubagentsConfig(
                subagents=[
                    ResolvedAttachedSubagentRef(
                        preset="old-analyst-slug",
                        preset_version=2,
                        name="analyst",
                        description=None,
                        max_turns=None,
                        preset_id=preset_id,
                        preset_version_id=attached_version_id,
                    )
                ],
            ),
        )
    )

    service.resolve_agent_preset_version.assert_awaited_once_with(
        preset_id=preset_id,
        include_deleted=True,
    )
    service.resolve_agent_preset_config.assert_awaited_once_with(
        preset_version_id=current_version_id,
        resolve_dependencies_from_heads=True,
        include_deleted=True,
        environment="default",
    )
    assert result.subagents[0].binding.preset_version_id == current_version_id
    assert result.subagents[0].binding.preset_version == 4


@pytest.mark.anyio
async def test_resolve_agent_config_activity_moves_inline_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _role()
    retired_catalog_id = uuid.uuid4()
    replacement = ModelReplacement(
        model_provider="anthropic",
        model_name="claude-opus-4-8",
        catalog_id=uuid.uuid4(),
    )
    resolve = AsyncMock(return_value=replacement)
    monkeypatch.setattr(AgentCatalogService, "resolve_model_replacement", resolve)
    _patch_preset_service(monkeypatch)
    require_credentials = _patch_provider_credentials(
        monkeypatch, AsyncMock(return_value={"ANTHROPIC_API_KEY": "synthetic"})
    )
    inline = AgentConfigPayload(
        model_name="claude-opus-4-1",
        model_provider="anthropic",
        catalog_id=retired_catalog_id,
        instructions="keep me",
        retries=3,
    )

    preset_id = uuid.uuid4()
    result = await resolve_agent_config_activity(
        ResolveAgentConfigActivityInput(role=role, source=inline, preset_id=preset_id)
    )

    # The moved model's credentials are checked for the config's preset.
    assert _resolved_for(require_credentials) == [
        ("anthropic", preset_id, replacement.catalog_id)
    ]
    resolve.assert_awaited_once_with(
        role=role,
        model_provider="anthropic",
        model_name="claude-opus-4-1",
        catalog_id=retired_catalog_id,
    )
    assert (result.model_name, result.catalog_id) == (
        "claude-opus-4-8",
        replacement.catalog_id,
    )
    assert result.instructions == "keep me"


@pytest.mark.anyio
async def test_resolve_agent_config_activity_returns_resolved_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preset_config = AgentConfig(model_name="gpt-5.6-sol", model_provider="openai")
    preset_service = _patch_preset_service(
        monkeypatch, resolve_agent_preset_config=AsyncMock(return_value=preset_config)
    )
    resolve_credentials = _patch_provider_credentials(monkeypatch)
    run_preset_id = uuid.uuid4()

    result = await resolve_agent_config_activity(
        ResolveAgentConfigActivityInput(
            role=_role(),
            source=AgentPresetRef(preset_slug="analyst"),
            preset_id=run_preset_id,
        )
    )

    # The run's preset id, which its LLM token carries too, picks the bound key.
    assert _resolved_for(resolve_credentials) == [("openai", run_preset_id, None)]
    # The workflow prunes tool tunnels after its own action overrides and
    # resolves subagents in its own preparation step right after.
    resolve_kwargs = preset_service.resolve_agent_preset_config.call_args.kwargs
    assert resolve_kwargs["prune_tool_tunnels"] is False
    assert resolve_kwargs["resolve_subagents"] is False
    assert result.model_name == "gpt-5.6-sol"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ({"preset_slug": "analyst"}, AgentPresetRef),
        ({"model_name": "m", "model_provider": "p", "retries": 3}, AgentConfigPayload),
    ],
    ids=["preset", "inline"],
)
def test_resolve_agent_config_input_decodes_each_source(
    source: dict[str, Any], expected: type
) -> None:
    decoded = ResolveAgentConfigActivityInput.model_validate(
        {"role": _role(), "source": source}
    )

    assert type(decoded.source) is expected


@pytest.mark.anyio
async def test_resolve_agents_config_explicitly_disables_latest_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preset_id = uuid.uuid4()
    preset_version_id = uuid.uuid4()
    version = SimpleNamespace(
        id=preset_version_id,
        preset_id=preset_id,
        version=4,
        agents={},
        tool_approvals={},
    )
    service = SimpleNamespace(
        session=None,
        resolve_agent_preset_version=AsyncMock(return_value=version),
        resolve_preset_tool_policy=AsyncMock(
            return_value=SimpleNamespace(tool_approvals=version.tool_approvals)
        ),
        get_preset=AsyncMock(return_value=SimpleNamespace(description="Child preset")),
        resolve_agent_preset_config=AsyncMock(
            return_value=AgentConfig(
                model_name="gpt-4o-mini",
                model_provider="openai",
                retries=3,
            )
        ),
    )
    role = _role()

    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(service),
    )
    _patch_provider_credentials(monkeypatch)

    result = await resolve_agents_config_activity(
        ResolveAgentsConfigActivityInput(
            role=role,
            agents=AgentSubagentsConfig(
                subagents=[
                    ResolvedAttachedSubagentRef(
                        preset="old-analyst-slug",
                        preset_version=2,
                        name="analyst",
                        preset_id=preset_id,
                        preset_version_id=preset_version_id,
                    )
                ],
            ),
            follow_latest_versions=False,
        )
    )

    service.resolve_agent_preset_version.assert_awaited_once_with(
        preset_version_id=preset_version_id,
        include_deleted=True,
    )
    assert result.subagents[0].binding.preset_version_id == preset_version_id


@pytest.mark.anyio
async def test_resolve_agents_config_classifies_missing_subagent_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SimpleNamespace(
        resolve_agent_preset_version=AsyncMock(
            side_effect=TracecatNotFoundError("Agent preset 'missing-child' not found")
        ),
        use_latest_resource_versions=AsyncMock(return_value=False),
    )
    role = _role()
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(service),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agents_config_activity(
            ResolveAgentsConfigActivityInput(
                role=role,
                agents=AgentSubagentsConfig.model_validate(
                    {
                        "enabled": True,
                        "subagents": [{"preset": "missing-child"}],
                    }
                ),
            )
        )

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert exc_info.value.non_retryable is True


class _ApprovingBackend(DefaultBackend):
    subagent_approvals = True


@pytest.fixture
def approving_backend_installed() -> Iterator[None]:
    """Another enabled backend runs approval-gated subagents."""
    registry.get_agent_backends.cache_clear()
    try:
        with patch.object(
            registry,
            "entry_points",
            return_value=[
                SimpleNamespace(name="external", load=lambda: _ApprovingBackend)
            ],
        ):
            assert registry.subagent_approvals_available()
            yield
    finally:
        registry.get_agent_backends.cache_clear()


@pytest.mark.anyio
@pytest.mark.usefixtures("approving_backend_installed")
async def test_resolve_agents_config_rejects_subagent_with_tool_approvals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The built-in backend's resolution rejects them, whatever else is installed."""
    version = SimpleNamespace(
        id=uuid.uuid4(),
        preset_id=uuid.uuid4(),
        version=1,
        agents={},
        tool_approvals={"core.http_request": True},
    )
    service = SimpleNamespace(
        resolve_agent_preset_version=AsyncMock(return_value=version),
        resolve_preset_tool_policy=AsyncMock(
            return_value=SimpleNamespace(tool_approvals=version.tool_approvals)
        ),
        get_preset=AsyncMock(return_value=None),
        resolve_agent_preset_config=AsyncMock(
            return_value=AgentConfig(
                model_name="gpt-4o-mini",
                model_provider="openai",
                tool_approvals=version.tool_approvals,
            )
        ),
        use_latest_resource_versions=AsyncMock(return_value=False),
    )
    role = _role()

    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(service),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agents_config_activity(
            ResolveAgentsConfigActivityInput(
                role=role,
                agents=AgentSubagentsConfig.model_validate(
                    {
                        "subagents": [{"preset": "approval-child"}],
                    }
                ),
            )
        )

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert exc_info.value.non_retryable is True
    service.resolve_preset_tool_policy.assert_not_awaited()


@pytest.mark.anyio
async def test_resolve_agents_config_accepts_subagent_with_tool_approvals_on_request() -> (
    None
):
    """A backend that holds a subagent's calls for the parent's decision opts in."""
    version = SimpleNamespace(
        id=uuid.uuid4(),
        preset_id=uuid.uuid4(),
        version=1,
        agents={},
        tool_approvals={"core.http_request": True},
    )
    service = SimpleNamespace(
        resolve_agent_preset_version=AsyncMock(return_value=version),
        resolve_preset_tool_policy=AsyncMock(),
        get_preset=AsyncMock(return_value=None),
        resolve_agent_preset_config=AsyncMock(
            return_value=AgentConfig(
                model_name="gpt-4o-mini",
                model_provider="openai",
                tool_approvals=version.tool_approvals,
            )
        ),
    )

    result = await resolve_agents_config(
        cast(AgentPresetResolutionService, service),
        agents=AgentSubagentsConfig.model_validate(
            {"subagents": [{"preset": "approval-child"}]}
        ),
        include_runtime_config=True,
        supports_subagent_approvals=True,
    )

    (child,) = result.subagents
    assert child.binding.preset_id == version.preset_id
    assert child.binding.preset_version_id == version.id
    assert child.config is not None
    assert child.config.tool_approvals == version.tool_approvals
    service.resolve_preset_tool_policy.assert_not_awaited()


@pytest.mark.anyio
async def test_resolve_agents_config_classifies_malformed_persisted_agents_as_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    version = SimpleNamespace(
        id=uuid.uuid4(),
        preset_id=uuid.uuid4(),
        version=1,
        agents={"enabled": True, "subagents": {}},
        tool_approvals={},
    )
    service = SimpleNamespace(
        resolve_agent_preset_version=AsyncMock(return_value=version),
        resolve_preset_tool_policy=AsyncMock(
            return_value=SimpleNamespace(tool_approvals=version.tool_approvals)
        ),
        get_preset=AsyncMock(return_value=None),
        resolve_agent_preset_config=AsyncMock(
            return_value=AgentConfig(
                model_name="gpt-4o-mini",
                model_provider="openai",
                tool_approvals=version.tool_approvals,
            )
        ),
        use_latest_resource_versions=AsyncMock(return_value=False),
    )
    role = _role()
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(service),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agents_config_activity(
            ResolveAgentsConfigActivityInput(
                role=role,
                agents=AgentSubagentsConfig.model_validate(
                    {
                        "enabled": True,
                        "subagents": [{"preset": "malformed-child"}],
                    }
                ),
            )
        )

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert exc_info.value.non_retryable is True


@pytest.mark.anyio
async def test_resolve_agents_config_rejects_invalid_fallback_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _role()

    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(
            SimpleNamespace(use_latest_resource_versions=AsyncMock(return_value=False))
        ),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agents_config_activity(
            ResolveAgentsConfigActivityInput(
                role=role,
                agents=AgentSubagentsConfig.model_validate(
                    {
                        "subagents": [{"preset": "Bad Alias"}],
                    }
                ),
            )
        )

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert exc_info.value.non_retryable is True


@pytest.mark.anyio
async def test_resolve_custom_model_provider_config_classifies_invalid_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_provider_credentials(
        monkeypatch,
        AsyncMock(return_value={"CUSTOM_MODEL_PROVIDER_API_KEY": "opaque-secret"}),
    )
    role = _role()
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentManagementService.with_session",
        lambda *_args, **_kwargs: _AsyncContext(SimpleNamespace(session=None)),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_custom_model_provider_config_activity(role)

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert exc_info.value.message == "Agent configuration is invalid"
    assert "opaque-secret" not in str(exc_info.value)


@pytest.mark.anyio
async def test_resolve_custom_model_provider_config_classifies_revoked_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_id = uuid.uuid4()
    _patch_provider_credentials(
        monkeypatch,
        AsyncMock(side_effect=TracecatAuthorizationError("catalog access revoked")),
    )
    role = _role()
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentManagementService.with_session",
        lambda *_args, **_kwargs: _AsyncContext(SimpleNamespace(session=None)),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_custom_model_provider_config_activity(role, catalog_id)

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert exc_info.value.non_retryable is True
    assert "catalog access revoked" not in str(exc_info.value)


@pytest.mark.anyio
async def test_resolve_agent_config_activity_resolves_inline_gateway_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _role()
    catalog_id = uuid.uuid4()
    replacement_catalog_id = uuid.uuid4()
    replacement = ModelReplacement(
        model_provider="custom-model-provider",
        model_name="custom",
        catalog_id=replacement_catalog_id,
    )
    resolve_replacement = AsyncMock(return_value=replacement)
    monkeypatch.setattr(
        AgentCatalogService, "resolve_model_replacement", resolve_replacement
    )
    load_creds = _patch_provider_credentials(
        monkeypatch,
        AsyncMock(
            return_value={
                "CUSTOM_MODEL_PROVIDER_BASE_URL": "https://gateway.example.com/v1/",
                "CUSTOM_MODEL_PROVIDER_MODEL_NAME": "upstream-model",
                "CUSTOM_MODEL_PROVIDER_PASSTHROUGH": "true",
            }
        ),
    )
    _patch_preset_service(monkeypatch)

    result = await resolve_agent_config_activity(
        ResolveAgentConfigActivityInput(
            role=role,
            source=AgentConfigPayload(
                model_name="old-model",
                model_provider="custom-model-provider",
                catalog_id=catalog_id,
                retries=3,
            ),
        )
    )

    assert _resolved_for(load_creds) == [
        ("custom-model-provider", None, replacement_catalog_id)
    ]
    assert result.catalog_id == replacement_catalog_id
    assert result.base_url == "https://gateway.example.com/v1"
    assert result.passthrough is True
    assert result.model_name == "upstream-model"


@pytest.mark.anyio
async def test_resolve_agents_config_activity_deduplicates_gateway_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _role()
    shared_catalog_id = uuid.uuid4()
    other_catalog_id = uuid.uuid4()
    subagent_specs = [
        ("child-1", "custom-model-provider", shared_catalog_id, "custom"),
        ("child-2", "custom-model-provider", shared_catalog_id, "custom"),
        ("child-3", "custom-model-provider", shared_catalog_id, "custom"),
        ("child-4", "litellm", other_catalog_id, "proxy-model"),
        ("child-5", "anthropic", uuid.uuid4(), "claude-sonnet-4-5"),
    ]
    versions_by_slug = {
        slug: SimpleNamespace(
            id=uuid.uuid4(),
            preset_id=uuid.uuid4(),
            version=1,
            agents={},
            tool_approvals={},
        )
        for slug, *_ in subagent_specs
    }
    configs_by_version_id = {
        versions_by_slug[slug].id: AgentConfig(
            model_name=model_name,
            model_provider=provider,
            catalog_id=catalog_id,
            retries=3,
        )
        for slug, provider, catalog_id, model_name in subagent_specs
    }

    service = SimpleNamespace(
        session=None,
        resolve_agent_preset_version=AsyncMock(
            side_effect=lambda *, slug, **_: versions_by_slug[slug]
        ),
        resolve_preset_tool_policy=AsyncMock(),
        get_preset=AsyncMock(return_value=SimpleNamespace(description="Subagent")),
        resolve_agent_preset_config=AsyncMock(
            side_effect=lambda *, preset_version_id, **_: configs_by_version_id[
                preset_version_id
            ]
        ),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(service),
    )

    async def resolve_credentials(
        provider: str,
        *,
        preset_id: uuid.UUID | None,
        catalog_id: uuid.UUID | None,
        **_: object,
    ) -> dict[str, str]:
        if catalog_id == shared_catalog_id:
            return {
                "CUSTOM_MODEL_PROVIDER_BASE_URL": "https://shared.example.com/v1",
                "CUSTOM_MODEL_PROVIDER_MODEL_NAME": "shared-resolved-model",
                "CUSTOM_MODEL_PROVIDER_PASSTHROUGH": "true",
            }
        assert (provider, catalog_id) == ("litellm", other_catalog_id)
        return {
            "LITELLM_BASE_URL": "https://litellm.example.com",
            "LITELLM_PASSTHROUGH": "false",
        }

    require_credentials = _patch_provider_credentials(
        monkeypatch, AsyncMock(side_effect=resolve_credentials)
    )

    result = await resolve_agents_config_activity(
        ResolveAgentsConfigActivityInput(
            role=role,
            agents=AgentSubagentsConfig.model_validate(
                {"subagents": [{"preset": slug} for slug, *_ in subagent_specs]}
            ),
        )
    )

    # Only gateway provider subagents preflight, each with its own preset's key.
    assert sorted(map(str, _resolved_for(require_credentials))) == sorted(
        str((provider, versions_by_slug[slug].preset_id, catalog_id))
        for slug, provider, catalog_id, _ in subagent_specs[:4]
    )
    # Runtime config resolution never repeats resolve_preset_tool_policy.
    service.resolve_preset_tool_policy.assert_not_awaited()
    by_alias = {s.alias: s.config for s in result.subagents}
    for alias in ("child-1", "child-2", "child-3"):
        assert by_alias[alias].base_url == "https://shared.example.com/v1"
        assert by_alias[alias].passthrough is True
        assert by_alias[alias].model_name == "shared-resolved-model"
    assert by_alias["child-4"].base_url == "https://litellm.example.com"
    assert by_alias["child-4"].passthrough is False
    assert by_alias["child-4"].model_name == "proxy-model"
    assert by_alias["child-5"].base_url is None
    assert by_alias["child-5"].passthrough is False
    assert by_alias["child-5"].model_name == "claude-sonnet-4-5"


@pytest.mark.anyio
async def test_prepare_agent_run_activity_fresh_resumed_and_gateway_per_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One DB session resolves the root, the session and subagents; each preset resolves its own key."""
    role = _role()
    session_id = uuid.uuid4()
    shared_catalog_id = uuid.uuid4()
    child_preset_id = uuid.uuid4()
    pinned_version_id = uuid.uuid4()
    head_version_id = uuid.uuid4()

    pinned_ref = ResolvedAttachedSubagentRef(
        preset="analyst",
        preset_version=1,
        preset_id=child_preset_id,
        preset_version_id=pinned_version_id,
    )
    head_ref = ResolvedAttachedSubagentRef(
        preset="analyst",
        preset_version=2,
        preset_id=child_preset_id,
        preset_version_id=head_version_id,
    )
    pinned_version = SimpleNamespace(
        id=pinned_version_id,
        preset_id=child_preset_id,
        version=1,
        agents={},
        tool_approvals={},
    )
    head_version = SimpleNamespace(
        id=head_version_id,
        preset_id=child_preset_id,
        version=2,
        agents={},
        tool_approvals={},
    )

    fake_db_session = object()
    root_preset_config = AgentConfig(
        model_name="custom",
        model_provider="custom-model-provider",
        catalog_id=shared_catalog_id,
        retries=3,
        agents=AgentSubagentsConfig(subagents=[head_ref]),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities._apply_model_replacement",
        AsyncMock(side_effect=lambda _session, _role, cfg: cfg),
    )

    session_service = SimpleNamespace(session=fake_db_session)
    session_ctor = Mock(return_value=session_service)
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentSessionService", session_ctor
    )

    child_config = AgentConfig(
        model_name="custom",
        model_provider="custom-model-provider",
        catalog_id=shared_catalog_id,
        retries=3,
    )
    preset_service = SimpleNamespace(
        session=fake_db_session,
        resolve_agent_preset_version=AsyncMock(
            side_effect=lambda *, preset_id=None, preset_version_id=None, **_: (
                pinned_version
                if preset_version_id == pinned_version_id
                else head_version
            )
        ),
        resolve_preset_tool_policy=AsyncMock(),
        get_preset=AsyncMock(return_value=SimpleNamespace(description="Analyst")),
        resolve_agent_preset_config=AsyncMock(
            side_effect=lambda **kwargs: (
                root_preset_config
                if kwargs.get("slug") == "root-agent"
                else child_config
            )
        ),
    )
    preset_with_session = Mock(side_effect=lambda **_: _AsyncContext(preset_service))
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        preset_with_session,
    )
    load_creds = AsyncMock(
        return_value={
            "CUSTOM_MODEL_PROVIDER_BASE_URL": "https://gateway.example.com/v1",
            "CUSTOM_MODEL_PROVIDER_MODEL_NAME": "resolved-model",
            "CUSTOM_MODEL_PROVIDER_PASSTHROUGH": "true",
        }
    )
    _patch_provider_credentials(monkeypatch, load_creds)

    # 1. Resumed session with stored binding pins to pinned_version_id even when
    # root preset config points at head_version_id.
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.load_session_metadata",
        AsyncMock(
            return_value=LoadSessionResult(
                found=True,
                sdk_session_id="sdk-1",
                agents_binding=ResolvedAgentsConfig(subagents=[pinned_ref]),
                has_resume_state=True,
            )
        ),
    )
    resumed = await prepare_agent_run_activity(
        PrepareAgentRunActivityInput(
            role=role,
            source=AgentPresetRef(preset_slug="root-agent"),
            session_id=session_id,
            environment="test-environment",
        )
    )
    assert resumed.config.base_url == "https://gateway.example.com/v1"
    assert resumed.config.model_name == "resolved-model"
    assert resumed.config.passthrough is True
    assert resumed.session.sdk_session_id == "sdk-1"
    assert len(resumed.agents.subagents) == 1
    assert resumed.agents.subagents[0].binding.preset_version_id == pinned_version_id
    assert (
        resumed.agents.subagents[0].config.base_url == "https://gateway.example.com/v1"
    )
    assert resumed.agents.subagents[0].config.model_name == "resolved-model"
    assert resumed.agents.subagents[0].config.passthrough is True
    session_ctor.assert_called_once_with(fake_db_session, role=role)
    preset_with_session.assert_called_once_with(role=role)
    root_call = preset_service.resolve_agent_preset_config.await_args_list[0]
    assert root_call.kwargs["environment"] == "test-environment"
    # The child resolves its own preset's key, so it never shares the root's lookup.
    assert _resolved_for(load_creds) == [
        ("custom-model-provider", None, shared_catalog_id),
        ("custom-model-provider", child_preset_id, shared_catalog_id),
    ]
    preset_service.resolve_preset_tool_policy.assert_not_awaited()

    # 2. Resumed session with resume state and no stored binding preserves empty
    # subagents and skips subagent preset work entirely.
    preset_service.resolve_agent_preset_version.reset_mock()
    load_creds.reset_mock()
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.load_session_metadata",
        AsyncMock(
            return_value=LoadSessionResult(
                found=True,
                sdk_session_id="sdk-legacy",
                agents_binding=None,
                has_resume_state=True,
            )
        ),
    )
    legacy_resumed = await prepare_agent_run_activity(
        PrepareAgentRunActivityInput(
            role=role,
            source=AgentConfigPayload(
                model_name="claude-sonnet-4-5",
                model_provider="anthropic",
                retries=3,
                agents=AgentSubagentsConfig(subagents=[head_ref]),
            ),
            session_id=session_id,
        )
    )
    assert legacy_resumed.session.sdk_session_id == "sdk-legacy"
    assert legacy_resumed.agents.subagents == []
    preset_service.resolve_agent_preset_version.assert_not_awaited()
    load_creds.assert_awaited_once()

    # 3. Fresh session follows child heads; root and child resolve separately.
    load_creds.reset_mock()
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.load_session_metadata",
        AsyncMock(return_value=LoadSessionResult(found=False)),
    )
    fresh = await prepare_agent_run_activity(
        PrepareAgentRunActivityInput(
            role=role,
            source=AgentConfigPayload(
                model_name="custom",
                model_provider="custom-model-provider",
                catalog_id=shared_catalog_id,
                retries=3,
                agents=AgentSubagentsConfig(subagents=[pinned_ref]),
            ),
            session_id=session_id,
        )
    )
    assert fresh.session.found is False
    assert fresh.config.base_url == "https://gateway.example.com/v1"
    assert fresh.agents.subagents[0].binding.preset_version_id == head_version_id
    assert _resolved_for(load_creds) == [
        ("custom-model-provider", None, shared_catalog_id),
        ("custom-model-provider", child_preset_id, shared_catalog_id),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected_owner", "expected_kind"),
    [
        (
            AgentProviderCredentialsNotFoundError("Missing OpenAI key"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_PROVIDER_CREDENTIALS_MISSING,
        ),
        (
            TracecatNotFoundError("Preset not found"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            TracecatAuthorizationError("Missing scope"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            TracecatValidationError("Invalid config"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
    ],
    ids=["missing-provider-creds", "not-found", "authorization", "validation"],
)
async def test_prepare_agent_run_activity_preserves_error_classifications(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_owner: RuntimeErrorOwner,
    expected_kind: RuntimeErrorKind,
) -> None:
    role = _role()
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(side_effect=error),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await prepare_agent_run_activity(
            PrepareAgentRunActivityInput(
                role=role,
                source=AgentPresetRef(preset_slug="broken-agent"),
                session_id=uuid.uuid4(),
            )
        )

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is expected_owner
    assert classification.kind is expected_kind
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE


def _patch_stored_credentials(
    monkeypatch: pytest.MonkeyPatch, *, catalog_row: object | None
) -> SimpleNamespace:
    """No bound key and no workspace secret; the catalog lookup returns ``catalog_row``."""
    stored = SimpleNamespace(
        workspace=AsyncMock(return_value=None),
        org=AsyncMock(return_value={"CUSTOM_MODEL_PROVIDER_BASE_URL": "https://org"}),
        custom_provider=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        gateway_credentials,
        "AgentProviderKeyService",
        lambda session, role: SimpleNamespace(
            resolve_bound_credentials=AsyncMock(return_value=None),
            allows_default_provider_credentials=AsyncMock(return_value=True),
        ),
    )
    monkeypatch.setattr(
        gateway_credentials,
        "_catalog_row_for_provider",
        AsyncMock(return_value=catalog_row),
    )
    monkeypatch.setattr(
        gateway_credentials, "get_workspace_provider_credentials", stored.workspace
    )
    monkeypatch.setattr(gateway_credentials, "get_org_provider_credentials", stored.org)
    monkeypatch.setattr(
        gateway_credentials, "_custom_provider_credentials", stored.custom_provider
    )
    return stored


@pytest.mark.anyio
@pytest.mark.parametrize("row_state", ["missing", "custom-provider-deleted"])
async def test_resolve_agent_config_activity_gateway_preset_fails_closed_without_row(
    monkeypatch: pytest.MonkeyPatch, row_state: str
) -> None:
    """A gateway preset whose row or custom provider is gone never uses org credentials."""
    role = _role()
    catalog_id = uuid.uuid4()
    preset_config = AgentConfig(
        model_name="custom",
        model_provider="custom-model-provider",
        catalog_id=catalog_id,
        base_url="https://org-legacy.example.com/v1",
        passthrough=True,
    )
    _patch_preset_service(
        monkeypatch,
        session=AsyncMock(),
        resolve_agent_preset_config=AsyncMock(return_value=preset_config),
    )
    catalog_row = (
        None
        if row_state == "missing"
        else SimpleNamespace(
            id=catalog_id,
            custom_provider_id=uuid.uuid4(),
            model_provider="custom-model-provider",
        )
    )
    stored = _patch_stored_credentials(monkeypatch, catalog_row=catalog_row)

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agent_config_activity(
            ResolveAgentConfigActivityInput(
                role=role,
                source=AgentPresetRef(preset_slug="gateway-preset"),
            )
        )

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_PROVIDER_CREDENTIALS_MISSING
    assert exc_info.value.non_retryable is True
    stored.org.assert_not_awaited()
    stored.workspace.assert_awaited_once()


@pytest.mark.anyio
async def test_resolve_agent_config_activity_gateway_preset_populates_non_passthrough_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-passthrough gateway presets get base_url and model_name via gateway resolution."""
    role = _role()
    preset_config = AgentConfig(
        model_name="custom",
        model_provider="custom-model-provider",
        catalog_id=uuid.uuid4(),
        base_url=None,
        passthrough=False,
    )
    _patch_preset_service(
        monkeypatch, resolve_agent_preset_config=AsyncMock(return_value=preset_config)
    )
    _patch_provider_credentials(
        monkeypatch,
        AsyncMock(
            return_value={
                "CUSTOM_MODEL_PROVIDER_BASE_URL": "https://managed.example.com/v1/",
                "CUSTOM_MODEL_PROVIDER_MODEL_NAME": "managed-routed-model",
                "CUSTOM_MODEL_PROVIDER_PASSTHROUGH": "false",
            }
        ),
    )

    result = await resolve_agent_config_activity(
        ResolveAgentConfigActivityInput(
            role=role,
            source=AgentPresetRef(preset_slug="gateway-preset"),
        )
    )

    assert result.base_url == "https://managed.example.com/v1"
    assert result.passthrough is False
    assert result.model_name == "managed-routed-model"


def _make_validation_error() -> ValidationError:
    try:
        AgentPresetRef.model_validate({})
    except ValidationError as exc:
        return exc
    raise AssertionError("Expected ValidationError")


def _make_sqlalchemy_errors() -> list[tuple[Exception, str]]:
    return [
        (
            ProgrammingError(
                "SELECT 1", {}, Exception("column agent_preset.missing does not exist")
            ),
            "programming-error",
        ),
        (
            OperationalError(
                "SELECT 1", {}, Exception("connection to server lost unexpectedly")
            ),
            "operational-error",
        ),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected_owner", "expected_kind"),
    [
        (
            TracecatNotFoundError("Preset not found"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            TracecatAuthorizationError("Missing scope"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            TracecatValidationError("Invalid preset ref"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            _make_validation_error(),
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
    ],
    ids=["not-found", "authorization", "validation", "pydantic-validation"],
)
async def test_resolve_agent_preset_version_ref_activity_classifies_non_retryable_errors(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_owner: RuntimeErrorOwner,
    expected_kind: RuntimeErrorKind,
) -> None:
    service = SimpleNamespace(
        resolve_agent_preset_version=AsyncMock(side_effect=error),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(service),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agent_preset_version_ref_activity(
            ResolveAgentPresetVersionRefActivityInput(
                role=_role(),
                preset_slug="triage-agent",
            )
        )

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is expected_owner
    assert classification.kind is expected_kind
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == type(error).__name__
    if isinstance(error, TracecatNotFoundError):
        assert exc_info.value.message == "Agent preset 'triage-agent' not found"
        transport = parse_classified_error_payload(exc_info.value.details[0])
        assert isinstance(transport, ErrorTransportDetail)
        assert transport.schema_ == "tracecat.temporal_error.v1"
        assert (
            transport.classification.message == "Agent preset 'triage-agent' not found"
        )
        # Verify the raw activity detail decodes cleanly through the DSL error-handler path.
        adapted_raw = adapt_error_handler_details(
            [{"run_preset": exc_info.value.details[0]}]
        )
        assert adapted_raw is not None
        assert len(adapted_raw) == 1
        assert adapted_raw[0].ref == "run_preset"
        assert adapted_raw[0].message == "Agent preset 'triage-agent' not found"
        assert adapted_raw[0].type == RuntimeErrorKind.AGENT_CONFIGURATION_INVALID.value

        terminal = build_terminal_application_error(
            {
                "run_preset": TaskExceptionInfo(
                    exception=exc_info.value,
                    details=ActionErrorInfo(
                        ref="run_preset",
                        message=exc_info.value.message,
                        type=exc_info.value.type or "ApplicationError",
                    ),
                )
            }
        )
        adapted = adapt_error_handler_details(terminal.details)
        assert adapted is not None
        assert len(adapted) == 1
        assert adapted[0].ref == "run_preset"
        assert adapted[0].message == "Agent preset 'triage-agent' not found"
        assert adapted[0].type == RuntimeErrorKind.AGENT_CONFIGURATION_INVALID.value


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("db_error",),
    [(err,) for err, _ in _make_sqlalchemy_errors()],
    ids=[label for _, label in _make_sqlalchemy_errors()],
)
async def test_resolve_agent_preset_version_ref_activity_classifies_db_errors_retryable(
    monkeypatch: pytest.MonkeyPatch,
    db_error: Exception,
) -> None:
    service = SimpleNamespace(
        resolve_agent_preset_version=AsyncMock(side_effect=db_error),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(service),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agent_preset_version_ref_activity(
            ResolveAgentPresetVersionRefActivityInput(
                role=_role(),
                preset_slug="triage-agent",
            )
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert classification.cause_type == type(db_error).__name__
    assert "SELECT 1" not in str(exc_info.value)


@pytest.mark.anyio
async def test_resolve_agent_config_activity_classifies_validation_error_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(side_effect=_make_validation_error()),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agent_config_activity(
            ResolveAgentConfigActivityInput(
                role=_role(),
                source=AgentPresetRef(preset_slug="broken-agent"),
            )
        )

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == "ValidationError"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("db_error",),
    [(err,) for err, _ in _make_sqlalchemy_errors()],
    ids=[label for _, label in _make_sqlalchemy_errors()],
)
async def test_resolve_agent_config_activity_classifies_db_errors_retryable(
    monkeypatch: pytest.MonkeyPatch,
    db_error: Exception,
) -> None:
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(side_effect=db_error),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agent_config_activity(
            ResolveAgentConfigActivityInput(
                role=_role(),
                source=AgentPresetRef(preset_slug="triage-agent"),
            )
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert classification.cause_type == type(db_error).__name__
    assert "SELECT 1" not in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("db_error",),
    [(err,) for err, _ in _make_sqlalchemy_errors()],
    ids=[label for _, label in _make_sqlalchemy_errors()],
)
async def test_resolve_agents_config_activity_classifies_db_errors_retryable(
    monkeypatch: pytest.MonkeyPatch,
    db_error: Exception,
) -> None:
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(SimpleNamespace(session=object())),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.resolve_agents_config",
        AsyncMock(side_effect=db_error),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agents_config_activity(
            ResolveAgentsConfigActivityInput(role=_role())
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert classification.cause_type == type(db_error).__name__
    assert "SELECT 1" not in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected_owner", "expected_kind"),
    [
        (
            PresetDefaultModelUnavailableError("No default model available"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            _make_validation_error(),
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
    ],
    ids=["default-model-unavailable", "pydantic-validation"],
)
async def test_prepare_agent_run_activity_classifies_default_model_and_validation_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_owner: RuntimeErrorOwner,
    expected_kind: RuntimeErrorKind,
) -> None:
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(side_effect=error),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await prepare_agent_run_activity(
            PrepareAgentRunActivityInput(
                role=_role(),
                source=AgentPresetRef(preset_slug="broken-agent"),
                session_id=uuid.uuid4(),
            )
        )

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is expected_owner
    assert classification.kind is expected_kind
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == type(error).__name__


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("db_error",),
    [(err,) for err, _ in _make_sqlalchemy_errors()],
    ids=[label for _, label in _make_sqlalchemy_errors()],
)
async def test_prepare_agent_run_activity_classifies_db_errors_retryable(
    monkeypatch: pytest.MonkeyPatch,
    db_error: Exception,
) -> None:
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(side_effect=db_error),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await prepare_agent_run_activity(
            PrepareAgentRunActivityInput(
                role=_role(),
                source=AgentPresetRef(preset_slug="triage-agent"),
                session_id=uuid.uuid4(),
            )
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert classification.cause_type == type(db_error).__name__
    assert "SELECT 1" not in str(exc_info.value)


@pytest.mark.anyio
async def test_prepare_agent_run_activity_classifies_session_load_db_error_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _role()
    root_config = AgentConfigPayload(
        model_name="claude-sonnet-4-6",
        model_provider="anthropic",
        retries=3,
    )
    _patch_preset_service(monkeypatch, session=object())
    _patch_provider_credentials(monkeypatch)
    monkeypatch.setattr(
        "tracecat.agent.preset.activities._apply_model_replacement",
        AsyncMock(return_value=root_config),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.load_session_metadata",
        AsyncMock(
            side_effect=OperationalError(
                "SELECT * FROM agent_session",
                {},
                Exception("connection terminated"),
            )
        ),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await prepare_agent_run_activity(
            PrepareAgentRunActivityInput(
                role=role,
                source=root_config,
                session_id=uuid.uuid4(),
            )
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert classification.cause_type == "OperationalError"
    assert "agent_session" not in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize("activity_kind", ["resolve-agents", "prepare-run"])
async def test_missing_subagent_runtime_config_is_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
    activity_kind: str,
) -> None:
    role = _role()
    incomplete_result = ResolvedAgentsConfigResult(
        subagents=[
            ResolvedSubagentResolution(
                binding=ResolvedAttachedSubagentRef(
                    preset="child-analyst",
                    preset_id=uuid.uuid4(),
                    preset_version_id=uuid.uuid4(),
                    preset_version=1,
                ),
                description=None,
                prompt=None,
                config=None,
            )
        ]
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.resolve_agents_config",
        AsyncMock(return_value=incomplete_result),
    )

    if activity_kind == "resolve-agents":
        monkeypatch.setattr(
            "tracecat.agent.preset.activities.AgentPresetService.with_session",
            lambda **_: _AsyncContext(SimpleNamespace(session=object())),
        )
        coro = resolve_agents_config_activity(
            ResolveAgentsConfigActivityInput(role=role)
        )
    else:
        root_config = AgentConfigPayload(
            model_name="claude-sonnet-4-6",
            model_provider="anthropic",
            retries=3,
            agents=AgentSubagentsConfig(
                subagents=[
                    {
                        "preset": "child-analyst",
                        "description": "Child helper",
                    }
                ]
            ),
        )
        _patch_preset_service(monkeypatch, session=object())
        _patch_provider_credentials(monkeypatch)
        monkeypatch.setattr(
            "tracecat.agent.preset.activities._apply_model_replacement",
            AsyncMock(return_value=root_config),
        )
        monkeypatch.setattr(
            "tracecat.agent.preset.activities.load_session_metadata",
            AsyncMock(return_value=LoadSessionResult(found=False)),
        )
        coro = prepare_agent_run_activity(
            PrepareAgentRunActivityInput(
                role=role,
                source=root_config,
                session_id=uuid.uuid4(),
            )
        )

    with pytest.raises(ApplicationError) as exc_info:
        await coro

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == "ValueError"


@pytest.mark.anyio
async def test_resolve_agent_config_activity_partial_azure_entra_config_is_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _role()
    preset_config = AgentConfig(
        model_name="claude-sonnet-4-5",
        model_provider="azure_ai",
    )
    _patch_preset_service(
        monkeypatch,
        session=AsyncMock(),
        resolve_agent_preset_config=AsyncMock(return_value=preset_config),
    )
    # A workspace secret missing the client secret; augmentation rejects it.
    monkeypatch.setattr(
        gateway_credentials,
        "AgentProviderKeyService",
        lambda session, role: SimpleNamespace(
            resolve_bound_credentials=AsyncMock(return_value=None)
        ),
    )
    monkeypatch.setattr(
        gateway_credentials,
        "get_workspace_provider_credentials",
        AsyncMock(
            return_value={
                "AZURE_API_BASE": "https://example.services.ai.azure.com/anthropic",
                "AZURE_AI_MODEL_NAME": "claude-sonnet-4-5",
                "AZURE_TENANT_ID": "tenant-id",
                "AZURE_CLIENT_ID": "client-id",
            }
        ),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agent_config_activity(
            ResolveAgentConfigActivityInput(
                role=role,
                source=AgentPresetRef(preset_slug="azure-agent"),
            )
        )

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == "TracecatValidationError"


@pytest.mark.anyio
async def test_resolve_agent_config_activity_raw_io_value_error_stays_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(
            return_value=AgentConfig(model_name="gpt-4o", model_provider="openai")
        ),
    )
    _patch_provider_credentials(
        monkeypatch,
        AsyncMock(
            side_effect=ValueError(
                "Failed to acquire Azure Entra token from client credentials."
            )
        ),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await resolve_agent_config_activity(
            ResolveAgentConfigActivityInput(
                role=_role(),
                source=AgentPresetRef(preset_slug="azure-agent"),
            )
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert classification.cause_type == "ValueError"


@pytest.mark.anyio
async def test_nested_prep_error_boundaries_capture_attempt_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role = _role()
    event_id = "b" * 32
    captured: list[tuple[BaseException, object]] = []

    def _fake_capture(err: BaseException, classification, **_kwargs):
        captured.append((err, classification))
        return PlatformErrorCapture.for_error(event_id, classification)

    incomplete_result = ResolvedAgentsConfigResult(
        subagents=[
            ResolvedSubagentResolution(
                binding=ResolvedAttachedSubagentRef(
                    preset="child-analyst",
                    preset_id=uuid.uuid4(),
                    preset_version_id=uuid.uuid4(),
                    preset_version=1,
                ),
                description=None,
                prompt=None,
                config=None,
            )
        ]
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_: _AsyncContext(SimpleNamespace(session=object())),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.resolve_agents_config",
        AsyncMock(return_value=incomplete_result),
    )

    with (
        patch(
            "tracecat.temporal.errors.capture_activity_failure",
            side_effect=_fake_capture,
        ),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await resolve_agents_config_activity(
            ResolveAgentsConfigActivityInput(role=role)
        )

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert len(captured) == 1
    assert isinstance(captured[0][0], ValueError)
    capture_detail = extract_error_capture(exc_info.value, classification)
    assert capture_detail is not None
    assert capture_detail.event_id == event_id

    # Explicit ValidationError handler inside outer activity_error_boundary also captures once.
    captured.clear()
    validation_error = _make_validation_error()
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(side_effect=validation_error),
    )

    with (
        patch(
            "tracecat.temporal.errors.capture_activity_failure",
            side_effect=_fake_capture,
        ),
        pytest.raises(ApplicationError) as val_exc_info,
    ):
        await resolve_agent_config_activity(
            ResolveAgentConfigActivityInput(
                role=role,
                source=AgentPresetRef(preset_slug="broken-agent"),
            )
        )

    val_classification = extract_error_classification(val_exc_info.value)
    assert val_classification is not None
    assert len(captured) == 1
    assert captured[0] == (validation_error, val_classification)
    val_capture = extract_error_capture(val_exc_info.value, val_classification)
    assert val_capture is not None
    assert val_capture.event_id == event_id


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("activity_name", "error", "expected_retryable"),
    [
        ("prepare", EntitlementRequired("external_secret_stores"), False),
        ("resolve_root", EntitlementRequired("external_secret_stores"), False),
        ("resolve_subagents", EntitlementRequired("external_secret_stores"), False),
        (
            "prepare",
            SecretResolutionError(
                SecretResolutionErrorCode.NOT_FOUND,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="AWS Secrets Manager",
            ),
            False,
        ),
        (
            "prepare",
            SecretResolutionError(
                SecretResolutionErrorCode.ACCESS_DENIED,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="AWS Secrets Manager",
            ),
            False,
        ),
        (
            "prepare",
            SecretResolutionError(
                SecretResolutionErrorCode.MALFORMED_JSON,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="Azure Key Vault",
            ),
            False,
        ),
        (
            "resolve_root",
            SecretResolutionError(
                SecretResolutionErrorCode.STORE_DISABLED,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="AWS Secrets Manager",
            ),
            False,
        ),
        (
            "resolve_subagents",
            SecretResolutionError(
                SecretResolutionErrorCode.NOT_FOUND,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="AWS Secrets Manager",
            ),
            False,
        ),
        (
            "prepare",
            SecretResolutionError(
                SecretResolutionErrorCode.THROTTLED,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="AWS Secrets Manager",
            ),
            True,
        ),
        (
            "resolve_root",
            SecretResolutionError(
                SecretResolutionErrorCode.TIMEOUT,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="Azure Key Vault",
            ),
            True,
        ),
        (
            "resolve_subagents",
            SecretResolutionError(
                SecretResolutionErrorCode.UNAVAILABLE,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="Bitwarden Secrets Manager",
            ),
            True,
        ),
        (
            "prepare",
            SecretResolutionError(
                SecretResolutionErrorCode.UNKNOWN,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="Azure Key Vault",
            ),
            True,
        ),
        (
            "prepare",
            SecretResolutionError(
                SecretResolutionErrorCode.ASSUME_ROLE_FAILED,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="AWS Secrets Manager",
            ),
            True,
        ),
        (
            "resolve_root",
            SecretResolutionError(
                SecretResolutionErrorCode.AUTH_FAILED,
                alias="agent-openai-credentials",
                environment="default",
                provider_label="Azure Key Vault",
            ),
            True,
        ),
    ],
)
async def test_prep_activities_classify_entitlement_and_secret_resolution_errors(
    monkeypatch: pytest.MonkeyPatch,
    activity_name: str,
    error: Exception,
    expected_retryable: bool,
) -> None:
    role = _role()
    if activity_name in {"prepare", "resolve_root"}:
        _patch_preset_service(
            monkeypatch,
            session=object(),
            resolve_agent_preset_config=AsyncMock(side_effect=error),
        )
    else:
        preset_service = SimpleNamespace(session=object())
        monkeypatch.setattr(
            "tracecat.agent.preset.activities.AgentPresetService.with_session",
            lambda **_: _AsyncContext(preset_service),
        )
        monkeypatch.setattr(
            "tracecat.agent.preset.activities.resolve_agents_config",
            AsyncMock(side_effect=error),
        )

    with pytest.raises(ApplicationError) as exc_info:
        if activity_name == "prepare":
            await prepare_agent_run_activity(
                PrepareAgentRunActivityInput(
                    role=role,
                    source=AgentPresetRef(preset_slug="triage-agent"),
                    session_id=uuid.uuid4(),
                )
            )
        elif activity_name == "resolve_root":
            await resolve_agent_config_activity(
                ResolveAgentConfigActivityInput(
                    role=role,
                    source=AgentPresetRef(preset_slug="triage-agent"),
                )
            )
        else:
            await resolve_agents_config_activity(
                ResolveAgentsConfigActivityInput(
                    role=role,
                    agents=AgentSubagentsConfig(),
                )
            )

    assert exc_info.value.non_retryable is (not expected_retryable)
    assert "agent-openai-credentials" not in str(exc_info.value)
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.cause_type == type(error).__name__
    if expected_retryable:
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
        assert classification.retry_disposition is RetryDisposition.RETRYABLE
    else:
        assert classification.owner is RuntimeErrorOwner.USER
        assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("vendor_code", "expected_owner", "expected_kind"),
    [
        (
            "dns_failed",
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            "server_not_public",
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            "builder_error",
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            "spawn_failed",
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "unparseable",
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "missing_result",
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
    ],
)
async def test_prep_fails_fast_on_deterministic_unavailable_vendor_codes(
    monkeypatch: pytest.MonkeyPatch,
    vendor_code: str,
    expected_owner: RuntimeErrorOwner,
    expected_kind: RuntimeErrorKind,
) -> None:
    error = SecretResolutionError(
        SecretResolutionErrorCode.UNAVAILABLE,
        alias="agent-openai-credentials",
        environment="default",
        provider_label="External Store",
        vendor_code=vendor_code,
    )
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(side_effect=error),
    )

    with pytest.raises(ApplicationError) as exc_info:
        await prepare_agent_run_activity(
            PrepareAgentRunActivityInput(
                role=_role(),
                source=AgentPresetRef(preset_slug="triage-agent"),
                session_id=uuid.uuid4(),
            )
        )

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is expected_owner
    assert classification.kind is expected_kind
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize(
    "vendor_code", ["connection", "fatal", "spawn_transient", "exit_1", "exit_-9"]
)
@pytest.mark.parametrize(
    ("attempt", "expected_non_retryable"),
    [
        (1, False),
        (MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS - 1, False),
        (MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS, True),
    ],
)
async def test_prep_caps_bounded_transient_secret_resolution_errors(
    monkeypatch: pytest.MonkeyPatch,
    vendor_code: str,
    attempt: int,
    expected_non_retryable: bool,
) -> None:
    error = SecretResolutionError(
        SecretResolutionErrorCode.UNAVAILABLE,
        alias="agent-openai-credentials",
        environment="default",
        provider_label="External Store",
        vendor_code=vendor_code,
    )
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(side_effect=error),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities._current_activity_attempt",
        lambda: attempt,
    )

    with pytest.raises(ApplicationError) as exc_info:
        await prepare_agent_run_activity(
            PrepareAgentRunActivityInput(
                role=_role(),
                source=AgentPresetRef(preset_slug="triage-agent"),
                session_id=uuid.uuid4(),
            )
        )

    assert exc_info.value.non_retryable is expected_non_retryable
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is (
        RetryDisposition.NON_RETRYABLE
        if expected_non_retryable
        else RetryDisposition.RETRYABLE
    )


@pytest.mark.anyio
async def test_prep_keeps_provider_5xx_unavailable_uncapped_past_bounded_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = SecretResolutionError(
        SecretResolutionErrorCode.UNAVAILABLE,
        alias="agent-openai-credentials",
        environment="default",
        provider_label="Azure Key Vault",
        vendor_code="http_503",
    )
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(side_effect=error),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities._current_activity_attempt",
        lambda: MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS + 10,
    )

    with pytest.raises(ApplicationError) as exc_info:
        await prepare_agent_run_activity(
            PrepareAgentRunActivityInput(
                role=_role(),
                source=AgentPresetRef(preset_slug="triage-agent"),
                session_id=uuid.uuid4(),
            )
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize(
    "code",
    [
        SecretResolutionErrorCode.AUTH_FAILED,
        SecretResolutionErrorCode.ASSUME_ROLE_FAILED,
    ],
)
@pytest.mark.parametrize(
    ("attempt", "expected_non_retryable"),
    [
        (1, False),
        (MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS - 1, False),
        (MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS, True),
    ],
)
async def test_prep_caps_auth_and_assume_role_secret_resolution_errors(
    monkeypatch: pytest.MonkeyPatch,
    code: SecretResolutionErrorCode,
    attempt: int,
    expected_non_retryable: bool,
) -> None:
    error = SecretResolutionError(
        code,
        alias="agent-openai-credentials",
        environment="default",
        provider_label="External Store",
    )
    _patch_preset_service(
        monkeypatch,
        session=object(),
        resolve_agent_preset_config=AsyncMock(side_effect=error),
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities._current_activity_attempt",
        lambda: attempt,
    )

    with pytest.raises(ApplicationError) as exc_info:
        await prepare_agent_run_activity(
            PrepareAgentRunActivityInput(
                role=_role(),
                source=AgentPresetRef(preset_slug="triage-agent"),
                session_id=uuid.uuid4(),
            )
        )

    assert exc_info.value.non_retryable is expected_non_retryable
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is (
        RetryDisposition.NON_RETRYABLE
        if expected_non_retryable
        else RetryDisposition.RETRYABLE
    )
