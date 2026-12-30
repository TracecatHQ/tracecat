"""Temporal and replay tests for PR 4 (ENG-2878): platform_retry, direct-chat deadline, and cancel race.

Verifies the PR 4 verification matrix rows:
1. DSL child prep (and parent DSL preset-agent prep) failing 10 times then
   succeeding: run completes and parent sees no failure.
2. Direct-chat prep failing forever: fails at ~2m with a streamed error, and
   ``request_cancel`` stops it at once.
3. Direct-chat mid-turn reload (post-approval ``load_session_activity``)
   failing forever even after an approval wait longer than 2m: gets a fresh
   2m timeout and fails with a streamed error, and ``request_cancel`` stops it
   at once.
4. Case-comment child prep failing: stays bounded (``activity:retry_rollout``)
   and ``CaseCommentAgentInvocationWorkflow._record_failure`` runs.
5. Replay compatibility: pre-patch histories with local-activity markers and
   ``fail_fast`` prep failures replay cleanly on current ``DSLWorkflow`` and
   ``DurableAgentWorkflow``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import socket
import uuid
from collections.abc import AsyncGenerator, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import orjson
import pytest
from aiohttp.client_exceptions import (
    ClientConnectorDNSError,
    ClientConnectorError,
)
from aiohttp.client_reqrep import ConnectionKey
from azure.core.exceptions import (
    ClientAuthenticationError,
    HttpResponseError,
    ServiceRequestError,
)
from cryptography.fernet import Fernet
from temporalio import activity
from temporalio import workflow as temporal_workflow
from temporalio.api.enums.v1 import IndexedValueType, RetryState, TimeoutType
from temporalio.api.history.v1 import ActivityTaskScheduledEventAttributes
from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
from temporalio.client import Client, WorkflowFailureError, WorkflowHistory
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from tracecat_ee.agent.activities import (
    ApplyApprovalResultsActivityInputs,
    BuildAgentToolDefsArgs,
    BuildAgentToolDefsResult,
    BuildToolDefsResult,
    EmitSessionCancelledInputs,
    EmitSessionDoneInputs,
    EmitSessionErrorInputs,
    PersistApprovalsActivityInputs,
)
from tracecat_ee.agent.schemas import PresetAgentActionArgs
from tracecat_ee.agent.types import AgentWorkflowID
from tracecat_ee.agent.workflows.durable import (
    AgentWorkflowArgs,
    DurableAgentWorkflow,
    WorkflowApprovalSubmission,
    WorkflowCancelRequest,
)
from tracecat_ee.secrets.providers import azure_key_vault as akv
from tracecat_ee.secrets.providers import bitwarden_secrets_manager as bw
from tracecat_ee.secrets.providers import bitwarden_sm_child as bw_child
from tracecat_ee.secrets.resolver import resolve_external_references

from tests.shared import recorded_patch_ids
from tracecat import config
from tracecat.agent.common.stream_types import ToolCallContent
from tracecat.agent.common.types import MCPToolDefinition
from tracecat.agent.error_policy import agent_preparation_failed
from tracecat.agent.executor.activity import AgentExecutorInput, AgentExecutorResult
from tracecat.agent.preset.activities import (
    MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS,
    AgentPresetVersionRef,
    PrepareAgentRunActivityInput,
    PrepareAgentRunResult,
    ResolveAgentConfigActivityInput,
    ResolveAgentPresetVersionRefActivityInput,
    ResolveAgentsConfigActivityInput,
    prepare_agent_run_activity,
    resolve_agent_preset_version_ref_activity,
)
from tracecat.agent.preset.resolver import ResolvedAgentsRuntimeConfig
from tracecat.agent.schemas import RunAgentArgs
from tracecat.agent.session.activities import (
    CreateSessionInput,
    CreateSessionResult,
    FinalizeTurnInput,
    FinalizeTurnResult,
    LoadSessionInput,
    LoadSessionMessagesInput,
    LoadSessionMessagesResult,
    LoadSessionResult,
    ReconcileToolResultsInput,
    ReconcileToolResultsResult,
)
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.types import AgentConfig
from tracecat.agent.worker import new_sandbox_runner as new_agent_sandbox_runner
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.agent.workflow_turns.activities import (
    SelectWorkflowAgentBackendResult,
    select_workflow_agent_backend_activity,
)
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import Role
from tracecat.cases.agent_invocations import schemas as case_schemas
from tracecat.cases.agent_invocations.workflows import (
    CaseCommentAgentInvocationWorkflow,
)
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.action import BuildAgentArgsActivityInput, DSLActivities
from tracecat.dsl.common import RETRY_POLICIES, DSLEntrypoint, DSLInput, DSLRunArgs
from tracecat.dsl.init_activities import (
    ResolveTimeAnchorActivityInputs,
    RunLimitsSnapshot,
    resolve_run_limits_activity,
    resolve_time_anchor_activity,
)
from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
from tracecat.dsl.schemas import ActionStatement, PlatformAction, RunActionInput
from tracecat.dsl.worker import new_sandbox_runner as new_dsl_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.network import DisallowedUrlError
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.secrets.encryption import encrypt_value
from tracecat.secrets.enums import SecretMappingMode, SecretStoreProvider
from tracecat.secrets.schemas import (
    AzureKeyVaultStoreConfig,
    BitwardenSecretsManagerStoreConfig,
    SecretKeyMapping,
)
from tracecat.secrets.types import ExternalSecretReference
from tracecat.storage import object as object_module
from tracecat.storage.object import InlineObject
from tracecat.temporal.errors import (
    extract_error_classification,
    raise_application_error_from_classification,
)
from tracecat.temporal.patches import DurableAgentWorkflowPatch
from tracecat.workflow.executions.enums import TemporalSearchAttr

pytestmark = [pytest.mark.temporal, pytest.mark.integration]


def _activity_name(activity_def: object) -> str:
    return getattr(activity_def, "__temporal_activity_definition").name


def _scheduled_attrs(
    history: WorkflowHistory,
) -> dict[str, list[ActivityTaskScheduledEventAttributes]]:
    grouped: dict[str, list[ActivityTaskScheduledEventAttributes]] = {}
    for event in history.events:
        if not event.HasField("activity_task_scheduled_event_attributes"):
            continue
        attrs = event.activity_task_scheduled_event_attributes
        grouped.setdefault(attrs.activity_type.name, []).append(attrs)
    return grouped


def _has_activity_cancel_requested(history: WorkflowHistory) -> bool:
    return any(
        event.HasField("activity_task_cancel_requested_event_attributes")
        for event in history.events
    )


def _activity_schedule_to_close_timeout_elapsed(
    history: WorkflowHistory,
    activity_name: str,
) -> timedelta:
    """Return elapsed workflow time from ActivityTaskScheduled to ScheduleToClose stop."""
    scheduled_time_by_id: dict[int, datetime] = {}
    for event in history.events:
        if event.HasField("activity_task_scheduled_event_attributes"):
            attrs = event.activity_task_scheduled_event_attributes
            if attrs.activity_type.name == activity_name:
                scheduled_time_by_id[event.event_id] = event.event_time.ToDatetime()
        elif event.HasField("activity_task_failed_event_attributes"):
            failed_attrs = event.activity_task_failed_event_attributes
            scheduled_at = scheduled_time_by_id.get(failed_attrs.scheduled_event_id)
            if scheduled_at is not None:
                assert failed_attrs.retry_state == RetryState.RETRY_STATE_TIMEOUT
                return event.event_time.ToDatetime() - scheduled_at
        elif event.HasField("activity_task_timed_out_event_attributes"):
            timeout_attrs = event.activity_task_timed_out_event_attributes
            scheduled_at = scheduled_time_by_id.get(timeout_attrs.scheduled_event_id)
            if scheduled_at is not None:
                failure = timeout_attrs.failure
                assert failure.HasField("timeout_failure_info")
                assert (
                    failure.timeout_failure_info.timeout_type
                    == TimeoutType.TIMEOUT_TYPE_SCHEDULE_TO_CLOSE
                )
                return event.event_time.ToDatetime() - scheduled_at
    raise AssertionError(
        f"Expected ScheduleToClose timeout stop for activity {activity_name!r}"
    )


def _local_activity_types(history: WorkflowHistory) -> list[str]:
    types: list[str] = []
    for event in history.events:
        if not event.HasField("marker_recorded_event_attributes"):
            continue
        attrs = event.marker_recorded_event_attributes
        if attrs.marker_name != "core_local_activity":
            continue
        data_payloads = attrs.details.get("data")
        assert data_payloads is not None and data_payloads.payloads
        metadata = orjson.loads(data_payloads.payloads[0].data)
        activity_type = metadata.get("activity_type")
        assert isinstance(activity_type, str)
        types.append(activity_type)
    return types


def _role() -> Role:
    return Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )


def _agent_config_payload() -> AgentConfigPayload:
    return AgentConfigPayload(
        model_name="claude-3-5-sonnet-20241022",
        model_provider="anthropic",
        actions=["core.http_request"],
        retries=3,
    )


def _agent_workflow_args(
    role: Role,
    *,
    session_id: uuid.UUID | None = None,
    source_wf_exec_id: str | None = None,
    curr_run_id: uuid.UUID | None = None,
    trigger_chain: list[uuid.UUID] | None = None,
) -> AgentWorkflowArgs:
    sid = session_id or uuid.uuid4()
    return AgentWorkflowArgs(
        role=role,
        agent_args=RunAgentArgs(
            session_id=sid,
            curr_run_id=curr_run_id,
            active_stream_id=uuid.uuid4(),
            user_prompt="Investigate alert",
            config=AgentConfig(
                model_name="claude-3-5-sonnet-20241022",
                model_provider="anthropic",
                actions=["core.http_request"],
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
        source_wf_exec_id=source_wf_exec_id,
        trigger_chain=trigger_chain or [],
    )


def _make_base_agent_activities(
    *,
    emitted_errors: list[EmitSessionErrorInputs],
    emitted_cancels: list[EmitSessionCancelledInputs],
    finalized_turns: list[FinalizeTurnInput],
    prepare_fn: Callable[[PrepareAgentRunActivityInput], Any] | None = None,
    load_session_fn: Callable[[LoadSessionInput], Any] | None = None,
    run_agent_fn: Callable[[AgentExecutorInput], Any] | None = None,
    resolve_agent_config_fn: Callable[[ResolveAgentConfigActivityInput], Any]
    | None = None,
    resolve_agents_config_fn: Callable[[ResolveAgentsConfigActivityInput], Any]
    | None = None,
) -> Sequence[Callable[..., Any]]:
    tool_def = MCPToolDefinition(
        name="core__http_request",
        description="Make HTTP requests",
        parameters_json_schema={"type": "object", "properties": {}},
    )
    registry_lock = RegistryLock(
        origins={"tracecat_registry": "test"},
        actions={"core.http_request": "tracecat_registry"},
    )

    @activity.defn(name="prepare_agent_run_activity")
    async def stub_prepare(
        inp: PrepareAgentRunActivityInput,
    ) -> PrepareAgentRunResult:
        if prepare_fn is not None:
            return await prepare_fn(inp)
        return PrepareAgentRunResult(
            config=_agent_config_payload(),
            session=LoadSessionResult(found=False),
            agents=ResolvedAgentsRuntimeConfig(),
        )

    @activity.defn(name="resolve_agent_config_activity")
    async def stub_resolve_agent_config(
        inp: ResolveAgentConfigActivityInput,
    ) -> AgentConfigPayload:
        if resolve_agent_config_fn is not None:
            return await resolve_agent_config_fn(inp)
        return _agent_config_payload()

    @activity.defn(name="resolve_agents_config_activity")
    async def stub_resolve_agents_config(
        inp: ResolveAgentsConfigActivityInput,
    ) -> ResolvedAgentsRuntimeConfig:
        if resolve_agents_config_fn is not None:
            return await resolve_agents_config_fn(inp)
        return ResolvedAgentsRuntimeConfig()

    @activity.defn(name="create_session_activity")
    async def stub_create_session(inp: CreateSessionInput) -> CreateSessionResult:
        return CreateSessionResult(session_id=inp.session_id, success=True)

    @activity.defn(name="load_session_activity")
    async def stub_load_session(inp: LoadSessionInput) -> LoadSessionResult:
        if load_session_fn is not None:
            return await load_session_fn(inp)
        return LoadSessionResult(found=True, sdk_session_id="sdk-session-1")

    @activity.defn(name="load_session_messages_activity")
    async def stub_load_messages(
        _inp: LoadSessionMessagesInput,
    ) -> LoadSessionMessagesResult:
        return LoadSessionMessagesResult(messages=[])

    @activity.defn(name="build_agent_tool_definitions")
    async def stub_build_tools(
        args: BuildAgentToolDefsArgs,
    ) -> BuildAgentToolDefsResult:
        return BuildAgentToolDefsResult(
            scopes={
                scope.scope: BuildToolDefsResult(
                    tool_definitions={"core.http_request": tool_def},
                    registry_lock=registry_lock,
                )
                for scope in args.scopes
            }
        )

    @activity.defn(name="run_agent_activity")
    async def stub_run_agent(inp: AgentExecutorInput) -> AgentExecutorResult:
        if run_agent_fn is not None:
            return await run_agent_fn(inp)
        return AgentExecutorResult(success=True, output={"answer": "done"})

    @activity.defn(name="record_approval_requests")
    async def stub_record_approvals(
        _inp: PersistApprovalsActivityInputs,
    ) -> None:
        return None

    @activity.defn(name="apply_approval_decisions")
    async def stub_apply_approvals(
        _inp: ApplyApprovalResultsActivityInputs,
    ) -> None:
        return None

    @activity.defn(name="reconcile_tool_results_activity")
    async def stub_reconcile(
        _inp: ReconcileToolResultsInput,
    ) -> ReconcileToolResultsResult:
        return ReconcileToolResultsResult(results=[])

    @activity.defn(name="emit_session_error")
    async def stub_emit_error(inp: EmitSessionErrorInputs) -> None:
        emitted_errors.append(inp)

    @activity.defn(name="emit_session_cancelled")
    async def stub_emit_cancelled(inp: EmitSessionCancelledInputs) -> None:
        emitted_cancels.append(inp)

    @activity.defn(name="emit_session_done")
    async def stub_emit_done(_inp: EmitSessionDoneInputs) -> None:
        return None

    @activity.defn(name="finalize_turn_activity")
    async def stub_finalize_turn(inp: FinalizeTurnInput) -> FinalizeTurnResult:
        finalized_turns.append(inp)
        return FinalizeTurnResult(terminal_done_emitted=True)

    return [
        stub_prepare,
        stub_resolve_agent_config,
        stub_resolve_agents_config,
        stub_create_session,
        stub_load_session,
        stub_load_messages,
        stub_build_tools,
        stub_run_agent,
        stub_record_approvals,
        stub_apply_approvals,
        stub_reconcile,
        stub_emit_error,
        stub_emit_cancelled,
        stub_emit_done,
        stub_finalize_turn,
    ]


@pytest.fixture
async def time_skipping_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    """Time-skipping Temporal environment with Tracecat search attributes."""
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=get_data_converter(compression_enabled=False),
    ) as env:
        await env.client.operator_service.add_search_attributes(
            AddSearchAttributesRequest(
                search_attributes={
                    attr.value: IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD
                    for attr in TemporalSearchAttr
                }
            )
        )
        yield env


@pytest.fixture
async def local_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    """Real local Temporal dev server (full Update + Replayer support)."""
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[attr.key for attr in TemporalSearchAttr],
        dev_server_log_level="error",
    ) as env:
        yield env


async def _replay_agent(client: Client, history: WorkflowHistory) -> None:
    result = await Replayer(
        workflows=[DurableAgentWorkflow],
        workflow_runner=new_agent_sandbox_runner(),
        data_converter=client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert result.replay_failure is None


async def _replay_dsl(client: Client, history: WorkflowHistory) -> None:
    result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_dsl_sandbox_runner(),
        data_converter=client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert result.replay_failure is None


@pytest.mark.anyio
async def test_dsl_child_prep_fails_10_times_then_succeeds_and_parent_sees_no_failure(
    time_skipping_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DSL preset-agent prep and child DurableAgentWorkflow prep retry uncapped (>10 attempts)."""
    dsl_queue = f"dsl-platform-retry-{uuid.uuid4()}"
    agent_queue = f"agent-platform-retry-{uuid.uuid4()}"
    exec_queue = f"exec-platform-retry-{uuid.uuid4()}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_QUEUE", agent_queue)
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", agent_queue)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", exec_queue)
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)

    preset_id = uuid.uuid4()
    preset_version_id = uuid.uuid4()
    build_args_attempts = 0
    resolve_ref_attempts = 0
    child_prep_attempts = 0

    @activity.defn(name=_activity_name(resolve_run_limits_activity))
    async def stub_run_limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
        return RunLimitsSnapshot(max_action_executions_per_workflow=50)

    @activity.defn(name=_activity_name(resolve_time_anchor_activity))
    async def stub_time_anchor(_inp: ResolveTimeAnchorActivityInputs) -> datetime:
        return datetime(2026, 12, 9, tzinfo=UTC)

    @activity.defn(name=_activity_name(DSLActivities.build_preset_agent_args_activity))
    async def flaky_build_preset_args(
        _inp: BuildAgentArgsActivityInput,
    ) -> PresetAgentActionArgs:
        nonlocal build_args_attempts
        build_args_attempts += 1
        if build_args_attempts <= 10:
            raise_application_error_from_classification(
                agent_preparation_failed(retryable=True)
            )
        return PresetAgentActionArgs(
            preset="triage-agent",
            user_prompt="Investigate incident",
        )

    @activity.defn(name=_activity_name(resolve_agent_preset_version_ref_activity))
    async def flaky_resolve_preset_ref(
        _inp: ResolveAgentPresetVersionRefActivityInput,
    ) -> AgentPresetVersionRef:
        nonlocal resolve_ref_attempts
        resolve_ref_attempts += 1
        if resolve_ref_attempts <= 10:
            raise_application_error_from_classification(
                agent_preparation_failed(retryable=True)
            )
        return AgentPresetVersionRef(
            preset_id=preset_id,
            preset_version_id=preset_version_id,
        )

    async def flaky_child_prepare(
        _inp: PrepareAgentRunActivityInput,
    ) -> PrepareAgentRunResult:
        nonlocal child_prep_attempts
        child_prep_attempts += 1
        if child_prep_attempts <= 10:
            raise_application_error_from_classification(
                agent_preparation_failed(retryable=True)
            )
        return PrepareAgentRunResult(
            config=_agent_config_payload(),
            session=LoadSessionResult(found=False),
            agents=ResolvedAgentsRuntimeConfig(),
        )

    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []

    @activity.defn(name=_activity_name(select_workflow_agent_backend_activity))
    async def stub_select_backend(
        _args: AgentWorkflowArgs,
    ) -> SelectWorkflowAgentBackendResult:
        return SelectWorkflowAgentBackendResult()

    agent_activities = [
        *_make_base_agent_activities(
            emitted_errors=emitted_errors,
            emitted_cancels=emitted_cancels,
            finalized_turns=finalized_turns,
            prepare_fn=flaky_child_prepare,
        ),
        stub_select_backend,
    ]

    run_args = DSLRunArgs(
        role=_role(),
        wf_id=WorkflowUUID.new_uuid4(),
        dsl=DSLInput(
            title="DSL child platform retry probe",
            description="Verify uncapped prep retries in DSL and child agent",
            entrypoint=DSLEntrypoint(ref="triage"),
            actions=[
                ActionStatement(
                    ref="triage",
                    action=PlatformAction.AI_PRESET_AGENT.value,
                    args={"preset": "triage-agent", "user_prompt": "Investigate"},
                )
            ],
        ),
        trigger_inputs=InlineObject(data={"alert": "high"}),
        registry_lock=RegistryLock(origins={}, actions={}),
        time_anchor=datetime(2026, 12, 9, tzinfo=UTC),
    )

    with ThreadPoolExecutor(max_workers=4) as executor:
        async with (
            Worker(
                client=time_skipping_env.client,
                task_queue=dsl_queue,
                activities=[
                    stub_run_limits,
                    stub_time_anchor,
                    DSLActivities.compile_dsl_dependencies_activity,
                    flaky_build_preset_args,
                    flaky_resolve_preset_ref,
                ],
                workflows=[DSLWorkflow],
                workflow_runner=new_dsl_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
            Worker(
                client=time_skipping_env.client,
                task_queue=agent_queue,
                activities=agent_activities,
                workflows=[DurableAgentWorkflow],
                workflow_runner=new_agent_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
                activity_executor=executor,
            ),
        ):
            handle = await time_skipping_env.client.start_workflow(
                DSLWorkflow.run,
                run_args,
                id=generate_exec_id(run_args.wf_id),
                task_queue=dsl_queue,
                execution_timeout=timedelta(minutes=30),
            )
            result = await handle.result()
            dsl_history = await handle.fetch_history()

    assert isinstance(result, InlineObject)
    assert build_args_attempts == 11
    assert resolve_ref_attempts == 11
    assert child_prep_attempts == 11
    assert emitted_errors == []

    scheduled = _scheduled_attrs(dsl_history)
    for act_name in (
        "resolve_run_limits_activity",
        "build_preset_agent_args_activity",
        "resolve_agent_preset_version_ref_activity",
    ):
        assert act_name in scheduled
        policy = scheduled[act_name][0].retry_policy
        assert policy.maximum_attempts == 0
        assert policy.initial_interval.ToTimedelta() == timedelta(seconds=1)
        assert policy.maximum_interval.ToTimedelta() == timedelta(seconds=30)
        assert list(policy.non_retryable_error_types) == []

    await _replay_dsl(time_skipping_env.client, dsl_history)


@pytest.mark.anyio
async def test_trigger_started_agent_run_prep_fails_10_times_then_succeeds(
    time_skipping_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trigger-started runs (non-empty trigger_chain) retry prep uncapped (>10 attempts)."""
    queue = f"trigger-uncapped-{uuid.uuid4()}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", queue)
    role = _role()
    args = _agent_workflow_args(
        role,
        source_wf_exec_id=None,
        trigger_chain=[uuid.uuid4()],
    )
    prep_attempts = 0
    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []

    async def flaky_prepare(
        _inp: PrepareAgentRunActivityInput,
    ) -> PrepareAgentRunResult:
        nonlocal prep_attempts
        prep_attempts += 1
        if prep_attempts <= 10:
            raise_application_error_from_classification(
                agent_preparation_failed(retryable=True)
            )
        return PrepareAgentRunResult(
            config=_agent_config_payload(),
            session=LoadSessionResult(found=False),
            agents=ResolvedAgentsRuntimeConfig(),
        )

    activities = _make_base_agent_activities(
        emitted_errors=emitted_errors,
        emitted_cancels=emitted_cancels,
        finalized_turns=finalized_turns,
        prepare_fn=flaky_prepare,
    )

    async with Worker(
        client=time_skipping_env.client,
        task_queue=queue,
        activities=activities,
        workflows=[DurableAgentWorkflow],
        workflow_runner=new_agent_sandbox_runner(),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ):
        handle = await time_skipping_env.client.start_workflow(
            DurableAgentWorkflow.run,
            args,
            id=AgentWorkflowID(args.agent_args.session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(minutes=30),
        )
        result = await handle.result()
        history = await handle.fetch_history()

    assert result.output == {"answer": "done"}
    assert prep_attempts == 11
    assert emitted_errors == []
    assert emitted_cancels == []
    assert len(finalized_turns) == 1

    prep_attrs = _scheduled_attrs(history)["prepare_agent_run_activity"][0]
    assert prep_attrs.retry_policy.maximum_attempts == 0
    assert prep_attrs.retry_policy.initial_interval.ToTimedelta() == timedelta(
        seconds=1
    )
    assert prep_attrs.retry_policy.maximum_interval.ToTimedelta() == timedelta(
        seconds=30
    )
    assert list(prep_attrs.retry_policy.non_retryable_error_types) == []
    assert prep_attrs.schedule_to_close_timeout.ToTimedelta() == timedelta(minutes=30)
    assert DurableAgentWorkflowPatch.PREP_PLATFORM_RETRY_CANCEL in (
        await recorded_patch_ids(time_skipping_env.client, history)
    )

    await _replay_agent(time_skipping_env.client, history)


@pytest.mark.anyio
async def test_trigger_started_agent_run_prep_cancel_stops_immediately(
    local_env: WorkflowEnvironment,
) -> None:
    """Session cancel stops an uncapped trigger-started run stuck retrying prep."""
    queue = f"trigger-prep-cancel-{uuid.uuid4()}"
    role = _role()
    args = _agent_workflow_args(
        role,
        source_wf_exec_id=None,
        trigger_chain=[uuid.uuid4()],
    )
    prep_started = asyncio.Event()
    prep_attempts = 0
    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []

    async def always_fail_prepare(
        _inp: PrepareAgentRunActivityInput,
    ) -> PrepareAgentRunResult:
        nonlocal prep_attempts
        prep_attempts += 1
        prep_started.set()
        raise_application_error_from_classification(
            agent_preparation_failed(retryable=True)
        )

    activities = _make_base_agent_activities(
        emitted_errors=emitted_errors,
        emitted_cancels=emitted_cancels,
        finalized_turns=finalized_turns,
        prepare_fn=always_fail_prepare,
    )

    async with Worker(
        client=local_env.client,
        task_queue=queue,
        activities=activities,
        workflows=[DurableAgentWorkflow],
        workflow_runner=new_agent_sandbox_runner(),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ):
        handle = await local_env.client.start_workflow(
            DurableAgentWorkflow.run,
            args,
            id=AgentWorkflowID(args.agent_args.session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
        )
        await asyncio.wait_for(prep_started.wait(), timeout=10)
        await handle.execute_update(
            "request_cancel",
            WorkflowCancelRequest(reason="user_cancel"),
        )
        output = await asyncio.wait_for(handle.result(), timeout=10)
        history = await handle.fetch_history()

    assert output.output is None
    assert prep_attempts >= 1
    assert _has_activity_cancel_requested(history)
    assert emitted_errors == []
    assert len(emitted_cancels) == 1
    assert emitted_cancels[0].emit_stream is True
    assert len(finalized_turns) == 1
    assert DurableAgentWorkflowPatch.PREP_PLATFORM_RETRY_CANCEL in (
        await recorded_patch_ids(local_env.client, history)
    )

    await _replay_agent(local_env.client, history)


@pytest.mark.anyio
async def test_direct_chat_prep_fails_forever_times_out_at_two_minutes_with_streamed_error(
    time_skipping_env: WorkflowEnvironment,
) -> None:
    """Direct interactive chat prep caps retries at 2m and streams the terminal error."""
    queue = f"direct-chat-deadline-{uuid.uuid4()}"
    role = _role()
    args = _agent_workflow_args(role, source_wf_exec_id=None)
    prep_attempts = 0
    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []

    async def always_fail_prepare(
        _inp: PrepareAgentRunActivityInput,
    ) -> PrepareAgentRunResult:
        nonlocal prep_attempts
        prep_attempts += 1
        raise_application_error_from_classification(
            agent_preparation_failed(retryable=True)
        )

    activities = _make_base_agent_activities(
        emitted_errors=emitted_errors,
        emitted_cancels=emitted_cancels,
        finalized_turns=finalized_turns,
        prepare_fn=always_fail_prepare,
    )

    async with Worker(
        client=time_skipping_env.client,
        task_queue=queue,
        activities=activities,
        workflows=[DurableAgentWorkflow],
        workflow_runner=new_agent_sandbox_runner(),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ):
        handle = await time_skipping_env.client.start_workflow(
            DurableAgentWorkflow.run,
            args,
            id=AgentWorkflowID(args.agent_args.session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(minutes=10),
        )
        with pytest.raises(WorkflowFailureError) as exc_info:
            await handle.result()
        history = await handle.fetch_history()

    elapsed = _activity_schedule_to_close_timeout_elapsed(
        history, "prepare_agent_run_activity"
    )
    assert prep_attempts >= 4
    assert timedelta(seconds=60) <= elapsed <= timedelta(minutes=2, seconds=5)

    classification = extract_error_classification(exc_info.value.cause)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED

    assert len(emitted_errors) == 1
    assert emitted_errors[0].should_stream is True
    assert emitted_errors[0].active_stream_id == args.agent_args.active_stream_id
    assert len(finalized_turns) == 1

    prep_attrs = _scheduled_attrs(history)["prepare_agent_run_activity"][0]
    assert prep_attrs.schedule_to_close_timeout.ToTimedelta() == timedelta(minutes=2)
    assert prep_attrs.retry_policy.maximum_attempts == 0
    assert DurableAgentWorkflowPatch.PREP_PLATFORM_RETRY_CANCEL in (
        await recorded_patch_ids(time_skipping_env.client, history)
    )

    await _replay_agent(time_skipping_env.client, history)


@pytest.mark.anyio
async def test_direct_chat_prep_cancel_stops_immediately(
    local_env: WorkflowEnvironment,
) -> None:
    """Direct interactive chat cancel interrupts retrying prep at once."""
    queue = f"direct-chat-prep-cancel-{uuid.uuid4()}"
    role = _role()
    args = _agent_workflow_args(role, source_wf_exec_id=None)
    prep_started = asyncio.Event()
    prep_attempts = 0
    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []

    async def always_fail_prepare(
        _inp: PrepareAgentRunActivityInput,
    ) -> PrepareAgentRunResult:
        nonlocal prep_attempts
        prep_attempts += 1
        prep_started.set()
        raise_application_error_from_classification(
            agent_preparation_failed(retryable=True)
        )

    activities = _make_base_agent_activities(
        emitted_errors=emitted_errors,
        emitted_cancels=emitted_cancels,
        finalized_turns=finalized_turns,
        prepare_fn=always_fail_prepare,
    )

    async with Worker(
        client=local_env.client,
        task_queue=queue,
        activities=activities,
        workflows=[DurableAgentWorkflow],
        workflow_runner=new_agent_sandbox_runner(),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ):
        handle = await local_env.client.start_workflow(
            DurableAgentWorkflow.run,
            args,
            id=AgentWorkflowID(args.agent_args.session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )
        await asyncio.wait_for(prep_started.wait(), timeout=10)
        await handle.execute_update(
            "request_cancel",
            WorkflowCancelRequest(reason="user_cancel"),
        )
        output = await asyncio.wait_for(handle.result(), timeout=10)
        history = await handle.fetch_history()

    assert output.output is None
    assert prep_attempts >= 1
    assert _has_activity_cancel_requested(history)
    assert emitted_errors == []
    assert len(emitted_cancels) == 1
    assert emitted_cancels[0].emit_stream is True
    assert len(finalized_turns) == 1
    assert DurableAgentWorkflowPatch.PREP_PLATFORM_RETRY_CANCEL in (
        await recorded_patch_ids(local_env.client, history)
    )

    await _replay_agent(local_env.client, history)


@pytest.mark.anyio
async def test_direct_chat_mid_turn_reload_gets_fresh_two_minute_deadline_and_streams_error(
    time_skipping_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-approval load_session_activity gets a fresh 2m timeout even after an approval wait > 2m."""
    queue = f"direct-chat-reload-deadline-{uuid.uuid4()}"
    exec_queue = f"direct-chat-reload-exec-{uuid.uuid4()}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", queue)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", exec_queue)
    role = _role()
    args = _agent_workflow_args(role, source_wf_exec_id=None)

    approval_paused = asyncio.Event()
    reload_attempts = 0
    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []

    async def approval_run_agent(_inp: AgentExecutorInput) -> AgentExecutorResult:
        return AgentExecutorResult(
            success=True,
            approval_requested=True,
            approval_items=[
                ToolCallContent(
                    id="call-reload-timeout",
                    name="core__http_request",
                    input={"url": "https://example.com"},
                )
            ],
        )

    async def always_fail_reload(_inp: LoadSessionInput) -> LoadSessionResult:
        nonlocal reload_attempts
        reload_attempts += 1
        raise_application_error_from_classification(
            agent_preparation_failed(retryable=True)
        )

    @activity.defn(name="emit_session_done")
    async def signal_pause_done(_inp: EmitSessionDoneInputs) -> None:
        approval_paused.set()

    @activity.defn(name="execute_action_activity")
    async def stub_exec_action(
        _inp: RunActionInput, _role: Role
    ) -> InlineObject[dict[str, str]]:
        return InlineObject(data={"status": "ok"})

    base_activities = [
        act
        for act in _make_base_agent_activities(
            emitted_errors=emitted_errors,
            emitted_cancels=emitted_cancels,
            finalized_turns=finalized_turns,
            load_session_fn=always_fail_reload,
            run_agent_fn=approval_run_agent,
        )
        if _activity_name(act) != "emit_session_done"
    ]

    async with (
        Worker(
            client=time_skipping_env.client,
            task_queue=queue,
            activities=[*base_activities, signal_pause_done],
            workflows=[DurableAgentWorkflow],
            workflow_runner=new_agent_sandbox_runner(),
            interceptors=[RuntimeErrorAttributionInterceptor()],
        ),
        Worker(
            client=time_skipping_env.client,
            task_queue=exec_queue,
            activities=[stub_exec_action],
        ),
    ):
        handle = await time_skipping_env.client.start_workflow(
            DurableAgentWorkflow.run,
            args,
            id=AgentWorkflowID(args.agent_args.session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(minutes=30),
        )
        await asyncio.wait_for(approval_paused.wait(), timeout=15)
        # Advance clock well past the initial 2-minute _prep_deadline.
        await time_skipping_env.sleep(timedelta(minutes=5))
        rotated_stream_id = uuid.uuid4()
        await handle.execute_update(
            "set_approvals",
            WorkflowApprovalSubmission(
                approvals={"call-reload-timeout": True},
                approved_by=role.user_id,
                new_stream_id=rotated_stream_id,
            ),
        )
        with pytest.raises(WorkflowFailureError) as exc_info:
            await handle.result()
        history = await handle.fetch_history()

    reload_elapsed = _activity_schedule_to_close_timeout_elapsed(
        history, "load_session_activity"
    )
    assert reload_attempts >= 4
    assert timedelta(seconds=60) <= reload_elapsed <= timedelta(minutes=2, seconds=5)

    classification = extract_error_classification(exc_info.value.cause)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED

    assert len(emitted_errors) == 1
    assert emitted_errors[0].should_stream is True
    assert emitted_errors[0].active_stream_id == rotated_stream_id
    assert len(finalized_turns) == 1

    reload_attrs = _scheduled_attrs(history)["load_session_activity"][-1]
    assert reload_attrs.schedule_to_close_timeout.ToTimedelta() == timedelta(minutes=2)
    assert reload_attrs.retry_policy.maximum_attempts == 0

    await _replay_agent(time_skipping_env.client, history)


@pytest.mark.anyio
async def test_direct_chat_mid_turn_reload_cancel_stops_immediately(
    local_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct interactive chat cancel stops a failing post-approval reload at once."""
    queue = f"direct-chat-reload-cancel-{uuid.uuid4()}"
    exec_queue = f"direct-chat-reload-cancel-exec-{uuid.uuid4()}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", queue)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", exec_queue)
    role = _role()
    args = _agent_workflow_args(role, source_wf_exec_id=None)

    approval_paused = asyncio.Event()
    reload_started = asyncio.Event()
    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []

    async def approval_run_agent(_inp: AgentExecutorInput) -> AgentExecutorResult:
        return AgentExecutorResult(
            success=True,
            approval_requested=True,
            approval_items=[
                ToolCallContent(
                    id="call-reload-cancel",
                    name="core__http_request",
                    input={"url": "https://example.com"},
                )
            ],
        )

    async def always_fail_reload(_inp: LoadSessionInput) -> LoadSessionResult:
        reload_started.set()
        raise_application_error_from_classification(
            agent_preparation_failed(retryable=True)
        )

    @activity.defn(name="emit_session_done")
    async def signal_pause_done(_inp: EmitSessionDoneInputs) -> None:
        approval_paused.set()

    @activity.defn(name="execute_action_activity")
    async def stub_exec_action(
        _inp: RunActionInput, _role: Role
    ) -> InlineObject[dict[str, str]]:
        return InlineObject(data={"status": "ok"})

    base_activities = [
        act
        for act in _make_base_agent_activities(
            emitted_errors=emitted_errors,
            emitted_cancels=emitted_cancels,
            finalized_turns=finalized_turns,
            load_session_fn=always_fail_reload,
            run_agent_fn=approval_run_agent,
        )
        if _activity_name(act) != "emit_session_done"
    ]

    async with (
        Worker(
            client=local_env.client,
            task_queue=queue,
            activities=[*base_activities, signal_pause_done],
            workflows=[DurableAgentWorkflow],
            workflow_runner=new_agent_sandbox_runner(),
            interceptors=[RuntimeErrorAttributionInterceptor()],
        ),
        Worker(
            client=local_env.client,
            task_queue=exec_queue,
            activities=[stub_exec_action],
        ),
    ):
        handle = await local_env.client.start_workflow(
            DurableAgentWorkflow.run,
            args,
            id=AgentWorkflowID(args.agent_args.session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )
        await asyncio.wait_for(approval_paused.wait(), timeout=10)
        rotated_stream_id = uuid.uuid4()
        await handle.execute_update(
            "set_approvals",
            WorkflowApprovalSubmission(
                approvals={"call-reload-cancel": True},
                approved_by=role.user_id,
                new_stream_id=rotated_stream_id,
            ),
        )
        await asyncio.wait_for(reload_started.wait(), timeout=10)
        await handle.execute_update(
            "request_cancel",
            WorkflowCancelRequest(reason="user_cancel"),
        )
        output = await asyncio.wait_for(handle.result(), timeout=10)
        history = await handle.fetch_history()

    assert output.output is None
    assert _has_activity_cancel_requested(history)
    assert emitted_errors == []
    assert len(emitted_cancels) == 1
    assert emitted_cancels[0].emit_stream is True
    assert emitted_cancels[0].active_stream_id == rotated_stream_id
    assert len(finalized_turns) == 1

    await _replay_agent(local_env.client, history)


@pytest.mark.anyio
async def test_case_comment_child_prep_failure_stays_bounded_and_records_parent_failure(
    time_skipping_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case-comment child keeps bounded prep retries so _record_failure runs on exhaustion."""
    queue = f"case-comment-bounded-{uuid.uuid4()}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_QUEUE", queue)
    role = _role()
    invocation_id = uuid.uuid4()
    prep_attempts = 0
    recorded_failures: list[case_schemas.FailCommentAgentInvocationInput] = []
    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []

    @activity.defn(name=case_schemas.PREPARE_COMMENT_AGENT_INVOCATION_ACTIVITY)
    async def stub_prepare_comment(
        inp: case_schemas.PrepareCommentAgentInvocationInput,
    ) -> case_schemas.PrepareCommentAgentInvocationResult:
        return case_schemas.PrepareCommentAgentInvocationResult(
            workflow_args=_agent_workflow_args(
                inp.role,
                session_id=inp.invocation_id,
                source_wf_exec_id=None,
                curr_run_id=inp.invocation_id,
            )
        )

    @activity.defn(name=case_schemas.FAIL_COMMENT_AGENT_INVOCATION_ACTIVITY)
    async def stub_record_failure(
        inp: case_schemas.FailCommentAgentInvocationInput,
    ) -> case_schemas.FailCommentAgentInvocationResult:
        recorded_failures.append(inp)
        return case_schemas.FailCommentAgentInvocationResult(transitioned=True)

    async def always_fail_prepare(
        _inp: PrepareAgentRunActivityInput,
    ) -> PrepareAgentRunResult:
        nonlocal prep_attempts
        prep_attempts += 1
        raise_application_error_from_classification(
            agent_preparation_failed(retryable=True)
        )

    agent_activities = _make_base_agent_activities(
        emitted_errors=emitted_errors,
        emitted_cancels=emitted_cancels,
        finalized_turns=finalized_turns,
        prepare_fn=always_fail_prepare,
    )

    async with Worker(
        client=time_skipping_env.client,
        task_queue=queue,
        activities=[
            *agent_activities,
            stub_prepare_comment,
            stub_record_failure,
        ],
        workflows=[CaseCommentAgentInvocationWorkflow, DurableAgentWorkflow],
        workflow_runner=new_agent_sandbox_runner(),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ):
        handle = await time_skipping_env.client.start_workflow(
            CaseCommentAgentInvocationWorkflow.run,
            case_schemas.CaseCommentAgentInvocationWorkflowInput(
                role=role,
                invocation_id=invocation_id,
            ),
            id=f"case-comment-invocation-{invocation_id}",
            task_queue=queue,
            execution_timeout=timedelta(minutes=30),
        )
        with pytest.raises(WorkflowFailureError):
            await handle.result()

    expected_bounded_attempts = RETRY_POLICIES[
        "activity:retry_rollout"
    ].maximum_attempts
    assert prep_attempts == expected_bounded_attempts
    assert len(recorded_failures) == 1
    assert recorded_failures[0].invocation_id == invocation_id
    assert recorded_failures[0].kind == "agent_turn"
    assert len(emitted_errors) == 1
    assert len(finalized_turns) == 1


@pytest.mark.anyio
async def test_replay_pre_prep_cancel_patch_batch_prep_approval_and_reload(
    local_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-flight batch-prep direct-chat history without PREP_PLATFORM_RETRY_CANCEL replays across approval + reload."""
    queue = f"agent-replay-batch-approval-{uuid.uuid4()}"
    exec_queue = f"agent-replay-batch-approval-exec-{uuid.uuid4()}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", queue)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", exec_queue)
    role = _role()
    args = _agent_workflow_args(role, source_wf_exec_id=None)

    approval_paused = asyncio.Event()
    turn_calls = 0
    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []

    async def approval_then_complete(_inp: AgentExecutorInput) -> AgentExecutorResult:
        nonlocal turn_calls
        turn_calls += 1
        if turn_calls == 1:
            return AgentExecutorResult(
                success=True,
                approval_requested=True,
                approval_items=[
                    ToolCallContent(
                        id="call-replay-approval",
                        name="core__http_request",
                        input={"url": "https://example.com"},
                    )
                ],
            )
        return AgentExecutorResult(success=True, output={"answer": "resumed"})

    @activity.defn(name="emit_session_done")
    async def signal_pause_done(_inp: EmitSessionDoneInputs) -> None:
        approval_paused.set()

    @activity.defn(name="execute_action_activity")
    async def stub_exec_action(
        _inp: RunActionInput, _role: Role
    ) -> InlineObject[dict[str, str]]:
        return InlineObject(data={"status": "ok"})

    base_activities = [
        act
        for act in _make_base_agent_activities(
            emitted_errors=emitted_errors,
            emitted_cancels=emitted_cancels,
            finalized_turns=finalized_turns,
            run_agent_fn=approval_then_complete,
        )
        if _activity_name(act) != "emit_session_done"
    ]

    orig_patched = temporal_workflow.patched
    with monkeypatch.context() as pre_patch:
        pre_patch.setattr(
            temporal_workflow,
            "patched",
            lambda patch_id: (
                False
                if patch_id is DurableAgentWorkflowPatch.PREP_PLATFORM_RETRY_CANCEL
                else orig_patched(patch_id)
            ),
        )
        async with (
            Worker(
                client=local_env.client,
                task_queue=queue,
                activities=[*base_activities, signal_pause_done],
                workflows=[DurableAgentWorkflow],
                workflow_runner=new_agent_sandbox_runner(),
                interceptors=[RuntimeErrorAttributionInterceptor()],
            ),
            Worker(
                client=local_env.client,
                task_queue=exec_queue,
                activities=[stub_exec_action],
            ),
        ):
            handle = await local_env.client.start_workflow(
                DurableAgentWorkflow.run,
                args,
                id=AgentWorkflowID(args.agent_args.session_id),
                task_queue=queue,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                execution_timeout=timedelta(seconds=30),
            )
            await asyncio.wait_for(approval_paused.wait(), timeout=10)
            await handle.execute_update(
                "set_approvals",
                WorkflowApprovalSubmission(
                    approvals={"call-replay-approval": True},
                    approved_by=role.user_id,
                    new_stream_id=uuid.uuid4(),
                ),
            )
            output = await asyncio.wait_for(handle.result(), timeout=10)
            pre_patch_history = await handle.fetch_history()

    assert output.output == {"answer": "resumed"}
    assert turn_calls == 2
    patch_ids = await recorded_patch_ids(local_env.client, pre_patch_history)
    assert DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES in patch_ids
    assert DurableAgentWorkflowPatch.PREP_PLATFORM_RETRY_CANCEL not in patch_ids
    scheduled = _scheduled_attrs(pre_patch_history)
    assert "prepare_agent_run_activity" in scheduled
    assert "load_session_activity" in scheduled
    assert scheduled["load_session_activity"][-1].retry_policy.maximum_attempts == (
        RETRY_POLICIES["activity:retry_idempotent"].maximum_attempts
    )

    # Replay on unmodified current DurableAgentWorkflow.
    await _replay_agent(local_env.client, pre_patch_history)


@pytest.mark.anyio
async def test_replay_pre_patch_agent_local_activity_and_fail_fast_prep_failure(
    local_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-patch DurableAgentWorkflow histories with local resolve_agent_config and fail_fast prep failure replay cleanly."""
    queue = f"agent-replay-pre-patch-{uuid.uuid4()}"
    role = _role()
    args = _agent_workflow_args(role, source_wf_exec_id=None)
    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []

    async def failing_load_session(_inp: LoadSessionInput) -> LoadSessionResult:
        raise ApplicationError("pre-patch load_session failure", non_retryable=True)

    activities = _make_base_agent_activities(
        emitted_errors=emitted_errors,
        emitted_cancels=emitted_cancels,
        finalized_turns=finalized_turns,
        load_session_fn=failing_load_session,
    )

    disabled_patches = {
        DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES,
        DurableAgentWorkflowPatch.PREP_PLATFORM_RETRY_CANCEL,
    }
    orig_patched = temporal_workflow.patched
    with monkeypatch.context() as pre_patch:
        pre_patch.setattr(
            temporal_workflow,
            "patched",
            lambda patch_id: (
                False if patch_id in disabled_patches else orig_patched(patch_id)
            ),
        )
        async with Worker(
            client=local_env.client,
            task_queue=queue,
            activities=activities,
            workflows=[DurableAgentWorkflow],
            workflow_runner=new_agent_sandbox_runner(),
            interceptors=[RuntimeErrorAttributionInterceptor()],
        ):
            handle = await local_env.client.start_workflow(
                DurableAgentWorkflow.run,
                args,
                id=AgentWorkflowID(args.agent_args.session_id),
                task_queue=queue,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                execution_timeout=timedelta(seconds=30),
            )
            with pytest.raises(WorkflowFailureError):
                await handle.result()
            pre_patch_history = await handle.fetch_history()

    patch_ids = await recorded_patch_ids(local_env.client, pre_patch_history)
    assert DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES not in patch_ids
    assert DurableAgentWorkflowPatch.PREP_PLATFORM_RETRY_CANCEL not in patch_ids
    assert "resolve_agent_config_activity" in _local_activity_types(pre_patch_history)
    assert "load_session_activity" in _scheduled_attrs(pre_patch_history)

    # Replay on unmodified current DurableAgentWorkflow.
    await _replay_agent(local_env.client, pre_patch_history)


_SECRET_STORE_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
_SECRET_STORE_CLIENT_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")
_SECRET_STORE_ORG_ID = uuid.UUID("00000000-0000-4000-8000-000000000003")
_SECRET_STORE_ID = uuid.UUID("00000000-0000-4000-8000-000000000004")
_SECRET_STORE_BW_SECRET_ID = "0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0"


def _secret_store_conn_key(
    host: str = "mistyped-vault.vault.azure.net",
) -> ConnectionKey:
    return ConnectionKey(
        host=host,
        port=443,
        is_ssl=True,
        ssl=True,
        proxy=None,
        proxy_auth=None,
        proxy_headers_hash=None,
    )


def _sealed_reference(ref: ExternalSecretReference) -> ExternalSecretReference:
    token = encrypt_value(b"synthetic-secret", key=get_db_encryption_key())
    return dataclasses.replace(ref, encrypted_access_token=token)


def _azure_reference() -> ExternalSecretReference:
    return _sealed_reference(
        ExternalSecretReference(
            secret_id=uuid.uuid4(),
            alias="agent-openai-credentials",
            environment="default",
            store_id=_SECRET_STORE_ID,
            provider=SecretStoreProvider.AZURE_KEY_VAULT,
            store_enabled=True,
            store_config=AzureKeyVaultStoreConfig(
                vault_url="https://mistyped-vault.vault.azure.net",
                tenant_id=_SECRET_STORE_TENANT_ID,
                client_id=_SECRET_STORE_CLIENT_ID,
            ),
            key="openai-key",
            mapping=SecretKeyMapping(
                mode=SecretMappingMode.WHOLE_STRING, keys=["OPENAI_API_KEY"]
            ),
        )
    )


def _bitwarden_reference(server: str = "eu") -> ExternalSecretReference:
    return _sealed_reference(
        ExternalSecretReference(
            secret_id=uuid.uuid4(),
            alias="agent-openai-credentials",
            environment="default",
            store_id=_SECRET_STORE_ID,
            provider=SecretStoreProvider.BITWARDEN_SECRETS_MANAGER,
            store_enabled=True,
            store_config=BitwardenSecretsManagerStoreConfig(
                server=server,
                organization_id=_SECRET_STORE_ORG_ID,
            ),
            key=_SECRET_STORE_BW_SECRET_ID,
            mapping=SecretKeyMapping(
                mode=SecretMappingMode.WHOLE_STRING, keys=["OPENAI_API_KEY"]
            ),
        )
    )


def _install_azure_vault_error(
    monkeypatch: pytest.MonkeyPatch,
    make_error: Callable[[int], Exception | None],
) -> ExternalSecretReference:
    calls = 0

    class _FakeCredential:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> _FakeCredential:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    class _FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def get_secret(self, _name: str) -> object:
            nonlocal calls
            calls += 1
            error = make_error(calls)
            if error is not None:
                raise error
            return SimpleNamespace(value="resolved-secret")

    monkeypatch.setattr(akv, "ClientSecretCredential", _FakeCredential)
    monkeypatch.setattr(akv, "SecretClient", _FakeClient)
    return _azure_reference()


def _install_secret_store_failure(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> ExternalSecretReference:
    if case == "azure_dns_failed":
        return _install_azure_vault_error(
            monkeypatch,
            lambda _n: ServiceRequestError(
                "dns failed",
                error=ClientConnectorDNSError(
                    _secret_store_conn_key(),
                    socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
                ),
            ),
        )
    if case == "azure_connection_refused":
        return _install_azure_vault_error(
            monkeypatch,
            lambda _n: ServiceRequestError(
                "connection refused",
                error=ClientConnectorError(
                    _secret_store_conn_key(),
                    ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
                ),
            ),
        )
    if case == "azure_dns_eai_again":
        return _install_azure_vault_error(
            monkeypatch,
            lambda _n: ServiceRequestError(
                "temporary dns failure",
                error=ClientConnectorDNSError(
                    _secret_store_conn_key(),
                    socket.gaierror(
                        socket.EAI_AGAIN, "Temporary failure in name resolution"
                    ),
                ),
            ),
        )
    if case == "azure_auth_failed":

        def _make_auth_error(_n: int) -> Exception:
            err = ClientAuthenticationError(message="invalid client secret")
            err.status_code = 401
            return err

        return _install_azure_vault_error(monkeypatch, _make_auth_error)
    if case == "azure_aad_dns_failed":
        return _install_azure_vault_error(
            monkeypatch,
            lambda _n: ServiceRequestError(
                "aad authority dns failure",
                error=ClientConnectorDNSError(
                    _secret_store_conn_key("login.microsoftonline.com"),
                    socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
                ),
            ),
        )
    if case == "bw_server_not_public":
        return _bitwarden_reference(server="https://127.0.0.1:8443")
    if case == "bw_dns_eai_again":

        async def _transient_dns(_server: str) -> None:
            raise DisallowedUrlError("Host could not be resolved") from socket.gaierror(
                socket.EAI_AGAIN, "Temporary failure in name resolution"
            )

        monkeypatch.setattr(bw, "validate_url_resolves_public_async", _transient_dns)
        return _bitwarden_reference(server="https://vault.example.com")
    if case == "bw_builder_error":

        class _FakeClient:
            def auth(self) -> _FakeClient:
                return self

            def login_access_token(self, _token: str) -> None:
                raise Exception(
                    "builder error for url (http://vault.example.com/identity/connect/token)"
                )

        monkeypatch.setattr(
            bw_child, "BitwardenClient", lambda _settings: _FakeClient()
        )

        async def _fake_run_child(payload: bytes) -> tuple[bytes, int]:
            return orjson.dumps(bw_child.run(orjson.loads(payload))), 0

        monkeypatch.setattr(bw, "_run_child", _fake_run_child)
        return _bitwarden_reference()
    if case == "bw_spawn_failed":
        monkeypatch.setattr(
            bw.asyncio,
            "create_subprocess_exec",
            AsyncMock(side_effect=OSError(errno.ENOEXEC, "exec format error")),
        )
        return _bitwarden_reference()
    if case == "bw_spawn_eagain":
        monkeypatch.setattr(
            bw.asyncio,
            "create_subprocess_exec",
            AsyncMock(
                side_effect=BlockingIOError(
                    errno.EAGAIN, "Resource temporarily unavailable"
                )
            ),
        )
        return _bitwarden_reference()
    if case == "bw_unparseable":

        async def _fake_run_child(_payload: bytes) -> tuple[bytes, int]:
            return b"not-json", 0

        monkeypatch.setattr(bw, "_run_child", _fake_run_child)
        return _bitwarden_reference()
    if case == "bw_missing_result":

        async def _fake_run_child(_payload: bytes) -> tuple[bytes, int]:
            return orjson.dumps({"results": {}, "fatal": False}), 0

        monkeypatch.setattr(bw, "_run_child", _fake_run_child)
        return _bitwarden_reference()
    if case == "bw_exit_nonzero":

        async def _fake_run_child(_payload: bytes) -> tuple[bytes, int]:
            return b"", 2

        monkeypatch.setattr(bw, "_run_child", _fake_run_child)
        return _bitwarden_reference()
    if case == "bw_fatal":

        async def _fake_run_child(_payload: bytes) -> tuple[bytes, int]:
            return orjson.dumps({"results": {}, "fatal": True}), 0

        monkeypatch.setattr(bw, "_run_child", _fake_run_child)
        return _bitwarden_reference()
    raise ValueError(f"Unknown secret store failure case: {case}")


def _patch_prepare_to_resolve_external_secret(
    monkeypatch: pytest.MonkeyPatch,
    ref: ExternalSecretReference,
    provider_credentials: AsyncMock,
) -> None:
    class _Ctx:
        def __init__(self, value: object) -> None:
            self._value = value

        async def __aenter__(self) -> object:
            return self._value

        async def __aexit__(self, *_exc: object) -> None:
            return None

    async def _resolve_agent_preset_config(**_kwargs: object) -> AgentConfig:
        await resolve_external_references([ref])
        return AgentConfig(
            model_name="claude-3-5-sonnet-20241022",
            model_provider="anthropic",
            actions=["core.http_request"],
        )

    preset_service = SimpleNamespace(
        session=object(),
        resolve_agent_preset_config=_resolve_agent_preset_config,
    )
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentPresetService.with_session",
        lambda **_kwargs: _Ctx(preset_service),
    )
    provider_credentials.return_value = {"ANTHROPIC_API_KEY": "synthetic"}
    monkeypatch.setattr(
        "tracecat.agent.preset.activities.load_session_metadata",
        AsyncMock(return_value=LoadSessionResult(found=False)),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "expected_attempts", "expected_owner", "expected_kind"),
    [
        (
            "azure_dns_failed",
            1,
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            "bw_server_not_public",
            1,
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            "bw_builder_error",
            1,
            RuntimeErrorOwner.USER,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            "bw_spawn_failed",
            1,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "bw_unparseable",
            1,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "bw_missing_result",
            1,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "azure_connection_refused",
            MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "azure_dns_eai_again",
            MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "azure_auth_failed",
            MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "azure_aad_dns_failed",
            MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "bw_dns_eai_again",
            MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "bw_spawn_eagain",
            MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "bw_exit_nonzero",
            MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
        (
            "bw_fatal",
            MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_PREPARATION_FAILED,
        ),
    ],
)
async def test_uncapped_prep_stops_on_secret_store_config_and_bounded_errors(
    provider_credentials: AsyncMock,
    time_skipping_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_attempts: int,
    expected_owner: RuntimeErrorOwner,
    expected_kind: RuntimeErrorKind,
) -> None:
    """Deterministic secret-store errors fail on attempt 1; ambiguous ones stop at the cap."""
    monkeypatch.setattr(
        "tracecat.config.TRACECAT__DB_ENCRYPTION_KEY", Fernet.generate_key().decode()
    )
    queue = f"secret-store-fail-fast-{case}-{uuid.uuid4()}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", queue)

    ref = _install_secret_store_failure(monkeypatch, case)
    _patch_prepare_to_resolve_external_secret(monkeypatch, ref, provider_credentials)

    attempts = 0

    async def real_prepare(inp: PrepareAgentRunActivityInput) -> PrepareAgentRunResult:
        nonlocal attempts
        attempts += 1
        if attempts > MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS + 2:
            raise ApplicationError("loop-guard-exceeded", non_retryable=True)
        return await prepare_agent_run_activity(inp)

    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []
    activities = _make_base_agent_activities(
        emitted_errors=emitted_errors,
        emitted_cancels=emitted_cancels,
        finalized_turns=finalized_turns,
        prepare_fn=real_prepare,
    )

    role = _role()
    args = _agent_workflow_args(role, source_wf_exec_id="wfe-secret-audit")
    args = args.model_copy(
        update={
            "agent_args": args.agent_args.model_copy(
                update={"preset_slug": "triage-agent"}
            )
        }
    )

    async with Worker(
        client=time_skipping_env.client,
        task_queue=queue,
        activities=activities,
        workflows=[DurableAgentWorkflow],
        workflow_runner=new_agent_sandbox_runner(),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ):
        handle = await time_skipping_env.client.start_workflow(
            DurableAgentWorkflow.run,
            args,
            id=AgentWorkflowID(args.agent_args.session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(minutes=30),
        )
        with pytest.raises(WorkflowFailureError) as exc_info:
            await handle.result()

    assert attempts == expected_attempts
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is expected_owner
    assert classification.kind is expected_kind
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "fail_count"),
    [
        ("azure_connection_refused", 2),
        ("azure_http_503", MAX_BOUNDED_SECRET_RESOLUTION_ATTEMPTS + 2),
    ],
)
async def test_uncapped_prep_recovers_from_transient_secret_store_outages(
    provider_credentials: AsyncMock,
    time_skipping_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    fail_count: int,
) -> None:
    """Transient connection errors recover within the cap; 5xx outages stay uncapped."""
    monkeypatch.setattr(
        "tracecat.config.TRACECAT__DB_ENCRYPTION_KEY", Fernet.generate_key().decode()
    )
    queue = f"secret-store-transient-{mode}-{uuid.uuid4()}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", queue)

    def _make_error(call_index: int) -> Exception | None:
        if call_index > fail_count:
            return None
        if mode == "azure_connection_refused":
            return ServiceRequestError(
                "connection refused",
                error=ClientConnectorError(
                    _secret_store_conn_key(),
                    ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
                ),
            )
        err = HttpResponseError(message="service unavailable")
        err.status_code = 503
        return err

    ref = _install_azure_vault_error(monkeypatch, _make_error)
    _patch_prepare_to_resolve_external_secret(monkeypatch, ref, provider_credentials)

    attempts = 0

    async def real_prepare(inp: PrepareAgentRunActivityInput) -> PrepareAgentRunResult:
        nonlocal attempts
        attempts += 1
        return await prepare_agent_run_activity(inp)

    emitted_errors: list[EmitSessionErrorInputs] = []
    emitted_cancels: list[EmitSessionCancelledInputs] = []
    finalized_turns: list[FinalizeTurnInput] = []
    activities = _make_base_agent_activities(
        emitted_errors=emitted_errors,
        emitted_cancels=emitted_cancels,
        finalized_turns=finalized_turns,
        prepare_fn=real_prepare,
    )

    role = _role()
    args = _agent_workflow_args(role, source_wf_exec_id="wfe-secret-transient")
    args = args.model_copy(
        update={
            "agent_args": args.agent_args.model_copy(
                update={"preset_slug": "triage-agent"}
            )
        }
    )

    async with Worker(
        client=time_skipping_env.client,
        task_queue=queue,
        activities=activities,
        workflows=[DurableAgentWorkflow],
        workflow_runner=new_agent_sandbox_runner(),
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ):
        handle = await time_skipping_env.client.start_workflow(
            DurableAgentWorkflow.run,
            args,
            id=AgentWorkflowID(args.agent_args.session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(minutes=30),
        )
        result = await handle.result()

    assert result.output == {"answer": "done"}
    assert attempts == fail_count + 1
    assert emitted_errors == []
