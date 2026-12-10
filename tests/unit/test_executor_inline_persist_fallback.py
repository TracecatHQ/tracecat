"""Unit tests for inline result persistence fallback and deferred persistence activity."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import orjson
import pytest
from aiohttp import ClientPayloadError
from botocore.exceptions import HTTPClientError
from temporalio.api.common.v1 import Payload, Payloads
from temporalio.api.enums.v1 import EventType
from temporalio.api.history.v1 import HistoryEvent
from temporalio.client import WorkflowHandle
from temporalio.exceptions import ApplicationError

from tracecat import config
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.dsl._converter import PydanticORJSONPayloadConverter
from tracecat.dsl.schemas import (
    ROOT_STREAM,
    ActionStatement,
    RunActionInput,
    RunContext,
)
from tracecat.executor import activities as executor_activities
from tracecat.executor.activities import (
    INLINE_RESULT_FALLBACK_MAX_BYTES,
    ExecutorActivities,
)
from tracecat.executor.error_policy import (
    deferred_result_persistence_error_classification,
)
from tracecat.executor.outcomes import (
    PENDING_RESULT_PERSISTENCE_TYPE,
    PendingResultPersistence,
    PersistActionResultInput,
    parse_pending_result_persistence,
)
from tracecat.identifiers import OrganizationID
from tracecat.identifiers.workflow import (
    WorkflowUUID,
    generate_exec_id,
)
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.storage.object import ExternalObject, InlineObject, ObjectRef
from tracecat.temporal.errors import extract_error_classification
from tracecat.workflow.executions.enums import (
    WorkflowEventType,
    WorkflowExecutionEventStatus,
)
from tracecat.workflow.executions.schemas import (
    EventFailure,
    EventGroup,
    WorkflowExecutionEventCompact,
)
from tracecat.workflow.executions.service import (
    WorkflowExecutionResultMaskedError,
    WorkflowExecutionsService,
)


def _role(*, workspace_id: uuid.UUID | None = None) -> Role:
    return Role(
        type="service",
        service_id="tracecat-executor",
        user_id=str(uuid.uuid4()),
        workspace_id=workspace_id,
        organization_id=OrganizationID(str(uuid.uuid4())),
    )


def _run_input(*, allow_inline_persist_fallback: bool = True) -> RunActionInput:
    wf_id = WorkflowUUID.new(uuid.uuid4())
    return RunActionInput(
        task=ActionStatement(
            ref="fetch_records",
            action="core.http_request",
            args={"url": "https://example.invalid"},
        ),
        exec_context={"TRIGGER": InlineObject(data={}), "ACTIONS": {}},
        run_context=RunContext(
            wf_id=wf_id,
            wf_exec_id=generate_exec_id(wf_id),
            wf_run_id=str(uuid.uuid4()),
            environment="development",
            logical_time=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        ),
        allow_inline_persist_fallback=allow_inline_persist_fallback,
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={"core.http_request": "tracecat_registry"},
        ),
    )


class TestPendingResultPersistenceModel:
    def test_round_trip_through_temporal_payload_converter_preserves_type_tag(
        self,
    ) -> None:
        """``exclude_unset=True`` serialization in Temporal must preserve the discriminator."""
        pending = PendingResultPersistence(
            key="ws/exec/actions/root/step.json",
            data={"items": [1, 2, 3]},
            typename="dict",
        )
        converter = PydanticORJSONPayloadConverter()
        payload = converter.to_payload(pending)
        assert payload is not None
        decoded = converter.from_payload(payload)
        assert decoded["type"] == PENDING_RESULT_PERSISTENCE_TYPE

        parsed = parse_pending_result_persistence(decoded)
        assert parsed == pending

    def test_parse_rejects_malformed_and_unrelated_values(self) -> None:
        assert parse_pending_result_persistence(None) is None
        assert parse_pending_result_persistence({"type": "inline", "data": 1}) is None
        # Missing required key field
        assert (
            parse_pending_result_persistence({"type": PENDING_RESULT_PERSISTENCE_TYPE})
            is None
        )


class TestDeferredResultPersistenceErrorClassification:
    @pytest.mark.parametrize(
        "exc",
        [
            HTTPClientError(error="reset"),
            ClientPayloadError("truncated"),
        ],
    )
    def test_transport_errors_are_retryable_platform(self, exc: Exception) -> None:
        classification = deferred_result_persistence_error_classification(exc)
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert (
            classification.kind
            is RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
        )
        assert classification.retry_disposition is RetryDisposition.RETRYABLE

    @pytest.mark.parametrize(
        "exc",
        [
            PermissionError("AccessDenied"),
            ValueError("bad key"),
        ],
    )
    def test_non_transport_errors_are_non_retryable_platform(
        self, exc: Exception
    ) -> None:
        classification = deferred_result_persistence_error_classification(exc)
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert classification.kind is RuntimeErrorKind.RUNTIME_UNCLASSIFIED
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE


class TestPersistActionResultActivity:
    @pytest.mark.anyio
    async def test_persists_result_sets_ctx_role_and_preserves_typename(self) -> None:
        ws_id = uuid.uuid4()
        role = _role(workspace_id=ws_id)
        key = f"{ws_id}/exec-1/actions/root/step.json"
        external = ExternalObject(
            ref=ObjectRef(
                backend="s3",
                bucket="test-bucket",
                key=f"{key}.abc.json",
                size_bytes=2048,
                sha256="abc",
            ),
            typename="list",
        )
        storage = MagicMock()
        storage.store = AsyncMock(return_value=external)

        prev_role = ctx_role.get()
        try:
            with (
                patch.object(
                    executor_activities.activity,
                    "info",
                    return_value=MagicMock(attempt=1, task_queue="shared-action-queue"),
                ),
                patch(
                    "tracecat.executor.activities.get_object_storage",
                    return_value=storage,
                ),
            ):
                stored = await ExecutorActivities.persist_action_result_activity(
                    PersistActionResultInput(
                        key=key,
                        data=[1, 2, 3],
                        typename="tuple",
                        task_ref="step",
                    ),
                    role,
                )
            current_role = ctx_role.get()
            assert current_role is not None
            assert current_role.workspace_id == ws_id
        finally:
            ctx_role.set(prev_role)

        storage.store.assert_awaited_once_with(key, [1, 2, 3])
        assert isinstance(stored, ExternalObject)
        assert stored.typename == "tuple"

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "bad_key",
        [
            "other-workspace/exec-1/actions/root/step.json",
            "/etc/passwd",
            "{ws}/../other/step.json",
            "{ws}\\..\\other\\step.json",
        ],
    )
    async def test_rejects_out_of_scope_storage_key_non_retryable(
        self, bad_key: str
    ) -> None:
        ws_id = uuid.uuid4()
        role = _role(workspace_id=ws_id)
        storage = MagicMock()
        storage.store = AsyncMock()

        prev_role = ctx_role.get()
        try:
            with (
                patch.object(
                    executor_activities.activity,
                    "info",
                    return_value=MagicMock(attempt=1, task_queue="shared-action-queue"),
                ),
                patch(
                    "tracecat.executor.activities.get_object_storage",
                    return_value=storage,
                ),
            ):
                with pytest.raises(ApplicationError) as exc_info:
                    await ExecutorActivities.persist_action_result_activity(
                        PersistActionResultInput(
                            key=bad_key.format(ws=ws_id),
                            data={"x": 1},
                        ),
                        role,
                    )
        finally:
            ctx_role.set(prev_role)

        storage.store.assert_not_awaited()
        assert exc_info.value.non_retryable is True
        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE

    @pytest.mark.anyio
    async def test_transport_error_raises_retryable_application_error(self) -> None:
        ws_id = uuid.uuid4()
        role = _role(workspace_id=ws_id)
        storage = MagicMock()
        storage.store = AsyncMock(side_effect=HTTPClientError(error="reset"))

        prev_role = ctx_role.get()
        try:
            with (
                patch.object(
                    executor_activities.activity,
                    "info",
                    return_value=MagicMock(attempt=1, task_queue="shared-action-queue"),
                ),
                patch(
                    "tracecat.executor.activities.get_object_storage",
                    return_value=storage,
                ),
            ):
                with pytest.raises(ApplicationError) as exc_info:
                    await ExecutorActivities.persist_action_result_activity(
                        PersistActionResultInput(
                            key=f"{ws_id}/exec-1/actions/root/step.json",
                            data={"x": 1},
                        ),
                        role,
                    )
        finally:
            ctx_role.set(prev_role)

        assert exc_info.value.non_retryable is False
        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert (
            classification.kind
            is RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
        )
        assert classification.retry_disposition is RetryDisposition.RETRYABLE


class TestExecuteActionInlineFallbackBoundary:
    @pytest.mark.anyio
    @pytest.mark.parametrize("exceed_by", [0, 1])
    async def test_exact_inline_size_cap_boundary(
        self,
        monkeypatch: pytest.MonkeyPatch,
        exceed_by: int,
    ) -> None:
        """Payloads <= cap return PendingResultPersistence; cap + 1 fails NON_RETRYABLE."""
        ws_id = uuid.uuid4()
        role = _role(workspace_id=ws_id)
        run_input = _run_input(allow_inline_persist_fallback=True)
        started = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        monkeypatch.setattr(
            executor_activities, "RESULT_STORE_RETRY_DEADLINE_MARGIN_SECONDS", 10_000.0
        )

        # Compute exact encoded wire size of a small envelope, then set cap right at/below it.
        result_value = {"payload": "x" * 200}
        key = (
            f"{ws_id}/{run_input.run_context.wf_exec_id}/actions/"
            f"{run_input.stream_id}/{run_input.task.ref}.json"
        )
        probe = PendingResultPersistence(
            key=key, data=result_value, typename=type(result_value).__name__
        )
        wire_payload = PydanticORJSONPayloadConverter().to_payload(probe)
        assert wire_payload is not None
        exact_bytes = len(wire_payload.data)
        monkeypatch.setattr(
            executor_activities,
            "INLINE_RESULT_FALLBACK_MAX_BYTES",
            exact_bytes - exceed_by,
        )

        storage = MagicMock()
        storage.store = AsyncMock(side_effect=HTTPClientError(error="outage"))
        skipped_counter = MagicMock()
        monkeypatch.setattr(
            executor_activities, "_INLINE_PERSIST_FALLBACK_SKIPPED", skipped_counter
        )

        act_info = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=60),
            schedule_to_close_timeout=None,
            workflow_id="wf-1",
            workflow_run_id="run-1",
            activity_id="act-1",
        )
        prev_role = ctx_role.get()
        try:
            with (
                patch.object(
                    executor_activities.activity, "info", return_value=act_info
                ),
                patch.object(
                    executor_activities.gate,
                    "acquire",
                    new=AsyncMock(return_value=None),
                ),
                patch(
                    "tracecat.executor.activities.get_executor_backend",
                    return_value=object(),
                ),
                patch(
                    "tracecat.executor.activities.dispatch_action",
                    new=AsyncMock(return_value=result_value),
                ),
                patch(
                    "tracecat.executor.activities.get_object_storage",
                    return_value=storage,
                ),
            ):
                if exceed_by == 0:
                    outcome = await ExecutorActivities.execute_action_activity(
                        run_input, role
                    )
                    assert isinstance(outcome, PendingResultPersistence)
                    assert outcome.key == key
                    assert outcome.data == result_value
                    skipped_counter.add.assert_not_called()
                else:
                    with pytest.raises(ApplicationError) as exc_info:
                        await ExecutorActivities.execute_action_activity(
                            run_input, role
                        )
                    assert exc_info.value.non_retryable is True
                    skipped_counter.add.assert_called_once_with(
                        1, {"reason": "oversized"}
                    )
        finally:
            ctx_role.set(prev_role)

    def test_inline_fallback_cap_is_one_mib(self) -> None:
        assert INLINE_RESULT_FALLBACK_MAX_BYTES == 1024 * 1024

    def test_config_flag_defaults_false(self) -> None:
        assert config.TRACECAT__RESULT_INLINE_PERSIST_FALLBACK_ENABLED is False

    @pytest.mark.anyio
    async def test_inline_fallback_preserves_storage_serialization_semantics(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Non-JSON values (e.g. timedelta) match serialize_object(), not Pydantic's ISO-8601."""
        ws_id = uuid.uuid4()
        role = _role(workspace_id=ws_id)
        run_input = _run_input(allow_inline_persist_fallback=True)
        started = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        monkeypatch.setattr(
            executor_activities, "RESULT_STORE_RETRY_DEADLINE_MARGIN_SECONDS", 10_000.0
        )

        storage = MagicMock()
        storage.store = AsyncMock(side_effect=HTTPClientError(error="outage"))
        act_info = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=60),
            schedule_to_close_timeout=None,
            workflow_id="wf-1",
            workflow_run_id="run-1",
            activity_id="act-1",
        )
        prev_role = ctx_role.get()
        try:
            with (
                patch.object(
                    executor_activities.activity, "info", return_value=act_info
                ),
                patch.object(
                    executor_activities.gate,
                    "acquire",
                    new=AsyncMock(return_value=None),
                ),
                patch(
                    "tracecat.executor.activities.get_executor_backend",
                    return_value=object(),
                ),
                patch(
                    "tracecat.executor.activities.dispatch_action",
                    new=AsyncMock(return_value={"duration": timedelta(minutes=1)}),
                ),
                patch(
                    "tracecat.executor.activities.get_object_storage",
                    return_value=storage,
                ),
            ):
                outcome = await ExecutorActivities.execute_action_activity(
                    run_input, role
                )
        finally:
            ctx_role.set(prev_role)

        assert isinstance(outcome, PendingResultPersistence)
        # Round-trip through Temporal converter to verify wire payload preserves "0:01:00".
        converter = PydanticORJSONPayloadConverter()
        payload = converter.to_payload(outcome)
        assert payload is not None
        decoded = converter.from_payload(payload)
        assert decoded["data"] == {"duration": "0:01:00"}

    @pytest.mark.anyio
    async def test_oversized_serialized_result_skips_deserialization(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Results whose serialized JSON exceeds the cap are rejected before deserializing."""
        ws_id = uuid.uuid4()
        role = _role(workspace_id=ws_id)
        run_input = _run_input(allow_inline_persist_fallback=True)
        started = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        monkeypatch.setattr(
            executor_activities, "RESULT_STORE_RETRY_DEADLINE_MARGIN_SECONDS", 10_000.0
        )
        monkeypatch.setattr(
            executor_activities, "INLINE_RESULT_FALLBACK_MAX_BYTES", 100
        )

        storage = MagicMock()
        storage.store = AsyncMock(side_effect=HTTPClientError(error="outage"))
        deserialize_spy = MagicMock(side_effect=AssertionError("must not deserialize"))
        monkeypatch.setattr(executor_activities, "deserialize_object", deserialize_spy)
        act_info = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=60),
            schedule_to_close_timeout=None,
            workflow_id="wf-1",
            workflow_run_id="run-1",
            activity_id="act-1",
        )
        prev_role = ctx_role.get()
        try:
            with (
                patch.object(
                    executor_activities.activity, "info", return_value=act_info
                ),
                patch.object(
                    executor_activities.gate,
                    "acquire",
                    new=AsyncMock(return_value=None),
                ),
                patch(
                    "tracecat.executor.activities.get_executor_backend",
                    return_value=object(),
                ),
                patch(
                    "tracecat.executor.activities.dispatch_action",
                    new=AsyncMock(return_value={"payload": "x" * 500}),
                ),
                patch(
                    "tracecat.executor.activities.get_object_storage",
                    return_value=storage,
                ),
            ):
                with pytest.raises(ApplicationError) as exc_info:
                    await ExecutorActivities.execute_action_activity(run_input, role)
        finally:
            ctx_role.set(prev_role)

        assert exc_info.value.non_retryable is True
        deserialize_spy.assert_not_called()


def _json_payloads(value: Any) -> Payloads:
    return Payloads(
        payloads=[
            Payload(
                metadata={"encoding": b"json/plain"},
                data=orjson.dumps(value),
            )
        ]
    )


def _mock_event(
    *,
    event_id: int,
    event_type: EventType.ValueType,
    activity_name: str | None = None,
    scheduled_event_id: int | None = None,
    input_value: Any = None,
    result_value: Any = None,
    ts_offset: int = 0,
) -> HistoryEvent:
    ev = HistoryEvent(event_id=event_id, event_type=event_type)
    ev.event_time.FromDatetime(
        datetime(2026, 12, 10, 12, 0, tzinfo=UTC) + timedelta(seconds=ts_offset)
    )
    if event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
        ev.activity_task_scheduled_event_attributes.activity_id = str(event_id)
        if activity_name is not None:
            ev.activity_task_scheduled_event_attributes.activity_type.name = (
                activity_name
            )
        if input_value is not None:
            ev.activity_task_scheduled_event_attributes.input.CopyFrom(
                _json_payloads(input_value)
            )
    elif event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
        assert scheduled_event_id is not None
        ev.activity_task_completed_event_attributes.scheduled_event_id = (
            scheduled_event_id
        )
        ev.activity_task_completed_event_attributes.started_event_id = (
            scheduled_event_id + 1
        )
        if result_value is not None:
            ev.activity_task_completed_event_attributes.result.CopyFrom(
                _json_payloads(result_value)
            )
    elif event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED:
        assert scheduled_event_id is not None
        ev.activity_task_failed_event_attributes.scheduled_event_id = scheduled_event_id
        ev.activity_task_failed_event_attributes.failure.message = "AccessDenied"
    return ev


class TestWorkflowExecutionsServiceDeferredPersistEdgeCases:
    @pytest.mark.anyio
    async def test_failed_persist_activity_marks_compact_and_full_events_failed(
        self,
    ) -> None:
        """If persist_action_result_activity fails, the action step reports FAILED."""
        ws_id = uuid.uuid4()
        wf_exec_id = generate_exec_id(WorkflowUUID.new(uuid.uuid4()))
        key = f"{ws_id}/{wf_exec_id}/actions/{ROOT_STREAM}/step_a.json"

        events = [
            _mock_event(
                event_id=10,
                event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED,
                activity_name="execute_action_activity",
                ts_offset=1,
            ),
            _mock_event(
                event_id=12,
                event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
                scheduled_event_id=10,
                result_value={
                    "type": PENDING_RESULT_PERSISTENCE_TYPE,
                    "key": key,
                    "data": {"rows": [1, 2]},
                    "typename": "dict",
                },
                ts_offset=2,
            ),
            _mock_event(
                event_id=14,
                event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED,
                activity_name="persist_action_result_activity",
                input_value={"key": key, "data": {"rows": [1, 2]}},
                ts_offset=3,
            ),
            _mock_event(
                event_id=16,
                event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED,
                scheduled_event_id=14,
                ts_offset=4,
            ),
        ]

        client = Mock()
        handle = Mock(spec=WorkflowHandle)

        async def _iter(**_kw: Any):
            for ev in events:
                yield ev

        handle.fetch_history_events.side_effect = lambda **kw: _iter(**kw)
        handle.fetch_history = AsyncMock(return_value=Mock(events=events))
        handle.describe = AsyncMock(
            return_value=Mock(raw_description=Mock(pending_activities=[]))
        )
        client.get_workflow_handle_for = Mock(return_value=handle)
        service = WorkflowExecutionsService(
            client=client, role=_role(workspace_id=ws_id)
        )
        service.require_execution = AsyncMock(return_value=Mock())  # type: ignore[method-assign]

        compact_source = WorkflowExecutionEventCompact(
            source_event_id=10,
            schedule_time=dt.datetime(2026, 12, 10, 12, 0, 1, tzinfo=dt.UTC),
            curr_event_type=WorkflowEventType.ACTIVITY_TASK_SCHEDULED,
            status=WorkflowExecutionEventStatus.SCHEDULED,
            action_name="core.http_request",
            action_ref="step_a",
            stream_id=ROOT_STREAM,
        )
        group = EventGroup(
            event_id=10,
            udf_namespace="core",
            udf_name="http_request",
            udf_key="core.http_request",
            action_ref="step_a",
            action_input=_run_input(),
        )

        with (
            patch(
                "tracecat.workflow.executions.service.WorkflowExecutionEventCompact.from_source_event",
                new=AsyncMock(return_value=compact_source),
            ),
            patch(
                "tracecat.workflow.executions.service.EventFailure.from_history_event",
                new=AsyncMock(return_value=EventFailure(message="AccessDenied")),
            ),
            patch(
                "tracecat.workflow.executions.service.EventGroup.from_scheduled_activity",
                new=AsyncMock(return_value=group),
            ),
        ):
            compact = await service.list_workflow_execution_events_compact(wf_exec_id)
            full = await service.list_workflow_execution_events(wf_exec_id)

        assert len(compact) == 1
        assert compact[0].status == WorkflowExecutionEventStatus.FAILED
        assert compact[0].action_result == {"rows": [1, 2]}
        assert compact[0].action_error is not None
        assert compact[0].action_error.message == "AccessDenied"

        failed_events = [
            ev for ev in full if ev.event_type == WorkflowEventType.ACTIVITY_TASK_FAILED
        ]
        assert len(failed_events) == 1
        assert failed_events[0].event_group == group

    @pytest.mark.anyio
    async def test_unpaired_persist_activity_fails_closed_as_masked(self) -> None:
        """An unpaired persist_action_result_activity cannot bypass mask_output."""
        ws_id = uuid.uuid4()
        wf_exec_id = generate_exec_id(WorkflowUUID.new(uuid.uuid4()))
        key = f"{ws_id}/{wf_exec_id}/actions/{ROOT_STREAM}/step_a.json"
        external_dict = ExternalObject(
            ref=ObjectRef(
                backend="s3",
                bucket="test-bucket",
                key=f"{key}.abc.json",
                size_bytes=2048,
                sha256="abc",
            ),
            typename="dict",
        ).model_dump(mode="json")

        events = [
            _mock_event(
                event_id=14,
                event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED,
                activity_name="persist_action_result_activity",
                input_value={"key": key, "data": {"secret": "hidden"}},
                ts_offset=1,
            ),
            _mock_event(
                event_id=16,
                event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
                scheduled_event_id=14,
                result_value=external_dict,
                ts_offset=2,
            ),
        ]

        client = Mock()
        handle = Mock(spec=WorkflowHandle)

        async def _iter(**_kw: Any):
            for ev in events:
                yield ev

        handle.fetch_history_events.side_effect = lambda **kw: _iter(**kw)
        client.get_workflow_handle_for = Mock(return_value=handle)
        service = WorkflowExecutionsService(
            client=client, role=_role(workspace_id=ws_id)
        )
        service.require_execution = AsyncMock(return_value=Mock())  # type: ignore[method-assign]

        with pytest.raises(WorkflowExecutionResultMaskedError):
            await service.get_external_action_result(wf_exec_id, 16)

    @pytest.mark.anyio
    async def test_pending_result_with_missing_source_mask_fails_closed(self) -> None:
        """If source mask metadata is absent, a pending inline result must fail closed."""
        ws_id = uuid.uuid4()
        wf_exec_id = generate_exec_id(WorkflowUUID.new(uuid.uuid4()))
        key = f"{ws_id}/{wf_exec_id}/actions/{ROOT_STREAM}/step_a.json"

        events = [
            _mock_event(
                event_id=10,
                event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED,
                activity_name="execute_action_activity",
                ts_offset=1,
            ),
            _mock_event(
                event_id=12,
                event_type=EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
                scheduled_event_id=10,
                result_value={
                    "type": PENDING_RESULT_PERSISTENCE_TYPE,
                    "key": key,
                    "data": {"secret": "hidden"},
                    "typename": "dict",
                },
                ts_offset=2,
            ),
        ]

        client = Mock()
        handle = Mock(spec=WorkflowHandle)

        async def _iter(**_kw: Any):
            for ev in events:
                yield ev

        handle.fetch_history_events.side_effect = lambda **kw: _iter(**kw)
        client.get_workflow_handle_for = Mock(return_value=handle)
        service = WorkflowExecutionsService(
            client=client, role=_role(workspace_id=ws_id)
        )
        service.require_execution = AsyncMock(return_value=Mock())  # type: ignore[method-assign]

        with patch(
            "tracecat.workflow.executions.service.WorkflowExecutionEventCompact.from_source_event",
            new=AsyncMock(return_value=None),
        ):
            with pytest.raises(WorkflowExecutionResultMaskedError):
                await service.get_external_action_result(wf_exec_id, 10)

    @pytest.mark.anyio
    async def test_execute_action_cancellation_does_not_trigger_inline_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Cancellation during storage propagates without returning PendingResultPersistence."""
        ws_id = uuid.uuid4()
        role = _role(workspace_id=ws_id)
        run_input = _run_input(allow_inline_persist_fallback=True)
        started = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        storage = MagicMock()
        storage.store = AsyncMock(side_effect=asyncio.CancelledError())
        act_info = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=60),
            schedule_to_close_timeout=None,
            workflow_id="wf-1",
            workflow_run_id="run-1",
            activity_id="act-1",
        )
        prev_role = ctx_role.get()
        try:
            with (
                patch.object(
                    executor_activities.activity, "info", return_value=act_info
                ),
                patch.object(
                    executor_activities.gate,
                    "acquire",
                    new=AsyncMock(return_value=None),
                ),
                patch(
                    "tracecat.executor.activities.get_executor_backend",
                    return_value=object(),
                ),
                patch(
                    "tracecat.executor.activities.dispatch_action",
                    new=AsyncMock(return_value={"ok": True}),
                ),
                patch(
                    "tracecat.executor.activities.get_object_storage",
                    return_value=storage,
                ),
            ):
                with pytest.raises(asyncio.CancelledError):
                    await ExecutorActivities.execute_action_activity(run_input, role)
        finally:
            ctx_role.set(prev_role)
