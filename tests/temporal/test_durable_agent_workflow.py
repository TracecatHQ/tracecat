"""Tests for DurableAgentWorkflow with approval handling.

These tests verify the end-to-end workflow behavior including:
- Agent execution loop
- Approval request handling
- Workflow updates for approval submission
- Integration with ApprovalManager
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock

import orjson
import pytest
import tracecat_ee.agent.workflows.durable as durable_workflow_module

from tracecat.temporal.patches import DurableAgentWorkflowPatch

pytestmark = [pytest.mark.temporal, pytest.mark.usefixtures("db")]

from temporalio import activity
from temporalio import workflow as temporal_workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import (
    Client,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowHistory,
)
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
from tracecat_ee.agent.activities import (
    AgentActivities,
    ApplyApprovalResultsActivityInputs,
    BuildAgentToolDefsArgs,
    BuildAgentToolDefsResult,
    BuildToolDefsResult,
    EmitSessionCancelledInputs,
    EmitSessionDoneInputs,
    EmitSessionErrorInputs,
    ExecuteRemoteMCPToolArgs,
    PersistApprovalsActivityInputs,
)
from tracecat_ee.agent.approvals.service import (
    ApprovalManager,
    ApprovalMap,
    ApprovalService,
)
from tracecat_ee.agent.types import AgentWorkflowID
from tracecat_ee.agent.workflows.durable import (
    AgentWorkflowArgs,
    DurableAgentWorkflow,
    WorkflowApprovalSubmission,
    WorkflowCancelRequest,
)

from tests.shared import recorded_patch_ids
from tests.temporal.durable_agent_failure_harness import (
    mock_prepare_agent_run_activity,
    mock_resolve_agent_config_activity,
)
from tracecat import config
from tracecat.agent.approvals.enums import ApprovalStatus
from tracecat.agent.catalog.types import ModelReplacement
from tracecat.agent.common.stream_types import ToolCallContent
from tracecat.agent.common.types import MCPToolDefinition
from tracecat.agent.executor.activity import (
    AgentExecutorInput,
    AgentExecutorResult,
    ToolExecutionResult,
)
from tracecat.agent.preset.activities import (
    AgentPresetRef,
    CustomModelProviderConfigResult,
    PrepareAgentRunActivityInput,
    PrepareAgentRunResult,
    ResolveAgentConfigActivityInput,
    ResolveAgentPresetConfigActivityInput,
    ResolveAgentsConfigActivityInput,
    prepare_agent_run_activity,
)
from tracecat.agent.preset.resolver import (
    ResolvedAgentsRuntimeConfig,
    ResolvedSubagentConfig,
)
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
    create_session_activity,
    finalize_turn_activity,
    load_session_activity,
    load_session_messages_activity,
    reconcile_tool_results_activity,
)
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.skill.types import ResolvedSkillRef
from tracecat.agent.subagents import (
    AgentSubagentsConfig,
    ResolvedAgentsConfig,
    ResolvedAttachedSubagentRef,
)
from tracecat.agent.tokens import UserMCPServerClaim, verify_llm_token
from tracecat.agent.types import AgentConfig, ToolApproved, ToolDenied
from tracecat.agent.workflow_config import agent_config_to_payload
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.chat.enums import MessageKind
from tracecat.chat.schemas import ChatMessage
from tracecat.config import TRACECAT__AGENT_SANDBOX_TIMEOUT
from tracecat.db.models import AgentSessionHistory, User
from tracecat.dsl.common import RETRY_POLICIES
from tracecat.dsl.schemas import RunActionInput
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import RuntimeErrorKind
from tracecat.storage.object import InlineObject
from tracecat.temporal.errors import extract_error_classification


@pytest.fixture(autouse=True)
async def close_shared_redis_client():
    """Close the shared Redis client while this test's event loop is alive.

    Tests that register the real ``create_session_activity`` initialize the
    module-level ``RedisClient`` (stream-cursor reset) on the current test's
    event loop. anyio gives every test a fresh loop, so without closing here
    the pooled connection outlives its loop and the next caller to touch it —
    e.g. the concurrency-limits fixture's defensive ``close()`` — raises
    "Event loop is closed".
    """
    yield
    from tracecat.redis.client import get_redis_client

    client = await get_redis_client()
    await client.close()


# =============================================================================
# Mock Activity Factories
# =============================================================================


def create_mock_create_session_activity() -> Callable[..., Any]:
    """Create a mock create_session_activity that returns success."""

    @activity.defn(name="create_session_activity")
    async def mock_create_session_activity(
        input: CreateSessionInput,
    ) -> CreateSessionResult:
        return CreateSessionResult(
            session_id=input.session_id,
            success=True,
        )

    return mock_create_session_activity


def create_mock_load_session_activity() -> Callable[..., Any]:
    """Create a mock load_session_activity that returns no existing session."""

    @activity.defn(name="load_session_activity")
    async def mock_load_session_activity(
        input: LoadSessionInput,
    ) -> LoadSessionResult:
        return LoadSessionResult(
            found=False,
            sdk_session_id=None,
            sdk_session_data=None,
        )

    return mock_load_session_activity


def create_mock_load_session_messages_activity(
    *,
    captured_inputs: list[LoadSessionMessagesInput] | None = None,
    messages: list[ChatMessage] | None = None,
    error: str | None = None,
) -> Callable[..., Any]:
    """Create a mock load_session_messages_activity for terminal history."""

    @activity.defn(name="load_session_messages_activity")
    async def mock_load_session_messages_activity(
        input: LoadSessionMessagesInput,
    ) -> LoadSessionMessagesResult:
        if captured_inputs is not None:
            captured_inputs.append(input)
        result_messages = None if error is not None else messages or []
        return LoadSessionMessagesResult(messages=result_messages, error=error)

    return mock_load_session_messages_activity


def create_mock_build_tool_definitions_activity(
    tool_definitions: dict[str, MCPToolDefinition] | None = None,
) -> Callable[..., Any]:
    """Create a mock build_agent_tool_definitions activity."""
    if tool_definitions is None:
        tool_definitions = {
            "core.http_request": MCPToolDefinition(
                name="core__http_request",
                description="Make HTTP requests",
                parameters_json_schema={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "method": {"type": "string"},
                    },
                    "required": ["url", "method"],
                },
            )
        }

    # Create a mock registry lock for the tools
    registry_lock = RegistryLock(
        origins={"tracecat_registry": "test-version"},
        actions=dict.fromkeys(tool_definitions.keys(), "tracecat_registry"),
    )

    @activity.defn(name="build_agent_tool_definitions")
    async def mock_build_agent_tool_definitions(
        args: BuildAgentToolDefsArgs,
    ) -> BuildAgentToolDefsResult:
        return BuildAgentToolDefsResult(
            scopes={
                scope.scope: BuildToolDefsResult(
                    tool_definitions=tool_definitions,  # ty: ignore[invalid-argument-type]
                    registry_lock=registry_lock,
                )
                for scope in args.scopes
            }
        )

    return mock_build_agent_tool_definitions


def create_mock_run_agent_activity(
    response_callback: Callable[[int, AgentExecutorInput], AgentExecutorResult],
) -> Callable[..., Any]:
    """Create a mock run_agent_activity with stateful responses.

    Args:
        response_callback: Function that takes (call_count, input) and returns AgentExecutorResult.
                          call_count starts at 0 and increments with each call.
    """
    call_count = 0

    @activity.defn(name="run_agent_activity")
    async def mock_run_agent_activity(
        input: AgentExecutorInput,
    ) -> AgentExecutorResult:
        nonlocal call_count
        activity.heartbeat("Mock agent running")
        result = response_callback(call_count, input)
        call_count += 1
        return result

    return mock_run_agent_activity


def create_mock_execute_action_activity(
    response_callback: Callable[[RunActionInput], InlineObject[dict[str, str]]]
    | None = None,
) -> Callable[..., Any]:
    """Create a mock executor activity for approved registry UDFs."""

    @activity.defn(name="execute_action_activity")
    async def mock_execute_action_activity(
        input: RunActionInput,
        role: Role,
    ) -> InlineObject[dict[str, str]]:
        del role
        if response_callback:
            return response_callback(input)
        return InlineObject(data={"status": "success"})

    return mock_execute_action_activity


def create_mock_reconcile_tool_results_activity() -> Callable[..., Any]:
    """Create a mock reconciliation activity for approval continuation."""

    @activity.defn(name="reconcile_tool_results_activity")
    async def mock_reconcile_tool_results_activity(
        input: ReconcileToolResultsInput,
    ) -> ReconcileToolResultsResult:
        results = [
            ToolExecutionResult(
                tool_call_id=pending.tool_call_id,
                tool_name=pending.tool_name,
                result={"status": "success"}
                if pending.stored_result is not None
                else pending.raw_result,
                is_error=pending.is_error,
            )
            for pending in input.pending_results
        ]
        return ReconcileToolResultsResult(results=results)

    return mock_reconcile_tool_results_activity


def create_mock_emit_session_done_activity(
    *,
    captured_inputs: list[EmitSessionDoneInputs] | None = None,
    call_order: list[str] | None = None,
    done_event: asyncio.Event | None = None,
) -> Callable[..., Any]:
    """Create a mock emit_session_done activity for stream closure."""

    @activity.defn(name="emit_session_done")
    async def mock_emit_session_done(input: EmitSessionDoneInputs) -> None:
        if captured_inputs is not None:
            captured_inputs.append(input)
        if call_order is not None:
            call_order.append("emit_session_done")
        if done_event is not None:
            done_event.set()

    return mock_emit_session_done


def create_mock_finalize_turn_activity() -> Callable[..., Any]:
    """Create a no-op finalize activity for workflow tests without a DB session."""

    @activity.defn(name="finalize_turn_activity")
    async def mock_finalize_turn_activity(input: FinalizeTurnInput) -> None:
        del input

    return mock_finalize_turn_activity


def create_legacy_finalize_turn_activity() -> Callable[..., Any]:
    """Create a DB-only finalize activity that emulates a pre-combined worker."""

    @activity.defn(name="finalize_turn_activity")
    async def legacy_finalize_turn_activity(input: FinalizeTurnInput) -> None:
        await finalize_turn_activity(
            input.model_copy(
                update={
                    "active_stream_id": None,
                    "emit_terminal_done": False,
                }
            )
        )

    return legacy_finalize_turn_activity


def create_activities_with_mock_executor(
    response_callback: Callable[[int, AgentExecutorInput], AgentExecutorResult],
    tool_exec_callback: Callable[[RunActionInput], InlineObject[dict[str, str]]]
    | None = None,
    tool_definitions: dict[str, MCPToolDefinition] | None = None,
    message_load_inputs: list[LoadSessionMessagesInput] | None = None,
    session_messages: list[ChatMessage] | None = None,
    done_inputs: list[EmitSessionDoneInputs] | None = None,
    done_call_order: list[str] | None = None,
    load_session_activity: Callable[..., Any] | None = None,
) -> Sequence[Callable[..., Any]]:
    """Create a full activity list with mocked agent executor.

    Args:
        response_callback: Function for mock run_agent_activity.
        tool_exec_callback: Optional function for mock execute_action_activity.
        tool_definitions: Optional tool definitions for build_agent_tool_definitions.
        load_session_activity: Optional replacement for the mock load_session_activity.

    Returns:
        List of activities including mocked activities and approval manager activities.
    """
    activities: list[Callable[..., Any]] = [
        create_mock_create_session_activity(),
        load_session_activity or create_mock_load_session_activity(),
        create_mock_load_session_messages_activity(
            captured_inputs=message_load_inputs,
            messages=session_messages,
        ),
        create_mock_build_tool_definitions_activity(tool_definitions),
        create_mock_run_agent_activity(response_callback),
        create_mock_execute_action_activity(tool_exec_callback),
        create_mock_reconcile_tool_results_activity(),
        create_mock_finalize_turn_activity(),
        create_mock_emit_session_done_activity(
            captured_inputs=done_inputs,
            call_order=done_call_order,
        ),
        *ApprovalManager.get_activities(),
    ]
    return activities


async def replay_durable_agent_workflow_history(
    temporal_client: Client,
    history: WorkflowHistory,
) -> None:
    """Replay a fetched durable-agent history against the current workflow code."""

    async def histories() -> AsyncIterator[WorkflowHistory]:
        yield history

    # Replayer creates an executor that it intentionally never shuts down when
    # none is supplied. Repeated replays would therefore keep xdist workers
    # alive after their final test.
    with ThreadPoolExecutor() as workflow_task_executor:
        replay_results = await Replayer(
            workflows=[DurableAgentWorkflow],
            workflow_task_executor=workflow_task_executor,
            workflow_runner=UnsandboxedWorkflowRunner(),
            data_converter=temporal_client.data_converter,
        ).replay_workflows(histories(), raise_on_replay_failure=False)
    assert not replay_results.replay_failures


async def fetch_history_after_completed_workflow_task(
    handle: WorkflowHandle[Any, Any],
) -> WorkflowHistory:
    """Fetch history once the workflow task that reached a wait state is recorded."""
    for _ in range(100):
        history = await handle.fetch_history()
        if (
            history.events
            and history.events[-1].event_type
            == EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
        ):
            return history
        await asyncio.sleep(0.05)
    raise AssertionError("Timed out waiting for workflow task completion")


# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def mock_session_id() -> uuid.UUID:
    """Return a fixed session ID for testing."""
    return uuid.uuid4()


@pytest.fixture
async def test_user(svc_role: Role) -> User:
    """Create a test user for approval tests.

    This user is committed to the actual database (not in a test transaction)
    so that Temporal activities can see it.
    """
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession

    from tracecat.db.engine import get_async_engine

    user_id = svc_role.user_id if svc_role.user_id else uuid.uuid4()

    engine = get_async_engine()
    async with AsyncSession(engine) as session:
        # Check if user already exists
        result = await session.execute(select(User).where(User.id == user_id))  # ty: ignore[invalid-argument-type]
        existing_user = result.scalars().first()

        if existing_user:
            return existing_user

        # Create new user
        user = User(
            id=user_id,
            email=f"test-{uuid.uuid4()}@example.com",
            hashed_password="test_password",
            is_active=True,
            is_verified=True,
            is_superuser=False,
            last_login_at=None,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


@pytest.fixture
def agent_config() -> AgentConfig:
    """Create a basic agent configuration without approvals."""
    return AgentConfig(
        model_name="claude-3-5-sonnet-20241022",
        model_provider="anthropic",
        namespaces=None,
        actions=["core.http_request"],
        tool_approvals=None,
    )


@pytest.fixture
def agent_config_with_approvals() -> AgentConfig:
    """Create agent configuration with tool approvals enabled."""
    return AgentConfig(
        model_name="claude-3-5-sonnet-20241022",
        model_provider="anthropic",
        namespaces=None,
        actions=["core.http_request"],
        tool_approvals={"core.http_request": True},
    )


@pytest.fixture
def run_agent_args(
    mock_session_id: uuid.UUID, agent_config: AgentConfig
) -> RunAgentArgs:
    """Create RunAgentArgs for testing."""
    return RunAgentArgs(
        session_id=mock_session_id,
        user_prompt="Test prompt",
        config=agent_config,
    )


@pytest.fixture
def agent_workflow_args(
    svc_role: Role, run_agent_args: RunAgentArgs
) -> AgentWorkflowArgs:
    """Create AgentWorkflowArgs for testing."""
    return AgentWorkflowArgs(
        role=svc_role,
        agent_args=run_agent_args,
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )


@pytest.fixture
async def agent_worker_factory(threadpool, monkeypatch: pytest.MonkeyPatch):
    """Factory to create workers configured for agent workflows."""

    def create_agent_worker(
        client: Client,
        *,
        task_queue: str | None = None,
        custom_activities: Sequence[Callable[..., Any]] | None = None,
        model_replacement: ModelReplacement | None = None,
        resolve_inputs: list[ResolveAgentConfigActivityInput] | None = None,
        preset_config: AgentConfigPayload | None = None,
    ) -> Worker:
        """Create a worker for agent workflows with required activities.

        Args:
            client: Temporal client
            task_queue: Task queue name
            custom_activities: List of custom activities to register.
        """
        if custom_activities is None:
            # Default: create activities that complete immediately
            def simple_response(
                call_count: int, input: AgentExecutorInput
            ) -> AgentExecutorResult:
                return AgentExecutorResult(success=True)

            custom_activities = create_activities_with_mock_executor(simple_response)

        queue_name = task_queue or os.environ["TEMPORAL__CLUSTER_QUEUE"]
        monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", queue_name)
        monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", queue_name)

        registered_names = {
            getattr(a, "__temporal_activity_definition").name for a in custom_activities
        }
        worker_activities: list[Callable[..., Any]] = [*custom_activities]
        resolve_config_fn = next(
            (
                a
                for a in custom_activities
                if getattr(a, "__temporal_activity_definition").name
                == "resolve_agent_config_activity"
            ),
            None,
        )
        if resolve_config_fn is None:
            resolve_config_fn = mock_resolve_agent_config_activity(
                replacement=model_replacement,
                received=resolve_inputs,
                preset_config=preset_config,
            )
            worker_activities.append(resolve_config_fn)
        if "prepare_agent_run_activity" not in registered_names:
            load_fn = next(
                (
                    a
                    for a in custom_activities
                    if getattr(a, "__temporal_activity_definition").name
                    == "load_session_activity"
                ),
                None,
            )
            resolve_agents_fn = next(
                (
                    a
                    for a in custom_activities
                    if getattr(a, "__temporal_activity_definition").name
                    == "resolve_agents_config_activity"
                ),
                None,
            )
            worker_activities.append(
                mock_prepare_agent_run_activity(
                    resolve_config=resolve_config_fn,
                    load_session=load_fn,
                    resolve_agents=resolve_agents_fn,
                )
            )

        return Worker(
            client=client,
            task_queue=queue_name,
            activities=worker_activities,
            workflows=[DurableAgentWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
            activity_executor=threadpool,
            # Evict suspended workflows through the SDK before their worker exits.
            # Garbage-collecting them later can run cleanup in another replay.
            max_cached_workflows=0,
        )

    yield create_agent_worker


# =============================================================================
# Tests: Basic Workflow Execution
# =============================================================================


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_simple_execution(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    agent_workflow_args: AgentWorkflowArgs,
    mock_session_id: uuid.UUID,
) -> None:
    """Test basic agent workflow execution without approvals.

    The mock agent executor returns success immediately, so the workflow
    completes without requiring any approvals.
    """
    # Use unique task queue to avoid conflicts with dev worker
    queue = f"test-agent-queue-{mock_session_id}"

    # Create mock that returns success immediately (no approval needed)
    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        return AgentExecutorResult(success=True, approval_requested=False)

    message_load_inputs: list[LoadSessionMessagesInput] = []
    session_messages = [ChatMessage(id="msg-1")]
    activities = create_activities_with_mock_executor(
        mock_executor,
        message_load_inputs=message_load_inputs,
        session_messages=session_messages,
    )

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        wf_handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            agent_workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )

        result = await wf_handle.result()
        assert result.session_id == mock_session_id
        assert result.message_history == session_messages

    assert [input.session_id for input in message_load_inputs] == [mock_session_id]


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_retries_transient_session_load_failure(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    agent_workflow_args: AgentWorkflowArgs,
    mock_session_id: uuid.UUID,
) -> None:
    """A transient preparation failure is retried instead of failing the turn."""
    queue = f"test-agent-queue-{mock_session_id}"
    load_attempts: list[int] = []

    @activity.defn(name="load_session_activity")
    async def flaky_load_session_activity(
        input: LoadSessionInput,
    ) -> LoadSessionResult:
        del input
        attempt = activity.info().attempt
        load_attempts.append(attempt)
        if attempt == 1:
            raise ConnectionError("transient database failure")
        return LoadSessionResult(found=False)

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        return AgentExecutorResult(success=True, approval_requested=False)

    activities = create_activities_with_mock_executor(
        mock_executor, load_session_activity=flaky_load_session_activity
    )

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        wf_handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            agent_workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )

        result = await wf_handle.result()
        assert result.session_id == mock_session_id

    assert load_attempts == [1, 2]


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_runs_retired_model_on_its_replacement(
    temporal_client: Client,
    agent_worker_factory,
    agent_workflow_args: AgentWorkflowArgs,
    mock_session_id: uuid.UUID,
) -> None:
    """A retired model's run executes on the replacement the lifecycle names."""
    queue = f"test-agent-queue-{mock_session_id}"
    replacement_catalog_id = uuid.uuid4()
    executor_inputs: list[AgentExecutorInput] = []
    lookups: list[ResolveAgentConfigActivityInput] = []
    retired = agent_workflow_args.agent_args.config
    assert retired is not None

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        del call_count
        executor_inputs.append(input)
        return AgentExecutorResult(success=True)

    async with agent_worker_factory(
        temporal_client,
        task_queue=queue,
        custom_activities=create_activities_with_mock_executor(mock_executor),
        model_replacement=ModelReplacement(
            model_provider="openai",
            model_name="gpt-5.6-sol",
            catalog_id=replacement_catalog_id,
        ),
        resolve_inputs=lookups,
    ):
        await temporal_client.execute_workflow(
            DurableAgentWorkflow.run,
            agent_workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )

    # The resolve step sees the configured model, and the run uses its answer.
    assert len(lookups) == 1
    source = lookups[0].source
    assert isinstance(source, AgentConfigPayload)
    assert (source.model_provider, source.model_name, source.catalog_id) == (
        retired.model_provider,
        retired.model_name,
        retired.catalog_id,
    )
    assert len(executor_inputs) == 1
    config = executor_inputs[0].config
    assert (config.model_provider, config.model_name, config.catalog_id) == (
        "openai",
        "gpt-5.6-sol",
        replacement_catalog_id,
    )


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_runs_preset_through_the_resolve_step(
    temporal_client: Client,
    agent_worker_factory,
    agent_workflow_args: AgentWorkflowArgs,
    mock_session_id: uuid.UUID,
) -> None:
    """A preset run executes the config its resolve step returns."""
    queue = f"test-agent-queue-{mock_session_id}"
    executor_inputs: list[AgentExecutorInput] = []
    sources: list[ResolveAgentConfigActivityInput] = []
    preset_args = agent_workflow_args.model_copy(
        update={
            "agent_args": agent_workflow_args.agent_args.model_copy(
                update={"preset_slug": "analyst", "config": None}
            )
        }
    )

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        del call_count
        executor_inputs.append(input)
        return AgentExecutorResult(success=True)

    async with agent_worker_factory(
        temporal_client,
        task_queue=queue,
        custom_activities=create_activities_with_mock_executor(mock_executor),
        resolve_inputs=sources,
        preset_config=AgentConfigPayload(
            model_name="gpt-5.6-sol", model_provider="openai", retries=3
        ),
    ):
        await temporal_client.execute_workflow(
            DurableAgentWorkflow.run,
            preset_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )

    assert len(sources) == 1
    assert isinstance(sources[0].source, AgentPresetRef)
    assert sources[0].source.preset_slug == "analyst"
    assert len(executor_inputs) == 1
    assert executor_inputs[0].config.model_name == "gpt-5.6-sol"


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.parametrize("recorded", ["payload", "main", "named-keys-draft"])
async def test_agent_workflow_token_names_the_preset_prep_checked_and_replays(
    temporal_client: Client,
    agent_worker_factory,
    agent_workflow_args: AgentWorkflowArgs,
    mock_session_id: uuid.UUID,
    recorded: str,
) -> None:
    """The token carries the payload's preset; older prep result shapes still replay."""
    queue = f"test-agent-prep-preset-{mock_session_id}"
    session_preset_id = uuid.uuid4()
    executor_inputs: list[AgentExecutorInput] = []
    preset_args = agent_workflow_args.model_copy(
        update={
            "agent_args": agent_workflow_args.agent_args.model_copy(
                update={"preset_slug": "analyst", "config": None}
            ),
            "agent_preset_id": session_preset_id,
        }
    )

    names_preset = recorded == "payload"

    @activity.defn(name="prepare_agent_run_activity")
    async def prepare_agent_run(input: PrepareAgentRunActivityInput) -> dict[str, Any]:
        assert isinstance(input.source, AgentPresetRef)
        result = PrepareAgentRunResult(
            config=AgentConfigPayload(
                model_name="gpt-5.6-sol",
                model_provider="openai",
                retries=3,
                preset_id=session_preset_id if names_preset else None,
            ),
            session=LoadSessionResult(found=False),
        ).model_dump(mode="json", exclude_none=not names_preset)
        if recorded == "named-keys-draft":
            # An earlier draft put the preset beside the payload, not in it.
            result["preset_id"] = str(session_preset_id)
        return result

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        del call_count
        executor_inputs.append(input)
        return AgentExecutorResult(success=True)

    async with agent_worker_factory(
        temporal_client,
        task_queue=queue,
        custom_activities=[
            *create_activities_with_mock_executor(mock_executor),
            prepare_agent_run,
        ],
    ):
        handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            preset_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )
        await handle.result()
        history = await handle.fetch_history()

    claims = verify_llm_token(executor_inputs[0].llm_gateway_auth_token)
    # Older prep results name no preset; their runs resolve the workspace key.
    assert claims.preset_id == (session_preset_id if names_preset else None)
    await replay_durable_agent_workflow_history(temporal_client, history)


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.parametrize(
    ("configured_timeout_seconds", "expected_timeout_seconds"),
    [(None, None), (TRACECAT__AGENT_SANDBOX_TIMEOUT, TRACECAT__AGENT_SANDBOX_TIMEOUT)],
)
async def test_agent_workflow_approval_continuation_gets_fresh_timeout_window(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    agent_config_with_approvals: AgentConfig,
    mock_session_id: uuid.UUID,
    test_user: User,
    configured_timeout_seconds: int | None,
    expected_timeout_seconds: int | None,
) -> None:
    """Each continuous execution window receives the configured timeout."""
    del test_user
    queue = f"test-agent-timeout-window-{mock_session_id}"
    approval_request_recorded = asyncio.Event()
    approval_done_emitted = asyncio.Event()
    executor_inputs: list[AgentExecutorInput] = []
    run_preset_id = uuid.uuid4()
    stamped_preset_ids: list[uuid.UUID | None] = []

    def timed_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        executor_inputs.append(input)
        if call_count == 0:
            assert input.timeout_seconds == expected_timeout_seconds
            return AgentExecutorResult(
                success=True,
                approval_requested=True,
                approval_items=[
                    ToolCallContent(
                        id="call-timeout-boundary",
                        name="core__http_request",
                        input={"url": "https://example.com", "method": "GET"},
                    )
                ],
            )

        assert input.timeout_seconds == expected_timeout_seconds
        return AgentExecutorResult(
            success=True,
            output={"status": "completed-after-approval"},
        )

    @activity.defn(name="emit_session_error")
    async def mock_emit_session_error(input: EmitSessionErrorInputs) -> None:
        del input

    @activity.defn(name="record_approval_requests")
    async def mock_record_approval_requests(
        input: PersistApprovalsActivityInputs,
    ) -> None:
        stamped_preset_ids.append(input.agent_preset_id)
        approval_request_recorded.set()

    @activity.defn(name="apply_approval_decisions")
    async def mock_apply_approval_decisions(input: Any) -> None:
        del input

    activities = [
        create_mock_create_session_activity(),
        create_mock_load_session_activity(),
        create_mock_load_session_messages_activity(),
        create_mock_build_tool_definitions_activity(),
        create_mock_run_agent_activity(timed_executor),
        create_mock_execute_action_activity(),
        create_mock_reconcile_tool_results_activity(),
        create_mock_finalize_turn_activity(),
        create_mock_emit_session_done_activity(done_event=approval_done_emitted),
        mock_record_approval_requests,
        mock_apply_approval_decisions,
        mock_emit_session_error,
    ]

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Exercise the maximum timeout boundary",
            config=agent_config_with_approvals,
            timeout_seconds=configured_timeout_seconds,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
        agent_preset_id=run_preset_id,
    )

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )
        await asyncio.wait_for(approval_request_recorded.wait(), timeout=10)
        await asyncio.wait_for(approval_done_emitted.wait(), timeout=10)
        await handle.execute_update(
            DurableAgentWorkflow.set_approvals,
            WorkflowApprovalSubmission(
                approvals={"call-timeout-boundary": True},
                approved_by=svc_role.user_id,
            ),
        )  # ty: ignore[no-matching-overload]

        result = await handle.result()

    assert result.output == {"status": "completed-after-approval"}
    # The run's own preset, which decides who may approve.
    assert stamped_preset_ids == [run_preset_id]
    assert [item.timeout_seconds for item in executor_inputs] == [
        expected_timeout_seconds,
        expected_timeout_seconds,
    ]


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_replays_approval_stream_v2_patch_history(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deprecated bridge must replay suspended histories with the v2 marker."""
    queue = f"test-agent-queue-{mock_session_id}"
    approval_done_emitted = asyncio.Event()

    def approval_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        del input
        assert call_count == 0
        return AgentExecutorResult(
            success=True,
            approval_requested=True,
            approval_items=[
                ToolCallContent(
                    id="call-1",
                    name="core__http_request",
                    input={"url": "https://example.com", "method": "GET"},
                )
            ],
        )

    @activity.defn(name="record_approval_requests")
    async def mock_record_approval_requests(
        input: PersistApprovalsActivityInputs,
    ) -> None:
        assert [item.tool_call_id for item in input.approvals] == ["call-1"]

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Request an approved action",
            config=AgentConfig(
                model_name="claude-3-5-sonnet-20241022",
                model_provider="anthropic",
                actions=["core.http_request"],
                tool_approvals={"core.http_request": True},
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )
    activities = [
        create_mock_create_session_activity(),
        create_mock_load_session_activity(),
        create_mock_load_session_messages_activity(),
        create_mock_build_tool_definitions_activity(),
        create_mock_run_agent_activity(approval_executor),
        mock_record_approval_requests,
        create_mock_emit_session_done_activity(done_event=approval_done_emitted),
    ]

    # Simulate the prior worker version at the exact production call site:
    # patched() records the v2 marker, while deprecate_patch() preserves replay
    # compatibility without writing that marker into new histories.
    with monkeypatch.context() as legacy_patch:
        legacy_patch.setattr(
            temporal_workflow,
            "deprecate_patch",
            temporal_workflow.patched,
        )
        async with agent_worker_factory(
            temporal_client,
            task_queue=queue,
            custom_activities=activities,
        ):
            wf_handle = await temporal_client.start_workflow(
                DurableAgentWorkflow.run,
                workflow_args,
                id=AgentWorkflowID(mock_session_id),
                task_queue=queue,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                execution_timeout=timedelta(seconds=30),
            )
            await asyncio.wait_for(approval_done_emitted.wait(), timeout=10)
            marked_history = await fetch_history_after_completed_workflow_task(
                wf_handle
            )

    await wf_handle.terminate(reason="Replay regression history captured")
    assert DurableAgentWorkflowPatch.APPROVAL_STREAM_V2 in await recorded_patch_ids(
        temporal_client,
        marked_history,
    )
    await replay_durable_agent_workflow_history(temporal_client, marked_history)


@pytest.mark.anyio
@pytest.mark.integration
async def test_terminal_end_observes_publishable_final_history(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """END is emitted only after final rows are visible to canonical reads."""
    del test_user
    queue = f"test-agent-queue-{mock_session_id}"
    active_stream_id = uuid.uuid4()
    call_order: list[str] = []

    @activity.defn(name="run_agent_activity")
    async def mock_run_agent_activity(
        input: AgentExecutorInput,
    ) -> AgentExecutorResult:
        assert input.active_stream_id == active_stream_id
        assert input.curr_run_id == mock_session_id
        async with AgentSessionService.with_session(role=input.role) as service:
            service.session.add(
                AgentSessionHistory(
                    session_id=input.session_id,
                    workspace_id=input.workspace_id,
                    kind=MessageKind.CHAT_MESSAGE.value,
                    curr_run_id=input.curr_run_id,
                    content={
                        "uuid": str(uuid.uuid4()),
                        "sessionId": "sdk-session",
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Final answer"}],
                        },
                    },
                )
            )
            await service.session.commit()
        call_order.append("persist_final_history")
        return AgentExecutorResult(success=True, output={"status": "done"})

    @activity.defn(name="load_session_messages_activity")
    async def observed_load_session_messages_activity(
        input: LoadSessionMessagesInput,
    ) -> LoadSessionMessagesResult:
        result = await load_session_messages_activity(input)
        call_order.append("load_terminal_history")
        return result

    class ObservedTerminalStream:
        async def done(self) -> None:
            async with AgentSessionService.with_session(role=svc_role) as service:
                session = await service.get_session(mock_session_id)
                assert session is not None
                assert session.curr_run_id is None
                messages = await service.list_messages(
                    mock_session_id,
                    include_active=False,
                )
            assert len(messages) == 1
            assert messages[0].kind is MessageKind.CHAT_MESSAGE
            assert messages[0].message is not None
            call_order.append("emit_session_done")

    class InitialSessionStream:
        async def clear_buffer(self) -> None:
            return None

    async def observed_stream_new(
        *,
        workspace_id: uuid.UUID,
        session_id: uuid.UUID,
        stream_id: uuid.UUID | None = None,
    ) -> ObservedTerminalStream | InitialSessionStream:
        assert workspace_id == svc_role.workspace_id
        assert session_id == mock_session_id
        if stream_id is None:
            return InitialSessionStream()
        assert stream_id == active_stream_id
        return ObservedTerminalStream()

    monkeypatch.setattr(
        "tracecat.agent.session.service.AgentStream.new",
        observed_stream_new,
    )

    @activity.defn(name="finalize_turn_activity")
    async def observed_finalize_turn_activity(
        input: FinalizeTurnInput,
    ) -> FinalizeTurnResult | None:
        result = await finalize_turn_activity(input)
        call_order.append("finalize_turn")
        return result

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Return a final answer",
            config=AgentConfig(
                model_name="claude-3-5-sonnet-20241022",
                model_provider="anthropic",
                actions=[],
            ),
            active_stream_id=active_stream_id,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )
    activities = [
        create_session_activity,
        load_session_activity,
        observed_load_session_messages_activity,
        observed_finalize_turn_activity,
        create_mock_build_tool_definitions_activity({}),
        mock_run_agent_activity,
    ]

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )
        result = await handle.result()
        completed_history = await handle.fetch_history()
        await replay_durable_agent_workflow_history(
            temporal_client,
            completed_history,
        )

    assert result.output == {"status": "done"}
    assert call_order == [
        "persist_final_history",
        "load_terminal_history",
        "emit_session_done",
        "finalize_turn",
    ]


@pytest.mark.anyio
@pytest.mark.integration
async def test_executor_cancellation_persists_marker_before_terminal_end(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
    test_user: User,
) -> None:
    del test_user
    queue = f"test-agent-queue-{mock_session_id}"
    active_stream_id = uuid.uuid4()
    terminal_done_observed = asyncio.Event()

    def cancelled_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        del call_count
        return AgentExecutorResult(
            success=True,
            cancelled=True,
            cancelled_reason="user_cancel",
            interrupted_tool_call_ids=["tool-call-1"],
        )

    @activity.defn(name="emit_session_done")
    async def observe_terminal_done(input: EmitSessionDoneInputs) -> None:
        assert input.active_stream_id == active_stream_id
        async with AgentSessionService.with_session(role=input.role) as service:
            session = await service.get_session(input.session_id)
            assert session is not None
            assert session.curr_run_id is None
            messages = await service.list_messages(
                input.session_id,
                include_active=False,
            )
        cancelled_messages = [
            message for message in messages if message.kind is MessageKind.CANCELLED
        ]
        assert len(cancelled_messages) == 1
        assert cancelled_messages[0].cancelled == {
            "reason": "user_cancel",
            "tool_call_ids": ["tool-call-1"],
        }
        terminal_done_observed.set()

    agent_activities = AgentActivities()

    @activity.defn(name="emit_session_cancelled")
    async def persist_executor_cancellation(
        input: EmitSessionCancelledInputs,
    ) -> None:
        assert input.emit_stream is False
        await agent_activities.emit_session_cancelled(input)

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Start then cancel",
            config=AgentConfig(
                model_name="claude-3-5-sonnet-20241022",
                model_provider="anthropic",
                actions=[],
            ),
            active_stream_id=active_stream_id,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )
    activities = [
        create_session_activity,
        load_session_activity,
        load_session_messages_activity,
        create_legacy_finalize_turn_activity(),
        create_mock_build_tool_definitions_activity({}),
        create_mock_run_agent_activity(cancelled_executor),
        persist_executor_cancellation,
        observe_terminal_done,
    ]

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        result = await temporal_client.execute_workflow(
            DurableAgentWorkflow.run,
            workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )

    assert result.output is None
    assert terminal_done_observed.is_set()


@pytest.mark.anyio
@pytest.mark.integration
async def test_approval_wait_cancellation_defers_end_until_marker_and_finalize(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
    test_user: User,
) -> None:
    del test_user
    queue = f"test-agent-queue-{mock_session_id}"
    active_stream_id = uuid.uuid4()
    approval_pause_done = asyncio.Event()
    done_session_run_ids: list[uuid.UUID | None] = []
    cancelled_inputs: list[EmitSessionCancelledInputs] = []

    def approval_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        assert call_count == 0
        return AgentExecutorResult(
            success=True,
            approval_requested=True,
            approval_items=[
                ToolCallContent(
                    id="tool-call-1",
                    name="core__http_request",
                    input={"url": "https://example.com", "method": "GET"},
                )
            ],
        )

    @activity.defn(name="record_approval_requests")
    async def mock_record_approval_requests(
        input: PersistApprovalsActivityInputs,
    ) -> None:
        assert [item.tool_call_id for item in input.approvals] == ["tool-call-1"]

    @activity.defn(name="apply_approval_decisions")
    async def mock_apply_approval_decisions(
        input: ApplyApprovalResultsActivityInputs,
    ) -> None:
        assert [item.tool_call_id for item in input.decisions] == ["tool-call-1"]
        assert input.decisions[0].approved is False

    @activity.defn(name="emit_session_cancelled")
    async def persist_cancelled_notice(input: EmitSessionCancelledInputs) -> None:
        cancelled_inputs.append(input)
        assert input.emit_stream is True
        async with AgentSessionService.with_session(role=input.role) as service:
            await service.append_cancelled_marker(
                input.session_id,
                reason=input.reason,
                interrupted_tool_call_ids=input.interrupted_tool_call_ids,
                curr_run_id=input.curr_run_id,
            )

    @activity.defn(name="emit_session_done")
    async def observe_pause_or_terminal_done(input: EmitSessionDoneInputs) -> None:
        assert input.active_stream_id == active_stream_id
        async with AgentSessionService.with_session(role=input.role) as service:
            session = await service.get_session(input.session_id)
            assert session is not None
            done_session_run_ids.append(session.curr_run_id)
            if session.curr_run_id is None:
                messages = await service.list_messages(
                    input.session_id,
                    include_active=False,
                )
                assert any(
                    message.kind is MessageKind.CANCELLED for message in messages
                )
            else:
                approval_pause_done.set()

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Request an approved action",
            config=AgentConfig(
                model_name="claude-3-5-sonnet-20241022",
                model_provider="anthropic",
                actions=["core.http_request"],
                tool_approvals={"core.http_request": True},
            ),
            active_stream_id=active_stream_id,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )
    activities = [
        create_session_activity,
        load_session_activity,
        load_session_messages_activity,
        create_legacy_finalize_turn_activity(),
        create_mock_build_tool_definitions_activity(),
        create_mock_run_agent_activity(approval_executor),
        mock_record_approval_requests,
        mock_apply_approval_decisions,
        persist_cancelled_notice,
        observe_pause_or_terminal_done,
    ]

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )
        await asyncio.wait_for(approval_pause_done.wait(), timeout=10)
        await handle.execute_update(
            DurableAgentWorkflow.request_cancel,
            WorkflowCancelRequest(reason="user_cancel"),
        )  # ty: ignore[no-matching-overload]
        result = await handle.result()

    assert result.output is None
    assert len(cancelled_inputs) == 1
    assert done_session_run_ids == [mock_session_id, None]


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.parametrize(
    ("legacy", "stored_has_agents", "incoming_has_agents", "session_activity"),
    [
        (True, True, True, "stub"),
        (True, True, True, "current"),
        (True, True, True, "previous"),
        (False, True, True, "stub"),
        (False, True, False, "stub"),
        (False, False, True, "stub"),
        (False, True, True, "current"),
        (False, True, True, "previous"),
    ],
    ids=[
        "compatibility-pinned",
        "compatibility-current-activity",
        "compatibility-previous-activity",
        "new-version",
        "removed",
        "added",
        "current-session-activity",
        "previous-session-activity-rejects-new-binding",
    ],
)
async def test_agent_workflow_resolves_turn_bindings_and_replays(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
    stored_has_agents: bool,
    incoming_has_agents: bool,
    session_activity: Literal["stub", "current", "previous"],
) -> None:
    """Compatibility turns work on both activities; activation needs the new one."""
    queue = f"test-agent-queue-{mock_session_id}"
    child_preset_id = uuid.uuid4()
    stored_version_id = uuid.uuid4()
    latest_version_id = uuid.uuid4()
    stored_ref = ResolvedAttachedSubagentRef(
        preset="analyst",
        preset_version=1,
        preset_id=child_preset_id,
        preset_version_id=stored_version_id,
    )
    latest_ref = ResolvedAttachedSubagentRef(
        preset="analyst",
        preset_version=2,
        preset_id=child_preset_id,
        preset_version_id=latest_version_id,
    )
    stored_binding = ResolvedAgentsConfig(
        subagents=[stored_ref] if stored_has_agents else []
    )
    latest_agents_config = AgentSubagentsConfig(
        subagents=[latest_ref] if incoming_has_agents else []
    )
    expected_refs = (
        [stored_ref] if legacy else ([latest_ref] if incoming_has_agents else [])
    )
    resolve_inputs: list[ResolveAgentsConfigActivityInput] = []
    create_inputs: list[CreateSessionInput] = []
    agent_inputs: list[AgentExecutorInput] = []
    approval_done = asyncio.Event()
    approval_continuation = (
        not legacy
        and stored_has_agents
        and incoming_has_agents
        and session_activity == "stub"
    )
    skill_ref = ResolvedSkillRef(
        skill_id=uuid.uuid4(),
        skill_name="analysis",
        skill_version_id=uuid.uuid4(),
        manifest_sha256="a" * 64,
    )

    @activity.defn(name="load_session_activity")
    async def mock_load_session_activity(
        input: LoadSessionInput,
    ) -> LoadSessionResult:
        assert input.session_id == mock_session_id
        return LoadSessionResult(
            found=True,
            sdk_session_id="sdk-session",
            agents_binding=stored_binding,
            has_resume_state=True,
        )

    @activity.defn(name="resolve_agents_config_activity")
    async def mock_resolve_agents_config_activity(
        input: ResolveAgentsConfigActivityInput,
    ) -> ResolvedAgentsRuntimeConfig:
        resolve_inputs.append(input)
        assert input.follow_latest_versions is (False if legacy else None)
        assert len(input.agents.subagents) == 1
        resolved_ref = input.agents.subagents[0]
        assert isinstance(resolved_ref, ResolvedAttachedSubagentRef)
        assert resolved_ref == expected_refs[0]

        return ResolvedAgentsRuntimeConfig(
            subagents=[
                ResolvedSubagentConfig(
                    binding=expected_refs[0],
                    description="Resolved analyst",
                    prompt="Complete the delegated analysis.",
                    config=agent_config_to_payload(
                        AgentConfig(
                            model_name="claude-3-5-sonnet-20241022",
                            model_provider="anthropic",
                            actions=[],
                        )
                    ),
                )
            ],
        )

    if session_activity != "stub":
        # Keep real activity validation; only database/Redis I/O is mocked.
        stored_session = MagicMock(backend_id="oss", harness_type="claude_code")
        stored_session.agents_binding = stored_binding.model_dump(mode="json")
        stored_session.sdk_session_id = "sdk-session"
        service = AsyncMock()
        service.workspace_id = svc_role.workspace_id
        service.get_or_create_session.return_value = (stored_session, False)
        service.session = MagicMock()
        claimed_row = MagicMock(
            workspace_id=svc_role.workspace_id,
            active_stream_id=None,
        )
        execute_result = MagicMock()
        execute_result.one_or_none.return_value = claimed_row
        service.session.execute = AsyncMock(return_value=execute_result)
        service.session.commit = AsyncMock()
        context = AsyncMock()
        context.__aenter__.return_value = service
        monkeypatch.setattr(AgentSessionService, "with_session", lambda **kw: context)
        monkeypatch.setattr(
            "tracecat.agent.session.activities.AgentStream.new", AsyncMock()
        )

    @activity.defn(name="create_session_activity")
    async def mock_create_session_activity(
        input: CreateSessionInput,
    ) -> CreateSessionResult:
        create_inputs.append(input)
        assert input.agents_binding == ResolvedAgentsConfig(subagents=expected_refs)
        assert input.enforce_session_agents_binding is legacy
        if session_activity == "previous":
            # Simulate the previous Pydantic schema ignoring the unknown flag.
            # The retained legacy branch enforces the old binding comparison.
            # This is a contract simulation, not execution of an old binary.
            input = CreateSessionInput.model_validate(
                input.model_dump(exclude={"enforce_session_agents_binding"})
            )
            assert input.enforce_session_agents_binding is True
        if session_activity != "stub":
            return await create_session_activity(input)
        return CreateSessionResult(session_id=input.session_id, success=True)

    @activity.defn(name="run_agent_activity")
    async def mock_run_agent_activity(
        input: AgentExecutorInput,
    ) -> AgentExecutorResult:
        agent_inputs.append(input)
        if approval_continuation and len(agent_inputs) == 1:
            return AgentExecutorResult(
                success=True,
                approval_requested=True,
                approval_items=[
                    ToolCallContent(
                        id="call-frozen-turn",
                        name="core__http_request",
                        input={"url": "https://example.com", "method": "GET"},
                    )
                ],
            )
        return AgentExecutorResult(success=True, output={"status": "ok"})

    @activity.defn(name="record_approval_requests")
    async def mock_record_approval_requests(
        input: PersistApprovalsActivityInputs,
    ) -> None:
        del input

    @activity.defn(name="apply_approval_decisions")
    async def mock_apply_approval_decisions(
        input: ApplyApprovalResultsActivityInputs,
    ) -> None:
        del input

    @activity.defn(name="emit_session_error")
    async def mock_emit_session_error(input: EmitSessionErrorInputs) -> None:
        del input

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Continue the existing session",
            config=AgentConfig(
                model_name="claude-3-5-sonnet-20241022",
                model_provider="anthropic",
                actions=[],
                agents=latest_agents_config,
                resolved_skills=[skill_ref],
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    activities = [
        mock_load_session_activity,
        mock_resolve_agents_config_activity,
        mock_create_session_activity,
        create_mock_load_session_messages_activity(),
        create_mock_build_tool_definitions_activity(),
        mock_run_agent_activity,
        create_mock_execute_action_activity(),
        create_mock_reconcile_tool_results_activity(),
        create_mock_finalize_turn_activity(),
        create_mock_emit_session_done_activity(done_event=approval_done),
        mock_record_approval_requests,
        mock_apply_approval_decisions,
        mock_emit_session_error,
    ]

    compatibility_gate = durable_workflow_module._use_per_turn_agent_bindings
    orig_patched = temporal_workflow.patched
    if not legacy:
        # Simulate a pre-BATCH_PREP_ACTIVITIES activation worker recording
        # RESOLVE_AGENTS_PER_TURN inside _run_with_agent_executor(). The
        # compatibility release must replay these activated histories cleanly.
        monkeypatch.setattr(
            temporal_workflow,
            "patched",
            lambda patch_id: (
                False
                if patch_id == DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES
                else orig_patched(patch_id)
            ),
        )
        monkeypatch.setattr(
            durable_workflow_module,
            "_use_per_turn_agent_bindings",
            lambda: orig_patched(DurableAgentWorkflowPatch.RESOLVE_AGENTS_PER_TURN),
        )

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )
        if approval_continuation:
            await asyncio.wait_for(approval_done.wait(), timeout=10)
            suspended_history = await handle.fetch_history()
            with monkeypatch.context() as rollback:
                rollback.setattr(temporal_workflow, "patched", orig_patched)
                rollback.setattr(
                    durable_workflow_module,
                    "_use_per_turn_agent_bindings",
                    compatibility_gate,
                )
                await replay_durable_agent_workflow_history(
                    temporal_client, suspended_history
                )
            await handle.execute_update(
                DurableAgentWorkflow.set_approvals,
                WorkflowApprovalSubmission(
                    approvals={"call-frozen-turn": True},
                    approved_by=svc_role.user_id,
                ),
            )  # ty: ignore[no-matching-overload]
        result = None
        if session_activity == "previous" and not legacy:
            with pytest.raises(WorkflowFailureError) as exc_info:
                await handle.result()
            classification = extract_error_classification(exc_info.value.cause)
            assert classification is not None
            assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
        else:
            result = await handle.result()
        completed_history = await handle.fetch_history()
        patch_ids = await recorded_patch_ids(temporal_client, completed_history)
        assert (
            DurableAgentWorkflowPatch.PRESERVE_RESUMED_AGENT_BINDINGS
            if legacy
            else DurableAgentWorkflowPatch.RESOLVE_AGENTS_PER_TURN
        ) in patch_ids
        if legacy:
            assert DurableAgentWorkflowPatch.RESOLVE_AGENTS_PER_TURN not in patch_ids
        # Restore the actual compatibility release before replaying either
        # compatibility or activation history (including approval continuation).
        monkeypatch.setattr(temporal_workflow, "patched", orig_patched)
        monkeypatch.setattr(
            durable_workflow_module, "_use_per_turn_agent_bindings", compatibility_gate
        )
        await replay_durable_agent_workflow_history(
            temporal_client,
            completed_history,
        )

    if session_activity == "previous" and not legacy:
        assert len(resolve_inputs) == 1
        assert len(create_inputs) == 1
        assert create_inputs[0].enforce_session_agents_binding is False
        assert not agent_inputs  # Rejected before the model can run.
        return
    assert result is not None
    assert result.session_id == mock_session_id
    assert result.output == {"status": "ok"}
    assert len(resolve_inputs) == bool(expected_refs)
    if expected_refs:
        assert resolve_inputs[0].agents.subagents == expected_refs
    assert len(create_inputs) == 1
    assert create_inputs[0].agents_binding == ResolvedAgentsConfig(
        subagents=expected_refs
    )
    assert len(agent_inputs) == (2 if approval_continuation else 1)
    assert agent_inputs[0].sdk_session_id == "sdk-session"
    assert [subagent.alias for subagent in agent_inputs[0].subagents] == (
        ["analyst"] if expected_refs else []
    )
    if approval_continuation:
        # Approval may refresh credentials, but it must not resolve dependencies
        # again or replace the recorded Skill version/configuration.
        assert agent_inputs[0].config == agent_inputs[1].config
        assert agent_inputs[0].config.resolved_skills == [skill_ref]
        assert (
            agent_inputs[0].subagents[0].config == agent_inputs[1].subagents[0].config
        )


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_preserves_legacy_activity_message_history(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    agent_workflow_args: AgentWorkflowArgs,
    mock_session_id: uuid.UUID,
) -> None:
    """Existing activity payloads with messages should not schedule a new load."""
    queue = f"test-agent-queue-{mock_session_id}"
    legacy_messages = [ChatMessage(id="legacy-msg")]

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        return AgentExecutorResult(
            success=True,
            approval_requested=False,
            messages=legacy_messages,
        )

    message_load_inputs: list[LoadSessionMessagesInput] = []
    activities = create_activities_with_mock_executor(
        mock_executor,
        message_load_inputs=message_load_inputs,
    )

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        wf_handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            agent_workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )

        result = await wf_handle.result()
        assert result.session_id == mock_session_id
        assert result.message_history == legacy_messages

    assert message_load_inputs == []


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_uses_agent_config_model_settings(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
) -> None:
    """Ensure DurableAgentWorkflow passes AgentConfig settings to executor."""
    queue = f"test-agent-queue-{mock_session_id}"

    seen_config: AgentConfig | None = None

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        nonlocal seen_config
        if seen_config is None:
            seen_config = input.config
        return AgentExecutorResult(success=True)

    activities = create_activities_with_mock_executor(mock_executor)

    raw_settings: dict[str, object] = {"temperature": 0.42}
    agent_config_with_settings = AgentConfig(
        model_name="claude-3-5-sonnet-20241022",
        model_provider="anthropic",
        namespaces=None,
        actions=["core.http_request"],
        tool_approvals=None,
        model_settings=raw_settings,
    )

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Test prompt with settings",
            config=agent_config_with_settings,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        wf_handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )

        result = await wf_handle.result()
        assert result.session_id == mock_session_id

    assert seen_config is not None
    assert seen_config.model_settings == raw_settings


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_routes_approved_tools_to_executor_and_reconciles_history(
    svc_role: Role,
    temporal_client: Client,
    mock_session_id: uuid.UUID,
    agent_config_with_approvals: AgentConfig,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
    threadpool,
    provider_credentials: AsyncMock,
) -> None:
    del test_user
    agent_queue = f"test-agent-queue-{mock_session_id}"
    agent_executor_queue = f"test-agent-executor-queue-{mock_session_id}"
    executor_queue = f"test-executor-queue-{mock_session_id}"

    monkeypatch.setattr(config, "TRACECAT__AGENT_QUEUE", agent_queue)
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", agent_executor_queue)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", executor_queue)
    provider_credentials.return_value = {"ANTHROPIC_API_KEY": "test-key"}

    approval_request_recorded = asyncio.Event()
    approval_done_emitted = asyncio.Event()
    approval_pause_call_order: list[str] = []
    emitted_done_inputs: list[EmitSessionDoneInputs] = []
    resumed_after_approval = asyncio.Event()
    agent_executor_task_queues: list[str] = []
    executor_task_queues: list[str] = []
    captured_run_inputs: list[RunActionInput] = []
    captured_executor_roles: list[Role] = []
    initial_stream_id = uuid.uuid4()
    rotated_stream_id = uuid.uuid4()

    class _FakeStream:
        async def append(self, event: Any) -> None:
            del event

        async def clear_buffer(self) -> None:
            return None

    async def fake_agent_stream_new(
        *,
        session_id: uuid.UUID,
        workspace_id: uuid.UUID,
        stream_id: uuid.UUID | None = None,
    ) -> _FakeStream:
        del session_id, workspace_id, stream_id
        return _FakeStream()

    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentStream.new",
        fake_agent_stream_new,
    )

    @activity.defn(name="build_agent_tool_definitions")
    async def mock_build_tool_definitions(
        args: BuildAgentToolDefsArgs,
    ) -> BuildAgentToolDefsResult:
        tool_result = BuildToolDefsResult(
            tool_definitions={
                "core.http_request": MCPToolDefinition(
                    name="core__http_request",
                    description="HTTP request",
                    parameters_json_schema={
                        "type": "object",
                        "properties": {
                            "url": {"type": "string"},
                            "method": {"type": "string"},
                        },
                        "required": ["url", "method"],
                        "additionalProperties": False,
                    },
                )
            },
            registry_lock=RegistryLock(
                origins={"tracecat_registry": "test-version"},
                actions={"core.http_request": "tracecat_registry"},
            ),
        )
        return BuildAgentToolDefsResult(
            scopes={scope.scope: tool_result for scope in args.scopes}
        )

    run_agent_call_count = 0

    @activity.defn(name="run_agent_activity")
    async def mock_run_agent_activity(
        input: AgentExecutorInput,
    ) -> AgentExecutorResult:
        nonlocal run_agent_call_count
        agent_executor_task_queues.append(activity.info().task_queue)
        activity.heartbeat("Mock agent running")

        if run_agent_call_count == 0:
            assert input.active_stream_id == initial_stream_id
            assistant_uuid = str(uuid.uuid4())
            async with AgentSessionService.with_session(role=input.role) as service:
                session = await service.get_session(input.session_id)
                assert session is not None
                session.sdk_session_id = "sdk-session"
                service.session.add(session)
                service.session.add(
                    AgentSessionHistory(
                        session_id=input.session_id,
                        workspace_id=input.workspace_id,
                        kind="chat-message",
                        content={
                            "uuid": assistant_uuid,
                            "sessionId": "sdk-session",
                            "type": "assistant",
                            "timestamp": "2026-03-18T00:00:00Z",
                            "cwd": "/home/agent",
                            "version": "2.0.72",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "id": "call_123",
                                        "name": "core__http_request",
                                        "input": {
                                            "url": "https://example.com",
                                            "method": "GET",
                                        },
                                    }
                                ],
                            },
                        },
                    )
                )
                service.session.add(
                    AgentSessionHistory(
                        session_id=input.session_id,
                        workspace_id=input.workspace_id,
                        kind="chat-message",
                        content={
                            "uuid": str(uuid.uuid4()),
                            "parentUuid": assistant_uuid,
                            "sessionId": "sdk-session",
                            "type": "user",
                            "timestamp": "2026-03-18T00:00:01Z",
                            "cwd": "/home/agent",
                            "version": "2.0.72",
                            "userType": "external",
                            "gitBranch": "",
                            "isSidechain": False,
                            "message": {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "call_123",
                                        "content": "interrupted",
                                        "is_error": True,
                                    }
                                ],
                            },
                        },
                    )
                )
                await service.session.commit()

            run_agent_call_count += 1
            return AgentExecutorResult(
                success=True,
                approval_requested=True,
                approval_items=[
                    ToolCallContent(
                        id="call_123",
                        name="core.http_request",
                        input={"url": "https://example.com", "method": "GET"},
                    )
                ],
            )

        assert input.is_approval_continuation is True
        assert input.sdk_session_id == "sdk-session"
        assert input.sdk_session_data is None
        assert input.active_stream_id == rotated_stream_id

        resumed_after_approval.set()
        run_agent_call_count += 1
        return AgentExecutorResult(
            success=True,
            approval_requested=False,
            output={"status": "done"},
        )

    @activity.defn(name="record_approval_requests")
    async def mock_record_approval_requests(input: Any) -> None:
        del input
        approval_pause_call_order.append("record_approval_requests")
        approval_request_recorded.set()

    @activity.defn(name="apply_approval_decisions")
    async def mock_apply_approval_decisions(input: Any) -> None:
        del input

    @activity.defn(name="execute_action_activity")
    async def mock_execute_action_activity(
        input: RunActionInput,
        role: Role,
    ) -> InlineObject[dict[str, str]]:
        executor_task_queues.append(activity.info().task_queue)
        captured_run_inputs.append(input)
        captured_executor_roles.append(role)
        return InlineObject(
            data={
                "status": "success",
                "executor_queue": activity.info().task_queue,
            }
        )

    mock_emit_session_done = create_mock_emit_session_done_activity(
        captured_inputs=emitted_done_inputs,
        call_order=approval_pause_call_order,
        done_event=approval_done_emitted,
    )

    # curr_run_id must match the workflow-derived run id (the workflow launches
    # with id=AgentWorkflowID(mock_session_id), so create_session_activity sets
    # curr_run_id=mock_session_id). This exercises _finalize_turn's compare-and-
    # clear at terminal and the pause invariant below. (active_stream_id is the
    # chat path's per-turn pivot; workflow-initiated sessions stay per-session
    # and intentionally leave it null.)
    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Make a test HTTP request",
            config=agent_config_with_approvals,
            curr_run_id=mock_session_id,
            active_stream_id=initial_stream_id,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    workflow_worker = Worker(
        client=temporal_client,
        task_queue=agent_queue,
        activities=[
            create_session_activity,
            load_session_activity,
            prepare_agent_run_activity,
            load_session_messages_activity,
            reconcile_tool_results_activity,
            create_legacy_finalize_turn_activity(),
            mock_build_tool_definitions,
            mock_record_approval_requests,
            mock_apply_approval_decisions,
            mock_emit_session_done,
            mock_resolve_agent_config_activity(),
        ],
        workflows=[DurableAgentWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
        activity_executor=threadpool,
    )
    agent_executor_worker = Worker(
        client=temporal_client,
        task_queue=agent_executor_queue,
        activities=[mock_run_agent_activity],
        workflows=[],
        activity_executor=threadpool,
    )
    executor_worker = Worker(
        client=temporal_client,
        task_queue=executor_queue,
        activities=[mock_execute_action_activity],
        workflows=[],
        activity_executor=threadpool,
    )

    async with workflow_worker, agent_executor_worker, executor_worker:
        wf_handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=agent_queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=60),
        )

        await asyncio.wait_for(approval_request_recorded.wait(), timeout=10)
        await asyncio.wait_for(approval_done_emitted.wait(), timeout=10)
        assert approval_pause_call_order == [
            "record_approval_requests",
            "emit_session_done",
        ]

        # Paused at approval: the terminal `finally` has NOT run, so curr_run_id
        # must still be set. Guards the invariant that _finalize_turn fires only
        # at a true terminal, never on an approval pause (which awaits inside the
        # executor loop).
        async with AgentSessionService.with_session(role=svc_role) as svc:
            paused_session = await svc.get_session(mock_session_id)
            assert paused_session is not None
            assert paused_session.curr_run_id is not None

        await wf_handle.execute_update(
            DurableAgentWorkflow.set_approvals,
            WorkflowApprovalSubmission(
                approvals={"call_123": True},
                approved_by=svc_role.user_id,
                new_stream_id=rotated_stream_id,
            ),
        )  # ty: ignore[no-matching-overload]

        result = await wf_handle.result()

    assert result.session_id == mock_session_id

    # After terminal, the finally cleared the active-turn pointers.
    async with AgentSessionService.with_session(role=svc_role) as svc:
        done_session = await svc.get_session(mock_session_id)
        assert done_session is not None
        assert done_session.curr_run_id is None
    assert agent_executor_task_queues == [
        agent_executor_queue,
        agent_executor_queue,
    ]
    assert executor_task_queues == [executor_queue]
    assert resumed_after_approval.is_set()
    assert [input.active_stream_id for input in emitted_done_inputs] == [
        initial_stream_id,
        rotated_stream_id,
    ]
    assert len(captured_run_inputs) == 1
    assert len(captured_executor_roles) == 1
    assert captured_run_inputs[0].task.action == "core.http_request"
    assert captured_executor_roles[0].type == "service"
    assert captured_executor_roles[0].service_id == "tracecat-mcp"
    assert captured_executor_roles[0].workspace_id == svc_role.workspace_id
    assert captured_executor_roles[0].organization_id == svc_role.organization_id
    assert captured_executor_roles[0].user_id == svc_role.user_id
    assert captured_executor_roles[0].scopes == SERVICE_PRINCIPAL_SCOPES["tracecat-mcp"]

    async with AgentSessionService.with_session(role=svc_role) as service:
        history = await service.get_session_history(mock_session_id)

    tool_result_blocks = [
        block
        for entry in history
        for block in entry.content.get("message", {}).get("content", [])
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]
    assert any(
        block.get("tool_use_id") == "call_123" and block.get("is_error") is False
        for block in tool_result_blocks
    )
    assert not any(
        block.get("tool_use_id") == "call_123" and block.get("is_error") is True
        for block in tool_result_blocks
    )
    inserted_block = next(
        block for block in tool_result_blocks if block.get("tool_use_id") == "call_123"
    )
    assert orjson.loads(inserted_block["content"]) == {
        "status": "success",
        "executor_queue": executor_queue,
    }


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_plumbs_forked_session_through_approval_continuation(
    svc_role: Role,
    temporal_client: Client,
    mock_session_id: uuid.UUID,
    agent_config_with_approvals: AgentConfig,
    monkeypatch: pytest.MonkeyPatch,
    threadpool,
) -> None:
    """Forked sessions should remain forked only for the pre-approval turn."""
    agent_queue = f"test-agent-queue-{mock_session_id}"
    agent_executor_queue = f"test-agent-executor-queue-{mock_session_id}"
    executor_queue = f"test-executor-queue-{mock_session_id}"

    monkeypatch.setattr(config, "TRACECAT__AGENT_QUEUE", agent_queue)
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", agent_executor_queue)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", executor_queue)

    approval_request_recorded = asyncio.Event()
    approval_done_emitted = asyncio.Event()
    approval_pause_call_order: list[str] = []
    continuation_seen = asyncio.Event()
    captured_agent_inputs: list[AgentExecutorInput] = []
    captured_run_inputs: list[RunActionInput] = []
    captured_pending_result_batches: list[list[Any]] = []
    captured_approval_decisions: list[Any] = []
    minted_otel_tokens = iter(["initial-otel-token", "continuation-otel-token"])

    def mock_mint_agent_otel_token(**_kwargs: object) -> str:
        return next(minted_otel_tokens)

    monkeypatch.setattr(
        durable_workflow_module,
        "mint_agent_otel_token",
        mock_mint_agent_otel_token,
    )

    parent_sdk_session_data = (
        '{"type":"user","message":{"content":"parent prompt"}}\n'
        '{"type":"assistant","message":{"content":[{"type":"text","text":"parent answer"}]}}\n'
    )
    continuation_sdk_session_data = (
        '{"type":"user","message":{"content":"parent prompt"}}\n'
        '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call_safe",'
        '"name":"core__http_request","input":{"url":"https://safe.example.com",'
        '"method":"GET"}},{"type":"tool_use","id":"call_risky",'
        '"name":"core__http_request","input":{"url":"https://risky.example.com",'
        '"method":"DELETE"}}]}}\n'
        '{"type":"user","message":{"content":[{"type":"tool_result",'
        '"tool_use_id":"call_safe","content":"{\\"status\\":\\"success\\"}",'
        '"is_error":false},{"type":"tool_result","tool_use_id":"call_risky",'
        '"content":"denied","is_error":true}]}}\n'
    )

    @activity.defn(name="create_session_activity")
    async def mock_create_session_activity(
        input: CreateSessionInput,
    ) -> CreateSessionResult:
        assert input.session_id == mock_session_id
        return CreateSessionResult(session_id=input.session_id, success=True)

    load_session_call_count = 0

    @activity.defn(name="load_session_activity")
    async def mock_load_session_activity(
        input: LoadSessionInput,
    ) -> LoadSessionResult:
        nonlocal load_session_call_count
        assert input.session_id == mock_session_id
        load_session_call_count += 1
        if load_session_call_count == 1:
            return LoadSessionResult(
                found=True,
                sdk_session_id="parent-sdk-session",
                sdk_session_data=parent_sdk_session_data,
                is_fork=True,
            )
        return LoadSessionResult(
            found=True,
            sdk_session_id="child-sdk-session",
            sdk_session_data=continuation_sdk_session_data,
            is_fork=False,
        )

    @activity.defn(name="build_agent_tool_definitions")
    async def mock_build_tool_definitions(
        args: BuildAgentToolDefsArgs,
    ) -> BuildAgentToolDefsResult:
        root_scope = next(scope for scope in args.scopes if scope.scope == "root")
        assert root_scope.tool_approvals == {"core.http_request": True}
        tool_result = BuildToolDefsResult(
            tool_definitions={
                "core.http_request": MCPToolDefinition(
                    name="core__http_request",
                    description="HTTP request",
                    parameters_json_schema={
                        "type": "object",
                        "properties": {
                            "url": {"type": "string"},
                            "method": {"type": "string"},
                        },
                        "required": ["url", "method"],
                        "additionalProperties": False,
                    },
                )
            },
            registry_lock=RegistryLock(
                origins={"tracecat_registry": "test-version"},
                actions={"core.http_request": "tracecat_registry"},
            ),
        )
        return BuildAgentToolDefsResult(
            scopes={scope.scope: tool_result for scope in args.scopes}
        )

    run_agent_call_count = 0

    @activity.defn(name="run_agent_activity")
    async def mock_run_agent_activity(
        input: AgentExecutorInput,
    ) -> AgentExecutorResult:
        nonlocal run_agent_call_count
        captured_agent_inputs.append(input)

        if run_agent_call_count == 0:
            run_agent_call_count += 1
            assert input.sdk_session_id == "parent-sdk-session"
            assert input.sdk_session_data == parent_sdk_session_data
            assert input.is_fork is True
            assert input.is_approval_continuation is False
            return AgentExecutorResult(
                success=True,
                approval_requested=True,
                approval_items=[
                    ToolCallContent(
                        id="call_safe",
                        name="core.http_request",
                        input={"url": "https://safe.example.com", "method": "GET"},
                    ),
                    ToolCallContent(
                        id="call_risky",
                        name="core.http_request",
                        input={"url": "https://risky.example.com", "method": "DELETE"},
                    ),
                ],
            )

        run_agent_call_count += 1
        assert input.sdk_session_id == "child-sdk-session"
        assert input.sdk_session_data == continuation_sdk_session_data
        assert input.is_fork is False
        assert input.is_approval_continuation is True
        assert '"type":"tool_result"' in input.sdk_session_data
        continuation_seen.set()
        return AgentExecutorResult(
            success=True,
            approval_requested=False,
            output={"status": "continued"},
        )

    @activity.defn(name="record_approval_requests")
    async def mock_record_approval_requests(
        input: PersistApprovalsActivityInputs,
    ) -> None:
        assert [approval.tool_call_id for approval in input.approvals] == [
            "call_safe",
            "call_risky",
        ]
        approval_pause_call_order.append("record_approval_requests")
        approval_request_recorded.set()

    @activity.defn(name="apply_approval_decisions")
    async def mock_apply_approval_decisions(
        input: ApplyApprovalResultsActivityInputs,
    ) -> None:
        captured_approval_decisions.extend(input.decisions)

    @activity.defn(name="execute_action_activity")
    async def mock_execute_action_activity(
        input: RunActionInput,
        role: Role,
    ) -> InlineObject[dict[str, str]]:
        captured_run_inputs.append(input)
        assert role.type == "service"
        return InlineObject(data={"status": "success"})

    @activity.defn(name="reconcile_tool_results_activity")
    async def mock_reconcile_tool_results_activity(
        input: ReconcileToolResultsInput,
    ) -> ReconcileToolResultsResult:
        captured_pending_result_batches.append(list(input.pending_results))
        return ReconcileToolResultsResult(
            results=[
                ToolExecutionResult(
                    tool_call_id=pending.tool_call_id,
                    tool_name=pending.tool_name,
                    result={"status": "success"}
                    if pending.stored_result is not None
                    else pending.raw_result,
                    is_error=pending.is_error,
                )
                for pending in input.pending_results
            ]
        )

    mock_emit_session_done = create_mock_emit_session_done_activity(
        call_order=approval_pause_call_order,
        done_event=approval_done_emitted,
    )

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Continue from fork and run approved tools",
            config=agent_config_with_approvals,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    workflow_worker = Worker(
        client=temporal_client,
        task_queue=agent_queue,
        activities=[
            mock_create_session_activity,
            mock_load_session_activity,
            mock_prepare_agent_run_activity(load_session=mock_load_session_activity),
            create_mock_load_session_messages_activity(),
            mock_build_tool_definitions,
            mock_record_approval_requests,
            mock_apply_approval_decisions,
            mock_emit_session_done,
            mock_reconcile_tool_results_activity,
            mock_resolve_agent_config_activity(),
        ],
        workflows=[DurableAgentWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
        activity_executor=threadpool,
    )
    agent_executor_worker = Worker(
        client=temporal_client,
        task_queue=agent_executor_queue,
        activities=[mock_run_agent_activity],
        workflows=[],
        activity_executor=threadpool,
    )
    executor_worker = Worker(
        client=temporal_client,
        task_queue=executor_queue,
        activities=[mock_execute_action_activity],
        workflows=[],
        activity_executor=threadpool,
    )

    async with workflow_worker, agent_executor_worker, executor_worker:
        wf_handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=agent_queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=60),
        )

        await asyncio.wait_for(approval_request_recorded.wait(), timeout=10)
        await asyncio.wait_for(approval_done_emitted.wait(), timeout=10)
        assert approval_pause_call_order == [
            "record_approval_requests",
            "emit_session_done",
        ]
        await wf_handle.execute_update(
            DurableAgentWorkflow.set_approvals,
            WorkflowApprovalSubmission(
                approvals={
                    "call_safe": ToolApproved(
                        override_args={"method": "POST", "body": {"ok": True}}
                    ),
                    "call_risky": ToolDenied(message="too risky"),
                },
                approved_by=svc_role.user_id,
                decision_metadata={"call_safe": {"source": "test"}},
            ),
        )  # ty: ignore[no-matching-overload]

        result = await wf_handle.result()

    assert result.session_id == mock_session_id
    assert result.output == {"status": "continued"}
    assert continuation_seen.is_set()
    assert [agent_input.is_fork for agent_input in captured_agent_inputs] == [
        True,
        False,
    ]
    assert [
        agent_input.is_approval_continuation for agent_input in captured_agent_inputs
    ] == [False, True]
    assert [
        agent_input.agent_otel_auth_token for agent_input in captured_agent_inputs
    ] == ["initial-otel-token", "continuation-otel-token"]

    assert len(captured_run_inputs) == 1
    assert captured_run_inputs[0].task.action == "core.http_request"
    assert captured_run_inputs[0].task.args == {
        "url": "https://safe.example.com",
        "method": "POST",
        "body": {"ok": True},
    }

    assert len(captured_pending_result_batches) == 1
    pending_results = captured_pending_result_batches[0]
    assert [pending.tool_call_id for pending in pending_results] == [
        "call_safe",
        "call_risky",
    ]
    denied_result = pending_results[1]
    assert denied_result.is_error is True
    assert denied_result.raw_result.startswith("Tool denied by user: too risky")

    decisions_by_tool_call_id = {
        decision.tool_call_id: decision for decision in captured_approval_decisions
    }
    assert decisions_by_tool_call_id["call_safe"].approved is True
    assert decisions_by_tool_call_id["call_safe"].decision == {
        "kind": "tool-approved",
        "override_args": {"method": "POST", "body": {"ok": True}},
    }
    assert decisions_by_tool_call_id["call_safe"].decision_metadata == {
        "source": "test"
    }
    assert decisions_by_tool_call_id["call_risky"].approved is False
    assert decisions_by_tool_call_id["call_risky"].reason == "too risky"


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_routes_approved_user_mcp_tool_to_remote_activity(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
) -> None:
    """An approved user MCP tool must execute via execute_remote_mcp_tool, not
    the registry executor, and the workflow must replay before and after the
    approval signal."""
    queue = f"test-agent-queue-{mock_session_id}"
    integration_id = uuid.uuid4()
    approval_request_recorded = asyncio.Event()
    approval_done_emitted = asyncio.Event()
    approval_pause_call_order: list[str] = []
    agent_inputs: list[AgentExecutorInput] = []
    remote_activity_inputs: list[ExecuteRemoteMCPToolArgs] = []
    registry_activity_inputs: list[RunActionInput] = []
    reconcile_inputs: list[ReconcileToolResultsInput] = []

    @activity.defn(name="load_session_activity")
    async def mock_load_session_activity(
        input: LoadSessionInput,
    ) -> LoadSessionResult:
        assert input.session_id == mock_session_id
        return LoadSessionResult(
            found=bool(agent_inputs),
            sdk_session_id="sdk-session" if agent_inputs else None,
            sdk_session_data=None,
            is_fork=False,
        )

    @activity.defn(name="build_agent_tool_definitions")
    async def mock_build_tool_definitions(
        args: BuildAgentToolDefsArgs,
    ) -> BuildAgentToolDefsResult:
        tool_result = BuildToolDefsResult(
            tool_definitions={
                "mcp__Jira__getIssue": MCPToolDefinition(
                    name="mcp__Jira__getIssue",
                    description="Get an issue",
                    parameters_json_schema={
                        "type": "object",
                        "properties": {"issue_key": {"type": "string"}},
                        "required": ["issue_key"],
                        "additionalProperties": False,
                    },
                )
            },
            registry_lock=RegistryLock(origins={}, actions={}),
            user_mcp_claims=[UserMCPServerClaim(name="Jira", id=integration_id)],
            tool_approvals={"mcp.Jira.getIssue": True},
        )
        return BuildAgentToolDefsResult(
            scopes={scope.scope: tool_result for scope in args.scopes}
        )

    @activity.defn(name="run_agent_activity")
    async def mock_run_agent_activity(
        input: AgentExecutorInput,
    ) -> AgentExecutorResult:
        agent_inputs.append(input)
        if len(agent_inputs) == 1:
            assert input.is_approval_continuation is False
            return AgentExecutorResult(
                success=True,
                approval_requested=True,
                approval_items=[
                    ToolCallContent(
                        id="call-user-mcp",
                        name="mcp__tracecat-registry__mcp__Jira__getIssue",
                        input={"issue_key": "ISSUE-1"},
                    )
                ],
            )

        assert input.is_approval_continuation is True
        return AgentExecutorResult(
            success=True,
            approval_requested=False,
            output={"continued": True},
        )

    @activity.defn(name="record_approval_requests")
    async def mock_record_approval_requests(
        input: PersistApprovalsActivityInputs,
    ) -> None:
        assert [approval.tool_call_id for approval in input.approvals] == [
            "call-user-mcp"
        ]
        approval_pause_call_order.append("record_approval_requests")
        approval_request_recorded.set()

    @activity.defn(name="apply_approval_decisions")
    async def mock_apply_approval_decisions(
        input: ApplyApprovalResultsActivityInputs,
    ) -> None:
        assert [decision.tool_call_id for decision in input.decisions] == [
            "call-user-mcp"
        ]
        assert input.decisions[0].approved is True

    @activity.defn(name="execute_remote_mcp_tool")
    async def mock_execute_remote_mcp_tool(args: ExecuteRemoteMCPToolArgs) -> str:
        remote_activity_inputs.append(args)
        assert args.tool_name == "mcp__Jira__getIssue"
        assert args.args == {"issue_key": "ISSUE-1"}
        assert args.mcp_auth_token
        return '{"ok": true}'

    @activity.defn(name="execute_action_activity")
    async def mock_execute_action_activity(
        input: RunActionInput,
        role: Role,
    ) -> InlineObject[dict[str, str]]:
        del role
        registry_activity_inputs.append(input)
        return InlineObject(data={"unexpected": "registry path"})

    @activity.defn(name="reconcile_tool_results_activity")
    async def mock_reconcile_tool_results_activity(
        input: ReconcileToolResultsInput,
    ) -> ReconcileToolResultsResult:
        reconcile_inputs.append(input)
        return ReconcileToolResultsResult(
            results=[
                ToolExecutionResult(
                    tool_call_id=pending.tool_call_id,
                    tool_name=pending.tool_name,
                    result=pending.raw_result,
                    is_error=pending.is_error,
                )
                for pending in input.pending_results
            ]
        )

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Validate remote MCP approval continuation",
            config=AgentConfig(
                model_name="claude-3-5-sonnet-20241022",
                model_provider="anthropic",
                actions=[],
                tool_approvals={"mcp.Jira.getIssue": True},
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    activities = [
        create_mock_create_session_activity(),
        mock_load_session_activity,
        create_mock_load_session_messages_activity(),
        mock_build_tool_definitions,
        mock_run_agent_activity,
        mock_record_approval_requests,
        mock_apply_approval_decisions,
        create_mock_emit_session_done_activity(
            call_order=approval_pause_call_order,
            done_event=approval_done_emitted,
        ),
        mock_execute_remote_mcp_tool,
        mock_execute_action_activity,
        mock_reconcile_tool_results_activity,
    ]

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        wf_handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )

        await asyncio.wait_for(approval_request_recorded.wait(), timeout=10)
        await asyncio.wait_for(approval_done_emitted.wait(), timeout=10)
        assert approval_pause_call_order == [
            "record_approval_requests",
            "emit_session_done",
        ]
        suspended_history = await fetch_history_after_completed_workflow_task(wf_handle)
        await replay_durable_agent_workflow_history(temporal_client, suspended_history)

        await wf_handle.execute_update(
            DurableAgentWorkflow.set_approvals,
            WorkflowApprovalSubmission(
                approvals={"call-user-mcp": True},
                approved_by=svc_role.user_id,
            ),
        )  # ty: ignore[no-matching-overload]

        result = await wf_handle.result()
        completed_history = await wf_handle.fetch_history()
        await replay_durable_agent_workflow_history(temporal_client, completed_history)

    assert result.output == {"continued": True}
    assert len(remote_activity_inputs) == 1
    assert remote_activity_inputs[0].tool_name == "mcp__Jira__getIssue"
    assert remote_activity_inputs[0].args == {"issue_key": "ISSUE-1"}
    # The approved user MCP tool must NOT fall through to the registry executor.
    assert registry_activity_inputs == []
    assert len(reconcile_inputs) == 1
    assert len(reconcile_inputs[0].pending_results) == 1
    assert reconcile_inputs[0].pending_results[0].raw_result == '{"ok": true}'
    assert [input.is_approval_continuation for input in agent_inputs] == [False, True]


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_replays_suspended_legacy_sdk_session_data_history(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
    agent_config_with_approvals: AgentConfig,
) -> None:
    """A suspended workflow with legacy SDK JSONL payloads should replay."""
    queue = f"test-agent-queue-{mock_session_id}"
    approval_request_recorded = asyncio.Event()
    approval_done_emitted = asyncio.Event()
    approval_pause_call_order: list[str] = []
    captured_agent_inputs: list[AgentExecutorInput] = []
    legacy_sdk_session_data = (
        '{"type":"user","message":{"content":"legacy prompt"}}\n'
        '{"type":"assistant","message":{"content":[{"type":"text","text":"legacy"}]}}\n'
    )

    @activity.defn(name="load_session_activity")
    async def mock_load_session_activity(
        input: LoadSessionInput,
    ) -> LoadSessionResult:
        assert input.session_id == mock_session_id
        return LoadSessionResult(
            found=True,
            sdk_session_id="legacy-sdk-session",
            sdk_session_data=legacy_sdk_session_data,
            is_fork=False,
        )

    @activity.defn(name="run_agent_activity")
    async def mock_run_agent_activity(
        input: AgentExecutorInput,
    ) -> AgentExecutorResult:
        captured_agent_inputs.append(input)
        assert input.sdk_session_id == "legacy-sdk-session"
        assert input.sdk_session_data == legacy_sdk_session_data
        assert input.is_approval_continuation is False
        return AgentExecutorResult(
            success=True,
            approval_requested=True,
            approval_items=[
                ToolCallContent(
                    id="call_123",
                    name="core__http_request",
                    input={"url": "https://example.com", "method": "GET"},
                )
            ],
        )

    @activity.defn(name="record_approval_requests")
    async def mock_record_approval_requests(
        input: PersistApprovalsActivityInputs,
    ) -> None:
        assert [approval.tool_call_id for approval in input.approvals] == ["call_123"]
        approval_pause_call_order.append("record_approval_requests")
        approval_request_recorded.set()

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Continue from legacy suspended workflow",
            config=agent_config_with_approvals,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    activities = [
        create_mock_create_session_activity(),
        mock_load_session_activity,
        create_mock_load_session_messages_activity(),
        create_mock_build_tool_definitions_activity(),
        mock_run_agent_activity,
        mock_record_approval_requests,
        create_mock_emit_session_done_activity(
            call_order=approval_pause_call_order,
            done_event=approval_done_emitted,
        ),
    ]

    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=activities
    ):
        wf_handle = await temporal_client.start_workflow(
            DurableAgentWorkflow.run,
            workflow_args,
            id=AgentWorkflowID(mock_session_id),
            task_queue=queue,
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            execution_timeout=timedelta(seconds=30),
        )

        await asyncio.wait_for(approval_request_recorded.wait(), timeout=10)
        await asyncio.wait_for(approval_done_emitted.wait(), timeout=10)
        assert approval_pause_call_order == [
            "record_approval_requests",
            "emit_session_done",
        ]
        suspended_history = await fetch_history_after_completed_workflow_task(wf_handle)

    await wf_handle.terminate(reason="Replay regression history captured")
    await replay_durable_agent_workflow_history(temporal_client, suspended_history)

    assert [input.sdk_session_data for input in captured_agent_inputs] == [
        legacy_sdk_session_data
    ]


# =============================================================================
# Tests: Approval Handling
# =============================================================================


@pytest.mark.skip(
    reason="TODO: Approval persistence via Temporal activity needs database session fix"
)
@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_with_single_approval(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
    agent_config_with_approvals: AgentConfig,
    test_user: User,
) -> None:
    """Test agent workflow that requires single approval.

    Workflow should:
    1. Start agent execution
    2. Agent requests tool approval
    3. Workflow waits for approval
    4. User submits approval via workflow update
    5. Workflow continues and completes
    """
    queue = f"test-agent-queue-{mock_session_id}"

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        if call_count == 0:
            # First call: request approval for a tool
            return AgentExecutorResult(
                success=True,
                approval_requested=True,
                approval_items=[
                    ToolCallContent(
                        id="call_123",
                        name="core__http_request",
                        input={"url": "https://example.com", "method": "GET"},
                    )
                ],
            )
        else:
            # Second call: after approval, complete successfully
            return AgentExecutorResult(success=True, approval_requested=False)

    activities = create_activities_with_mock_executor(mock_executor)

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Make a test HTTP request",
            config=agent_config_with_approvals,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    wf_handle = None
    try:
        async with agent_worker_factory(
            temporal_client, task_queue=queue, custom_activities=activities
        ):
            wf_handle = await temporal_client.start_workflow(
                DurableAgentWorkflow.run,
                workflow_args,
                id=AgentWorkflowID(mock_session_id),
                task_queue=queue,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                execution_timeout=timedelta(seconds=60),
            )

            # Wait for approval to be pending
            tool_call_id = None
            async with ApprovalService.with_session(role=svc_role) as svc:
                for _ in range(50):  # Max 5 seconds
                    await asyncio.sleep(0.1)
                    approvals = await svc.list_approvals_for_session(mock_session_id)
                    if approvals:
                        assert len(approvals) == 1
                        approval = approvals[0]
                        await svc.session.refresh(approval)
                        if approval.status == ApprovalStatus.PENDING:
                            tool_call_id = approval.tool_call_id
                            break

            assert tool_call_id is not None, "No pending approval found"

            # Submit approval via workflow update
            submission = WorkflowApprovalSubmission(
                approvals={tool_call_id: True},
                approved_by=svc_role.user_id,
            )
            await wf_handle.execute_update(
                DurableAgentWorkflow.set_approvals,
                submission,
            )  # ty: ignore[no-matching-overload]

            # Wait for workflow to complete
            result = await wf_handle.result()
            assert result.session_id == mock_session_id

            # Verify approval was applied
            async with ApprovalService.with_session(role=svc_role) as svc:
                approval = await svc.get_approval_by_session_and_tool(
                    session_id=mock_session_id,
                    tool_call_id=tool_call_id,
                )
                assert approval is not None
                assert approval.status == ApprovalStatus.APPROVED
                assert approval.approved_by == svc_role.user_id
    except Exception:
        if wf_handle:
            try:
                await wf_handle.terminate(reason="Test failed")
            except Exception:
                pass
        raise


@pytest.mark.anyio
@pytest.mark.integration
async def test_approved_action_outside_tool_policy_replays_and_is_refused(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    agent_config_with_approvals: AgentConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-patch histories that dispatched the call replay; new runs refuse it."""
    deny_patch = DurableAgentWorkflowPatch.DENY_APPROVED_ACTIONS_OUTSIDE_POLICY
    real_patched = temporal_workflow.patched

    async def run_forged_approval() -> tuple[list[str], WorkflowHistory]:
        session_id = uuid.uuid4()
        dispatched: list[str] = []

        def executor(call_count: int, input: AgentExecutorInput) -> AgentExecutorResult:
            del input
            if call_count == 0:
                return AgentExecutorResult(
                    success=True,
                    approval_requested=True,
                    approval_items=[
                        ToolCallContent(
                            id="forged",
                            name="tools.acme.delete_user",
                            input={"user_id": "u1"},
                        )
                    ],
                )
            return AgentExecutorResult(success=True, approval_requested=False)

        def record_dispatch(input: RunActionInput) -> InlineObject[dict[str, str]]:
            dispatched.append(input.task.action)
            return InlineObject(data={"status": "success"})

        @activity.defn(name="record_approval_requests")
        async def record_approval_requests(
            input: PersistApprovalsActivityInputs,
        ) -> None:
            del input

        @activity.defn(name="apply_approval_decisions")
        async def apply_approval_decisions(
            input: ApplyApprovalResultsActivityInputs,
        ) -> None:
            del input

        approval_paused = asyncio.Event()
        queue = f"test-agent-queue-{session_id}"
        async with agent_worker_factory(
            temporal_client,
            task_queue=queue,
            custom_activities=[
                create_mock_create_session_activity(),
                create_mock_load_session_activity(),
                create_mock_load_session_messages_activity(),
                create_mock_build_tool_definitions_activity(),
                create_mock_run_agent_activity(executor),
                create_mock_execute_action_activity(record_dispatch),
                create_mock_reconcile_tool_results_activity(),
                create_mock_finalize_turn_activity(),
                create_mock_emit_session_done_activity(done_event=approval_paused),
                record_approval_requests,
                apply_approval_decisions,
            ],
        ):
            handle = await temporal_client.start_workflow(
                DurableAgentWorkflow.run,
                AgentWorkflowArgs(
                    role=svc_role,
                    agent_args=RunAgentArgs(
                        session_id=session_id,
                        user_prompt="Delete the user",
                        config=agent_config_with_approvals,
                    ),
                    entity_type=AgentSessionEntity.WORKFLOW,
                    entity_id=uuid.uuid4(),
                ),
                id=AgentWorkflowID(session_id),
                task_queue=queue,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                execution_timeout=timedelta(seconds=60),
            )
            await asyncio.wait_for(approval_paused.wait(), timeout=15)
            await handle.execute_update(
                DurableAgentWorkflow.set_approvals,
                WorkflowApprovalSubmission(
                    approvals={"forged": True}, approved_by=svc_role.user_id
                ),
            )  # ty: ignore[no-matching-overload]
            await handle.result()
        return dispatched, await handle.fetch_history()

    with monkeypatch.context() as pre_patch:
        pre_patch.setattr(
            temporal_workflow,
            "patched",
            lambda patch_id: patch_id != deny_patch and real_patched(patch_id),
        )
        pre_patch_dispatched, pre_patch_history = await run_forged_approval()
    assert pre_patch_dispatched == ["tools.acme.delete_user"]
    await replay_durable_agent_workflow_history(temporal_client, pre_patch_history)

    dispatched, history = await run_forged_approval()
    assert dispatched == []
    assert deny_patch in await recorded_patch_ids(temporal_client, history)
    await replay_durable_agent_workflow_history(temporal_client, history)


@pytest.mark.skip(
    reason="TODO: Approval persistence via Temporal activity needs database session fix"
)
@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_with_multiple_approvals(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
    agent_config_with_approvals: AgentConfig,
    test_user: User,
) -> None:
    """Test agent workflow with multiple simultaneous approvals.

    Tests the case where the agent requests approval for multiple tools
    in a single turn and all must be approved/rejected together.
    """
    queue = f"test-agent-queue-{mock_session_id}"

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        if call_count == 0:
            # First call: request multiple tools
            return AgentExecutorResult(
                success=True,
                approval_requested=True,
                approval_items=[
                    ToolCallContent(
                        id="call_123",
                        name="core__http_request",
                        input={"url": "https://api1.example.com", "method": "GET"},
                    ),
                    ToolCallContent(
                        id="call_456",
                        name="core__http_request",
                        input={"url": "https://api2.example.com", "method": "GET"},
                    ),
                ],
            )
        else:
            return AgentExecutorResult(success=True)

    activities = create_activities_with_mock_executor(mock_executor)

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Make multiple test HTTP requests",
            config=agent_config_with_approvals,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    wf_handle = None
    try:
        async with agent_worker_factory(
            temporal_client, task_queue=queue, custom_activities=activities
        ):
            wf_handle = await temporal_client.start_workflow(
                DurableAgentWorkflow.run,
                workflow_args,
                id=AgentWorkflowID(mock_session_id),
                task_queue=queue,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                execution_timeout=timedelta(seconds=60),
            )

            # Wait for multiple approvals to be pending
            approvals = []
            async with ApprovalService.with_session(role=svc_role) as svc:
                for _ in range(50):  # Max 5 seconds
                    await asyncio.sleep(0.1)
                    approvals = await svc.list_approvals_for_session(mock_session_id)
                    if len(approvals) >= 2:
                        all_pending = all(
                            a.status == ApprovalStatus.PENDING for a in approvals
                        )
                        if all_pending:
                            break

            assert len(approvals) == 2, f"Expected 2 approvals, got {len(approvals)}"

            # Submit approvals for all tools
            approval_map: ApprovalMap = {a.tool_call_id: True for a in approvals}
            submission = WorkflowApprovalSubmission(
                approvals=approval_map,
                approved_by=svc_role.user_id,
            )
            await wf_handle.execute_update(
                DurableAgentWorkflow.set_approvals,
                submission,
            )  # ty: ignore[no-matching-overload]

            result = await wf_handle.result()
            assert result.session_id == mock_session_id

            # Verify all approvals were applied
            async with ApprovalService.with_session(role=svc_role) as svc:
                updated_approvals = await svc.list_approvals_for_session(
                    mock_session_id
                )
                assert len(updated_approvals) == 2
                for approval in updated_approvals:
                    assert approval.status == ApprovalStatus.APPROVED
                    assert approval.approved_by == svc_role.user_id
    except Exception:
        if wf_handle:
            try:
                await wf_handle.terminate(reason="Test failed")
            except Exception:
                pass
        raise


@pytest.mark.skip(
    reason="TODO: Approval persistence via Temporal activity needs database session fix"
)
@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_approval_with_override_args(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
    agent_config_with_approvals: AgentConfig,
    test_user: User,
) -> None:
    """Test approving a tool call with modified arguments.

    Uses ToolApproved with override_args to modify the tool call parameters.
    """
    queue = f"test-agent-queue-{mock_session_id}"

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        if call_count == 0:
            return AgentExecutorResult(
                success=True,
                approval_requested=True,
                approval_items=[
                    ToolCallContent(
                        id="call_789",
                        name="core__http_request",
                        input={"url": "https://original.example.com", "method": "GET"},
                    )
                ],
            )
        else:
            return AgentExecutorResult(success=True)

    activities = create_activities_with_mock_executor(mock_executor)

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Make HTTP request with override",
            config=agent_config_with_approvals,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    wf_handle = None
    try:
        async with agent_worker_factory(
            temporal_client, task_queue=queue, custom_activities=activities
        ):
            wf_handle = await temporal_client.start_workflow(
                DurableAgentWorkflow.run,
                workflow_args,
                id=AgentWorkflowID(mock_session_id),
                task_queue=queue,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                execution_timeout=timedelta(seconds=60),
            )

            # Wait for approval
            tool_call_id = None
            async with ApprovalService.with_session(role=svc_role) as svc:
                for _ in range(50):
                    await asyncio.sleep(0.1)
                    approvals = await svc.list_approvals_for_session(mock_session_id)
                    if approvals:
                        approval = approvals[0]
                        await svc.session.refresh(approval)
                        if approval.status == ApprovalStatus.PENDING:
                            tool_call_id = approval.tool_call_id
                            break

            assert tool_call_id is not None, "No pending approval found"

            # Approve with override args
            submission = WorkflowApprovalSubmission(
                approvals={
                    tool_call_id: ToolApproved(
                        override_args={"url": "https://modified.example.com"}
                    )
                },
                approved_by=svc_role.user_id,
            )
            await wf_handle.execute_update(
                DurableAgentWorkflow.set_approvals,
                submission,
            )  # ty: ignore[no-matching-overload]

            result = await wf_handle.result()
            assert result.session_id == mock_session_id

            # Verify decision includes override args
            async with ApprovalService.with_session(role=svc_role) as svc:
                approval = await svc.get_approval_by_session_and_tool(
                    session_id=mock_session_id,
                    tool_call_id=tool_call_id,
                )
                assert approval is not None
                assert approval.status == ApprovalStatus.APPROVED
                decision = approval.decision
                assert isinstance(decision, dict)
                assert "kind" in decision
                assert decision["kind"] == "tool-approved"
                assert "override_args" in decision
                assert (
                    decision["override_args"]["url"] == "https://modified.example.com"  # ty: ignore[not-subscriptable]
                )
    except Exception:
        if wf_handle:
            try:
                await wf_handle.terminate(reason="Test failed")
            except Exception:
                pass
        raise


@pytest.mark.skip(
    reason="TODO: Approval persistence via Temporal activity needs database session fix"
)
@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_mixed_approvals_and_rejections(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    mock_session_id: uuid.UUID,
    agent_config_with_approvals: AgentConfig,
    test_user: User,
) -> None:
    """Test workflow with some tools approved and others rejected.

    Verifies that:
    - Approved tools execute
    - Rejected tools don't execute but are recorded
    - Agent receives both results and continues
    """
    queue = f"test-agent-queue-{mock_session_id}"

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        if call_count == 0:
            return AgentExecutorResult(
                success=True,
                approval_requested=True,
                approval_items=[
                    ToolCallContent(
                        id="call_safe",
                        name="core__http_request",
                        input={"url": "https://safe.example.com", "method": "GET"},
                    ),
                    ToolCallContent(
                        id="call_risky",
                        name="core__http_request",
                        input={"url": "https://risky.example.com", "method": "DELETE"},
                    ),
                ],
            )
        else:
            return AgentExecutorResult(success=True)

    activities = create_activities_with_mock_executor(mock_executor)

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=mock_session_id,
            user_prompt="Make mixed requests",
            config=agent_config_with_approvals,
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    wf_handle = None
    try:
        async with agent_worker_factory(
            temporal_client, task_queue=queue, custom_activities=activities
        ):
            wf_handle = await temporal_client.start_workflow(
                DurableAgentWorkflow.run,
                workflow_args,
                id=AgentWorkflowID(mock_session_id),
                task_queue=queue,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                execution_timeout=timedelta(seconds=60),
            )

            # Wait for approvals
            approvals = []
            async with ApprovalService.with_session(role=svc_role) as svc:
                for _ in range(50):
                    await asyncio.sleep(0.1)
                    approvals = await svc.list_approvals_for_session(mock_session_id)
                    if len(approvals) >= 2:
                        all_pending = all(
                            a.status == ApprovalStatus.PENDING for a in approvals
                        )
                        if all_pending:
                            break

            assert len(approvals) == 2, f"Expected 2 approvals, got {len(approvals)}"

            # Approve first, reject second
            submission = WorkflowApprovalSubmission(
                approvals={
                    approvals[0].tool_call_id: True,
                    approvals[1].tool_call_id: ToolDenied(message="Too risky"),
                },
                approved_by=svc_role.user_id,
            )
            await wf_handle.execute_update(
                DurableAgentWorkflow.set_approvals,
                submission,
            )  # ty: ignore[no-matching-overload]

            result = await wf_handle.result()
            assert result.session_id == mock_session_id

            # Verify mixed statuses
            async with ApprovalService.with_session(role=svc_role) as svc:
                updated_approvals = await svc.list_approvals_for_session(
                    mock_session_id
                )
                statuses = {a.tool_call_id: a.status for a in updated_approvals}
                assert ApprovalStatus.APPROVED in statuses.values()
                assert ApprovalStatus.REJECTED in statuses.values()

                # Verify rejection message
                rejected = [
                    a for a in updated_approvals if a.status == ApprovalStatus.REJECTED
                ]
                assert len(rejected) == 1
                decision = rejected[0].decision
                assert isinstance(decision, dict)
                assert "kind" in decision
                assert decision["kind"] == "tool-denied"
                assert "message" in decision
                assert decision["message"] == "Too risky"
    except Exception:
        if wf_handle:
            try:
                await wf_handle.terminate(reason="Test failed")
            except Exception:
                pass
        raise


def _prep_event_summary(
    history: WorkflowHistory,
) -> tuple[list[str], int, int]:
    """Return remote prep activity names before run_agent_activity, local marker count, and WFT count."""
    remote_prep: list[str] = []
    local_prep = 0
    workflow_tasks_before_run = 0
    for event in history.events:
        if event.HasField("workflow_task_completed_event_attributes"):
            workflow_tasks_before_run += 1
        elif event.HasField("marker_recorded_event_attributes"):
            if (
                event.marker_recorded_event_attributes.marker_name
                == "core_local_activity"
            ):
                local_prep += 1
        elif event.HasField("activity_task_scheduled_event_attributes"):
            name = event.activity_task_scheduled_event_attributes.activity_type.name
            if name == "run_agent_activity":
                break
            remote_prep.append(name)
    return remote_prep, local_prep, workflow_tasks_before_run


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_batch_prep_6_scope_gateway_event_history_and_replay(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh 6-scope gateway run cuts prep to 3 remote / 0 local activities and replays pre-RESOLVE, local-RESOLVE, and batched-prep histories."""
    shared_catalog_id = uuid.uuid4()
    subagent_refs = [
        ResolvedAttachedSubagentRef(
            preset=f"specialist-{idx}",
            preset_version=1,
            preset_id=uuid.uuid4(),
            preset_version_id=uuid.uuid4(),
        )
        for idx in range(1, 6)
    ]

    async def run_6_scope(
        *,
        mode: Literal["pre_resolve_config", "local_resolve_config", "batched_prep"],
    ) -> tuple[WorkflowHistory, AgentExecutorInput, int, str]:
        session_id = uuid.uuid4()
        queue = f"test-agent-batch-prep-{mode}-{session_id}"
        gateway_calls = 0
        captured_executor_inputs: list[AgentExecutorInput] = []
        is_batched = mode == "batched_prep"

        @activity.defn(name="resolve_agent_config_activity")
        async def resolve_root(
            input: ResolveAgentConfigActivityInput,
        ) -> AgentConfigPayload:
            assert isinstance(input.source, AgentConfigPayload)
            if not is_batched:
                return input.source
            return input.source.model_copy(
                update={
                    "base_url": "https://gateway.example.com/v1",
                    "passthrough": True,
                    "model_name": "resolved-gateway-model",
                }
            )

        @activity.defn(name="resolve_custom_model_provider_config_activity")
        async def resolve_gateway(
            role: Role | dict[str, object],
            catalog_id: uuid.UUID | None = None,
            use_workspace_credentials: bool = False,
            model_provider: str = "custom-model-provider",
        ) -> CustomModelProviderConfigResult:
            del role, use_workspace_credentials, model_provider
            nonlocal gateway_calls
            gateway_calls += 1
            assert catalog_id == shared_catalog_id
            return CustomModelProviderConfigResult(
                base_url="https://gateway.example.com/v1",
                passthrough=True,
                model_name="resolved-gateway-model",
            )

        def _subagent_configs(*, include_gateway: bool) -> list[ResolvedSubagentConfig]:
            return [
                ResolvedSubagentConfig(
                    binding=ref,
                    description=f"Specialist {ref.alias}",
                    prompt=f"Handle {ref.alias}",
                    config=AgentConfigPayload(
                        model_name=(
                            "resolved-gateway-model" if include_gateway else "custom"
                        ),
                        model_provider="custom-model-provider",
                        catalog_id=shared_catalog_id,
                        base_url=(
                            "https://gateway.example.com/v1"
                            if include_gateway
                            else None
                        ),
                        passthrough=include_gateway,
                        actions=[],
                        retries=3,
                    ),
                )
                for ref in subagent_refs
            ]

        @activity.defn(name="resolve_agents_config_activity")
        async def resolve_agents(
            input: ResolveAgentsConfigActivityInput,
        ) -> ResolvedAgentsRuntimeConfig:
            del input
            return ResolvedAgentsRuntimeConfig(
                subagents=_subagent_configs(include_gateway=is_batched)
            )

        @activity.defn(name="prepare_agent_run_activity")
        async def prepare_agent_run(
            input: PrepareAgentRunActivityInput,
        ) -> PrepareAgentRunResult:
            assert input.session_id == session_id
            assert isinstance(input.source, AgentConfigPayload)
            resolved_root = input.source.model_copy(
                update={
                    "base_url": "https://gateway.example.com/v1",
                    "passthrough": True,
                    "model_name": "resolved-gateway-model",
                }
            )
            return PrepareAgentRunResult(
                config=resolved_root,
                session=LoadSessionResult(found=False),
                agents=ResolvedAgentsRuntimeConfig(
                    subagents=_subagent_configs(include_gateway=True)
                ),
            )

        def mock_executor(
            call_count: int, input: AgentExecutorInput
        ) -> AgentExecutorResult:
            del call_count
            captured_executor_inputs.append(input)
            return AgentExecutorResult(success=True, output={"ok": True})

        activities = [
            *create_activities_with_mock_executor(mock_executor),
            resolve_root,
            resolve_gateway,
            resolve_agents,
            prepare_agent_run,
        ]
        workflow_args = AgentWorkflowArgs(
            role=svc_role,
            agent_args=RunAgentArgs(
                session_id=session_id,
                user_prompt="Analyze with 5 specialists",
                config=AgentConfig(
                    model_name="custom",
                    model_provider="custom-model-provider",
                    catalog_id=shared_catalog_id,
                    actions=[],
                    agents=AgentSubagentsConfig(subagents=subagent_refs),
                ),
            ),
            entity_type=AgentSessionEntity.WORKFLOW,
            entity_id=uuid.uuid4(),
        )

        disabled_patches: set[DurableAgentWorkflowPatch] = set()
        if mode == "pre_resolve_config":
            disabled_patches = {
                DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES,
                DurableAgentWorkflowPatch.RESOLVE_AGENT_CONFIG,
            }
        elif mode == "local_resolve_config":
            disabled_patches = {DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES}

        orig_patched = temporal_workflow.patched
        with monkeypatch.context() as patch_ctx:
            if disabled_patches:
                patch_ctx.setattr(
                    temporal_workflow,
                    "patched",
                    lambda patch_id: (
                        False
                        if patch_id in disabled_patches
                        else orig_patched(patch_id)
                    ),
                )
            async with agent_worker_factory(
                temporal_client, task_queue=queue, custom_activities=activities
            ):
                handle = await temporal_client.start_workflow(
                    DurableAgentWorkflow.run,
                    workflow_args,
                    id=AgentWorkflowID(session_id),
                    task_queue=queue,
                    retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                    execution_timeout=timedelta(minutes=3),
                )
                result = await handle.result()
                assert result.output == {"ok": True}
                history = await handle.fetch_history()
        return history, captured_executor_inputs[0], gateway_calls, queue

    pre_resolve_history, pre_resolve_input, pre_resolve_gw, _ = await run_6_scope(
        mode="pre_resolve_config"
    )
    local_history, local_input, local_gw, local_queue = await run_6_scope(
        mode="local_resolve_config"
    )
    post_history, post_input, post_gw, post_queue = await run_6_scope(
        mode="batched_prep"
    )

    pre_resolve_remote, pre_resolve_local, _ = _prep_event_summary(pre_resolve_history)
    local_remote, local_local, local_wfts = _prep_event_summary(local_history)
    post_remote, post_local, post_wfts = _prep_event_summary(post_history)

    assert pre_resolve_gw == 6
    assert local_gw == 6
    assert post_gw == 0
    assert (
        pre_resolve_remote.count("resolve_custom_model_provider_config_activity") == 6
    )
    assert local_remote.count("resolve_custom_model_provider_config_activity") == 6
    assert post_remote.count("resolve_custom_model_provider_config_activity") == 0
    assert len(pre_resolve_remote) == 10
    assert pre_resolve_local == 0
    assert len(local_remote) == 10
    assert local_local == 1
    assert post_remote == [
        "prepare_agent_run_activity",
        "create_session_activity",
        "build_agent_tool_definitions",
    ]
    assert post_local == 0
    assert post_wfts < local_wfts

    # Batched prep is a regular ActivityTaskScheduled on the same task queue
    # as the workflow's old prep path, with platform_retry + 2m deadline for
    # direct interactive chat.
    scheduled_attrs = {
        event.activity_task_scheduled_event_attributes.activity_type.name: (
            event.activity_task_scheduled_event_attributes
        )
        for event in post_history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    }
    local_scheduled_attrs = {
        event.activity_task_scheduled_event_attributes.activity_type.name: (
            event.activity_task_scheduled_event_attributes
        )
        for event in local_history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    }
    assert local_scheduled_attrs["load_session_activity"].task_queue.name == local_queue
    assert (
        local_scheduled_attrs["resolve_agents_config_activity"].task_queue.name
        == local_queue
    )
    batched_attrs = scheduled_attrs["prepare_agent_run_activity"]
    assert batched_attrs.task_queue.name == post_queue
    platform_policy = RETRY_POLICIES["activity:platform_retry"]
    assert (
        batched_attrs.retry_policy.maximum_attempts == platform_policy.maximum_attempts
    )
    assert (
        batched_attrs.retry_policy.initial_interval.ToTimedelta()
        == platform_policy.initial_interval
    )
    assert (
        batched_attrs.retry_policy.maximum_interval.ToTimedelta()
        == platform_policy.maximum_interval
    )
    assert batched_attrs.schedule_to_close_timeout.ToTimedelta() == timedelta(minutes=2)

    pre_resolve_patch_ids = await recorded_patch_ids(
        temporal_client, pre_resolve_history
    )
    local_patch_ids = await recorded_patch_ids(temporal_client, local_history)
    post_patch_ids = await recorded_patch_ids(temporal_client, post_history)
    assert DurableAgentWorkflowPatch.RESOLVE_AGENT_CONFIG not in pre_resolve_patch_ids
    assert DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES not in pre_resolve_patch_ids
    assert DurableAgentWorkflowPatch.RESOLVE_AGENT_CONFIG in local_patch_ids
    assert DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES not in local_patch_ids
    assert DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES in post_patch_ids
    assert DurableAgentWorkflowPatch.RESOLVE_AGENT_CONFIG not in post_patch_ids

    # Runtime executor inputs are behaviorally identical across all 3 modes.
    for candidate in (pre_resolve_input, local_input, post_input):
        assert candidate.config.base_url == "https://gateway.example.com/v1"
        assert candidate.config.passthrough is True
        assert candidate.config.model_name == "resolved-gateway-model"
        assert [
            (s.alias, s.config.base_url, s.config.passthrough, s.config.model_name)
            for s in candidate.subagents
        ] == [
            (s.alias, s.config.base_url, s.config.passthrough, s.config.model_name)
            for s in post_input.subagents
        ]

    # All 3 histories replay cleanly on current workflow code.
    await replay_durable_agent_workflow_history(temporal_client, pre_resolve_history)
    await replay_durable_agent_workflow_history(temporal_client, local_history)
    await replay_durable_agent_workflow_history(temporal_client, post_history)


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_batch_prep_resumed_session_replay(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preset-backed resumed session with overrides and preserved gateway subagent binding replays cleanly across all 3 patch eras."""
    shared_catalog_id = uuid.uuid4()
    child_preset_id = uuid.uuid4()
    pinned_ref = ResolvedAttachedSubagentRef(
        preset="analyst",
        preset_version=1,
        preset_id=child_preset_id,
        preset_version_id=uuid.uuid4(),
    )
    latest_ref = ResolvedAttachedSubagentRef(
        preset="analyst",
        preset_version=2,
        preset_id=child_preset_id,
        preset_version_id=uuid.uuid4(),
    )
    stored_binding = ResolvedAgentsConfig(subagents=[pinned_ref])

    async def run_resumed(
        *,
        mode: Literal["pre_resolve_config", "local_resolve_config", "batched_prep"],
    ) -> tuple[WorkflowHistory, AgentExecutorInput]:
        session_id = uuid.uuid4()
        queue = f"test-agent-batch-resumed-{mode}-{session_id}"
        captured: list[AgentExecutorInput] = []
        is_batched = mode == "batched_prep"

        def _root_payload(*, include_gateway: bool) -> AgentConfigPayload:
            return AgentConfigPayload(
                model_name="resolved-root-model" if include_gateway else "custom",
                model_provider="custom-model-provider",
                catalog_id=shared_catalog_id,
                base_url=(
                    "https://gateway.example.com/v1" if include_gateway else None
                ),
                passthrough=False,
                instructions="base preset instructions",
                actions=[],
                agents=AgentSubagentsConfig(subagents=[latest_ref]),
                retries=3,
            )

        @activity.defn(name="resolve_agent_preset_config_activity")
        async def resolve_preset_legacy(
            input: ResolveAgentPresetConfigActivityInput,
        ) -> AgentConfigPayload:
            assert input.preset_slug == "triage-root"
            return _root_payload(include_gateway=False)

        @activity.defn(name="resolve_agent_config_activity")
        async def resolve_root_local(
            input: ResolveAgentConfigActivityInput,
        ) -> AgentConfigPayload:
            assert isinstance(input.source, AgentPresetRef)
            assert input.source.preset_slug == "triage-root"
            return _root_payload(include_gateway=is_batched)

        @activity.defn(name="resolve_custom_model_provider_config_activity")
        async def resolve_gateway(
            role: Role | dict[str, object],
            catalog_id: uuid.UUID | None = None,
            use_workspace_credentials: bool = False,
            model_provider: str = "custom-model-provider",
        ) -> CustomModelProviderConfigResult:
            del role, catalog_id, use_workspace_credentials, model_provider
            return CustomModelProviderConfigResult(
                base_url="https://gateway.example.com/v1",
                passthrough=False,
                model_name="resolved-root-model",
            )

        @activity.defn(name="load_session_activity")
        async def mock_load_session(input: LoadSessionInput) -> LoadSessionResult:
            assert input.session_id == session_id
            return LoadSessionResult(
                found=True,
                sdk_session_id="sdk-resumed-1",
                agents_binding=stored_binding,
                has_resume_state=True,
            )

        @activity.defn(name="resolve_agents_config_activity")
        async def mock_resolve_agents(
            input: ResolveAgentsConfigActivityInput,
        ) -> ResolvedAgentsRuntimeConfig:
            assert input.follow_latest_versions is False
            assert input.agents.subagents == [pinned_ref]
            return ResolvedAgentsRuntimeConfig(
                subagents=[
                    ResolvedSubagentConfig(
                        binding=pinned_ref,
                        description="Pinned analyst",
                        prompt="Pinned prompt",
                        config=AgentConfigPayload(
                            model_name=(
                                "resolved-root-model" if is_batched else "custom"
                            ),
                            model_provider="custom-model-provider",
                            catalog_id=shared_catalog_id,
                            base_url=(
                                "https://gateway.example.com/v1" if is_batched else None
                            ),
                            passthrough=False,
                            actions=[],
                            retries=3,
                        ),
                    )
                ]
            )

        def mock_executor(
            call_count: int, input: AgentExecutorInput
        ) -> AgentExecutorResult:
            del call_count
            captured.append(input)
            return AgentExecutorResult(success=True, output={"resumed": True})

        activities = [
            *create_activities_with_mock_executor(
                mock_executor, load_session_activity=mock_load_session
            ),
            resolve_preset_legacy,
            resolve_root_local,
            resolve_gateway,
            mock_resolve_agents,
        ]
        workflow_args = AgentWorkflowArgs(
            role=svc_role,
            agent_args=RunAgentArgs(
                session_id=session_id,
                user_prompt="Follow up on prior turn",
                preset_slug="triage-root",
                config=AgentConfig(
                    model_name="override-ignored",
                    model_provider="override-ignored",
                    instructions="turn override instructions",
                    actions=[],
                ),
            ),
            entity_type=AgentSessionEntity.WORKFLOW,
            entity_id=uuid.uuid4(),
        )

        disabled_patches: set[DurableAgentWorkflowPatch] = set()
        if mode == "pre_resolve_config":
            disabled_patches = {
                DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES,
                DurableAgentWorkflowPatch.RESOLVE_AGENT_CONFIG,
            }
        elif mode == "local_resolve_config":
            disabled_patches = {DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES}

        orig_patched = temporal_workflow.patched
        with monkeypatch.context() as patch_ctx:
            if disabled_patches:
                patch_ctx.setattr(
                    temporal_workflow,
                    "patched",
                    lambda patch_id: (
                        False
                        if patch_id in disabled_patches
                        else orig_patched(patch_id)
                    ),
                )
            async with agent_worker_factory(
                temporal_client, task_queue=queue, custom_activities=activities
            ):
                handle = await temporal_client.start_workflow(
                    DurableAgentWorkflow.run,
                    workflow_args,
                    id=AgentWorkflowID(session_id),
                    task_queue=queue,
                    retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                    execution_timeout=timedelta(seconds=30),
                )
                result = await handle.result()
                assert result.output == {"resumed": True}
                history = await handle.fetch_history()
        return history, captured[0]

    pre_resolve_history, pre_resolve_input = await run_resumed(
        mode="pre_resolve_config"
    )
    local_history, local_input = await run_resumed(mode="local_resolve_config")
    post_history, post_input = await run_resumed(mode="batched_prep")

    for candidate in (pre_resolve_input, local_input, post_input):
        assert candidate.sdk_session_id == "sdk-resumed-1"
        assert (
            candidate.config.instructions
            == "base preset instructions\nturn override instructions"
        )
        assert candidate.config.base_url == "https://gateway.example.com/v1"
        assert candidate.config.model_name == "resolved-root-model"
        assert len(candidate.subagents) == 1
        assert (
            candidate.subagents[0].config.base_url == "https://gateway.example.com/v1"
        )
        assert candidate.subagents[0].config.model_name == "resolved-root-model"
        assert candidate.subagents[0].config.passthrough is False

    pre_resolve_remote, pre_resolve_local, _ = _prep_event_summary(pre_resolve_history)
    local_remote, local_local, _ = _prep_event_summary(local_history)
    post_remote, post_local, _ = _prep_event_summary(post_history)

    assert "resolve_agent_preset_config_activity" in pre_resolve_remote
    assert pre_resolve_local == 0
    assert "resolve_agent_preset_config_activity" not in local_remote
    assert local_local == 1
    assert post_remote == [
        "prepare_agent_run_activity",
        "create_session_activity",
        "build_agent_tool_definitions",
    ]
    assert post_local == 0

    await replay_durable_agent_workflow_history(temporal_client, pre_resolve_history)
    await replay_durable_agent_workflow_history(temporal_client, local_history)
    await replay_durable_agent_workflow_history(temporal_client, post_history)


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_batch_prep_retries_unregistered_activity_across_rollout(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An old worker without prepare_agent_run_activity fails with retryable NotFoundError and a new worker finishes the run."""
    session_id = uuid.uuid4()
    queue = f"test-agent-batch-rollout-{session_id}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", queue)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", queue)

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        del call_count, input
        return AgentExecutorResult(success=True, output={"rolled_out": True})

    base_activities = create_activities_with_mock_executor(mock_executor)
    old_worker_activities = [
        *base_activities,
        mock_resolve_agent_config_activity(),
    ]
    assert all(
        getattr(a, "__temporal_activity_definition").name
        != "prepare_agent_run_activity"
        for a in old_worker_activities
    )

    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=session_id,
            user_prompt="Survive rolling deploy",
            config=AgentConfig(
                model_name="claude-3-5-sonnet-20241022",
                model_provider="anthropic",
                actions=[],
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    # Phase 1: worker without prepare_agent_run_activity registered
    # polls the activity task and fails attempt 1 with retryable NotFoundError.
    with ThreadPoolExecutor(max_workers=4) as threadpool:
        old_worker = Worker(
            client=temporal_client,
            task_queue=queue,
            activities=old_worker_activities,
            workflows=[DurableAgentWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
            activity_executor=threadpool,
            disable_eager_activity_execution=True,
            max_cached_workflows=0,
        )
        async with old_worker:
            handle = await temporal_client.start_workflow(
                DurableAgentWorkflow.run,
                workflow_args,
                id=AgentWorkflowID(session_id),
                task_queue=queue,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                execution_timeout=timedelta(seconds=30),
            )
            observed_not_found_retry = False
            deadline = asyncio.get_running_loop().time() + 10.0
            while asyncio.get_running_loop().time() < deadline:
                desc = await handle.describe()
                for pending in desc.raw_description.pending_activities:
                    if (
                        pending.activity_type.name == "prepare_agent_run_activity"
                        and pending.attempt >= 2
                        and pending.last_failure.application_failure_info.type
                        == "NotFoundError"
                    ):
                        assert (
                            pending.last_failure.application_failure_info.non_retryable
                            is False
                        )
                        observed_not_found_retry = True
                        break
                if observed_not_found_retry:
                    break
                await asyncio.sleep(0.1)
            assert observed_not_found_retry, (
                "Expected prepare_agent_run_activity to fail with retryable "
                "NotFoundError on the old worker and remain scheduled for retry"
            )

    # Phase 2: new worker with prepare_agent_run_activity registered
    # picks up the retry and completes the workflow.
    async with agent_worker_factory(
        temporal_client, task_queue=queue, custom_activities=base_activities
    ):
        result = await handle.result()
        assert result.output == {"rolled_out": True}
        history = await handle.fetch_history()

    remote_prep, local_prep, _ = _prep_event_summary(history)
    assert "prepare_agent_run_activity" in remote_prep
    assert local_prep == 0


@pytest.mark.anyio
@pytest.mark.integration
async def test_agent_workflow_replays_activated_per_turn_history_after_remote_gateway_config(
    svc_role: Role,
    temporal_client: Client,
    agent_worker_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Activated RESOLVE_AGENTS_PER_TURN history with a remote root gateway activity in WFT 1 replays cleanly."""
    session_id = uuid.uuid4()
    queue = f"test-agent-per-turn-gw-replay-{session_id}"
    catalog_id = uuid.uuid4()
    captured: list[AgentExecutorInput] = []

    @activity.defn(name="resolve_custom_model_provider_config_activity")
    async def resolve_gateway(
        role: Role | dict[str, object],
        catalog_id: uuid.UUID | None = None,
        use_workspace_credentials: bool = False,
        model_provider: str = "custom-model-provider",
    ) -> CustomModelProviderConfigResult:
        del role, catalog_id, use_workspace_credentials, model_provider
        return CustomModelProviderConfigResult(
            base_url="https://gateway.example.com/v1",
            passthrough=True,
            model_name="resolved-gateway-model",
        )

    def mock_executor(
        call_count: int, input: AgentExecutorInput
    ) -> AgentExecutorResult:
        del call_count
        captured.append(input)
        return AgentExecutorResult(success=True, output={"ok": True})

    activities = [
        *create_activities_with_mock_executor(mock_executor),
        resolve_gateway,
    ]
    workflow_args = AgentWorkflowArgs(
        role=svc_role,
        agent_args=RunAgentArgs(
            session_id=session_id,
            user_prompt="Replay per-turn after remote gateway",
            config=AgentConfig(
                model_name="custom",
                model_provider="custom-model-provider",
                catalog_id=catalog_id,
                actions=[],
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
    )

    orig_patched = temporal_workflow.patched
    compatibility_gate = durable_workflow_module._use_per_turn_agent_bindings
    with monkeypatch.context() as patch_ctx:
        # Record a history like origin/main with RESOLVE_AGENTS_PER_TURN active:
        # WFT 1 schedules remote resolve_custom_model_provider_config_activity,
        # and WFT 2 records RESOLVE_AGENTS_PER_TURN inside _run_with_agent_executor().
        patch_ctx.setattr(
            temporal_workflow,
            "patched",
            lambda patch_id: (
                False
                if patch_id == DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES
                else orig_patched(patch_id)
            ),
        )
        patch_ctx.setattr(
            durable_workflow_module,
            "_use_per_turn_agent_bindings",
            lambda: orig_patched(DurableAgentWorkflowPatch.RESOLVE_AGENTS_PER_TURN),
        )
        async with agent_worker_factory(
            temporal_client, task_queue=queue, custom_activities=activities
        ):
            handle = await temporal_client.start_workflow(
                DurableAgentWorkflow.run,
                workflow_args,
                id=AgentWorkflowID(session_id),
                task_queue=queue,
                retry_policy=RETRY_POLICIES["workflow:fail_fast"],
                execution_timeout=timedelta(seconds=30),
            )
            result = await handle.result()
            assert result.output == {"ok": True}
            history = await handle.fetch_history()

    patch_ids = await recorded_patch_ids(temporal_client, history)
    assert DurableAgentWorkflowPatch.RESOLVE_AGENTS_PER_TURN in patch_ids
    assert DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES not in patch_ids
    assert captured[0].config.base_url == "https://gateway.example.com/v1"

    # Replay on the unmodified current workflow code (compatibility_gate + orig_patched).
    assert durable_workflow_module._use_per_turn_agent_bindings is compatibility_gate
    await replay_durable_agent_workflow_history(temporal_client, history)
