"""Unit tests for DurableAgentWorkflow search attribute upsert behavior."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from temporalio.common import TypedSearchAttributes
from temporalio.exceptions import ActivityError, ApplicationError
from tracecat_ee.agent.activities import (
    BuildAgentToolDefsResult,
    BuildToolDefsArgs,
    BuildToolDefsResult,
)
from tracecat_ee.agent.workflows.durable import (
    ROOT_AGENT_SCOPE,
    AgentWorkflowArgs,
    DurableAgentWorkflow,
    WorkflowApprovalSubmission,
    _agent_token_ttl_seconds,
    _apply_configured_timeout,
    _approved_user_mcp_tool_name,
    _build_approved_tool_run_input,
    _start_registry_tool_call,
)

from tracecat import config
from tracecat.agent.common.stream_types import ToolCallContent
from tracecat.agent.common.types import MCPToolDefinition
from tracecat.agent.executor.activity import AgentExecutorInput, AgentExecutorResult
from tracecat.agent.executor.schemas import ApprovedToolCall
from tracecat.agent.preset.activities import (
    AgentPresetRef,
    PrepareAgentRunActivityInput,
    PrepareAgentRunResult,
    ResolveAgentConfigActivityInput,
    ResolveAgentPresetConfigActivityInput,
    prepare_agent_run_activity,
)
from tracecat.agent.preset.resolver import ResolvedSubagentConfig
from tracecat.agent.resources.enums import ResourceKind
from tracecat.agent.resources.types import ResourceToolGrant
from tracecat.agent.schemas import AgentOutput, RunAgentArgs
from tracecat.agent.session.activities import (
    FinalizeTurnInput,
    FinalizeTurnResult,
    LoadSessionResult,
)
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.subagents import ResolvedAttachedSubagentRef
from tracecat.agent.tokens import verify_llm_token
from tracecat.agent.types import AgentConfig
from tracecat.agent.usage.types import LLMUsageClaim
from tracecat.agent.workflow_config import agent_config_to_payload
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.types import Role
from tracecat.dsl._converter import _serializer
from tracecat.dsl.common import NON_RETRYABLE_ERROR_TYPES, RETRY_POLICIES
from tracecat.identifiers.workflow import ExecutionUUID, WorkflowUUID
from tracecat.registry.lock.types import RegistryLock
from tracecat.temporal.patches import DurableAgentWorkflowPatch
from tracecat.workflow.executions.correlation import build_agent_session_correlation_id
from tracecat.workflow.executions.enums import (
    ExecutionType,
    TemporalSearchAttr,
    TriggerType,
)


def _user_role() -> Role:
    return Role(
        type="user",
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute", "secret:read"}),
    )


def _build_workflow_args(role: Role) -> AgentWorkflowArgs:
    agent_config_ctor = cast(Any, AgentConfig)
    return AgentWorkflowArgs(
        role=role,
        agent_args=RunAgentArgs(
            session_id=uuid.uuid4(),
            user_prompt="hello",
            config=agent_config_ctor(
                model_name="gpt-4o-mini",
                model_provider="openai",
                actions=["core.http_request"],
            ),
        ),
        entity_type=AgentSessionEntity.WORKSPACE_CHAT,
        entity_id=uuid.uuid4(),
    )


def _update_map(updates: list[Any]) -> dict[str, str]:
    return {update.key.name: update.value for update in updates}


def test_agent_workflow_args_ignores_legacy_workspace_credentials() -> None:
    role = _user_role()
    payload = _build_workflow_args(role).model_dump(mode="python")
    payload["use_workspace_credentials"] = True
    payload["agent_args"]["use_workspace_credentials"] = True

    workflow_args = AgentWorkflowArgs.model_validate(payload)

    assert workflow_args.role == role
    assert workflow_args.agent_args.session_id == payload["agent_args"]["session_id"]
    assert not hasattr(workflow_args, "use_workspace_credentials")
    assert not hasattr(workflow_args.agent_args, "use_workspace_credentials")


def test_agent_token_ttl_includes_executor_queue_and_setup_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tracecat_ee.agent.workflows.durable.config.TRACECAT__EXECUTOR_CLIENT_TIMEOUT",
        300,
    )

    assert _agent_token_ttl_seconds(65) == 365


@pytest.mark.parametrize("configured_timeout_seconds", [None, 3600])
def test_apply_configured_timeout_preserves_inheritance_or_pins_explicit_value(
    configured_timeout_seconds: int | None,
) -> None:
    role = Role(
        type="service",
        service_id="tracecat-service",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )
    assert role.workspace_id is not None
    executor_input = AgentExecutorInput(
        session_id=uuid.uuid4(),
        workspace_id=role.workspace_id,
        user_prompt="hello",
        config=AgentConfig(model_name="gpt-4o-mini", model_provider="openai"),
        role=role,
        mcp_auth_token="mcp-token",
        llm_gateway_auth_token="llm-token",
    )

    result = _apply_configured_timeout(executor_input, configured_timeout_seconds)
    payload = _serializer(result)

    if configured_timeout_seconds is None:
        assert "timeout_seconds" not in payload
    else:
        assert payload["timeout_seconds"] == configured_timeout_seconds


def test_workflow_rotates_stream_from_new_approval_update() -> None:
    role = _user_role()
    workflow_instance = DurableAgentWorkflow(_build_workflow_args(role))
    previous_stream_id = uuid.uuid4()
    new_stream_id = uuid.uuid4()
    workflow_instance.active_stream_id = previous_stream_id

    cast(Any, workflow_instance.set_approvals)(
        WorkflowApprovalSubmission(
            approvals={"tool_call_123": True},
            approved_by=role.user_id,
            new_stream_id=new_stream_id,
        )
    )

    assert workflow_instance.active_stream_id == new_stream_id
    assert workflow_instance.approvals.is_ready()


def test_an_update_deciding_nothing_new_is_refused_before_it_rotates() -> None:
    """Every accepted update rotates the stream, so a repeat must not be accepted."""
    role = _user_role()
    workflow_instance = DurableAgentWorkflow(_build_workflow_args(role))
    workflow_instance.approvals._expected_tool_calls = {
        tool_call_id: ToolCallContent(
            id=tool_call_id, name="core.http_request", input={}
        )
        for tool_call_id in ("tool_call_123", "tool_call_456")
    }
    newer_stream_id = uuid.uuid4()
    cast(Any, workflow_instance.set_approvals)(
        WorkflowApprovalSubmission(
            approvals={"tool_call_123": True}, new_stream_id=newer_stream_id
        )
    )

    with pytest.raises(ValueError, match="already decided"):
        workflow_instance.validate_set_approvals(
            WorkflowApprovalSubmission(
                approvals={"tool_call_123": True}, new_stream_id=uuid.uuid4()
            )
        )
    assert workflow_instance.active_stream_id == newer_stream_id


def test_approval_update_does_not_rotate_stream_when_decision_set_fails() -> None:
    role = _user_role()
    workflow_instance = DurableAgentWorkflow(_build_workflow_args(role))
    previous_stream_id = uuid.uuid4()
    workflow_instance.active_stream_id = previous_stream_id

    with (
        patch.object(
            workflow_instance.approvals,
            "set",
            side_effect=RuntimeError("approval manager rejected decisions"),
        ),
        pytest.raises(RuntimeError, match="approval manager rejected decisions"),
    ):
        cast(Any, workflow_instance.set_approvals)(
            WorkflowApprovalSubmission(
                approvals={"tool_call_123": True},
                approved_by=role.user_id,
                new_stream_id=uuid.uuid4(),
            )
        )

    assert workflow_instance.active_stream_id == previous_stream_id


@pytest.mark.anyio
async def test_upsert_tracecat_search_attributes_fills_missing_keys() -> None:
    role = _user_role()
    workflow_args = _build_workflow_args(role)
    workflow_instance = DurableAgentWorkflow(workflow_args)
    existing_attrs = TypedSearchAttributes(search_attributes=[])

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.info",
            return_value=SimpleNamespace(typed_search_attributes=existing_attrs),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.upsert_search_attributes"
        ) as upsert_mock,
    ):
        workflow_instance._upsert_tracecat_search_attributes()

    upsert_mock.assert_called_once()
    updates = upsert_mock.call_args.args[0]
    values = _update_map(updates)
    assert values[TemporalSearchAttr.TRIGGER_TYPE.value] == TriggerType.MANUAL.value
    assert (
        values[TemporalSearchAttr.EXECUTION_TYPE.value] == ExecutionType.PUBLISHED.value
    )
    assert values[
        TemporalSearchAttr.CORRELATION_ID.value
    ] == build_agent_session_correlation_id(workflow_args.agent_args.session_id)
    assert values[TemporalSearchAttr.WORKSPACE_ID.value] == str(role.workspace_id)
    assert values[TemporalSearchAttr.TRIGGERED_BY_USER_ID.value] == str(role.user_id)


@pytest.mark.anyio
async def test_upsert_tracecat_search_attributes_preserves_existing_values() -> None:
    role = Role(
        type="service",
        service_id="tracecat-mcp",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=None,
    )
    workflow_args = _build_workflow_args(role)
    workflow_instance = DurableAgentWorkflow(workflow_args)
    existing_workspace = str(uuid.uuid4())
    existing_user = str(uuid.uuid4())
    existing_attrs = TypedSearchAttributes(
        search_attributes=[
            TemporalSearchAttr.TRIGGER_TYPE.create_pair(TriggerType.SCHEDULED.value),
            TemporalSearchAttr.EXECUTION_TYPE.create_pair(ExecutionType.DRAFT.value),
            TemporalSearchAttr.WORKSPACE_ID.create_pair(existing_workspace),
            TemporalSearchAttr.TRIGGERED_BY_USER_ID.create_pair(existing_user),
            TemporalSearchAttr.CORRELATION_ID.create_pair("agent-session:existing"),
        ]
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.info",
            return_value=SimpleNamespace(typed_search_attributes=existing_attrs),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.upsert_search_attributes"
        ) as upsert_mock,
    ):
        workflow_instance._upsert_tracecat_search_attributes()

    upsert_mock.assert_not_called()


@pytest.mark.anyio
async def test_run_skips_search_attribute_upsert_without_patch_marker() -> None:
    role = _user_role()
    workflow_args = _build_workflow_args(role)
    workflow_instance = DurableAgentWorkflow(workflow_args)
    cfg = cast(Any, workflow_args.agent_args.config)
    expected_output = AgentOutput(
        output="ok",
        duration=0.1,
        session_id=workflow_args.agent_args.session_id,
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched",
            return_value=False,
        ) as patched_mock,
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.unsafe.is_replaying",
            return_value=False,
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.info",
            return_value=SimpleNamespace(parent=None),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=datetime(2026, 12, 9, tzinfo=UTC),
        ),
        patch.object(
            workflow_instance, "_upsert_tracecat_search_attributes"
        ) as upsert_mock,
        patch.object(workflow_instance, "_build_config", AsyncMock(return_value=cfg)),
        patch.object(
            workflow_instance,
            "_run_with_agent_executor",
            AsyncMock(return_value=expected_output),
        ) as run_mock,
        patch.object(
            workflow_instance,
            "_finalize_turn",
            AsyncMock(),
        ) as finalize_turn_mock,
        patch.object(
            workflow_instance,
            "_emit_terminal_done",
            AsyncMock(),
        ) as emit_terminal_done_mock,
    ):
        result = await workflow_instance.run(workflow_args)

    # Search-attribute upsert, batched prep, and both finalization history shapes
    # retain their independent patch gates.
    assert patched_mock.call_args_list == [
        ((DurableAgentWorkflowPatch.UPSERT_TRACECAT_SEARCH_ATTRIBUTES,),),
        ((DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES,),),
        ((DurableAgentWorkflowPatch.FINALIZE_TURN_WITH_END,),),
        ((DurableAgentWorkflowPatch.FINALIZE_TURN,),),
    ]
    upsert_mock.assert_not_called()
    run_mock.assert_awaited_once_with(workflow_args, cfg)
    finalize_turn_mock.assert_not_awaited()
    emit_terminal_done_mock.assert_awaited_once_with(None)
    assert result == expected_output


@pytest.mark.anyio
async def test_run_preserves_v1_finalize_then_done_history_shape() -> None:
    role = _user_role()
    workflow_args = _build_workflow_args(role)
    workflow_instance = DurableAgentWorkflow(workflow_args)
    cfg = cast(Any, workflow_args.agent_args.config)
    active_stream_id = uuid.uuid4()
    expected_output = AgentOutput(
        output="ok",
        duration=0.1,
        session_id=workflow_args.agent_args.session_id,
    )
    call_order: list[str] = []

    async def terminal_run(*_: object, **__: object) -> AgentOutput:
        workflow_instance.active_stream_id = active_stream_id
        return expected_output

    async def finalize(*_: object, **__: object) -> None:
        call_order.append("finalize")

    async def emit_done(*_: object) -> None:
        call_order.append("done")

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched",
            side_effect=lambda patch_id: (
                patch_id == DurableAgentWorkflowPatch.FINALIZE_TURN
            ),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.unsafe.is_replaying",
            return_value=False,
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.info",
            return_value=SimpleNamespace(parent=None),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=datetime(2026, 12, 9, tzinfo=UTC),
        ),
        patch.object(workflow_instance, "_build_config", AsyncMock(return_value=cfg)),
        patch.object(
            workflow_instance,
            "_run_with_agent_executor",
            AsyncMock(side_effect=terminal_run),
        ),
        patch.object(
            workflow_instance,
            "_finalize_turn",
            AsyncMock(side_effect=finalize),
        ) as finalize_turn_mock,
        patch.object(
            workflow_instance,
            "_emit_terminal_done",
            AsyncMock(side_effect=emit_done),
        ) as emit_terminal_done_mock,
    ):
        result = await workflow_instance.run(workflow_args)

    assert result == expected_output
    finalize_turn_mock.assert_awaited_once_with(None, emit_terminal_done=False)
    emit_terminal_done_mock.assert_awaited_once_with(active_stream_id)
    assert call_order == ["finalize", "done"]


@pytest.mark.anyio
async def test_run_does_not_emit_done_after_combined_finalize_failure() -> None:
    """A failed DB/Redis finalization must not claim the stream is complete."""
    role = _user_role()
    workflow_args = _build_workflow_args(role)
    workflow_instance = DurableAgentWorkflow(workflow_args)
    cfg = cast(Any, workflow_args.agent_args.config)
    rotated_stream_id = uuid.uuid4()
    expected_output = AgentOutput(
        output="ok",
        duration=0.1,
        session_id=workflow_args.agent_args.session_id,
    )
    finalize_error = ActivityError(
        "finalize failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="finalize_turn_activity",
        activity_id="activity-id",
        retry_state=None,
    )

    async def terminal_run(*args: object, **kwargs: object) -> AgentOutput:
        del args, kwargs
        workflow_instance.active_stream_id = rotated_stream_id
        return expected_output

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched",
            side_effect=lambda patch_id: (
                patch_id == DurableAgentWorkflowPatch.FINALIZE_TURN_WITH_END
            ),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.unsafe.is_replaying",
            return_value=False,
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.info",
            return_value=SimpleNamespace(
                workflow_id=f"agent/{workflow_args.agent_args.session_id}",
                parent=None,
            ),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=datetime(2026, 12, 9, tzinfo=UTC),
        ),
        patch.object(workflow_instance, "_build_config", AsyncMock(return_value=cfg)),
        patch.object(
            workflow_instance,
            "_run_with_agent_executor",
            AsyncMock(side_effect=terminal_run),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity",
            AsyncMock(side_effect=finalize_error),
        ) as execute_activity_mock,
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity_method",
            AsyncMock(),
        ) as execute_activity_method_mock,
    ):
        result = await workflow_instance.run(workflow_args)

    assert result == expected_output
    execute_activity_mock.assert_awaited_once()
    execute_activity_method_mock.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("activity_result", "expects_fallback"),
    [
        pytest.param(None, True, id="legacy-worker"),
        pytest.param(
            FinalizeTurnResult(terminal_done_emitted=True),
            False,
            id="combined-worker",
        ),
    ],
)
async def test_finalize_turn_falls_back_only_for_legacy_worker_result(
    activity_result: FinalizeTurnResult | None,
    *,
    expects_fallback: bool,
) -> None:
    role = _user_role()
    workflow_args = _build_workflow_args(role)
    workflow_instance = DurableAgentWorkflow(workflow_args)
    active_stream_id = uuid.uuid4()

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.info",
            return_value=SimpleNamespace(
                workflow_id=f"agent/{workflow_args.agent_args.session_id}",
                parent=None,
            ),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=datetime(2026, 12, 9, tzinfo=UTC),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity",
            AsyncMock(return_value=activity_result),
        ) as execute_activity_mock,
        patch.object(
            workflow_instance,
            "_emit_terminal_done",
            AsyncMock(),
        ) as emit_terminal_done_mock,
    ):
        await workflow_instance._finalize_turn(
            active_stream_id,
            emit_terminal_done=True,
        )

    execute_activity_mock.assert_awaited_once()
    activity_call = execute_activity_mock.await_args
    assert activity_call is not None
    finalize_input = activity_call.args[1]
    assert isinstance(finalize_input, FinalizeTurnInput)
    assert finalize_input.active_stream_id == active_stream_id
    assert finalize_input.emit_terminal_done is True
    if expects_fallback:
        emit_terminal_done_mock.assert_awaited_once_with(active_stream_id)
    else:
        emit_terminal_done_mock.assert_not_awaited()


@pytest.mark.anyio
async def test_run_skips_activity_error_emission_without_patch_marker() -> None:
    """Legacy replays must not schedule the new session-error activity."""
    role = _user_role()
    workflow_args = _build_workflow_args(role)
    workflow_instance = DurableAgentWorkflow(workflow_args)
    cfg = cast(Any, workflow_args.agent_args.config)
    activity_error = ActivityError(
        "activity failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="create_session_activity",
        activity_id="activity-id",
        retry_state=None,
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched",
            side_effect=[False, False, False, False, False, False],
        ) as patched_mock,
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.unsafe.is_replaying",
            return_value=False,
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.info",
            return_value=SimpleNamespace(parent=None),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=datetime(2026, 12, 9, tzinfo=UTC),
        ),
        patch.object(workflow_instance, "_build_config", AsyncMock(return_value=cfg)),
        patch.object(
            workflow_instance,
            "_run_with_agent_executor",
            AsyncMock(side_effect=activity_error),
        ),
        # Let the real _finalize_session_error run so its patch-gated
        # early-return is exercised; mock only the actual scheduling call.
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity_method",
            AsyncMock(),
        ) as execute_activity_mock,
        patch.object(
            workflow_instance,
            "_emit_terminal_done",
            AsyncMock(),
        ) as emit_terminal_done_mock,
    ):
        with pytest.raises(ApplicationError):
            await workflow_instance.run(workflow_args)

    # Legacy replay (all patches off) on the pre-stream error path: should_stream
    # resolves False, and _finalize_session_error early-returns before scheduling
    # emit_session_error, preserving the legacy command shape.
    assert patched_mock.call_args_list == [
        ((DurableAgentWorkflowPatch.UPSERT_TRACECAT_SEARCH_ATTRIBUTES,),),
        ((DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES,),),
        ((DurableAgentWorkflowPatch.EMIT_PRE_STREAM_SESSION_ERRORS,),),
        ((DurableAgentWorkflowPatch.PERSIST_SESSION_ERROR,),),
        ((DurableAgentWorkflowPatch.FINALIZE_TURN_WITH_END,),),
        ((DurableAgentWorkflowPatch.FINALIZE_TURN,),),
    ]
    execute_activity_mock.assert_not_awaited()
    emit_terminal_done_mock.assert_awaited_once_with(None)


@pytest.mark.anyio
async def test_compile_agent_run_uses_legacy_activity_without_patch_marker() -> None:
    role = _user_role()
    workflow_args = _build_workflow_args(role)
    workflow_instance = DurableAgentWorkflow(workflow_args)
    cfg = cast(Any, workflow_args.agent_args.config)
    build_result = BuildToolDefsResult(
        tool_definitions={
            "core.http_request": MCPToolDefinition(
                name="core__http_request",
                description="Make HTTP requests",
                parameters_json_schema={"type": "object"},
            )
        },
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test-version"},
            actions={"core.http_request": "tracecat_registry"},
        ),
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched",
            return_value=False,
        ) as patched_mock,
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity_method",
            AsyncMock(return_value=build_result),
        ) as execute_activity_mock,
        patch.object(
            workflow_instance,
            "_mint_scope_mcp_token",
            return_value="mcp-token",
        ),
    ):
        compiled = await workflow_instance._compile_agent_run(
            cfg=cfg,
            subagents=[],
            internal_tool_context=None,
            token_ttl_seconds=None,
        )

    patched_mock.assert_called_once_with(
        DurableAgentWorkflowPatch.BUILD_AGENT_TOOL_DEFINITIONS
    )
    execute_activity_mock.assert_awaited_once()
    assert execute_activity_mock.await_args is not None
    activity_args = execute_activity_mock.await_args.kwargs["arg"]
    assert isinstance(activity_args, BuildToolDefsArgs)
    assert activity_args.tool_filters.actions == ["core.http_request"]
    assert compiled.root.build_result == build_result
    assert compiled.root.mcp_auth_token == "mcp-token"
    assert compiled.subagents == []
    assert compiled.llm_routes == {}


@pytest.mark.anyio
async def test_load_terminal_message_history_skips_activity_without_patch_marker() -> (
    None
):
    """Legacy replays must not schedule the new terminal-history activity."""
    role = _user_role()
    workflow_args = _build_workflow_args(role)
    workflow_instance = DurableAgentWorkflow(workflow_args)

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched",
            return_value=False,
        ) as patched_mock,
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity",
            new_callable=AsyncMock,
        ) as execute_activity_mock,
    ):
        execute_activity_mock.side_effect = AssertionError(
            "legacy replay scheduled terminal message load"
        )
        message_history = await workflow_instance._load_terminal_message_history(
            AgentExecutorResult(success=True)
        )

    patched_mock.assert_called_once_with(
        DurableAgentWorkflowPatch.LOAD_TERMINAL_MESSAGE_HISTORY
    )
    execute_activity_mock.assert_not_called()
    assert message_history is None


@pytest.mark.anyio
async def test_approval_pause_done_failure_does_not_abort_workflow() -> None:
    """A Redis close failure must not strand already-persisted approvals."""
    role = _user_role()
    workflow_instance = DurableAgentWorkflow(_build_workflow_args(role))
    workflow_instance._initialize_run()
    activity_error = ActivityError(
        "stream close failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="emit_session_done",
        activity_id="activity-id",
        retry_state=None,
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity_method",
            AsyncMock(side_effect=activity_error),
        ),
    ):
        workflow_instance.active_stream_id = uuid.uuid4()
        await workflow_instance._emit_approval_pause_done()


def _inline_retired_model_case() -> tuple[DurableAgentWorkflow, AgentWorkflowArgs]:
    cfg = AgentConfig(
        model_name="gpt-5.1-codex-max", model_provider="openai", catalog_id=uuid.uuid4()
    )
    workflow_args = AgentWorkflowArgs(
        role=_user_role(),
        agent_args=RunAgentArgs(
            session_id=uuid.uuid4(), user_prompt="hello", config=cast(Any, cfg)
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )
    return DurableAgentWorkflow(workflow_args), workflow_args


@pytest.mark.anyio
async def test_build_config_runs_inline_config_as_given_before_patch() -> None:
    workflow_instance, workflow_args = _inline_retired_model_case()

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=False
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_local_activity",
            AsyncMock(),
        ) as execute_mock,
    ):
        cfg = await workflow_instance._build_config(workflow_args)

    execute_mock.assert_not_awaited()
    assert workflow_args.agent_args.config is not None
    assert (cfg.model_name, cfg.catalog_id) == (
        workflow_args.agent_args.config.model_name,
        workflow_args.agent_args.config.catalog_id,
    )


@pytest.mark.anyio
async def test_build_config_resolves_inline_config_through_resolve_step() -> None:
    workflow_instance, workflow_args = _inline_retired_model_case()
    inline = workflow_args.agent_args.config
    assert inline is not None
    replacement_catalog_id = uuid.uuid4()
    resolved = agent_config_to_payload(inline).model_copy(
        update={"model_name": "gpt-5.6-sol", "catalog_id": replacement_catalog_id}
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_local_activity",
            AsyncMock(return_value=resolved),
        ) as execute_mock,
    ):
        cfg = await workflow_instance._build_config(workflow_args)

    assert execute_mock.await_args is not None
    activity_input = execute_mock.await_args.args[1]
    assert isinstance(activity_input, ResolveAgentConfigActivityInput)
    source = activity_input.source
    assert isinstance(source, AgentConfigPayload)
    assert (source.model_name, source.catalog_id) == (
        "gpt-5.1-codex-max",
        inline.catalog_id,
    )
    assert (cfg.model_name, cfg.catalog_id) == ("gpt-5.6-sol", replacement_catalog_id)


@pytest.mark.anyio
async def test_llm_token_and_config_preflight_carry_the_run_preset() -> None:
    workflow_instance, workflow_args = _inline_retired_model_case()
    preset_id = uuid.uuid4()
    workflow_instance.workspace_id = uuid.uuid4()
    workflow_instance.organization_id = uuid.uuid4()
    assert workflow_args.agent_args.config is not None
    inline = replace(workflow_args.agent_args.config, preset_id=preset_id)
    workflow_args.agent_args.config = inline

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_local_activity",
            AsyncMock(return_value=agent_config_to_payload(inline)),
        ) as execute_mock,
    ):
        cfg = await workflow_instance._build_config(workflow_args)
    workflow_instance._llm_usage_claim = LLMUsageClaim()
    token = workflow_instance._mint_llm_gateway_token(cfg, routes={}, ttl_seconds=None)

    assert execute_mock.await_args is not None
    assert execute_mock.await_args.args[1].source.preset_id == preset_id
    assert cfg.preset_id == preset_id
    assert verify_llm_token(token).preset_id == preset_id


@pytest.mark.anyio
@pytest.mark.parametrize("names_preset", [True, False], ids=["current", "before-keys"])
async def test_slug_only_run_token_names_the_preset_its_payload_carries(
    names_preset: bool,
) -> None:
    """Pre-batched-prep and batched-prep runs alike; older payloads name none."""
    workflow_instance, workflow_args = _inline_retired_model_case()
    workflow_instance.workspace_id = uuid.uuid4()
    workflow_instance.organization_id = uuid.uuid4()
    inline = workflow_args.agent_args.config
    assert inline is not None
    workflow_args.agent_args.config = None
    workflow_args.agent_args.preset_slug = "triage"
    preset_id = uuid.uuid4() if names_preset else None
    payload = agent_config_to_payload(replace(inline, preset_id=preset_id))
    prep_result = PrepareAgentRunResult(
        config=payload, session=LoadSessionResult(found=False)
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_local_activity",
            AsyncMock(return_value=payload),
        ),
    ):
        built = await workflow_instance._build_config(workflow_args)
    with patch.object(
        workflow_instance, "_execute_prep", AsyncMock(return_value=prep_result)
    ):
        prepared, _ = await workflow_instance._prepare_agent_run(workflow_args)
    workflow_instance._llm_usage_claim = LLMUsageClaim()

    for cfg in (built, prepared):
        token = workflow_instance._mint_llm_gateway_token(
            cfg, routes={}, ttl_seconds=None
        )
        assert cfg.preset_id == preset_id
        assert verify_llm_token(token).preset_id == preset_id


@pytest.mark.parametrize(
    ("preset_slug", "config_preset", "session_preset", "expected"),
    [
        (None, "config", "session", "config"),
        # An empty slug runs the inline config.
        ("", "config", "session", "config"),
        # Legacy: configs built before named keys carry no preset id.
        (None, None, "session", "session"),
        # Forked reviewer sessions name no preset.
        (None, None, None, None),
    ],
)
def test_inline_config_source_names_its_preset(
    preset_slug: str | None,
    config_preset: str | None,
    session_preset: str | None,
    expected: str | None,
) -> None:
    workflow_instance, workflow_args = _inline_retired_model_case()
    ids = {"session": uuid.uuid4(), "config": uuid.uuid4(), None: None}
    workflow_args.agent_preset_id = ids[session_preset]
    workflow_args.agent_args.preset_slug = preset_slug
    assert workflow_args.agent_args.config is not None
    workflow_args.agent_args.config = replace(
        workflow_args.agent_args.config, preset_id=ids[config_preset]
    )

    source = workflow_instance._config_source(workflow_args)

    assert isinstance(source, AgentConfigPayload)
    assert source.preset_id == ids[expected]


@pytest.mark.anyio
async def test_subagent_route_claim_names_its_own_preset() -> None:
    workflow_instance, workflow_args = _inline_retired_model_case()
    workflow_args.agent_preset_id = uuid.uuid4()
    assert workflow_args.agent_args.config is not None
    inline = replace(
        workflow_args.agent_args.config, preset_id=workflow_args.agent_preset_id
    )
    subagent_preset_id = uuid.uuid4()
    subagent = ResolvedSubagentConfig(
        binding=ResolvedAttachedSubagentRef(
            preset="analyst",
            preset_id=subagent_preset_id,
            preset_version_id=uuid.uuid4(),
        ),
        description="Analyst",
        prompt="Analyze",
        config=AgentConfigPayload(
            model_name="gpt-5",
            model_provider="openai",
            retries=3,
            preset_id=subagent_preset_id,
        ),
    )
    build_result = BuildToolDefsResult(
        tool_definitions={}, registry_lock=RegistryLock(origins={}, actions={})
    )
    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity_method",
            AsyncMock(
                return_value=BuildAgentToolDefsResult(
                    scopes={ROOT_AGENT_SCOPE: build_result, "analyst": build_result}
                )
            ),
        ),
        patch.object(
            workflow_instance, "_mint_scope_mcp_token", return_value="mcp-token"
        ),
    ):
        compiled = await workflow_instance._compile_agent_run(
            cfg=inline,
            subagents=[subagent],
            internal_tool_context=None,
            token_ttl_seconds=None,
        )
    (route_claim,) = compiled.llm_routes.values()
    assert route_claim.preset_id == subagent_preset_id


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("patched", "execute"),
    [(True, "execute_local_activity"), (False, "execute_activity")],
    ids=["resolve-step", "pre-patch"],
)
async def test_build_config_prefers_pinned_preset_version_id(
    patched: bool, execute: str
) -> None:
    role = _user_role()
    pinned_version_id = uuid.uuid4()
    workflow_args = AgentWorkflowArgs(
        role=role,
        agent_args=RunAgentArgs(
            session_id=uuid.uuid4(),
            user_prompt="hello",
            preset_slug="triage-agent",
            preset_version=None,
            config=cast(
                Any,
                AgentConfig(
                    model_name="gpt-4o-mini",
                    model_provider="openai",
                    actions=["core.http_request"],
                    instructions="append this",
                ),
            ),
        ),
        entity_type=AgentSessionEntity.WORKSPACE_CHAT,
        entity_id=uuid.uuid4(),
        agent_preset_version_id=pinned_version_id,
    )
    workflow_instance = DurableAgentWorkflow(workflow_args)
    pinned_config = AgentConfig(
        model_name="claude-3-5-sonnet-20241022",
        model_provider="anthropic",
        instructions="base instructions",
        actions=["core.http_request"],
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched",
            return_value=patched,
        ),
        patch(
            f"tracecat_ee.agent.workflows.durable.workflow.{execute}",
            AsyncMock(return_value=agent_config_to_payload(pinned_config)),
        ) as execute_activity_mock,
    ):
        cfg = await workflow_instance._build_config(workflow_args)

    execute_activity_mock.assert_awaited_once()
    assert execute_activity_mock.await_args is not None
    activity_input = execute_activity_mock.await_args.args[1]
    expected_preset = AgentPresetRef(preset_version_id=pinned_version_id)
    if patched:
        assert isinstance(activity_input, ResolveAgentConfigActivityInput)
        assert activity_input.source == expected_preset
    else:
        assert type(activity_input) is ResolveAgentPresetConfigActivityInput
        assert activity_input.preset_version_id == pinned_version_id
        assert activity_input.preset_slug is None
        assert activity_input.preset_version is None
    assert cfg.model_name == pinned_config.model_name
    assert cfg.model_provider == pinned_config.model_provider
    assert cfg.actions == ["core.http_request"]
    assert cfg.instructions == "base instructions\nappend this"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("preset_output_type", "override_output_type", "expected"),
    [
        (None, None, None),
        ("str", None, "str"),
        (None, "int", "int"),
        (
            "str",
            {"type": "object", "properties": {"verdict": {"type": "string"}}},
            {"type": "object", "properties": {"verdict": {"type": "string"}}},
        ),
    ],
    ids=["unset", "preset-only", "override-only", "override-replaces-preset"],
)
async def test_build_config_applies_preset_output_type_override(
    preset_output_type: str | dict[str, Any] | None,
    override_output_type: str | dict[str, Any] | None,
    expected: str | dict[str, Any] | None,
) -> None:
    role = _user_role()
    workflow_args = AgentWorkflowArgs(
        role=role,
        agent_args=RunAgentArgs(
            session_id=uuid.uuid4(),
            user_prompt="hello",
            preset_slug="triage-agent",
            config=cast(
                Any,
                AgentConfig(
                    model_name="preset-override",
                    model_provider="preset-override",
                    output_type=override_output_type,
                ),
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )
    workflow_instance = DurableAgentWorkflow(workflow_args)
    preset_config = AgentConfig(
        model_name="claude-3-5-sonnet-20241022",
        model_provider="anthropic",
        instructions="base instructions",
        actions=["core.http_request"],
        output_type=preset_output_type,
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_local_activity",
            AsyncMock(return_value=agent_config_to_payload(preset_config)),
        ),
    ):
        cfg = await workflow_instance._build_config(workflow_args)

    assert cfg.output_type == expected
    assert cfg.model_name == preset_config.model_name
    assert cfg.instructions == "base instructions"
    assert cfg.actions == ["core.http_request"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("override_actions", "expected"),
    [
        (None, {"core.http_request": "dmz"}),
        (["tools.test.dropped"], {"tools.test.dropped": "onprem"}),
    ],
    ids=["preset-actions", "override-re-adds-tool"],
)
async def test_build_config_prunes_tool_tunnels_after_action_override(
    override_actions: list[str] | None,
    expected: dict[str, str],
) -> None:
    """Tool tunnels are pruned against the final actions: a tool an override
    re-adds keeps its tunnel instead of running direct, and a stale one is
    dropped instead of failing the tool build."""
    role = _user_role()
    workflow_args = AgentWorkflowArgs(
        role=role,
        agent_args=RunAgentArgs(
            session_id=uuid.uuid4(),
            user_prompt="hello",
            preset_slug="triage-agent",
            config=cast(
                Any,
                AgentConfig(
                    model_name="preset-override",
                    model_provider="preset-override",
                    actions=override_actions,
                ),
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )
    workflow_instance = DurableAgentWorkflow(workflow_args)
    preset_config = AgentConfig(
        model_name="claude-3-5-sonnet-20241022",
        model_provider="anthropic",
        actions=["core.http_request"],
        tool_tunnels={"core.http_request": "dmz", "tools.test.dropped": "onprem"},
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_local_activity",
            AsyncMock(return_value=agent_config_to_payload(preset_config)),
        ),
    ):
        cfg = await workflow_instance._build_config(workflow_args)

    assert cfg.tool_tunnels == expected


def test_approved_user_mcp_tool_name_from_normalized_approval() -> None:
    assert _approved_user_mcp_tool_name("mcp.Jira.getIssue") == ("mcp__Jira__getIssue")
    assert (
        _approved_user_mcp_tool_name("mcp__tracecat-registry__mcp__Jira__getIssue")
        == "mcp__Jira__getIssue"
    )
    assert _approved_user_mcp_tool_name("core.http_request") is None


@pytest.mark.anyio
async def test_sequential_approved_remote_tools_receive_fresh_mcp_tokens() -> None:
    role = _user_role()
    workflow_instance = DurableAgentWorkflow(_build_workflow_args(role))
    workflow_instance._initialize_run()
    build_result = BuildToolDefsResult(
        tool_definitions={},
        registry_lock=RegistryLock(origins={}, actions={}),
    )
    approved_tools = [
        ApprovedToolCall(
            tool_call_id="call-1",
            tool_name="mcp.Jira.getIssue",
            args={"issue_key": "ISSUE-1"},
        ),
        ApprovedToolCall(
            tool_call_id="call-2",
            tool_name="mcp.Jira.getIssue",
            args={"issue_key": "ISSUE-2"},
        ),
    ]

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=datetime(2026, 7, 14, tzinfo=UTC),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable._start_remote_mcp_tool_call"
        ) as start_remote_mock,
        patch.object(
            workflow_instance,
            "_race_tool_activity_against_cancel",
            AsyncMock(side_effect=['{"issue": 1}', '{"issue": 2}']),
        ),
        patch.object(
            workflow_instance,
            "_mint_scope_mcp_token",
            side_effect=["fresh-token-1", "fresh-token-2"],
        ) as mint_token_mock,
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity",
            AsyncMock(return_value=SimpleNamespace(results=[])),
        ),
    ):
        await workflow_instance._execute_and_reconcile_approved_tools(
            approved_tools=approved_tools,
            denied_tools=[],
            registry_lock=build_result.registry_lock,
            mcp_build_result=build_result,
            internal_tool_context=None,
            token_ttl_seconds=365,
            active_stream_id=None,
        )

    assert mint_token_mock.call_count == 2
    assert [call.kwargs["ttl_seconds"] for call in mint_token_mock.call_args_list] == [
        365,
        365,
    ]
    assert [
        call.kwargs["mcp_auth_token"] for call in start_remote_mock.call_args_list
    ] == ["fresh-token-1", "fresh-token-2"]


@pytest.mark.anyio
async def test_approved_registry_calls_outside_allowed_actions_are_refused() -> None:
    """Resource grants pin core.table.* in the lock, never as plain actions."""
    role = _user_role()
    workflow_instance = DurableAgentWorkflow(_build_workflow_args(role))
    workflow_instance._initialize_run()
    resource_tool = "resource.table.alerts_1a2b3c4d.insert_row"
    build_result = BuildToolDefsResult(
        tool_definitions={
            name: MCPToolDefinition(
                name=name, description="d", parameters_json_schema={}
            )
            for name in (resource_tool, "core.http_request")
        },
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "v"},
            actions={
                "core.http_request": "tracecat_registry",
                "core.table.insert_row": "tracecat_registry",
            },
        ),
        resource_grants={
            resource_tool: ResourceToolGrant(
                kind=ResourceKind.TABLE,
                resource_id=uuid.uuid4(),
                operation="insert_row",
            )
        },
    )
    approved_tools = [
        ApprovedToolCall(
            tool_call_id="smuggled",
            tool_name="mcp__tracecat-registry__core__table__insert_row",
            args={"table": "other", "row_data": {}},
        ),
        ApprovedToolCall(
            tool_call_id="listed",
            tool_name="mcp__tracecat-registry__core__http_request",
            args={"url": "https://example.com"},
        ),
        ApprovedToolCall(
            tool_call_id="resource",
            tool_name="mcp__tracecat-registry__resource__table__alerts_1a2b3c4d__insert_row",
            args={"row_data": {}},
        ),
    ]
    admission = AsyncMock(return_value=None)
    reconcile = AsyncMock(return_value=SimpleNamespace(results=[]))

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=datetime(2026, 7, 14, tzinfo=UTC),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable._start_remote_mcp_tool_call"
        ) as start_remote_mock,
        patch.object(
            workflow_instance,
            "_race_tool_activity_against_cancel",
            AsyncMock(return_value='{"ok": true}'),
        ),
        patch.object(workflow_instance, "_mint_scope_mcp_token", return_value="t"),
        patch.object(workflow_instance._tool_admission, "execute", admission),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity", reconcile
        ),
    ):
        await workflow_instance._execute_and_reconcile_approved_tools(
            approved_tools=approved_tools,
            denied_tools=[],
            registry_lock=build_result.registry_lock,
            mcp_build_result=build_result,
            internal_tool_context=None,
            token_ttl_seconds=365,
            active_stream_id=None,
        )

    [dispatched] = admission.call_args_list
    assert dispatched.args[0].keywords["tool_call"].tool_call_id == "listed"
    [remote] = start_remote_mock.call_args_list
    assert remote.kwargs["remote_tool_name"] == (
        "resource__table__alerts_1a2b3c4d__insert_row"
    )
    pending = {r.tool_call_id: r for r in reconcile.call_args.args[1].pending_results}
    assert pending["smuggled"].is_error is True
    assert "not available" in pending["smuggled"].raw_result
    assert not pending["listed"].is_error
    assert not pending["resource"].is_error


def _tool_definitions(*names: str) -> dict[str, MCPToolDefinition]:
    return {
        name: MCPToolDefinition(name=name, description="d", parameters_json_schema={})
        for name in names
    }


def _resource_only_build_result() -> BuildToolDefsResult:
    resource_tool = "resource.table.alerts_1a2b3c4d.insert_row"
    return BuildToolDefsResult(
        tool_definitions=_tool_definitions(resource_tool),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "v"},
            actions={"core.table.insert_row": "tracecat_registry"},
        ),
        resource_grants={
            resource_tool: ResourceToolGrant(
                kind=ResourceKind.TABLE,
                resource_id=uuid.uuid4(),
                operation="insert_row",
            )
        },
    )


def _template_build_result() -> BuildToolDefsResult:
    # Template step actions are pinned in the lock but never given to the agent.
    return BuildToolDefsResult(
        tool_definitions=_tool_definitions("tools.acme.safe_lookup"),
        registry_lock=RegistryLock(
            origins={"git+ssh://acme": "v"},
            actions={
                "tools.acme.safe_lookup": "git+ssh://acme",
                "tools.acme.delete_user": "git+ssh://acme",
            },
        ),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("build_result_factory", "tool_name", "dispatched"),
    [
        pytest.param(
            _resource_only_build_result,
            "mcp__tracecat-registry__core__table__insert_row",
            False,
            id="resource-grant-action",
        ),
        pytest.param(
            _template_build_result,
            "mcp__tracecat-registry__tools__acme__delete_user",
            False,
            id="template-step-action",
        ),
        pytest.param(
            _template_build_result,
            "tools.acme.safe_lookup",
            True,
            id="allowed-action",
        ),
    ],
)
async def test_forged_registry_approvals_run_only_allowed_actions(
    build_result_factory: Callable[[], BuildToolDefsResult],
    tool_name: str,
    dispatched: bool,
) -> None:
    workflow_instance = DurableAgentWorkflow(_build_workflow_args(_user_role()))
    workflow_instance._initialize_run()
    build_result = build_result_factory()
    admission = AsyncMock(return_value=None)
    reconcile = AsyncMock(return_value=SimpleNamespace(results=[]))

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=datetime(2026, 7, 14, tzinfo=UTC),
        ),
        patch.object(workflow_instance._tool_admission, "execute", admission),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity", reconcile
        ),
    ):
        await workflow_instance._execute_and_reconcile_approved_tools(
            approved_tools=[
                ApprovedToolCall(tool_call_id="forged", tool_name=tool_name, args={})
            ],
            denied_tools=[],
            registry_lock=build_result.registry_lock,
            mcp_build_result=build_result,
            internal_tool_context=None,
            token_ttl_seconds=365,
            active_stream_id=None,
        )

    assert admission.call_count == int(dispatched)
    [pending] = reconcile.call_args.args[1].pending_results
    assert pending.is_error is not dispatched
    if not dispatched:
        assert "not available" in pending.raw_result


def test_build_approved_tool_run_input_is_deterministic() -> None:
    workflow_id = uuid.UUID("00000000-0000-4000-8000-000000000123")
    run_id = uuid.UUID("00000000-0000-4000-8000-000000000456")
    execution_id = uuid.UUID("00000000-0000-4000-8000-000000000789")
    logical_time = datetime(2026, 3, 17, tzinfo=UTC)
    agent_session_id = uuid.UUID("00000000-0000-4000-8000-000000000999")
    registry_lock = RegistryLock(
        origins={"tracecat_registry": "test-version"},
        actions={"core.http_request": "tracecat_registry"},
    )
    tool_call = ApprovedToolCall(
        tool_call_id="toolu_123",
        tool_name="mcp__tracecat__core_http_request",
        args={"url": "https://example.com"},
    )

    result = _build_approved_tool_run_input(
        tool_call=tool_call,
        registry_lock=registry_lock,
        workflow_id=workflow_id,
        run_id=run_id,
        execution_id=execution_id,
        logical_time=logical_time,
        agent_session_id=agent_session_id,
        environment="environment_a",
    )

    assert result.task.action == "core_http_request"
    assert result.task.args == {"url": "https://example.com"}
    assert result.task.environment is None
    assert result.run_context.wf_id == WorkflowUUID.from_uuid(workflow_id)
    assert result.run_context.wf_run_id == run_id
    assert (
        result.run_context.wf_exec_id
        == f"{WorkflowUUID.from_uuid(workflow_id).short()}/{ExecutionUUID.from_uuid(execution_id).short()}"
    )
    assert result.run_context.environment == "environment_a"
    assert result.run_context.logical_time == logical_time
    assert result.agent_session_id == agent_session_id


def test_approved_registry_tool_failures_are_not_retried() -> None:
    role = Role(
        type="user",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
    )
    registry_lock = RegistryLock(
        origins={"tracecat_registry": "test-version"},
        actions={"core.http_request": "tracecat_registry"},
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.uuid4",
            side_effect=[uuid.uuid4(), uuid.uuid4(), uuid.uuid4()],
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.start_activity"
        ) as start_activity_mock,
    ):
        _start_registry_tool_call(
            ApprovedToolCall(
                tool_call_id="call_123",
                tool_name="core__http_request",
                args={"url": "https://example.com", "method": "GET"},
            ),
            registry_lock=registry_lock,
            service_role=role,
            logical_time=datetime(2026, 3, 18, tzinfo=UTC),
            agent_session_id=uuid.uuid4(),
            environment="default",
        )

    retry_policy = start_activity_mock.call_args.kwargs["retry_policy"]
    assert retry_policy == RETRY_POLICIES["activity:fail_fast"]
    assert retry_policy.maximum_attempts == 1
    assert start_activity_mock.call_args.kwargs["task_queue"] == (
        config.TRACECAT__EXECUTOR_QUEUE
    )


def test_build_approved_tool_run_input_strips_proxy_metadata() -> None:
    workflow_id = uuid.UUID("00000000-0000-4000-8000-000000000123")
    run_id = uuid.UUID("00000000-0000-4000-8000-000000000456")
    execution_id = uuid.UUID("00000000-0000-4000-8000-000000000789")
    logical_time = datetime(2026, 3, 17, tzinfo=UTC)
    agent_session_id = uuid.UUID("00000000-0000-4000-8000-000000000999")
    registry_lock = RegistryLock(
        origins={"tracecat_registry": "test-version"},
        actions={"core.cases.create_case": "tracecat_registry"},
    )
    tool_call = ApprovedToolCall(
        tool_call_id="toolu_123",
        tool_name="mcp__tracecat_registry__core__cases__create_case",
        args={
            "summary": "hello",
            "__tracecat": {"tool_call_id": "toolu_123"},
        },
    )

    result = _build_approved_tool_run_input(
        tool_call=tool_call,
        registry_lock=registry_lock,
        workflow_id=workflow_id,
        run_id=run_id,
        execution_id=execution_id,
        logical_time=logical_time,
        agent_session_id=agent_session_id,
        environment="default",
    )

    assert result.task.action == "core.cases.create_case"
    assert result.task.args == {"summary": "hello"}
    assert result.agent_session_id == agent_session_id


@pytest.mark.anyio
@pytest.mark.parametrize("batch_prep_patched", [True, False], ids=["patched", "legacy"])
async def test_run_gates_single_prep_activity_on_batch_prep_patch(
    batch_prep_patched: bool,
) -> None:
    role = _user_role()
    catalog_id = uuid.uuid4()
    workflow_args = AgentWorkflowArgs(
        role=role,
        agent_args=RunAgentArgs(
            session_id=uuid.uuid4(),
            user_prompt="hello",
            config=cast(
                Any,
                AgentConfig(
                    model_name="custom",
                    model_provider="custom-model-provider",
                    catalog_id=catalog_id,
                    actions=[],
                ),
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )
    workflow_instance = DurableAgentWorkflow(workflow_args)
    resolved_payload = AgentConfigPayload(
        model_name="resolved-model",
        model_provider="custom-model-provider",
        catalog_id=catalog_id,
        base_url="https://gateway.example.com/v1",
        passthrough=True,
        actions=[],
        retries=3,
    )
    prep_result = PrepareAgentRunResult(
        config=resolved_payload,
        session=LoadSessionResult(found=False),
    )
    legacy_cfg = cast(Any, workflow_args.agent_args.config)
    expected_output = AgentOutput(
        output="ok",
        duration=0.1,
        session_id=workflow_args.agent_args.session_id,
    )

    def fake_patched(patch_id: DurableAgentWorkflowPatch) -> bool:
        if patch_id is DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES:
            return batch_prep_patched
        return False

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched",
            side_effect=fake_patched,
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.unsafe.is_replaying",
            return_value=False,
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.info",
            return_value=SimpleNamespace(parent=None),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=datetime(2026, 12, 9, tzinfo=UTC),
        ),
        patch.object(
            workflow_instance,
            "_prepare_agent_run",
            AsyncMock(return_value=(legacy_cfg, prep_result)),
        ) as prepare_mock,
        patch.object(
            workflow_instance,
            "_build_config",
            AsyncMock(return_value=legacy_cfg),
        ) as build_config_mock,
        patch.object(
            workflow_instance,
            "_run_with_agent_executor",
            AsyncMock(return_value=expected_output),
        ) as run_mock,
        patch.object(
            workflow_instance,
            "_emit_terminal_done",
            AsyncMock(),
        ),
    ):
        result = await workflow_instance.run(workflow_args)

    assert result == expected_output
    if batch_prep_patched:
        prepare_mock.assert_awaited_once_with(workflow_args)
        build_config_mock.assert_not_awaited()
        run_mock.assert_awaited_once_with(
            workflow_args,
            legacy_cfg,
            prep_result=prep_result,
        )
    else:
        prepare_mock.assert_not_awaited()
        build_config_mock.assert_awaited_once_with(workflow_args)
        run_mock.assert_awaited_once_with(workflow_args, legacy_cfg)


@pytest.mark.anyio
async def test_prepare_agent_run_schedules_regular_activity_and_applies_preset_overrides() -> (
    None
):
    role = _user_role()
    pinned_version_id = uuid.uuid4()
    workflow_args = AgentWorkflowArgs(
        role=role,
        agent_args=RunAgentArgs(
            session_id=uuid.uuid4(),
            user_prompt="hello",
            preset_slug="triage-agent",
            config=cast(
                Any,
                AgentConfig(
                    model_name="preset-override",
                    model_provider="preset-override",
                    actions=["tools.test.dropped"],
                    instructions="append this",
                    output_type="int",
                ),
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
        environment="test-environment",
        agent_preset_id=uuid.uuid4(),
        agent_preset_version_id=pinned_version_id,
    )
    workflow_instance = DurableAgentWorkflow(workflow_args)
    resolved_payload = AgentConfigPayload(
        model_name="claude-3-5-sonnet-20241022",
        model_provider="anthropic",
        instructions="base instructions",
        actions=["core.http_request"],
        tool_tunnels={"core.http_request": "dmz", "tools.test.dropped": "onprem"},
        output_type="str",
        retries=3,
    )
    expected = PrepareAgentRunResult(
        config=resolved_payload,
        session=LoadSessionResult(found=False),
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity",
            AsyncMock(return_value=expected),
        ) as execute_activity_mock,
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_local_activity",
            AsyncMock(side_effect=AssertionError("must not run as local activity")),
        ) as execute_local_activity_mock,
    ):
        cfg, result = await workflow_instance._prepare_agent_run(workflow_args)

    assert result is expected
    execute_local_activity_mock.assert_not_awaited()
    execute_activity_mock.assert_awaited_once()
    call_args, call_kwargs = execute_activity_mock.call_args
    assert call_args[0] is prepare_agent_run_activity
    assert isinstance(call_args[1], PrepareAgentRunActivityInput)
    assert call_args[1].source == AgentPresetRef(preset_version_id=pinned_version_id)
    assert call_args[1].session_id == workflow_args.agent_args.session_id
    assert call_args[1].parent_preset_id == workflow_args.agent_preset_id
    assert call_args[1].parent_slug == "triage-agent"
    assert call_args[1].environment == "test-environment"
    # Omit task_queue so it inherits the workflow's task queue, matching
    # load_session_activity and resolve_agents_config_activity.
    assert "task_queue" not in call_kwargs
    assert call_kwargs["start_to_close_timeout"] == timedelta(seconds=30)
    assert call_kwargs["retry_policy"] == RETRY_POLICIES["activity:retry_rollout"]
    # Preset overrides are applied in the exact same order as _build_config.
    assert cfg.model_name == "claude-3-5-sonnet-20241022"
    assert cfg.actions == ["tools.test.dropped"]
    assert cfg.instructions == "base instructions\nappend this"
    assert cfg.output_type == "int"
    assert cfg.tool_tunnels == {"tools.test.dropped": "onprem"}


def test_rollout_retry_policy_retries_not_found_and_bounds_window() -> None:
    policy = RETRY_POLICIES["activity:retry_rollout"]
    assert policy.non_retryable_error_types == NON_RETRYABLE_ERROR_TYPES
    assert "NotFoundError" not in (policy.non_retryable_error_types or ())
    assert policy.maximum_attempts >= 10
    assert policy.maximum_interval is not None

    # Compute total sleep across all retries (attempts - 1 sleeps).
    interval = policy.initial_interval.total_seconds()
    max_interval = policy.maximum_interval.total_seconds()
    total_backoff_seconds = 0.0
    for _ in range(policy.maximum_attempts - 1):
        total_backoff_seconds += interval
        interval = min(interval * policy.backoff_coefficient, max_interval)
    # Long enough to ride out a few-minute rolling deploy, bounded so real
    # transient failures do not retry forever.
    assert 180.0 <= total_backoff_seconds <= 600.0
