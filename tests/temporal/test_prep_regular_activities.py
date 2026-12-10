"""Replay and regular-activity scheduling tests for PR 3 (ENG-2878).

Verifies that:
1. Pre-patch histories recording ``resolve_run_limits_activity`` as a
   local-activity marker replay cleanly on current ``DSLWorkflow`` code.
2. Post-patch executions schedule ``resolve_run_limits_activity`` as a regular
   ``ActivityTaskScheduled`` event on the workflow's own task queue with the
   ``activity:platform_retry`` retry policy, while leaving untouched local
   activities (``resolve_time_anchor_activity``,
   ``resolve_workflow_concurrency_limits_enabled_activity``) as local markers.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import meteorjson as orjson
import pytest
from temporalio import activity
from temporalio.api.history.v1 import ActivityTaskScheduledEventAttributes
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from tests.shared import recorded_patch_ids
from tracecat import config
from tracecat.auth.types import Role
from tracecat.dsl import workflow as dsl_workflow_module
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.action import DSLActivities
from tracecat.dsl.common import RETRY_POLICIES, DSLEntrypoint, DSLInput, DSLRunArgs
from tracecat.dsl.init_activities import (
    ResolveTimeAnchorActivityInputs,
    RunLimitsSnapshot,
    resolve_run_limits_activity,
    resolve_time_anchor_activity,
    resolve_workflow_concurrency_limits_enabled_activity,
)
from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
from tracecat.dsl.schemas import ActionStatement, RunActionInput
from tracecat.dsl.worker import new_sandbox_runner as new_dsl_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.storage import object as object_module
from tracecat.storage.object import InlineObject
from tracecat.temporal.patches import WorkflowPatch
from tracecat.workflow.executions.enums import TemporalSearchAttr

pytestmark = [pytest.mark.temporal, pytest.mark.integration]


def _activity_name(activity_def: object) -> str:
    """Read the name Temporal attaches dynamically to an activity definition."""
    return getattr(activity_def, "__temporal_activity_definition").name


def _scheduled_activity_attrs(
    history: WorkflowHistory,
) -> dict[str, list[ActivityTaskScheduledEventAttributes]]:
    """Group ActivityTaskScheduled attributes by activity type name."""
    grouped: dict[str, list[ActivityTaskScheduledEventAttributes]] = {}
    for event in history.events:
        if not event.HasField("activity_task_scheduled_event_attributes"):
            continue
        attrs = event.activity_task_scheduled_event_attributes
        grouped.setdefault(attrs.activity_type.name, []).append(attrs)
    return grouped


def _local_activity_types(history: WorkflowHistory) -> list[str]:
    """Extract activity_type names from core_local_activity marker events."""
    local_types: list[str] = []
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
        local_types.append(activity_type)
    return local_types


@activity.defn(name=_activity_name(resolve_run_limits_activity))
async def _stub_run_limits(_org_id: OrganizationID) -> RunLimitsSnapshot:
    return RunLimitsSnapshot(max_action_executions_per_workflow=50)


@activity.defn(
    name=_activity_name(resolve_workflow_concurrency_limits_enabled_activity)
)
async def _stub_limits_disabled() -> bool:
    return False


@activity.defn(name=_activity_name(resolve_time_anchor_activity))
async def _stub_time_anchor(
    _inputs: ResolveTimeAnchorActivityInputs,
) -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC)


@activity.defn(name="execute_action_activity")
async def _stub_noop_action(
    _input: RunActionInput,
    _role: Role,
) -> InlineObject:
    return InlineObject(data={"ok": True})


@pytest.fixture
async def local_temporal_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    """Isolated local Temporal server with workflow search attributes registered."""
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[attr.key for attr in TemporalSearchAttr],
        dev_server_log_level="error",
    ) as environment:
        yield environment


def _dsl_run_args(*, time_anchor: datetime | None = None) -> DSLRunArgs:
    return DSLRunArgs(
        role=Role(
            type="service",
            service_id="tracecat-runner",
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
        wf_id=WorkflowUUID.new_uuid4(),
        dsl=DSLInput(
            title="Run-limits regular activity probe",
            description="Verify run-limits activity scheduling and replay",
            entrypoint=DSLEntrypoint(ref="noop"),
            actions=[
                ActionStatement(
                    ref="noop",
                    action="core.noop",
                    args={},
                )
            ],
        ),
        trigger_inputs=InlineObject(data={"source": "prep-regular-test"}),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.noop": "tracecat_registry"},
        ),
        time_anchor=time_anchor,
    )


async def _run_dsl(
    env: WorkflowEnvironment,
    *,
    monkeypatch: pytest.MonkeyPatch,
    disabled_patches: set[WorkflowPatch],
) -> tuple[WorkflowHistory, str]:
    client = env.client
    task_queue = f"dsl-prep-regular-{uuid.uuid4()}"
    executor_queue = f"dsl-prep-regular-exec-{uuid.uuid4()}"
    monkeypatch.setattr(config, "TRACECAT__EXECUTOR_QUEUE", executor_queue)
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", False, raising=False
    )
    monkeypatch.setattr(object_module, "_object_storage", None)

    orig_patched = dsl_workflow_module.workflow.patched
    with monkeypatch.context() as patch_ctx:
        if disabled_patches:
            patch_ctx.setattr(
                dsl_workflow_module.workflow,
                "patched",
                lambda patch_id: (
                    False if patch_id in disabled_patches else orig_patched(patch_id)
                ),
            )
        run_args = _dsl_run_args(time_anchor=None)
        with ThreadPoolExecutor(max_workers=4) as executor:
            async with (
                Worker(
                    client=client,
                    task_queue=task_queue,
                    activities=[
                        _stub_limits_disabled,
                        _stub_run_limits,
                        _stub_time_anchor,
                        DSLActivities.compile_dsl_dependencies_activity,
                    ],
                    workflows=[DSLWorkflow],
                    workflow_runner=new_dsl_sandbox_runner(),
                    interceptors=[RuntimeErrorAttributionInterceptor()],
                    activity_executor=executor,
                ),
                Worker(
                    client=client,
                    task_queue=executor_queue,
                    activities=[_stub_noop_action],
                ),
            ):
                handle = await client.start_workflow(
                    DSLWorkflow.run,
                    run_args,
                    id=generate_exec_id(run_args.wf_id),
                    task_queue=task_queue,
                    execution_timeout=timedelta(seconds=60),
                )
                await handle.result()
                history = await handle.fetch_history()
    return history, task_queue


async def _replay_dsl(env: WorkflowEnvironment, history: WorkflowHistory) -> None:
    result = await Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_dsl_sandbox_runner(),
        data_converter=env.client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert result.replay_failure is None


@pytest.mark.anyio
async def test_dsl_workflow_run_limits_replays_pre_patch_local_history_and_schedules_regular_activity(
    local_temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-patch local resolve_run_limits_activity histories replay cleanly; new runs schedule a regular activity."""
    pre_patch_history, _ = await _run_dsl(
        local_temporal_env,
        monkeypatch=monkeypatch,
        disabled_patches={WorkflowPatch.RUN_LIMITS_REGULAR_ACTIVITY},
    )
    pre_patch_ids = await recorded_patch_ids(
        local_temporal_env.client, pre_patch_history
    )
    assert WorkflowPatch.ADMISSION_RUN_LIMITS in pre_patch_ids
    assert WorkflowPatch.RUN_LIMITS_REGULAR_ACTIVITY not in pre_patch_ids
    assert "resolve_run_limits_activity" in _local_activity_types(pre_patch_history)
    assert "resolve_run_limits_activity" not in _scheduled_activity_attrs(
        pre_patch_history
    )

    # Replay pre-patch local-activity history on unmodified DSLWorkflow.
    await _replay_dsl(local_temporal_env, pre_patch_history)

    # New execution schedules resolve_run_limits_activity as a regular activity.
    post_patch_history, post_queue = await _run_dsl(
        local_temporal_env,
        monkeypatch=monkeypatch,
        disabled_patches=set(),
    )
    post_patch_ids = await recorded_patch_ids(
        local_temporal_env.client, post_patch_history
    )
    assert WorkflowPatch.ADMISSION_RUN_LIMITS in post_patch_ids
    assert WorkflowPatch.RUN_LIMITS_REGULAR_ACTIVITY in post_patch_ids

    post_local = _local_activity_types(post_patch_history)
    assert "resolve_run_limits_activity" not in post_local
    # Untouched local activity stays local.
    assert "resolve_time_anchor_activity" in post_local

    scheduled = _scheduled_activity_attrs(post_patch_history)
    run_limits_scheduled = scheduled["resolve_run_limits_activity"]
    assert len(run_limits_scheduled) == 1
    attrs = run_limits_scheduled[0]
    assert attrs.task_queue.name == post_queue
    assert attrs.start_to_close_timeout.ToTimedelta() == timedelta(seconds=30)
    expected_policy = RETRY_POLICIES["activity:platform_retry"]
    assert attrs.retry_policy.maximum_attempts == expected_policy.maximum_attempts
    assert (
        attrs.retry_policy.initial_interval.ToTimedelta()
        == expected_policy.initial_interval
    )
    assert (
        attrs.retry_policy.maximum_interval.ToTimedelta()
        == expected_policy.maximum_interval
    )
    assert attrs.retry_policy.backoff_coefficient == expected_policy.backoff_coefficient
    assert list(attrs.retry_policy.non_retryable_error_types) == list(
        expected_policy.non_retryable_error_types or ()
    )

    # Replay post-patch regular-activity history on unmodified DSLWorkflow.
    await _replay_dsl(local_temporal_env, post_patch_history)


@pytest.mark.anyio
async def test_dsl_workflow_pre_admission_run_limits_history_replays_cleanly(
    local_temporal_env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Histories before ADMISSION_RUN_LIMITS keep their untouched local activity and replay cleanly."""
    legacy_history, _ = await _run_dsl(
        local_temporal_env,
        monkeypatch=monkeypatch,
        disabled_patches={WorkflowPatch.ADMISSION_RUN_LIMITS},
    )
    patch_ids = await recorded_patch_ids(local_temporal_env.client, legacy_history)
    assert WorkflowPatch.ADMISSION_RUN_LIMITS not in patch_ids
    assert WorkflowPatch.RUN_LIMITS_REGULAR_ACTIVITY not in patch_ids
    assert "resolve_workflow_concurrency_limits_enabled_activity" in (
        _local_activity_types(legacy_history)
    )
    assert "resolve_run_limits_activity" not in _scheduled_activity_attrs(
        legacy_history
    )

    await _replay_dsl(local_temporal_env, legacy_history)
