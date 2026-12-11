from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from temporalio.exceptions import ApplicationError
from tracecat_registry import ActionIsInterfaceError
from tracecat_registry.integrations.agents import slack
from tracecat_registry.integrations.agents.slack import (
    PreparedSlackbotPrompt,
    SlackbotContext,
)

from tracecat.auth.types import Role
from tracecat.dsl import action as dsl_action
from tracecat.dsl.action import (
    BuildAgentArgsActivityInput,
    DSLActivities,
    FinalizeSlackbotActivityInput,
    _EvaluatedAgentArgs,
)
from tracecat.dsl.common import create_default_execution_context
from tracecat.registry.lock.types import RegistryLock


@pytest.mark.anyio
async def test_slackbot_implementation_cannot_run_in_executor() -> None:
    assert getattr(slack.slackbot, "__tracecat_udf_kwargs")["deprecated"] is None
    with pytest.raises(ActionIsInterfaceError):
        await slack.slackbot(
            event=None,
            prompt="Investigate this issue",
            instructions="Reply in the channel",
            channel_id="C01234567",
            model=cast(
                Any,
                {
                    "model_name": "claude-sonnet-4-5",
                    "model_provider": "anthropic",
                },
            ),
        )


@pytest.mark.anyio
async def test_slackbot_interface_prepares_direct_agent_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        dsl_action,
        "_evaluate_agent_args",
        AsyncMock(
            return_value=_EvaluatedAgentArgs(
                args={
                    "event": None,
                    "prompt": "Investigate this issue",
                    "instructions": "Reply in the channel",
                    "channel_id": "C01234567",
                    "model": {
                        "model_name": "claude-sonnet-4-5",
                        "model_provider": "anthropic",
                    },
                    "actions": None,
                    "model_settings": None,
                    "retries": 6,
                    "limit_messages": 5,
                },
                environment="environment_a",
            )
        ),
    )
    secret_context = AsyncMock(return_value={"SLACK_BOT_TOKEN": "synthetic-token"})
    monkeypatch.setattr(dsl_action, "_slackbot_secret_context", secret_context)
    prepare = AsyncMock(
        return_value=PreparedSlackbotPrompt(
            user_prompt="Prepared Slack prompt",
            instructions="Prepared Slack instructions",
            actions=["tools.slack.post_message"],
            context=SlackbotContext(channel_id="C01234567"),
        )
    )
    monkeypatch.setattr(dsl_action, "prepare_slackbot", prepare)

    result = await DSLActivities.prepare_slackbot_activity(
        BuildAgentArgsActivityInput(
            action="ai.slackbot",
            args={},
            operand=create_default_execution_context(),
            role=Role(type="service", service_id="tracecat-api"),
            task_environment=None,
            default_environment="default",
            registry_lock=RegistryLock(origins={}, actions={}),
        )
    )

    assert result.args.user_prompt == "Prepared Slack prompt"
    assert result.args.instructions == "Prepared Slack instructions"
    assert result.args.actions == ["tools.slack.post_message"]
    assert result.args.environment == "environment_a"
    assert secret_context.await_args is not None
    assert secret_context.await_args.kwargs["environment"] == "environment_a"
    assert result.context == SlackbotContext(channel_id="C01234567")
    prepare.assert_awaited_once()


@pytest.mark.anyio
async def test_slackbot_prepare_normalizes_blank_workflow_environment_to_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_context = AsyncMock(return_value={"SLACK_BOT_TOKEN": "synthetic-token"})
    monkeypatch.setattr(dsl_action, "_slackbot_secret_context", secret_context)
    prepare = AsyncMock(
        return_value=PreparedSlackbotPrompt(
            user_prompt="Prepared Slack prompt",
            instructions="Prepared Slack instructions",
            actions=["tools.slack.post_message"],
            context=SlackbotContext(channel_id="C01234567"),
        )
    )
    monkeypatch.setattr(dsl_action, "prepare_slackbot", prepare)

    result = await DSLActivities.prepare_slackbot_activity(
        BuildAgentArgsActivityInput(
            action="ai.slackbot",
            args={
                "event": None,
                "prompt": "Investigate this issue",
                "instructions": "Reply in the channel",
                "channel_id": "C01234567",
                "model": {
                    "model_name": "claude-sonnet-4-5",
                    "model_provider": "anthropic",
                },
            },
            operand=create_default_execution_context(),
            role=Role(type="service", service_id="tracecat-api"),
            task_environment=None,
            default_environment="",
            registry_lock=RegistryLock(origins={}, actions={}),
        )
    )

    assert result.args.environment == "default"
    assert secret_context.await_args is not None
    assert secret_context.await_args.kwargs["environment"] == "default"


@pytest.mark.anyio
async def test_slackbot_prepare_failure_after_ack_clears_slack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        dsl_action,
        "_evaluate_agent_args",
        AsyncMock(
            return_value=_EvaluatedAgentArgs(
                args={
                    "event": None,
                    "prompt": "p",
                    "instructions": None,
                    "channel_id": "C01234567",
                    "model": {"model_name": "m", "model_provider": "anthropic"},
                    "actions": None,
                    "model_settings": None,
                    "retries": 6,
                    "limit_messages": 5,
                },
                environment="environment_a",
            )
        ),
    )
    secret_context = AsyncMock(return_value={"SLACK_BOT_TOKEN": "synthetic-token"})
    monkeypatch.setattr(dsl_action, "_slackbot_secret_context", secret_context)
    context = SlackbotContext(channel_id="C01234567", ts="1.2")
    monkeypatch.setattr(
        dsl_action,
        "prepare_slackbot",
        AsyncMock(
            return_value=PreparedSlackbotPrompt(
                user_prompt="p", instructions="i", actions=[], context=context
            )
        ),
    )
    monkeypatch.setattr(
        dsl_action, "_apply_mcp_servers", AsyncMock(side_effect=RuntimeError("boom"))
    )
    finalize = AsyncMock()
    monkeypatch.setattr(dsl_action, "finalize_slackbot", finalize)

    with pytest.raises(ApplicationError):
        await DSLActivities.prepare_slackbot_activity(
            BuildAgentArgsActivityInput(
                action="ai.slackbot",
                args={},
                operand=create_default_execution_context(),
                role=Role(type="service", service_id="tracecat-api"),
                task_environment=None,
                default_environment="default",
                registry_lock=RegistryLock(origins={}, actions={}),
            )
        )

    finalize.assert_awaited_once_with(context, succeeded=False)
    secret_context.assert_awaited_once()
    assert secret_context.await_args is not None
    assert secret_context.await_args.kwargs["environment"] == "environment_a"


@pytest.mark.anyio
async def test_finalize_slackbot_activity_uses_input_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_context = AsyncMock(return_value={"SLACK_BOT_TOKEN": "synthetic-token"})
    monkeypatch.setattr(dsl_action, "_slackbot_secret_context", secret_context)
    finalize = AsyncMock()
    monkeypatch.setattr(dsl_action, "finalize_slackbot", finalize)
    context = SlackbotContext(channel_id="C01234567", ts="1.2")

    await DSLActivities.finalize_slackbot_activity(
        FinalizeSlackbotActivityInput(
            role=Role(type="service", service_id="tracecat-api"),
            registry_lock=RegistryLock(origins={}, actions={}),
            context=context,
            succeeded=True,
            environment="environment_a",
        )
    )

    assert secret_context.await_args is not None
    assert secret_context.await_args.kwargs["environment"] == "environment_a"
    finalize.assert_awaited_once_with(context, succeeded=True)


@pytest.mark.anyio
async def test_build_agent_args_activity_does_not_prepare_slackbot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generic agent path must contain no Slack preparation."""
    monkeypatch.setattr(
        dsl_action,
        "_evaluate_agent_args",
        AsyncMock(
            return_value=_EvaluatedAgentArgs(
                args={
                    "user_prompt": "Investigate this issue",
                    "model": {
                        "model_name": "claude-sonnet-4-5",
                        "model_provider": "anthropic",
                    },
                },
                environment="default",
            )
        ),
    )
    prepare = AsyncMock()
    monkeypatch.setattr(dsl_action, "prepare_slackbot", prepare)

    result = await DSLActivities.build_agent_args_activity(
        BuildAgentArgsActivityInput(
            action="ai.slackbot",
            args={},
            operand=create_default_execution_context(),
            role=Role(type="service", service_id="tracecat-api"),
            task_environment=None,
            default_environment="default",
            registry_lock=RegistryLock(origins={}, actions={}),
        )
    )

    assert result.user_prompt == "Investigate this issue"
    prepare.assert_not_awaited()
