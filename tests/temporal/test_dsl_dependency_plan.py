"""Exercise dependency compilation and replay across real activity boundaries."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from temporalio import activity, workflow
from temporalio.converter import DataConverter, DefaultFailureConverter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from tests.shared import recorded_patch_ids
from tracecat import config
from tracecat.auth.types import Role
from tracecat.dsl._converter import PydanticPayloadConverter, get_data_converter
from tracecat.dsl.action import (
    DSLActivities,
    EvaluateTemplatedObjectActivityInput,
    clear_dsl_dependency_plan_cache,
    materialize_context,
)
from tracecat.dsl.common import DSLEntrypoint, DSLInput, DSLRunArgs
from tracecat.dsl.init_activities import RunLimitsSnapshot
from tracecat.dsl.schemas import ActionStatement, RunActionInput
from tracecat.dsl.worker import new_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.expressions.eval import eval_templated_object
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.storage.object import InlineObject, StoredObject
from tracecat.temporal.codec import (
    TRACECAT_TEMPORAL_ENCODING,
    CompositePayloadCodec,
    CompressionPayloadCodec,
    EncryptionPayloadCodec,
    reset_temporal_payload_secret_cache,
)
from tracecat.temporal.patches import WorkflowPatch

pytestmark = [pytest.mark.temporal, pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@activity.defn(name="resolve_workflow_concurrency_limits_enabled_activity")
async def _disable_limits() -> bool:
    return False


@activity.defn(name="resolve_run_limits_activity")
async def _unlimited_run_limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
    return RunLimitsSnapshot()


@activity.defn(name="execute_action_activity")
async def _produce_result(input: RunActionInput, _role: Role) -> StoredObject:
    if input.task.ref == "summary":
        operand = await materialize_context(input.exec_context)
        assert eval_templated_object(input.task.args["input"], operand=operand) == (
            "x" * (100 * 1024)
        )
        return InlineObject(data={"count": input.task.args["count"]})
    return InlineObject(data="x" * (100 * 1024))


@activity.defn(name="resolve_return_expression_activity")
async def _evaluate_return(input: EvaluateTemplatedObjectActivityInput) -> StoredObject:
    operand = await materialize_context(input.operand)
    return InlineObject(data=eval_templated_object(input.obj, operand=operand))


@workflow.defn(name="DSLWorkflow", sandboxed=False)
class _BeforeDependencyCompilationWorkflow(DSLWorkflow):
    """Capture the former command sequence without the compilation marker."""

    @workflow.run
    async def run(self, args: DSLRunArgs) -> StoredObject:
        return await super().run(args)

    async def _compile_dependencies(self) -> None:
        pass


def _run_args(count: int) -> DSLRunArgs:
    return DSLRunArgs(
        role=Role(
            type="service",
            service_id="tracecat-runner",
            workspace_id=uuid4(),
            organization_id=uuid4(),
        ),
        wf_id=WorkflowUUID.new_uuid4(),
        dsl=DSLInput(
            title="Activity dependency payload probe",
            entrypoint=DSLEntrypoint(ref="step_0"),
            description="Synthetic accumulated inline results",
            actions=[
                *[
                    ActionStatement(
                        ref=f"step_{i}",
                        action="core.noop",
                        depends_on=[f"step_{i - 1}"] if i else [],
                    )
                    for i in range(count)
                ],
                ActionStatement(
                    ref="summary",
                    action="core.noop",
                    depends_on=[f"step_{count - 1}"],
                    args={"input": "${{ ACTIONS.step_0.result }}", "count": count},
                ),
            ],
            returns="${{ ACTIONS.summary.result }}",
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.noop": "tracecat_registry"},
        ),
        time_anchor=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.mark.parametrize("compiled", [True, False])
@pytest.mark.parametrize(
    ("expression", "optimizable"),
    [
        ("${{ ACTIONS.summary.result.count }}", True),
        ("${{ ACTIONS['summary'].result.count }}", False),
        ("${{ ACTIONS.*.result.count }}", False),
        ("${{ ACTIONS..count }}", False),
        ("${{ ACTIONS.step_0.`parent`.summary.result.count }}", False),
    ],
)
async def test_dependency_plan_activity_payloads_and_replay(
    compiled: bool, expression: str, optimizable: bool
) -> None:
    # New runs exceed 2 MiB of accumulated inline data. Keep old runs below the
    # activity limit so we can capture a successful pre-patch return history.
    filtered = compiled and optimizable
    count = 24 if filtered else 3
    args = _run_args(count)
    assert args.dsl is not None
    args.dsl.returns = expression
    task_queue = f"dependency-plan-{uuid4()}"
    workflow_class = DSLWorkflow if compiled else _BeforeDependencyCompilationWorkflow
    converter = get_data_converter(compression_enabled=False)
    async with await WorkflowEnvironment.start_local(
        data_converter=converter,
        dev_server_log_level="error",
    ) as env:
        with ThreadPoolExecutor(max_workers=4) as executor:
            async with (
                Worker(
                    env.client,
                    task_queue=task_queue,
                    workflows=[workflow_class],
                    workflow_runner=new_sandbox_runner(),
                    activities=[
                        _disable_limits,
                        _unlimited_run_limits,
                        DSLActivities.compile_dsl_dependencies_activity,
                        _evaluate_return,
                    ],
                    activity_executor=executor,
                ),
                Worker(
                    env.client,
                    task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                    activities=[_produce_result],
                ),
            ):
                handle = await env.client.start_workflow(
                    "DSLWorkflow",
                    args,
                    id=generate_exec_id(args.wf_id),
                    task_queue=task_queue,
                    execution_timeout=timedelta(seconds=60),
                    result_type=InlineObject,
                )
                assert await handle.result() == InlineObject(data=count)
        history = await handle.fetch_history()
        patch_ids = await recorded_patch_ids(env.client, history)
        assert (WorkflowPatch.COMPILE_DSL_DEPENDENCIES in patch_ids) is compiled
        scheduled = [
            event.activity_task_scheduled_event_attributes
            for event in history.events
            if event.HasField("activity_task_scheduled_event_attributes")
        ]
        compile_calls = [
            event
            for event in scheduled
            if event.activity_type.name == "compile_dsl_dependencies_activity"
        ]
        assert len(compile_calls) == int(compiled)
        action_calls = [
            event
            for event in scheduled
            if event.activity_type.name == "execute_action_activity"
        ]
        assert len(action_calls) == count + 1
        for index, event in enumerate(action_calls):
            action_input, _ = await converter.decode(
                event.input.payloads, [RunActionInput, Role]
            )
            expected_refs = {"step_0"} if index == count else set()
            assert set(action_input.exec_context["ACTIONS"]) == expected_refs
        return_call = next(
            event
            for event in scheduled
            if event.activity_type.name == "resolve_return_expression_activity"
        )
        [return_input] = await converter.decode(
            return_call.input.payloads, [EvaluateTemplatedObjectActivityInput]
        )
        assert set(return_input.operand["ACTIONS"]) == (
            {"summary"} if filtered else {"summary", "step_0", "step_1", "step_2"}
        )
        if filtered:
            assert return_call.input.ByteSize() < 2048
        else:
            assert return_call.input.ByteSize() > 300 * 1024
        await Replayer(
            workflows=[DSLWorkflow],
            workflow_runner=new_sandbox_runner(),
            data_converter=converter,
        ).replay_workflow(history)


async def test_dependency_plan_encrypted_compressed_codec_and_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sync RawValue compile activity decodes compressed+encrypted payloads and replays cleanly."""
    clear_dsl_dependency_plan_cache()
    reset_temporal_payload_secret_cache()
    monkeypatch.setattr(config, "TEMPORAL__PAYLOAD_ENCRYPTION_KEYRING_ARN", None)
    monkeypatch.setattr(
        config,
        "TEMPORAL__PAYLOAD_ENCRYPTION_KEYRING",
        '{"current_key_id":"k1","keys":{"k1":"synthetic-test-temporal-payload-key-32b"}}',
    )
    args = _run_args(count=4)
    assert args.dsl is not None
    args.dsl.returns = "${{ ACTIONS.summary.result.count }}"
    task_queue = f"dependency-plan-codec-{uuid4()}"

    codec = CompositePayloadCodec(
        [
            CompressionPayloadCodec(
                threshold_bytes=1,
                algorithm="zstd",
                enabled=True,
            ),
            EncryptionPayloadCodec(enabled=True),
        ]
    )
    converter = DataConverter(
        payload_converter_class=PydanticPayloadConverter,
        payload_codec=codec,
        failure_converter_class=DefaultFailureConverter,
    )

    try:
        async with await WorkflowEnvironment.start_local(
            data_converter=converter,
            dev_server_log_level="error",
        ) as env:
            with ThreadPoolExecutor(max_workers=4) as executor:
                async with (
                    Worker(
                        env.client,
                        task_queue=task_queue,
                        workflows=[DSLWorkflow],
                        workflow_runner=new_sandbox_runner(),
                        activities=[
                            _disable_limits,
                            _unlimited_run_limits,
                            DSLActivities.compile_dsl_dependencies_activity,
                            _evaluate_return,
                        ],
                        activity_executor=executor,
                    ),
                    Worker(
                        env.client,
                        task_queue=config.TRACECAT__EXECUTOR_QUEUE,
                        activities=[_produce_result],
                    ),
                ):
                    handle = await env.client.start_workflow(
                        "DSLWorkflow",
                        args,
                        id=generate_exec_id(args.wf_id),
                        task_queue=task_queue,
                        execution_timeout=timedelta(seconds=60),
                        result_type=InlineObject,
                    )
                    assert await handle.result() == InlineObject(data=4)

            history = await handle.fetch_history()
            compile_events = [
                event.activity_task_scheduled_event_attributes
                for event in history.events
                if event.HasField("activity_task_scheduled_event_attributes")
                and event.activity_task_scheduled_event_attributes.activity_type.name
                == "compile_dsl_dependencies_activity"
            ]
            assert len(compile_events) == 1
            wire_payload = compile_events[0].input.payloads[0]
            assert wire_payload.metadata.get("encoding") == TRACECAT_TEMPORAL_ENCODING
            assert (
                wire_payload.metadata.get("tracecat_original_encoding")
                == b"binary/zstd"
            )

            return_call = next(
                event.activity_task_scheduled_event_attributes
                for event in history.events
                if event.HasField("activity_task_scheduled_event_attributes")
                and event.activity_task_scheduled_event_attributes.activity_type.name
                == "resolve_return_expression_activity"
            )
            [return_input] = await converter.decode(
                return_call.input.payloads, [EvaluateTemplatedObjectActivityInput]
            )
            assert set(return_input.operand["ACTIONS"]) == {"summary"}

            await Replayer(
                workflows=[DSLWorkflow],
                workflow_runner=new_sandbox_runner(),
                data_converter=converter,
            ).replay_workflow(history)
    finally:
        reset_temporal_payload_secret_cache()
