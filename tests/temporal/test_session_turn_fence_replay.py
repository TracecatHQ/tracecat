"""Temporal replay tests for DurableAgentWorkflowPatch.SESSION_TURN_FENCE (PR 5 / ENG-2878).

Verifies that:
1. Pre-patch histories (without ``DurableAgentWorkflowPatch.SESSION_TURN_FENCE``)
   replay cleanly on unmodified ``DurableAgentWorkflow`` and pass
   ``expected_turn_generation=None`` to ``create_session_activity``.
2. Post-patch runs record ``DurableAgentWorkflowPatch.SESSION_TURN_FENCE``,
   forward the frozen ``turn_generation`` from ``prepare_agent_run_activity``
   into ``CreateSessionInput.expected_turn_generation``, and replay cleanly.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from temporalio import activity
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
from tracecat_ee.agent.activities import (
    BuildAgentToolDefsArgs,
    BuildAgentToolDefsResult,
    BuildToolDefsResult,
    EmitSessionDoneInputs,
)
from tracecat_ee.agent.types import AgentWorkflowID
from tracecat_ee.agent.workflows import durable as durable_module
from tracecat_ee.agent.workflows.durable import AgentWorkflowArgs, DurableAgentWorkflow

from tests.shared import recorded_patch_ids
from tracecat import config
from tracecat.agent.executor.activity import AgentExecutorInput, AgentExecutorResult
from tracecat.agent.preset.activities import (
    PrepareAgentRunActivityInput,
    PrepareAgentRunResult,
)
from tracecat.agent.schemas import RunAgentArgs
from tracecat.agent.session.activities import (
    CreateSessionInput,
    CreateSessionResult,
    FinalizeTurnInput,
    FinalizeTurnResult,
    LoadSessionMessagesInput,
    LoadSessionMessagesResult,
    LoadSessionResult,
)
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.types import AgentConfig
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.types import Role
from tracecat.dsl._converter import get_data_converter
from tracecat.registry.lock.types import RegistryLock
from tracecat.temporal.patches import DurableAgentWorkflowPatch
from tracecat.workflow.executions.enums import TemporalSearchAttr

pytestmark = [pytest.mark.temporal, pytest.mark.integration]


@pytest.fixture
async def local_temporal_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    """Isolated local Temporal server with workflow search attributes registered."""
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[attr.key for attr in TemporalSearchAttr],
        dev_server_log_level="error",
    ) as environment:
        yield environment


def _workflow_args(session_id: uuid.UUID) -> AgentWorkflowArgs:
    return AgentWorkflowArgs(
        role=Role(
            type="service",
            service_id="tracecat-runner",
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
        agent_args=RunAgentArgs(
            session_id=session_id,
            user_prompt="Summarize the alert",
            config=AgentConfig(
                model_name="claude-sonnet-4-5-20250929",
                model_provider="anthropic",
                instructions="You are a test agent.",
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
        title="Fence replay test",
    )


async def _run_durable(
    env: WorkflowEnvironment,
    *,
    monkeypatch: pytest.MonkeyPatch,
    disabled_patches: set[DurableAgentWorkflowPatch],
    prep_turn_generation: int | None,
) -> tuple[
    WorkflowHistory,
    list[CreateSessionInput],
    list[FinalizeTurnInput],
    list[str | None],
]:
    client = env.client
    task_queue = f"agent-session-fence-replay-{uuid.uuid4()}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_EXECUTOR_QUEUE", task_queue)
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", task_queue)
    captured_create_inputs: list[CreateSessionInput] = []
    captured_finalize_inputs: list[FinalizeTurnInput] = []
    captured_claim_tokens: list[str | None] = []

    @activity.defn(name="prepare_agent_run_activity")
    async def stub_prepare(
        _args: PrepareAgentRunActivityInput,
    ) -> PrepareAgentRunResult:
        return PrepareAgentRunResult(
            config=AgentConfigPayload(
                model_name="claude-sonnet-4-5-20250929",
                model_provider="anthropic",
                instructions="You are a test agent.",
                retries=3,
            ),
            session=LoadSessionResult(
                found=prep_turn_generation not in (None, 0),
                turn_generation=prep_turn_generation,
            ),
        )

    @activity.defn(name="create_session_activity")
    async def stub_create_session(input: CreateSessionInput) -> CreateSessionResult:
        captured_create_inputs.append(input)
        token = (
            activity.info().workflow_run_id
            if input.expected_turn_generation is not None
            else None
        )
        captured_claim_tokens.append(token)
        return CreateSessionResult(
            session_id=input.session_id,
            success=True,
            claim_run_id=token,
        )

    @activity.defn(name="build_agent_tool_definitions")
    async def stub_build_tools(
        args: BuildAgentToolDefsArgs,
    ) -> BuildAgentToolDefsResult:
        lock = RegistryLock(origins={}, actions={})
        return BuildAgentToolDefsResult(
            scopes={
                scope.scope: BuildToolDefsResult(
                    tool_definitions={},
                    registry_lock=lock,
                )
                for scope in args.scopes
            }
        )

    @activity.defn(name="run_agent_activity")
    async def stub_run_agent(_input: AgentExecutorInput) -> AgentExecutorResult:
        return AgentExecutorResult(
            success=True,
            output="done",
        )

    @activity.defn(name="load_session_messages_activity")
    async def stub_load_messages(
        _input: LoadSessionMessagesInput,
    ) -> LoadSessionMessagesResult:
        return LoadSessionMessagesResult(messages=[])

    @activity.defn(name="finalize_turn_activity")
    async def stub_finalize(input: FinalizeTurnInput) -> FinalizeTurnResult:
        captured_finalize_inputs.append(input)
        return FinalizeTurnResult(terminal_done_emitted=True)

    @activity.defn(name="emit_session_done")
    async def stub_emit_done(_input: EmitSessionDoneInputs) -> None:
        return None

    orig_patched = durable_module.workflow.patched
    with monkeypatch.context() as patch_ctx:
        if disabled_patches:
            patch_ctx.setattr(
                durable_module.workflow,
                "patched",
                lambda patch_id: (
                    False if patch_id in disabled_patches else orig_patched(patch_id)
                ),
            )
        session_id = uuid.uuid4()
        wf_args = _workflow_args(session_id)
        with ThreadPoolExecutor(max_workers=4) as executor:
            async with Worker(
                client=client,
                task_queue=task_queue,
                activities=[
                    stub_prepare,
                    stub_create_session,
                    stub_build_tools,
                    stub_run_agent,
                    stub_load_messages,
                    stub_finalize,
                    stub_emit_done,
                ],
                workflows=[DurableAgentWorkflow],
                workflow_runner=UnsandboxedWorkflowRunner(),
                activity_executor=executor,
            ):
                handle = await client.start_workflow(
                    DurableAgentWorkflow.run,
                    wf_args,
                    id=str(AgentWorkflowID(uuid.uuid4())),
                    task_queue=task_queue,
                    execution_timeout=timedelta(seconds=60),
                )
                await handle.result()
                history = await handle.fetch_history()

    return (
        history,
        captured_create_inputs,
        captured_finalize_inputs,
        captured_claim_tokens,
    )


async def _replay_durable(
    env: WorkflowEnvironment,
    history: WorkflowHistory,
) -> None:
    with ThreadPoolExecutor() as workflow_task_executor:
        result = await Replayer(
            workflows=[DurableAgentWorkflow],
            workflow_task_executor=workflow_task_executor,
            workflow_runner=UnsandboxedWorkflowRunner(),
            data_converter=env.client.data_converter,
        ).replay_workflow(history, raise_on_replay_failure=False)
    assert result.replay_failure is None


@pytest.mark.anyio
async def test_session_turn_fence_replays_pre_patch_history_and_forwards_generation_post_patch(
    local_temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-patch histories replay cleanly; post-patch runs freeze turn_generation into CreateSessionInput."""
    pre_patch_history, pre_inputs, pre_finalize, pre_claim_tokens = await _run_durable(
        local_temporal_env,
        monkeypatch=monkeypatch,
        disabled_patches={DurableAgentWorkflowPatch.SESSION_TURN_FENCE},
        prep_turn_generation=None,
    )
    pre_patch_ids = await recorded_patch_ids(
        local_temporal_env.client, pre_patch_history
    )
    assert DurableAgentWorkflowPatch.BATCH_PREP_ACTIVITIES in pre_patch_ids
    assert DurableAgentWorkflowPatch.SESSION_TURN_FENCE not in pre_patch_ids
    assert len(pre_inputs) == 1
    assert pre_inputs[0].expected_turn_generation is None
    assert pre_claim_tokens == [None]
    assert len(pre_finalize) == 1
    assert pre_finalize[0].claim_run_id is None

    # Pre-patch history must replay cleanly on unmodified DurableAgentWorkflow.
    await _replay_durable(local_temporal_env, pre_patch_history)

    # Post-patch run records the patch and forwards frozen turn_generation=3
    # and the recorded claim_run_id into finalize_turn_activity.
    (
        post_patch_history,
        post_inputs,
        post_finalize,
        post_claim_tokens,
    ) = await _run_durable(
        local_temporal_env,
        monkeypatch=monkeypatch,
        disabled_patches=set(),
        prep_turn_generation=3,
    )
    post_patch_ids = await recorded_patch_ids(
        local_temporal_env.client, post_patch_history
    )
    assert DurableAgentWorkflowPatch.SESSION_TURN_FENCE in post_patch_ids
    assert len(post_inputs) == 1
    assert post_inputs[0].expected_turn_generation == 3
    assert len(post_claim_tokens) == 1
    assert post_claim_tokens[0] is not None
    assert len(post_finalize) == 1
    assert post_finalize[0].claim_run_id == post_claim_tokens[0]

    # Post-patch history also replays cleanly.
    await _replay_durable(local_temporal_env, post_patch_history)
