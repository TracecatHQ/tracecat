"""Tests for build_agent_args_activity and build_preset_agent_args_activity.

Verifies that:
- Build activities correctly evaluate templated args against materialized context.
- VARS are resolved inline within each build activity (fetched from DB, scoped
  to the given environment).

Note: These tests mock get_workspace_variables to isolate expression
evaluation logic from the database layer, consistent with the pattern
in test_executor_manifest_resolution.py.

Both build activities are async and can be called directly from async tests.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from botocore.exceptions import HTTPClientError
from sqlalchemy.exc import OperationalError, ProgrammingError
from temporalio.exceptions import ApplicationError
from tracecat_ee.agent.schemas import AgentActionArgs, PresetAgentActionArgs

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.common.types import MCPHttpServerConfig, MCPStdioServerConfig
from tracecat.auth.types import Role
from tracecat.dsl.action import (
    BuildAgentArgsActivityInput,
    DSLActivities,
)
from tracecat.dsl.schemas import ExecutionContext, TaskResult
from tracecat.exceptions import TracecatValidationError
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.storage.object import InlineObject, StoredObject
from tracecat.temporal.errors import extract_error_classification


@pytest.fixture
def role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-service",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
    )


def _inline(data: object) -> InlineObject:
    """Wrap data in an InlineObject for use in ExecutionContext."""
    return InlineObject(data=data, typename=type(data).__name__)


def _make_context(
    actions: dict[str, TaskResult] | None = None,
) -> ExecutionContext:
    """Build a minimal ExecutionContext for testing."""
    return ExecutionContext(
        ACTIONS=actions or {},
        TRIGGER=_inline({}),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("preset", [False, True], ids=["agent", "preset-agent"])
async def test_agent_materialization_failure_keeps_platform_attribution(
    role: Role,
    preset: bool,
) -> None:
    args = (
        {"preset": "my-preset", "user_prompt": "Hello"}
        if preset
        else {
            "user_prompt": "Hello",
            "model_name": "test-model",
            "model_provider": "test-provider",
        }
    )
    input = BuildAgentArgsActivityInput(
        args=args,
        operand=_make_context(),
        role=role,
        task_environment=None,
        default_environment="default",
    )
    input.operand["TRIGGER"] = cast(StoredObject, {"type": "external"})
    build_activity = (
        DSLActivities.build_preset_agent_args_activity
        if preset
        else DSLActivities.build_agent_args_activity
    )

    with pytest.raises(ApplicationError) as exc_info:
        await build_activity(input)

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.STORAGE_MATERIALIZATION_INVALID_DATA


@pytest.mark.anyio
@pytest.mark.parametrize("preset", [False, True], ids=["agent", "preset-agent"])
@pytest.mark.parametrize(
    ("error", "owner", "kind", "retry_disposition"),
    [
        (
            TracecatValidationError("invalid agent input diagnostic"),
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.WORKFLOW_AGENT_INPUT_INVALID,
            RetryDisposition.NON_RETRYABLE,
        ),
        (
            RuntimeError("agent dependency diagnostic"),
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.WORKFLOW_AGENT_PREPARATION_FAILED,
            RetryDisposition.RETRYABLE,
        ),
    ],
    ids=["invalid-input", "dependency-failure"],
)
async def test_agent_preparation_classifies_user_and_platform_failures(
    role: Role,
    preset: bool,
    error: Exception,
    owner: RuntimeErrorOwner,
    kind: RuntimeErrorKind,
    retry_disposition: RetryDisposition,
) -> None:
    input = BuildAgentArgsActivityInput(
        args=(
            {"preset": "my-preset", "user_prompt": "Hello"}
            if preset
            else {
                "user_prompt": "Hello",
                "model_name": "test-model",
                "model_provider": "test-provider",
            }
        ),
        operand=_make_context(),
        role=role,
        task_environment=None,
        default_environment="default",
    )
    build_activity = (
        DSLActivities.build_preset_agent_args_activity
        if preset
        else DSLActivities.build_agent_args_activity
    )

    with (
        patch(
            "tracecat.dsl.action._evaluate_agent_args",
            new=AsyncMock(side_effect=error),
        ),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await build_activity(input)

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is owner
    assert classification.kind is kind
    assert classification.retry_disposition is retry_disposition
    assert str(error) not in str(exc_info.value)


class TestBuildAgentArgsActivity:
    """Tests for DSLActivities.build_agent_args_activity."""

    @pytest.mark.anyio
    async def test_resolves_vars_in_model_name(self, role: Role):
        """VARS expressions like ${{ VARS.models.claude }} should resolve
        via inline workspace variable fetch."""
        args = {
            "user_prompt": "Hello",
            "model_name": "${{ VARS.models.claude }}",
            "model_provider": "anthropic",
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        with patch(
            "tracecat.dsl.action.get_workspace_variables",
            new_callable=AsyncMock,
            return_value={"models": {"claude": "claude-sonnet-4-5-20250929"}},
        ):
            result = await DSLActivities.build_agent_args_activity(input)

        assert isinstance(result, AgentActionArgs)
        assert result.model_name == "claude-sonnet-4-5-20250929"
        assert result.model_provider == "anthropic"
        assert result.user_prompt == "Hello"

    @pytest.mark.anyio
    async def test_no_vars_works(self, role: Role):
        """When no VARS expressions are present, static values pass through."""
        args = {
            "user_prompt": "Hello",
            "model_name": "claude-sonnet-4-5-20250929",
            "model_provider": "anthropic",
            "base_url": "https://llm.example.com/v1",
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        with patch(
            "tracecat.dsl.action.get_workspace_variables",
            new_callable=AsyncMock,
        ) as mock_get_vars:
            result = await DSLActivities.build_agent_args_activity(input)

        mock_get_vars.assert_not_called()
        assert result.model_name == "claude-sonnet-4-5-20250929"
        assert result.base_url == "https://llm.example.com/v1"

    @pytest.mark.anyio
    async def test_model_selection_overrides_deprecated_model_fields(self, role: Role):
        """When both model shapes are present, the new model selection wins."""
        catalog_id = uuid.uuid4()
        args = {
            "user_prompt": "Hello",
            "model": {
                "model_name": "claude-sonnet-4-5-20250929",
                "model_provider": "anthropic",
                "catalog_id": str(catalog_id),
            },
            "model_name": "gpt-4o-mini",
            "model_provider": "openai",
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        result = await DSLActivities.build_agent_args_activity(input)

        assert result.model_name == "claude-sonnet-4-5-20250929"
        assert result.model_provider == "anthropic"
        assert result.catalog_id == catalog_id

    @pytest.mark.anyio
    async def test_strips_whitespace_around_expressions(self, role: Role):
        """Leading/trailing whitespace on arg values should be stripped so
        expressions like '  ${{ VARS.x }}  ' are treated as template-only."""
        args = {
            "user_prompt": "Hello",
            "model_name": "  ${{ VARS.models.claude }}  ",
            "model_provider": "  anthropic  ",
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        with patch(
            "tracecat.dsl.action.get_workspace_variables",
            new_callable=AsyncMock,
            return_value={"models": {"claude": "claude-sonnet-4-5-20250929"}},
        ):
            result = await DSLActivities.build_agent_args_activity(input)

        assert result.model_name == "claude-sonnet-4-5-20250929"
        assert result.model_provider == "anthropic"

    @pytest.mark.anyio
    async def test_passes_environment_to_get_workspace_variables(self, role: Role):
        """The environment should be forwarded to get_workspace_variables."""
        args = {
            "user_prompt": "Hello",
            "model_name": "${{ VARS.models.claude }}",
            "model_provider": "anthropic",
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="staging",
        )

        with patch(
            "tracecat.dsl.action.get_workspace_variables",
            new_callable=AsyncMock,
            return_value={"models": {"claude": "claude-sonnet-4-5-20250929"}},
        ) as mock_get_vars:
            result = await DSLActivities.build_agent_args_activity(input)

        mock_get_vars.assert_called_once_with(
            variable_exprs={"models"},
            environment="staging",
            role=role,
        )
        assert result.environment == "staging"

    @pytest.mark.anyio
    @pytest.mark.parametrize("preset", [False, True], ids=["agent", "preset-agent"])
    async def test_action_args_cannot_override_resolved_environment(
        self, role: Role, preset: bool
    ):
        """An environment key in action args must not override the resolved environment."""
        args = (
            {"preset": "my-preset", "user_prompt": "Hello", "environment": "prod"}
            if preset
            else {
                "user_prompt": "Hello",
                "model_name": "claude-sonnet-4-5-20250929",
                "model_provider": "anthropic",
                "environment": "prod",
            }
        )
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="staging",
        )
        build_activity = (
            DSLActivities.build_preset_agent_args_activity
            if preset
            else DSLActivities.build_agent_args_activity
        )

        result = await build_activity(input)

        assert result.environment == "staging"

    @pytest.mark.anyio
    async def test_blank_workflow_environment_falls_back_to_default(self, role: Role):
        """A cleared workflow environment falls back to default when no override is set."""
        input = BuildAgentArgsActivityInput(
            args={
                "user_prompt": "Hello",
                "model_name": "claude-sonnet-4-5-20250929",
                "model_provider": "anthropic",
            },
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="",
        )

        result = await DSLActivities.build_agent_args_activity(input)

        assert result.environment == "default"

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("thinking_args", "expected"),
        [
            ({"reasoning_effort": "max"}, ReasoningLevel.MAX),
            # No level runs the model's default.
            ({}, None),
            # Saved workflows still carry the deprecated flag.
            ({"enable_thinking": False}, ReasoningLevel.OFF),
            ({"enable_thinking": True}, ReasoningLevel.HIGH),
        ],
        ids=["explicit", "default", "legacy-off", "legacy-on"],
    )
    async def test_reads_reasoning_effort(
        self,
        role: Role,
        thinking_args: dict[str, object],
        expected: ReasoningLevel | None,
    ):
        args = {
            "user_prompt": "Hello",
            "model_name": "claude-sonnet-4-5-20250929",
            "model_provider": "anthropic",
            **thinking_args,
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        result = await DSLActivities.build_agent_args_activity(input)

        assert result.reasoning_effort == expected

    @pytest.mark.anyio
    async def test_preserves_explicit_reasoning_effort_in_model_settings(
        self, role: Role
    ):
        args = {
            "user_prompt": "Hello",
            "model_name": "claude-sonnet-4-5-20250929",
            "model_provider": "anthropic",
            "reasoning_effort": "low",
            "model_settings": {"reasoning_effort": "medium"},
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        result = await DSLActivities.build_agent_args_activity(input)

        assert result.model_settings == {"reasoning_effort": "medium"}

    @pytest.mark.anyio
    async def test_builds_agents_config(self, role: Role):
        args = {
            "user_prompt": "Hello",
            "model_name": "claude-sonnet-4-5-20250929",
            "model_provider": "anthropic",
            "agents": {
                "subagents": [
                    {
                        "preset": "qa-child-agent",
                        "preset_version": None,
                        "name": "child-analyst",
                        "description": "Use for enrichment analysis.",
                        "max_turns": 2,
                    }
                ],
            },
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        result = await DSLActivities.build_agent_args_activity(input)

        assert result.agents.model_dump(mode="json") == {
            "enabled": True,
            "subagents": args["agents"]["subagents"],
        }

    @pytest.mark.anyio
    async def test_null_agents_config_normalizes_to_empty(self, role: Role):
        args = {
            "user_prompt": "Hello",
            "model_name": "claude-sonnet-4-5-20250929",
            "model_provider": "anthropic",
            "agents": None,
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        result = await DSLActivities.build_agent_args_activity(input)

        assert result.agents.model_dump(mode="json") == {
            "enabled": True,
            "subagents": [],
        }


class TestBuildAgentArgsMcpResolution:
    """Tests for mcp_integration_ids → mcp_servers resolution inside build_agent_args_activity."""

    @pytest.mark.anyio
    async def test_mcp_integration_ids_resolve_to_mcp_servers(self, role: Role):
        """mcp_integration_ids in args are resolved to partial MCPServerConfigs
        and surfaced as mcp_servers on the result; the raw IDs are not present."""
        integration_id = str(uuid.uuid4())
        resolved: MCPHttpServerConfig = {
            "type": "http",
            "name": "my-server",
            "url": "https://mcp.example.com",
            "id": integration_id,
        }
        args = {
            "user_prompt": "Hello",
            "model_name": "claude-sonnet-4-5-20250929",
            "model_provider": "anthropic",
            "mcp_integrations": [integration_id],
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        with patch(
            "tracecat.dsl.action._resolve_mcp_integrations",
            new_callable=AsyncMock,
            return_value=[resolved],
        ) as mock_resolve:
            result = await DSLActivities.build_agent_args_activity(input)

        mock_resolve.assert_awaited_once_with([integration_id], role=role)
        assert result.mcp_servers == [resolved]

    @pytest.mark.anyio
    async def test_no_mcp_integration_ids_skips_resolution(self, role: Role):
        """When mcp_integration_ids is absent, resolution is never called and
        mcp_servers is None."""
        args = {
            "user_prompt": "Hello",
            "model_name": "claude-sonnet-4-5-20250929",
            "model_provider": "anthropic",
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        with patch(
            "tracecat.dsl.action._resolve_mcp_integrations",
            new_callable=AsyncMock,
        ) as mock_resolve:
            result = await DSLActivities.build_agent_args_activity(input)

        mock_resolve.assert_not_called()
        assert result.mcp_servers is None

    @pytest.mark.anyio
    async def test_stdio_mcp_integration_resolves(self, role: Role):
        """Stdio server configs are resolved the same way as HTTP ones."""
        integration_id = str(uuid.uuid4())
        resolved: MCPStdioServerConfig = {
            "type": "stdio",
            "name": "local-tools",
            "command": "python",
            "args": ["-m", "my_mcp_server"],
            "id": integration_id,
        }
        args = {
            "user_prompt": "Hello",
            "model_name": "claude-sonnet-4-5-20250929",
            "model_provider": "anthropic",
            "mcp_integrations": [integration_id],
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        with patch(
            "tracecat.dsl.action._resolve_mcp_integrations",
            new_callable=AsyncMock,
            return_value=[resolved],
        ):
            result = await DSLActivities.build_agent_args_activity(input)

        assert result.mcp_servers == [resolved]
        assert result.mcp_servers[0]["type"] == "stdio"  # type: ignore[index]

    @pytest.mark.anyio
    async def test_resolved_configs_carry_no_secrets(self, role: Role):
        """Resolved HTTP configs must not contain headers (secrets are omitted
        on the partial config that crosses Temporal boundaries)."""
        integration_id = str(uuid.uuid4())
        resolved: MCPHttpServerConfig = {
            "type": "http",
            "name": "secure-server",
            "url": "https://secure.example.com",
            "id": integration_id,
            # no 'headers' key — intentionally absent
        }
        args = {
            "user_prompt": "Hello",
            "model_name": "claude-sonnet-4-5-20250929",
            "model_provider": "anthropic",
            "mcp_integrations": [integration_id],
        }
        input = BuildAgentArgsActivityInput(
            args=args,
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        with patch(
            "tracecat.dsl.action._resolve_mcp_integrations",
            new_callable=AsyncMock,
            return_value=[resolved],
        ):
            result = await DSLActivities.build_agent_args_activity(input)

        assert result.mcp_servers is not None
        assert "headers" not in result.mcp_servers[0]


class TestBuildPresetAgentArgsActivity:
    """Tests for DSLActivities.build_preset_agent_args_activity."""

    @pytest.mark.anyio
    async def test_output_type_passes_through(self, role: Role):
        """Structured output overrides should evaluate into preset agent args."""
        schema = {
            "type": "object",
            "properties": {"verdict": {"type": "string"}},
            "required": ["verdict"],
        }
        input = BuildAgentArgsActivityInput(
            args={
                "preset": "my-preset",
                "user_prompt": "Hello",
                "output_type": schema,
            },
            operand=_make_context(),
            role=role,
            task_environment=None,
            default_environment="default",
        )

        with patch(
            "tracecat.dsl.action.get_workspace_variables",
            new_callable=AsyncMock,
            return_value={},
        ):
            result = await DSLActivities.build_preset_agent_args_activity(input)

        assert result.output_type == schema


def test_agent_action_args_limits_default_to_unlimited() -> None:
    args = AgentActionArgs(
        user_prompt="hi", model_name="claude-sonnet-4-6", model_provider="anthropic"
    )
    assert args.max_tool_calls is None
    assert args.max_requests is None


@pytest.mark.parametrize("args_cls", [AgentActionArgs, PresetAgentActionArgs])
def test_agent_action_args_limits_have_no_ceiling(
    args_cls: type[AgentActionArgs] | type[PresetAgentActionArgs],
) -> None:
    common = {"user_prompt": "hi", "max_tool_calls": 10_000, "max_requests": 30_000}
    if args_cls is AgentActionArgs:
        args = AgentActionArgs(
            model_name="claude-sonnet-4-6",
            model_provider="anthropic",
            **common,  # ty: ignore[invalid-argument-type]
        )
    else:
        args = PresetAgentActionArgs(preset="analyst", **common)  # ty: ignore[invalid-argument-type]
    assert args.max_tool_calls == 10_000
    assert args.max_requests == 30_000


@pytest.mark.anyio
@pytest.mark.parametrize("preset", [False, True], ids=["agent", "preset-agent"])
@pytest.mark.parametrize(
    "patch_target",
    [
        "tracecat.dsl.action._resolve_environment",
        "tracecat.dsl.action.collect_expressions",
        "tracecat.dsl.action.eval_templated_object",
    ],
    ids=["resolve-environment", "collect-expressions", "eval-templated-object"],
)
async def test_evaluate_agent_args_compute_stage_type_error_is_non_retryable(
    role: Role,
    preset: bool,
    patch_target: str,
) -> None:
    input = BuildAgentArgsActivityInput(
        args=(
            {"preset": "my-preset", "user_prompt": "Hello"}
            if preset
            else {
                "user_prompt": "Hello",
                "model_name": "test-model",
                "model_provider": "test-provider",
            }
        ),
        operand=_make_context(),
        role=role,
        task_environment=None,
        default_environment="default",
    )
    build_activity = (
        DSLActivities.build_preset_agent_args_activity
        if preset
        else DSLActivities.build_agent_args_activity
    )

    with (
        patch(patch_target, side_effect=TypeError("unexpected compute bug")),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await build_activity(input)

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.WORKFLOW_AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == "TypeError"
    assert "unexpected compute bug" not in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize("preset", [False, True], ids=["agent", "preset-agent"])
async def test_agent_args_pydantic_build_type_error_is_non_retryable(
    role: Role,
    preset: bool,
) -> None:
    input = BuildAgentArgsActivityInput(
        args=(
            {"preset": "my-preset", "user_prompt": "Hello"}
            if preset
            else {
                "user_prompt": "Hello",
                "model_name": "test-model",
                "model_provider": "test-provider",
            }
        ),
        operand=_make_context(),
        role=role,
        task_environment=None,
        default_environment="default",
    )
    build_activity = (
        DSLActivities.build_preset_agent_args_activity
        if preset
        else DSLActivities.build_agent_args_activity
    )
    model_target = (
        "tracecat.dsl.action.PresetAgentActionArgs"
        if preset
        else "tracecat.dsl.action.AgentActionArgs"
    )

    with (
        patch(model_target, side_effect=TypeError("unexpected pydantic build bug")),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await build_activity(input)

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.WORKFLOW_AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == "TypeError"
    assert "unexpected pydantic build bug" not in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize("preset", [False, True], ids=["agent", "preset-agent"])
@pytest.mark.parametrize(
    "io_error",
    [
        OperationalError("SELECT * FROM variable", {}, Exception("db unreachable")),
        ProgrammingError(
            "SELECT * FROM variable", {}, Exception("column missing in variable")
        ),
    ],
    ids=["operational-error", "programming-error"],
)
async def test_evaluate_agent_args_vars_io_failure_is_retryable(
    role: Role,
    preset: bool,
    io_error: Exception,
) -> None:
    input = BuildAgentArgsActivityInput(
        args=(
            {"preset": "my-preset", "user_prompt": "${{ VARS.prompts.triage }}"}
            if preset
            else {
                "user_prompt": "${{ VARS.prompts.triage }}",
                "model_name": "test-model",
                "model_provider": "test-provider",
            }
        ),
        operand=_make_context(),
        role=role,
        task_environment=None,
        default_environment="default",
    )
    build_activity = (
        DSLActivities.build_preset_agent_args_activity
        if preset
        else DSLActivities.build_agent_args_activity
    )

    with (
        patch(
            "tracecat.dsl.action.get_workspace_variables",
            new=AsyncMock(side_effect=io_error),
        ),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await build_activity(input)

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.WORKFLOW_AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert classification.cause_type == type(io_error).__name__
    assert "SELECT * FROM variable" not in str(exc_info.value)


@pytest.mark.anyio
async def test_build_preset_agent_args_pydantic_validation_error_is_user_non_retryable(
    role: Role,
) -> None:
    input = BuildAgentArgsActivityInput(
        args={"user_prompt": "Hello"},
        operand=_make_context(),
        role=role,
        task_environment=None,
        default_environment="default",
    )

    with pytest.raises(ApplicationError) as exc_info:
        await DSLActivities.build_preset_agent_args_activity(input)

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.WORKFLOW_AGENT_INPUT_INVALID
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == "ValidationError"


@asynccontextmanager
async def _noop_slackbot_secret_scope(**_kwargs: object) -> AsyncIterator[None]:
    yield


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("args", "side_effect", "expected_cause"),
    [
        (
            {
                "prompt": "Hi",
                "instructions": "Help",
                "channel_id": "C123",
                "limit_messages": 25,
            },
            ValueError("Cannot look back more than 20 messages in a conversation."),
            "ValueError",
        ),
        (
            {
                "instructions": "Help",
                "channel_id": "C123",
            },
            None,
            "KeyError",
        ),
    ],
    ids=["slackbot-value-error", "missing-required-arg"],
)
async def test_prepare_slackbot_validation_errors_are_non_retryable(
    role: Role,
    args: dict[str, object],
    side_effect: Exception | None,
    expected_cause: str,
) -> None:
    input = BuildAgentArgsActivityInput(
        args=args,
        operand=_make_context(),
        role=role,
        task_environment=None,
        default_environment="default",
    )

    with (
        patch(
            "tracecat.dsl.action._slackbot_secret_scope",
            side_effect=_noop_slackbot_secret_scope,
        ),
        patch(
            "tracecat.dsl.action.prepare_slackbot",
            new=AsyncMock(side_effect=side_effect),
        ),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await DSLActivities.prepare_slackbot_activity(input)

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.WORKFLOW_AGENT_INPUT_INVALID
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == expected_cause


@pytest.mark.anyio
async def test_prepare_slackbot_io_errors_remain_retryable(role: Role) -> None:
    input = BuildAgentArgsActivityInput(
        args={
            "prompt": "Hi",
            "instructions": "Help",
            "channel_id": "C123",
        },
        operand=_make_context(),
        role=role,
        task_environment=None,
        default_environment="default",
    )

    with (
        patch(
            "tracecat.dsl.action._slackbot_secret_scope",
            side_effect=_noop_slackbot_secret_scope,
        ),
        patch(
            "tracecat.dsl.action.prepare_slackbot",
            new=AsyncMock(side_effect=ConnectionError("slack api unreachable")),
        ),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await DSLActivities.prepare_slackbot_activity(input)

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.WORKFLOW_AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert classification.cause_type == "ConnectionError"
    assert "slack api unreachable" not in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("phase", "error", "expected_non_retryable", "expected_kind"),
    [
        pytest.param(
            "initial",
            FileNotFoundError("stored object missing"),
            True,
            RuntimeErrorKind.STORAGE_MATERIALIZATION_INVALID_DATA,
            id="initial-missing-object",
        ),
        pytest.param(
            "post-vars",
            FileNotFoundError("stored object missing after vars"),
            True,
            RuntimeErrorKind.STORAGE_MATERIALIZATION_INVALID_DATA,
            id="post-vars-missing-object",
        ),
        pytest.param(
            "initial",
            HTTPClientError(error=RuntimeError("s3 timeout")),
            False,
            RuntimeErrorKind.STORAGE_MATERIALIZATION_TRANSPORT_UNAVAILABLE,
            id="initial-transport-error",
        ),
    ],
)
async def test_build_preset_agent_args_materialize_context_boundary(
    role: Role,
    phase: str,
    error: Exception,
    expected_non_retryable: bool,
    expected_kind: RuntimeErrorKind,
) -> None:
    """Missing/corrupt stored objects fail fast; storage transport errors stay retryable."""
    args: dict[str, object] = {
        "preset": "my-preset",
        "user_prompt": "${{ VARS.prompt }}" if phase == "post-vars" else "Hello",
    }
    input = BuildAgentArgsActivityInput(
        args=args,
        operand=_make_context(),
        role=role,
        task_environment=None,
        default_environment="default",
    )
    materialize_calls = 0

    async def fake_materialize(operand: ExecutionContext) -> dict[str, object]:
        nonlocal materialize_calls
        materialize_calls += 1
        if phase == "initial" or materialize_calls == 2:
            raise error
        return {"TRIGGER": {}, "ACTIONS": {}, "VARS": {}, "CONTEXT": {}}

    with (
        patch(
            "tracecat.dsl.action.materialize_context",
            side_effect=fake_materialize,
        ),
        patch(
            "tracecat.dsl.action.get_workspace_variables",
            new=AsyncMock(return_value={"prompt": InlineObject(data="hi")}),
        ),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await DSLActivities.build_preset_agent_args_activity(input)

    assert exc_info.value.non_retryable is expected_non_retryable
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is expected_kind
    expected_disposition = (
        RetryDisposition.NON_RETRYABLE
        if expected_non_retryable
        else RetryDisposition.RETRYABLE
    )
    assert classification.retry_disposition is expected_disposition
