"""Tests for ExecutorActivities.

These tests cover the Temporal activity that handles action execution.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Executor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientPayloadError
from botocore.exceptions import HTTPClientError
from opentelemetry.propagate import get_global_textmap, set_global_textmap
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
)
from temporalio.exceptions import (
    CancelledError as TemporalCancelledError,
)

from tracecat import config
from tracecat.agent.backends.default import DefaultBackend
from tracecat.agent.executor.activity import (
    _resolve_and_probe_stdio_config,
    probe_stdio_mcp_connection_activity,
)
from tracecat.agent.mcp.activities import persist_stdio_mcp_connection_activity
from tracecat.agent.mcp.stdio_probe_types import (
    MCP_STDIO_PROBE_TIMEOUT_CAP,
    StdioMCPPersistInput,
    StdioMCPProbeInput,
    StdioMCPProbeResult,
)
from tracecat.agent.mcp.stdio_runner import StdioMCPServer
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.dsl.common import create_default_execution_context
from tracecat.dsl.error_transport import (
    ActionErrorTransportDetail,
    parse_classified_action_error_payload,
)
from tracecat.dsl.schemas import (
    ActionRetryPolicy,
    ActionStatement,
    RunActionInput,
    RunContext,
    StreamID,
)
from tracecat.exceptions import (
    EntitlementRequired,
    ExecutionError,
    LoopExecutionError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.executor import activities as executor_activities
from tracecat.executor.activities import ExecutorActivities
from tracecat.executor.registry_artifacts import (
    RegistryArtifactExtractionError,
)
from tracecat.executor.schemas import ExecutorActionErrorInfo
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.integrations.schemas import MCPToolSummary
from tracecat.observability.otel import (
    initialize_platform_tracing,
    shutdown_platform_tracing,
)
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.sandbox.exceptions import (
    SandboxInfrastructureError,
    SandboxWorkloadError,
)
from tracecat.sandbox.types import SandboxErrorCode
from tracecat.storage.backends import s3 as s3_storage_module
from tracecat.storage.backends.s3 import S3ObjectStorage
from tracecat.storage.blob import StorageUploadError
from tracecat.storage.object import ExternalObject, InlineObject
from tracecat.temporal.errors import (
    build_error_transport_detail,
    extract_error_classification,
    extract_workflow_user_retry_marker,
)
from tracecat.temporal.exceptions import UserError


@pytest.fixture(autouse=True)
def reset_platform_tracing(monkeypatch: pytest.MonkeyPatch):
    """Keep the process-global tracing runtime isolated between tests."""
    propagator = get_global_textmap()
    shutdown_platform_tracing()
    monkeypatch.setattr(config, "TRACECAT__PLATFORM_OTEL_ENABLED", False)
    yield
    shutdown_platform_tracing()
    set_global_textmap(propagator)


@pytest.fixture
def mock_role() -> Role:
    """Create a mock role for testing."""
    return Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-executor"],
    )


@pytest.fixture
def mock_run_action_input() -> RunActionInput:
    """Create a mock RunActionInput for testing."""
    wf_id = WorkflowUUID.new_uuid4()
    action_name = "core.http_request"
    return RunActionInput(
        task=ActionStatement(
            action=action_name,
            args={"url": "https://example.com"},
            ref="test_action",
        ),
        exec_context=create_default_execution_context(),
        run_context=RunContext(
            wf_id=wf_id,
            wf_exec_id=f"{wf_id.short()}/exec_test",
            wf_run_id=uuid.uuid4(),
            environment="test",
            logical_time=datetime.now(UTC),
        ),
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "test-version"},
            actions={action_name: "tracecat_registry"},
        ),
    )


class _AsyncContext:
    def __init__(self, value: object) -> None:
        self._value = value

    async def __aenter__(self) -> object:
        return self._value

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


def _stdio_backend(
    result: StdioMCPProbeResult | None = None,
    *,
    error: Exception | None = None,
    enabled: bool = True,
) -> MagicMock:
    """An agent backend that registers stdio servers with a fixed outcome."""
    backend = MagicMock()
    backend.is_enabled.return_value = enabled
    backend.register_stdio_mcp_server = AsyncMock(
        return_value=result, side_effect=error
    )
    return backend


def _stdio_probe_input(mcp_integration_id: uuid.UUID, role: Role) -> StdioMCPProbeInput:
    return StdioMCPProbeInput(mcp_integration_id=mcp_integration_id, role=role)


def _activity_error_from(cause: BaseException) -> ActivityError:
    try:
        raise ActivityError(
            "Synthetic activity cancellation",
            scheduled_event_id=1,
            started_event_id=2,
            identity="test-executor",
            activity_type="execute_action_activity",
            activity_id="synthetic-activity-id",
            retry_state=None,
        ) from cause
    except ActivityError as error:
        return error


@pytest.fixture
def activity_mocks() -> Iterator[SimpleNamespace]:
    with (
        patch("tracecat.executor.activities.activity") as mock_activity,
        patch("tracecat.executor.activities.get_executor_backend") as mock_backend,
        patch(
            "tracecat.executor.activities.dispatch_action",
            new_callable=AsyncMock,
        ) as mock_dispatch,
    ):
        mock_activity.info.return_value = MagicMock(
            attempt=1,
            start_to_close_timeout=None,
            schedule_to_close_timeout=None,
        )
        mock_activity.heartbeat = MagicMock()
        mock_backend.return_value = MagicMock()
        yield SimpleNamespace(
            activity=mock_activity, backend=mock_backend, dispatch=mock_dispatch
        )


def _error_info(
    message: str, *, loop_iteration: int | None = None
) -> ExecutorActionErrorInfo:
    return ExecutorActionErrorInfo(
        type="ValueError",
        message=message,
        action_name="test_action",
        filename="<test>",
        function="test_function",
        loop_iteration=loop_iteration,
    )


def _patch_fake_clock(
    monkeypatch: pytest.MonkeyPatch, initial: datetime
) -> list[datetime]:
    """Patch ``executor_activities.datetime.now`` to a controllable UTC clock."""
    clock = [initial]
    monkeypatch.setattr(
        executor_activities,
        "datetime",
        SimpleNamespace(now=lambda _tz=None: clock[0]),
    )
    return clock


class TestExecuteActionActivity:
    """Tests for the execute_action_activity function."""

    @pytest.mark.anyio
    async def test_successful_execution_emits_fine_grained_spans(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        monkeypatch: pytest.MonkeyPatch,
        activity_mocks: SimpleNamespace,
    ) -> None:
        """The action activity exposes input, runtime, and storage latency."""
        exporter = InMemorySpanExporter()
        monkeypatch.setattr(config, "TRACECAT__PLATFORM_OTEL_ENABLED", True)
        runtime = initialize_platform_tracing("tracecat-executor", exporter=exporter)
        assert runtime is not None

        try:
            with patch(
                "tracecat.executor.activities.materialize_context",
                new_callable=AsyncMock,
            ) as mock_materialize:
                activity_mocks.activity.info.return_value = MagicMock(
                    attempt=1,
                    task_queue="shared-action-queue",
                    start_to_close_timeout=None,
                    schedule_to_close_timeout=None,
                )
                activity_mocks.dispatch.return_value = {"status": "success"}
                mock_materialize.return_value = mock_run_action_input.exec_context

                tracer = runtime.tracer("test.executor-activity")
                with tracer.start_as_current_span("temporal.activity"):
                    await ExecutorActivities.execute_action_activity(
                        mock_run_action_input, mock_role
                    )
        finally:
            shutdown_platform_tracing()

        spans = {span.name: span for span in exporter.get_finished_spans()}
        assert set(spans) == {
            "temporal.activity",
            "tracecat.action.materialize_inputs",
            "tracecat.action.execute",
            "tracecat.action.store_result",
        }
        activity_span = spans["temporal.activity"]
        assert activity_span.context is not None
        activity_span_id = activity_span.context.span_id
        for child_name in (
            "tracecat.action.materialize_inputs",
            "tracecat.action.execute",
            "tracecat.action.store_result",
        ):
            child_parent = spans[child_name].parent
            assert child_parent is not None
            assert child_parent.span_id == activity_span_id

        attributes = activity_span.attributes
        assert attributes is not None
        assert attributes["tracecat.organization.id"] == str(mock_role.organization_id)
        assert attributes["tracecat.workspace.id"] == str(mock_role.workspace_id)
        assert attributes["tracecat.workflow.id"] == str(
            mock_run_action_input.run_context.wf_id
        )
        assert attributes["tracecat.workflow.execution.id"] == str(
            mock_run_action_input.run_context.wf_exec_id
        )
        assert attributes["tracecat.action.ref"] == "test_action"
        assert attributes["tracecat.action.name"] == "core.http_request"

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("make_error", "kind", "non_retryable", "has_diagnostic"),
        [
            pytest.param(
                lambda: ExecutionError(info=_error_info("Invalid argument")),
                RuntimeErrorKind.ACTION_EXECUTION_FAILED,
                False,
                True,
                id="execution_error",
            ),
            pytest.param(
                lambda: LoopExecutionError(
                    [
                        ExecutionError(
                            info=_error_info("Loop iteration failed", loop_iteration=0)
                        )
                    ]
                ),
                RuntimeErrorKind.ACTION_EXECUTION_FAILED,
                False,
                False,
                id="loop_execution_error",
            ),
            pytest.param(
                lambda: RuntimeError("Unexpected crash"),
                RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
                True,
                False,
                id="unexpected_error",
            ),
            pytest.param(
                lambda: ApplicationError("Original error", type="CustomError"),
                RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
                False,
                False,
                id="application_error_passthrough",
            ),
        ],
    )
    async def test_dispatch_error_is_converted_to_application_error(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        make_error: Callable[[], Exception],
        kind: RuntimeErrorKind,
        non_retryable: bool,
        has_diagnostic: bool,
    ) -> None:
        mock_run_action_input.stream_id = StreamID("test-stream-123")
        activity_mocks.dispatch.side_effect = make_error()

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                mock_run_action_input, mock_role
            )

        app_error = exc_info.value
        assert app_error.type == kind.value
        assert app_error.non_retryable is non_retryable
        if has_diagnostic:
            assert len(app_error.details) > 0
            transport = parse_classified_action_error_payload(app_error.details[0])
            assert isinstance(transport, ActionErrorTransportDetail)
            assert transport.diagnostic is not None
            assert transport.diagnostic.stream_id == "test-stream-123"

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "cancellation",
        [
            pytest.param(
                TemporalCancelledError("activity cancelled"),
                id="direct-temporal-cancellation",
            ),
            pytest.param(
                _activity_error_from(TemporalCancelledError("activity cancelled")),
                id="wrapped-temporal-cancellation",
            ),
        ],
    )
    async def test_temporal_cancellation_is_not_classified(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        cancellation: BaseException,
    ) -> None:
        activity_mocks.dispatch.side_effect = cancellation

        with pytest.raises(type(cancellation)) as exc_info:
            await ExecutorActivities.execute_action_activity(
                mock_run_action_input,
                mock_role,
            )

        assert exc_info.value is cancellation

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("stage", "side_effect", "expected"),
        [
            pytest.param("dispatch", None, {"succeeded": 1}, id="succeeded"),
            pytest.param("dispatch", ValueError("boom"), {"failed": 1}, id="failed"),
            pytest.param(
                "dispatch",
                TemporalCancelledError("activity cancelled"),
                {},
                id="cancelled",
            ),
            pytest.param(
                "materialize",
                ApplicationError("input storage unavailable"),
                {"failed": 1},
                id="materialize-failed",
            ),
            pytest.param(
                "materialize",
                TemporalCancelledError("activity cancelled"),
                {},
                id="materialize-cancelled",
            ),
        ],
    )
    async def test_action_outcome_is_counted(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        stage: str,
        side_effect: BaseException | None,
        expected: dict[str, int],
    ) -> None:
        reader = InMemoryMetricReader()
        meter = MeterProvider(metric_readers=[reader]).get_meter("test")
        monkeypatch.setattr(
            executor_activities, "_ACTIONS", meter.create_counter("executor.actions")
        )
        activity_mocks.dispatch.return_value = {"status": "success"}
        if stage == "materialize":
            monkeypatch.setattr(
                executor_activities,
                "materialize_context",
                AsyncMock(side_effect=side_effect),
            )
        else:
            activity_mocks.dispatch.side_effect = side_effect

        try:
            await ExecutorActivities.execute_action_activity(
                mock_run_action_input, mock_role
            )
        except BaseException as e:
            assert side_effect is not None
            assert isinstance(e, ApplicationError | TemporalCancelledError)

        data = reader.get_metrics_data()
        points = [
            point
            for resource in (data.resource_metrics if data else [])
            for scope in resource.scope_metrics
            for metric in scope.metrics
            for point in metric.data.data_points
            if isinstance(point, NumberDataPoint)
        ]
        outcomes = {str((p.attributes or {}).get("outcome")): p.value for p in points}
        assert outcomes == expected

    @pytest.mark.anyio
    async def test_executor_backend_initialization_failure_is_classified(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
    ) -> None:
        activity_mocks.backend.side_effect = RuntimeError("backend diagnostic")

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                mock_run_action_input, mock_role
            )

        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert (
            classification.kind
            is RuntimeErrorKind.EXECUTOR_BACKEND_INITIALIZATION_FAILED
        )
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        assert exc_info.value.non_retryable is True
        assert exc_info.value.type == classification.kind.value
        assert "backend diagnostic" not in exc_info.value.message
        activity_mocks.dispatch.assert_not_awaited()

    @pytest.mark.anyio
    async def test_result_persistence_transport_failure_is_classified(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
    ) -> None:
        storage = MagicMock()
        storage.store = AsyncMock(
            side_effect=HTTPClientError(error=RuntimeError("storage diagnostic"))
        )
        activity_mocks.dispatch.return_value = {"ok": True}
        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            with pytest.raises(ApplicationError) as exc_info:
                await ExecutorActivities.execute_action_activity(
                    mock_run_action_input, mock_role
                )

        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert (
            classification.kind
            is RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
        )
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        assert exc_info.value.type == classification.kind.value
        assert "storage diagnostic" not in exc_info.value.message

    @pytest.mark.anyio
    async def test_result_store_retries_transient_transport_errors_without_redispatching(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Transient store errors retry in-process while dispatching the action once."""
        started = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        clock = _patch_fake_clock(monkeypatch, started)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)
            clock[0] += timedelta(seconds=delay)

        monkeypatch.setattr(executor_activities.asyncio, "sleep", fake_sleep)
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=180),
            schedule_to_close_timeout=None,
        )

        wrapped_transport = StorageUploadError(error_code=None)
        wrapped_transport.__cause__ = HTTPClientError(error=RuntimeError("conn reset"))
        expected = InlineObject(data={"ok": True})
        storage = MagicMock()
        storage.store = AsyncMock(
            side_effect=[
                wrapped_transport,
                ClientPayloadError("truncated body"),
                expected,
            ]
        )
        activity_mocks.dispatch.return_value = {"ok": True}

        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            stored = await ExecutorActivities.execute_action_activity(
                mock_run_action_input, mock_role
            )

        assert stored == expected
        activity_mocks.dispatch.assert_awaited_once()
        assert storage.store.await_count == 3
        assert len(sleeps) == 2
        assert 0.0 <= sleeps[0] <= 1.0
        assert 0.0 <= sleeps[1] <= 2.0

    @pytest.mark.anyio
    async def test_result_store_non_retryable_error_raises_immediately(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Non-transport storage errors do not sleep or retry."""
        started = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        _patch_fake_clock(monkeypatch, started)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        fake_sleep = AsyncMock()
        monkeypatch.setattr(executor_activities.asyncio, "sleep", fake_sleep)
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=180),
            schedule_to_close_timeout=None,
        )

        storage = MagicMock()
        storage.store = AsyncMock(side_effect=ValueError("unserializable payload"))
        activity_mocks.dispatch.return_value = {"ok": True}

        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            with pytest.raises(ApplicationError) as exc_info:
                await ExecutorActivities.execute_action_activity(
                    mock_run_action_input, mock_role
                )

        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert classification.kind is RuntimeErrorKind.RUNTIME_UNCLASSIFIED
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        activity_mocks.dispatch.assert_awaited_once()
        storage.store.assert_awaited_once()
        fake_sleep.assert_not_awaited()

    @pytest.mark.anyio
    async def test_result_store_stops_before_activity_deadline_margin(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Retryable store errors stop at the deadline margin with exponential cap."""
        started = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        deadline = started + timedelta(seconds=160)
        cutoff = deadline - timedelta(
            seconds=executor_activities.RESULT_STORE_RETRY_DEADLINE_MARGIN_SECONDS
        )
        clock = _patch_fake_clock(monkeypatch, started)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        sleeps: list[float] = []
        attempt_times: list[datetime] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)
            clock[0] += timedelta(seconds=delay)

        async def failing_store(_key: str, _value: object) -> object:
            attempt_times.append(clock[0])
            raise HTTPClientError(error=RuntimeError("s3 outage diagnostic"))

        monkeypatch.setattr(executor_activities.asyncio, "sleep", fake_sleep)
        # Pin jitter to the upper bound so the backoff sequence is deterministic:
        # 1, 2, 4, 8, 16, 30, 30 (cumulative 91 s <= 100 s cutoff); next 30 s
        # would cross the 100 s cutoff and must not run.
        monkeypatch.setattr(
            "tenacity.wait.random.uniform",
            lambda _low, high: high,
        )
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started - timedelta(seconds=10),
            start_to_close_timeout=timedelta(seconds=300),
            # Earlier schedule-to-close deadline wins over start-to-close.
            schedule_to_close_timeout=timedelta(seconds=170),
        )

        storage = MagicMock()
        storage.store = AsyncMock(side_effect=failing_store)
        activity_mocks.dispatch.return_value = {"ok": True}

        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            with pytest.raises(ApplicationError) as exc_info:
                await ExecutorActivities.execute_action_activity(
                    mock_run_action_input, mock_role
                )

        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert (
            classification.kind
            is RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
        )
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        assert "s3 outage diagnostic" not in exc_info.value.message
        activity_mocks.dispatch.assert_awaited_once()
        assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
        assert len(attempt_times) == len(sleeps) + 1
        assert all(ts <= cutoff for ts in attempt_times)

    @pytest.mark.anyio
    async def test_result_store_already_past_cutoff_makes_no_extra_attempts(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If the action ends inside the deadline margin, store runs once unbounded."""
        started = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        _patch_fake_clock(monkeypatch, started + timedelta(seconds=100))
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        fake_sleep = AsyncMock()
        timeout_spy = MagicMock(side_effect=AssertionError("unexpected timeout"))
        monkeypatch.setattr(executor_activities.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(executor_activities.asyncio, "timeout", timeout_spy)
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=120),
            schedule_to_close_timeout=None,
        )

        storage = MagicMock()
        storage.store = AsyncMock(
            side_effect=HTTPClientError(error=RuntimeError("late outage"))
        )
        activity_mocks.dispatch.return_value = {"ok": True}

        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            with pytest.raises(ApplicationError) as exc_info:
                await ExecutorActivities.execute_action_activity(
                    mock_run_action_input, mock_role
                )

        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert (
            classification.kind
            is RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
        )
        activity_mocks.dispatch.assert_awaited_once()
        storage.store.assert_awaited_once()
        fake_sleep.assert_not_awaited()
        timeout_spy.assert_not_called()

    @pytest.mark.anyio
    async def test_result_store_without_deadline_runs_unbounded(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When activity.info() has no deadline, the first write runs without asyncio.timeout."""
        timeout_spy = MagicMock(side_effect=AssertionError("unexpected timeout"))
        monkeypatch.setattr(executor_activities.asyncio, "timeout", timeout_spy)
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            start_to_close_timeout=None,
            schedule_to_close_timeout=None,
        )

        expected = InlineObject(data={"ok": True})

        async def async_store(_key: str, _value: object) -> object:
            await asyncio.sleep(0)
            return expected

        storage = MagicMock()
        storage.store = AsyncMock(side_effect=async_store)
        activity_mocks.dispatch.return_value = {"ok": True}

        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            stored = await ExecutorActivities.execute_action_activity(
                mock_run_action_input, mock_role
            )

        assert stored == expected
        timeout_spy.assert_not_called()
        storage.store.assert_awaited_once()
        activity_mocks.dispatch.assert_awaited_once()

    @pytest.mark.anyio
    async def test_result_store_bounds_initial_write_by_remaining_cutoff(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A stalled initial write times out at the cutoff and never re-runs the action."""
        started = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        # Hard deadline at +180s, cutoff at +120s. Action finishes at +105s -> 15s budget.
        _patch_fake_clock(monkeypatch, started + timedelta(seconds=105))
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        recorded_timeouts: list[float | None] = []
        fake_sleep = AsyncMock()
        orig_timeout = asyncio.timeout

        def fast_timeout(delay: float | None) -> asyncio.Timeout:
            recorded_timeouts.append(delay)
            return orig_timeout(0.01)

        monkeypatch.setattr(executor_activities.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(executor_activities.asyncio, "timeout", fast_timeout)
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=180),
            schedule_to_close_timeout=None,
        )

        async def stalled_store(_key: str, _value: object) -> object:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        storage = MagicMock()
        storage.store = AsyncMock(side_effect=stalled_store)
        activity_mocks.dispatch.return_value = {"ok": True}

        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            with pytest.raises(ApplicationError) as exc_info:
                await ExecutorActivities.execute_action_activity(
                    mock_run_action_input, mock_role
                )

        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert classification.kind is RuntimeErrorKind.RUNTIME_UNCLASSIFIED
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        assert exc_info.value.non_retryable is True
        assert recorded_timeouts == [15.0]
        storage.store.assert_awaited_once()
        fake_sleep.assert_not_awaited()
        activity_mocks.dispatch.assert_awaited_once()

    @pytest.mark.anyio
    async def test_result_store_bounds_retried_write_by_remaining_cutoff(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A hanging retry is aborted at the cutoff and preserves transport attribution."""
        started = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        # Hard deadline at +180s, cutoff at +120s. First attempt fails at +105s;
        # after 1s sleep (+106s), the retried write gets a 14s timeout budget.
        clock = _patch_fake_clock(monkeypatch, started + timedelta(seconds=105))
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        recorded_timeouts: list[float | None] = []
        orig_timeout = asyncio.timeout

        async def fake_sleep(delay: float) -> None:
            clock[0] += timedelta(seconds=delay)

        def fast_timeout(delay: float | None) -> asyncio.Timeout:
            recorded_timeouts.append(delay)
            return orig_timeout(0.01)

        monkeypatch.setattr(executor_activities.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(executor_activities.asyncio, "timeout", fast_timeout)
        monkeypatch.setattr(
            "tenacity.wait.random.uniform",
            lambda _low, high: high,
        )
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=180),
            schedule_to_close_timeout=None,
        )

        wrapped_transport = StorageUploadError(error_code=None)
        wrapped_transport.__cause__ = HTTPClientError(
            error=RuntimeError("transport diagnostic")
        )
        attempts = 0

        async def fail_then_hang(_key: str, _value: object) -> object:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise wrapped_transport
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        storage = MagicMock()
        storage.store = AsyncMock(side_effect=fail_then_hang)
        activity_mocks.dispatch.return_value = {"ok": True}

        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            with pytest.raises(ApplicationError) as exc_info:
                await ExecutorActivities.execute_action_activity(
                    mock_run_action_input, mock_role
                )

        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert (
            classification.kind
            is RuntimeErrorKind.STORAGE_PERSISTENCE_TRANSPORT_UNAVAILABLE
        )
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        assert "transport diagnostic" not in exc_info.value.message
        assert recorded_timeouts == [15.0, 14.0]
        assert storage.store.await_count == 2
        activity_mocks.dispatch.assert_awaited_once()

    @pytest.mark.anyio
    async def test_heartbeat_task_keeps_running_during_result_store_retries(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The background heartbeat loop continues ticking across store backoffs."""
        started = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        _patch_fake_clock(monkeypatch, started)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0.01)
        monkeypatch.setattr(
            "tenacity.wait.random.uniform",
            lambda _low, high: high,
        )
        orig_sleep = asyncio.sleep

        async def fast_retry_sleep(delay: float) -> None:
            # Keep store backoff fast while yielding long enough for heartbeat ticks.
            await orig_sleep(0.03 if delay >= 0.5 else delay)

        monkeypatch.setattr(executor_activities.asyncio, "sleep", fast_retry_sleep)
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=180),
            schedule_to_close_timeout=None,
        )

        expected = InlineObject(data={"ok": True})
        storage = MagicMock()
        storage.store = AsyncMock(
            side_effect=[
                HTTPClientError(error=RuntimeError("blip 1")),
                HTTPClientError(error=RuntimeError("blip 2")),
                expected,
            ]
        )
        activity_mocks.dispatch.return_value = {"ok": True}

        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            stored = await ExecutorActivities.execute_action_activity(
                mock_run_action_input, mock_role
            )

        assert stored == expected
        activity_mocks.dispatch.assert_awaited_once()
        assert storage.store.await_count == 3
        heartbeat_messages = [
            call.args[0] for call in activity_mocks.activity.heartbeat.call_args_list
        ]
        storing_index = next(
            i
            for i, msg in enumerate(heartbeat_messages)
            if "completed, storing result" in msg
        )
        post_store_start_ticks = [
            msg for msg in heartbeat_messages[storing_index + 1 :] if "elapsed" in msg
        ]
        assert len(post_store_start_ticks) >= 1

    @pytest.mark.anyio
    async def test_result_store_cancellation_propagates_without_retry(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Activity cancellation during store retry sleep exits immediately."""
        started = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        _patch_fake_clock(monkeypatch, started)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        monkeypatch.setattr(
            executor_activities.asyncio,
            "sleep",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=180),
            schedule_to_close_timeout=None,
        )

        storage = MagicMock()
        storage.store = AsyncMock(
            side_effect=HTTPClientError(error=RuntimeError("transient"))
        )
        activity_mocks.dispatch.return_value = {"ok": True}

        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            with pytest.raises(asyncio.CancelledError):
                await ExecutorActivities.execute_action_activity(
                    mock_run_action_input, mock_role
                )

        activity_mocks.dispatch.assert_awaited_once()
        storage.store.assert_awaited_once()

    @pytest.mark.anyio
    async def test_result_store_cancellation_during_attempt_propagates_without_retry(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Activity cancellation inside storage.store() exits without sleeping or retrying."""
        started = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        _patch_fake_clock(monkeypatch, started)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)
        fake_sleep = AsyncMock()
        monkeypatch.setattr(executor_activities.asyncio, "sleep", fake_sleep)
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=180),
            schedule_to_close_timeout=None,
        )

        storage = MagicMock()
        storage.store = AsyncMock(side_effect=asyncio.CancelledError())
        activity_mocks.dispatch.return_value = {"ok": True}

        with patch(
            "tracecat.executor.activities.get_object_storage",
            return_value=storage,
        ):
            with pytest.raises(asyncio.CancelledError):
                await ExecutorActivities.execute_action_activity(
                    mock_run_action_input, mock_role
                )

        activity_mocks.dispatch.assert_awaited_once()
        storage.store.assert_awaited_once()
        fake_sleep.assert_not_awaited()

    @pytest.mark.anyio
    async def test_result_store_s3_retry_uses_store_serialized_off_rejoin_path(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """S3 retries serialize once via to_thread and call store_serialized off rejoin."""
        started = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
        clock = _patch_fake_clock(monkeypatch, started)
        monkeypatch.setattr(config, "TRACECAT__ACTIVITY_HEARTBEAT_INTERVAL", 0)

        async def fake_sleep(delay: float) -> None:
            clock[0] += timedelta(seconds=delay)

        monkeypatch.setattr(executor_activities.asyncio, "sleep", fake_sleep)
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=1,
            task_queue="shared-action-queue",
            started_time=started,
            scheduled_time=started,
            start_to_close_timeout=timedelta(seconds=180),
            schedule_to_close_timeout=None,
        )

        # >64 KiB payload ensures attempt 1 takes the rejoin serialization path in s3.py.
        activity_mocks.dispatch.return_value = {"payload": "x" * (80 * 1024)}
        s3_storage = S3ObjectStorage(bucket="test-bucket", threshold_bytes=16)
        rejoin_calls = 0
        orig_rejoin = s3_storage_module.run_blocking_rejoin_on_cancel

        async def counted_rejoin(
            operation: Callable[[], bytes], *, executor: Executor | None = None
        ) -> bytes:
            nonlocal rejoin_calls
            rejoin_calls += 1
            return await orig_rejoin(operation, executor=executor)

        store_serialized_spy = AsyncMock(wraps=s3_storage.store_serialized)
        monkeypatch.setattr(s3_storage, "store_serialized", store_serialized_spy)
        monkeypatch.setattr(
            s3_storage_module, "run_blocking_rejoin_on_cancel", counted_rejoin
        )

        upload_calls = 0

        async def flaky_upload(**_kwargs: object) -> None:
            nonlocal upload_calls
            upload_calls += 1
            if upload_calls < 3:
                raise HTTPClientError(error=RuntimeError(f"blip {upload_calls}"))

        with (
            patch(
                "tracecat.executor.activities.get_object_storage",
                return_value=s3_storage,
            ),
            patch(
                "tracecat.storage.backends.s3.blob.ensure_bucket_exists_once",
                new=AsyncMock(),
            ),
            patch(
                "tracecat.storage.backends.s3.blob.upload_file",
                new=AsyncMock(side_effect=flaky_upload),
            ),
        ):
            stored = await ExecutorActivities.execute_action_activity(
                mock_run_action_input, mock_role
            )

        assert isinstance(stored, ExternalObject)
        # Attempt 1 serialized through s3.store (1 rejoin call); retries 2 and 3
        # called store_serialized directly without re-entering rejoin.
        assert rejoin_calls == 1
        assert store_serialized_spy.await_count == 3
        assert upload_calls == 3
        activity_mocks.dispatch.assert_awaited_once()

    @pytest.mark.anyio
    async def test_loop_platform_failure_preserves_origin_kind(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
    ) -> None:
        error_info = ExecutorActionErrorInfo(
            type="RegistryArtifactExtractionError",
            message="masked loop error",
            action_name="test_action",
            filename="<test>",
            function="test_function",
            loop_iteration=0,
        )
        iteration_error = ExecutionError(info=error_info)
        iteration_error.__cause__ = RegistryArtifactExtractionError()
        activity_mocks.dispatch.side_effect = LoopExecutionError([iteration_error])

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                mock_run_action_input, mock_role
            )

        classification = extract_error_classification(exc_info.value)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert (
            classification.kind is RuntimeErrorKind.EXECUTOR_REGISTRY_EXTRACTION_FAILED
        )
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        assert exc_info.value.type == classification.kind.value

    @pytest.mark.anyio
    async def test_entitlement_error_raises_non_retryable_application_error(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
    ) -> None:
        """Test that EntitlementRequired is converted to non-retryable ApplicationError."""
        activity_mocks.dispatch.side_effect = EntitlementRequired("custom_registry")

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                mock_run_action_input, mock_role
            )

        app_error = exc_info.value
        assert app_error.type == RuntimeErrorKind.TENANT_ENTITLEMENT_DENIED.value
        assert app_error.non_retryable is True
        assert len(app_error.details) > 0
        transport = parse_classified_action_error_payload(app_error.details[0])
        assert isinstance(transport, ActionErrorTransportDetail)
        detail = transport.diagnostic
        assert detail is not None
        assert "custom_registry" in detail.message
        classification = extract_error_classification(app_error)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.USER
        assert classification.kind is RuntimeErrorKind.TENANT_ENTITLEMENT_DENIED

    @pytest.mark.anyio
    async def test_non_retryable_application_error_passthrough_drops_retry_delay(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
    ) -> None:
        classification = RuntimeErrorClassification.platform(
            kind=RuntimeErrorKind.EXECUTOR_REGISTRY_CAPACITY_EXHAUSTED,
            message="Tracecat executor artifact capacity is exhausted",
            retry_disposition=RetryDisposition.NON_RETRYABLE,
        )
        activity_mocks.dispatch.side_effect = ApplicationError(
            "Original error",
            build_error_transport_detail(classification).model_dump(mode="json"),
            type="CustomError",
            next_retry_delay=timedelta(seconds=1),
        )

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                mock_run_action_input, mock_role
            )

        app_error = exc_info.value
        assert extract_error_classification(app_error) == classification
        assert app_error.type == classification.kind.value
        assert app_error.non_retryable is True
        assert app_error.next_retry_delay is None


class TestProbeStdioMCPConnectionActivity:
    @staticmethod
    def _stdio_integration(mcp_integration_id: uuid.UUID) -> SimpleNamespace:
        return SimpleNamespace(
            id=mcp_integration_id,
            workspace_id=uuid.uuid4(),
            slug="test-stdio-server",
            name="Test stdio server",
            server_type="stdio",
            stdio_command="python",
            stdio_args=["-m", "example"],
            timeout=30,
        )

    @pytest.mark.anyio
    async def test_probe_registers_server_on_backend(
        self,
        mock_role: Role,
    ) -> None:
        """The activity hands the validated server to the backend."""
        integrations_svc = MagicMock()
        integrations_svc.validate_stdio_server_config.return_value = None
        preset_svc = MagicMock()
        preset_svc.role = mock_role
        expected = StdioMCPProbeResult(
            success=True,
            message="Connected successfully — 0 tools available",
        )
        backend = _stdio_backend(expected)
        server = StdioMCPServer(
            workspace_id=uuid.uuid4(),
            mcp_integration_id=uuid.uuid4(),
            name="test-stdio-server",
            command="python",
            args=("-m", "example"),
        )

        with patch(
            "tracecat.agent.executor.activity.get_agent_backends",
            return_value={"oss": backend},
        ):
            result = await _resolve_and_probe_stdio_config(
                preset_svc=preset_svc,
                integrations_svc=integrations_svc,
                server=server,
                stdio_env=None,
            )

        assert result == expected
        backend.register_stdio_mcp_server.assert_awaited_once_with(server, None)

    @pytest.mark.anyio
    async def test_probe_registers_server_on_every_usable_backend(
        self,
        mock_role: Role,
    ) -> None:
        """Enabled backends the organization may use each register the server."""
        integrations_svc = MagicMock()
        integrations_svc.validate_stdio_server_config.return_value = None
        preset_svc = MagicMock()
        preset_svc.role = mock_role
        builtin_result = StdioMCPProbeResult(success=True, message="built-in")
        builtin = _stdio_backend(builtin_result)
        installed = _stdio_backend(StdioMCPProbeResult(success=True, message="other"))
        disabled = _stdio_backend(enabled=False)
        not_entitled = _stdio_backend()
        server = StdioMCPServer(
            workspace_id=uuid.uuid4(),
            mcp_integration_id=uuid.uuid4(),
            name="test-stdio-server",
            command="python",
        )

        async def can_use(
            session: object,
            organization_id: object,
            backend_id: str,
            *,
            entity_type: object,
        ) -> bool:
            del session, organization_id, entity_type
            return backend_id != "not_entitled"

        with (
            patch(
                "tracecat.agent.executor.activity.get_agent_backends",
                return_value={
                    "oss": builtin,
                    "installed": installed,
                    "disabled": disabled,
                    "not_entitled": not_entitled,
                },
            ),
            patch("tracecat.agent.executor.activity.can_use_backend", can_use),
        ):
            result = await _resolve_and_probe_stdio_config(
                preset_svc=preset_svc,
                integrations_svc=integrations_svc,
                server=server,
                stdio_env=None,
            )

        # The built-in backend's tool list is the one saved.
        assert result == builtin_result
        installed.register_stdio_mcp_server.assert_awaited_once_with(server, None)
        disabled.register_stdio_mcp_server.assert_not_awaited()
        not_entitled.register_stdio_mcp_server.assert_not_awaited()

    @pytest.mark.anyio
    async def test_probe_fails_when_any_backend_fails(
        self,
        mock_role: Role,
    ) -> None:
        """A server one usable backend cannot run does not verify."""
        integrations_svc = MagicMock()
        integrations_svc.validate_stdio_server_config.return_value = None
        preset_svc = MagicMock()
        preset_svc.role = mock_role
        failure = StdioMCPProbeResult(
            success=False, message="Failed to install", error="boom"
        )

        with (
            patch(
                "tracecat.agent.executor.activity.get_agent_backends",
                return_value={
                    "oss": _stdio_backend(
                        StdioMCPProbeResult(success=True, message="ok")
                    ),
                    "installed": _stdio_backend(failure),
                },
            ),
            patch(
                "tracecat.agent.executor.activity.can_use_backend",
                AsyncMock(return_value=True),
            ),
        ):
            result = await _resolve_and_probe_stdio_config(
                preset_svc=preset_svc,
                integrations_svc=integrations_svc,
                server=StdioMCPServer(
                    workspace_id=uuid.uuid4(),
                    mcp_integration_id=uuid.uuid4(),
                    name="test-stdio-server",
                    command="python",
                ),
                stdio_env=None,
            )

        assert result == failure

    @pytest.mark.anyio
    @pytest.mark.parametrize("fails_by", ["result", "success", "exception"])
    async def test_probe_redacts_env_from_backend_diagnostics(
        self,
        mock_role: Role,
        fails_by: str,
    ) -> None:
        """A backend's diagnostics never carry the resolved env."""
        integrations_svc = MagicMock()
        integrations_svc.validate_stdio_server_config.return_value = None
        preset_svc = MagicMock()
        preset_svc.role = mock_role
        stdio_env = {"API_TOKEN": "super-secret-value"}
        preset_svc.resolve_stdio_env = AsyncMock(return_value=stdio_env)
        leaked = "server rejected token super-secret-value"
        if fails_by in ("result", "success"):
            backend = _stdio_backend(
                StdioMCPProbeResult(
                    success=fails_by == "success", message=leaked, error=leaked
                )
            )
        else:
            backend = _stdio_backend(error=RuntimeError(leaked))

        with patch(
            "tracecat.agent.executor.activity.get_agent_backends",
            return_value={"oss": backend},
        ):
            result = await _resolve_and_probe_stdio_config(
                preset_svc=preset_svc,
                integrations_svc=integrations_svc,
                server=StdioMCPServer(
                    workspace_id=uuid.uuid4(),
                    mcp_integration_id=uuid.uuid4(),
                    name="test-stdio-server",
                    command="python",
                ),
                stdio_env=stdio_env,
            )

        assert result.success is (fails_by == "success")
        assert "super-secret-value" not in result.model_dump_json()
        assert result.error is not None and "[redacted]" in result.error

    @pytest.mark.anyio
    async def test_default_backend_uses_verification_timeout(self) -> None:
        """The built-in backend passes the verification timeout to the probe."""
        expected = StdioMCPProbeResult(
            success=True,
            message="Connected successfully — 0 tools available",
        )
        server = StdioMCPServer(
            workspace_id=uuid.uuid4(),
            mcp_integration_id=uuid.uuid4(),
            name="test-stdio-server",
            command="python",
            args=("-m", "example"),
        )

        with patch(
            "tracecat.agent.backends.default.probe_stdio_mcp_tools_in_sandbox",
            new_callable=AsyncMock,
            return_value=expected,
        ) as probe_stdio:
            result = await DefaultBackend().register_stdio_mcp_server(server, None)

        assert result is expected
        probe_stdio.assert_awaited_once_with(
            command="python",
            args=["-m", "example"],
            env=None,
            timeout=MCP_STDIO_PROBE_TIMEOUT_CAP,
        )

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("resolve_error", "expected_error"),
        [
            (
                TracecatValidationError("invalid template references super-secret"),
                "invalid template references [redacted]",
            ),
            (
                ValueError("bad expression references super-secret"),
                "bad expression references [redacted]",
            ),
        ],
    )
    async def test_stdio_env_domain_error_returns_failed_probe_result(
        self,
        mock_role: Role,
        resolve_error: Exception,
        expected_error: str,
    ) -> None:
        mcp_integration_id = uuid.uuid4()
        integration = self._stdio_integration(mcp_integration_id)
        stdio_env = {"API_TOKEN": "super-secret"}
        preset_svc = SimpleNamespace(
            session=object(),
            role=mock_role,
            resolve_stdio_env=AsyncMock(side_effect=resolve_error),
        )

        class FakeIntegrationService:
            def __init__(self, session: object, *, role: Role) -> None:
                del session, role

            async def get_mcp_integration(
                self, *, mcp_integration_id: uuid.UUID
            ) -> SimpleNamespace:
                assert mcp_integration_id == integration.id
                return integration

            def decrypt_stdio_env(
                self, mcp_integration: SimpleNamespace
            ) -> dict[str, str]:
                assert mcp_integration is integration
                return stdio_env

            def validate_stdio_server_config(
                self,
                *,
                command: str | None,
                args: list[str] | None,
                env: dict[str, str] | None,
            ) -> None:
                del command, args, env

        with (
            patch("tracecat.agent.executor.activity.activity") as mock_activity,
            patch(
                "tracecat.agent.executor.activity.AgentPresetService.with_session",
                lambda *_, **__: _AsyncContext(preset_svc),
            ),
            patch(
                "tracecat.agent.executor.activity.IntegrationService",
                FakeIntegrationService,
            ),
            patch(
                "tracecat.agent.executor.activity.get_agent_backends"
            ) as get_backends,
        ):
            mock_activity.heartbeat = MagicMock()

            result = await probe_stdio_mcp_connection_activity(
                _stdio_probe_input(mcp_integration_id, mock_role)
            )

        assert result.success is False
        assert (
            result.message == "MCP integration stdio environment could not be resolved"
        )
        assert result.error == expected_error
        preset_svc.resolve_stdio_env.assert_awaited_once_with(
            stdio_env=stdio_env,
            mcp_integration_id=integration.id,
            mcp_integration_slug=integration.slug,
        )
        get_backends.assert_not_called()

    @pytest.mark.anyio
    async def test_stdio_env_unexpected_error_propagates(
        self,
        mock_role: Role,
    ) -> None:
        mcp_integration_id = uuid.uuid4()
        integration = self._stdio_integration(mcp_integration_id)
        stdio_env = {"API_TOKEN": "super-secret"}
        unexpected_error = RuntimeError("secret store unavailable")
        preset_svc = SimpleNamespace(
            session=object(),
            role=mock_role,
            resolve_stdio_env=AsyncMock(side_effect=unexpected_error),
        )

        class FakeIntegrationService:
            def __init__(self, session: object, *, role: Role) -> None:
                del session, role

            async def get_mcp_integration(
                self, *, mcp_integration_id: uuid.UUID
            ) -> SimpleNamespace:
                assert mcp_integration_id == integration.id
                return integration

            def decrypt_stdio_env(
                self, mcp_integration: SimpleNamespace
            ) -> dict[str, str]:
                assert mcp_integration is integration
                return stdio_env

            def validate_stdio_server_config(
                self,
                *,
                command: str | None,
                args: list[str] | None,
                env: dict[str, str] | None,
            ) -> None:
                del command, args, env

        with (
            patch("tracecat.agent.executor.activity.activity") as mock_activity,
            patch(
                "tracecat.agent.executor.activity.AgentPresetService.with_session",
                lambda *_, **__: _AsyncContext(preset_svc),
            ),
            patch(
                "tracecat.agent.executor.activity.IntegrationService",
                FakeIntegrationService,
            ),
            patch(
                "tracecat.agent.executor.activity.get_agent_backends"
            ) as get_backends,
        ):
            mock_activity.heartbeat = MagicMock()

            with pytest.raises(RuntimeError) as exc_info:
                await probe_stdio_mcp_connection_activity(
                    _stdio_probe_input(mcp_integration_id, mock_role)
                )

        assert exc_info.value is unexpected_error
        preset_svc.resolve_stdio_env.assert_awaited_once_with(
            stdio_env=stdio_env,
            mcp_integration_id=integration.id,
            mcp_integration_slug=integration.slug,
        )
        get_backends.assert_not_called()

    @pytest.mark.anyio
    async def test_persist_activity_persists_merged_tools(
        self,
        mock_role: Role,
    ) -> None:
        mcp_integration_id = uuid.uuid4()
        discovered_tools = [
            MCPToolSummary(name="search", description="New search"),
            MCPToolSummary(name="create", description="Create issue"),
        ]
        persisted_tools = [
            MCPToolSummary(
                name="search",
                description="New search",
                enabled=False,
                requires_approval=True,
            ),
            MCPToolSummary(name="create", description="Create issue"),
        ]

        class FakeIntegrationService:
            def __init__(self) -> None:
                self.persist_mcp_integration_tools = AsyncMock(
                    return_value=persisted_tools
                )

        fake_svc = FakeIntegrationService()

        with (
            patch("tracecat.agent.mcp.activities.activity") as mock_activity,
            patch(
                "tracecat.agent.mcp.activities.IntegrationService.with_session",
                lambda *_, **__: _AsyncContext(fake_svc),
            ),
        ):
            mock_activity.heartbeat = MagicMock()
            result = await persist_stdio_mcp_connection_activity(
                StdioMCPPersistInput(
                    mcp_integration_id=mcp_integration_id,
                    role=mock_role,
                    tools=discovered_tools,
                )
            )

        assert result.success is True
        assert result.message == "Connected successfully — 2 tools available"
        assert result.tools == persisted_tools
        fake_svc.persist_mcp_integration_tools.assert_awaited_once_with(
            mcp_integration_id=mcp_integration_id,
            discovered_tools=discovered_tools,
        )

    @pytest.mark.anyio
    async def test_persist_activity_reports_deleted_integration(
        self,
        mock_role: Role,
    ) -> None:
        class FakeIntegrationService:
            def __init__(self) -> None:
                self.persist_mcp_integration_tools = AsyncMock(
                    side_effect=TracecatNotFoundError("MCP integration not found")
                )

        fake_svc = FakeIntegrationService()

        with (
            patch("tracecat.agent.mcp.activities.activity") as mock_activity,
            patch(
                "tracecat.agent.mcp.activities.IntegrationService.with_session",
                lambda *_, **__: _AsyncContext(fake_svc),
            ),
        ):
            mock_activity.heartbeat = MagicMock()
            result = await persist_stdio_mcp_connection_activity(
                StdioMCPPersistInput(
                    mcp_integration_id=uuid.uuid4(),
                    role=mock_role,
                    tools=[MCPToolSummary(name="search")],
                )
            )

        assert result.success is False
        assert result.message == "MCP integration probe result could not be persisted"


class TestWorkflowOwnedUserRetriesProtocol:
    """Dual-protocol executor tests for X1 workflow-owned user retries."""

    @staticmethod
    def _x1_input(
        mock_run_action_input: RunActionInput,
        *,
        max_attempts: int = 3,
        user_attempt: int | None = 2,
    ) -> RunActionInput:
        task = mock_run_action_input.task.model_copy(
            update={"retry_policy": ActionRetryPolicy(max_attempts=max_attempts)}
        )
        return mock_run_action_input.model_copy(
            update={
                "task": task,
                "workflow_owned_user_retries": True,
                "user_attempt": user_attempt,
            }
        )

    @pytest.mark.anyio
    async def test_retryable_user_error_raises_non_retryable_with_marker_and_logical_attempt(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
    ) -> None:
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=5,
            task_queue="shared-action-queue",
            workflow_id="wf_1/exec_1",
            activity_id="act-1",
            start_to_close_timeout=None,
            schedule_to_close_timeout=None,
        )
        activity_mocks.dispatch.side_effect = ExecutionError(
            info=_error_info("Upstream 502")
        )

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                self._x1_input(mock_run_action_input, max_attempts=3, user_attempt=2),
                mock_role,
            )

        app_err = exc_info.value
        assert app_err.non_retryable is True
        assert app_err.next_retry_delay is None
        classification = extract_error_classification(app_err)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.USER
        assert classification.retry_disposition is RetryDisposition.RETRYABLE
        marker = extract_workflow_user_retry_marker(app_err)
        assert marker is not None
        assert marker.retry_delay_seconds is None
        transport = parse_classified_action_error_payload(app_err.details[0])
        assert isinstance(transport, ActionErrorTransportDetail)
        assert transport.diagnostic is not None
        assert transport.diagnostic.attempt == 2

    @pytest.mark.anyio
    async def test_retryable_user_error_forwards_requested_delay_in_marker(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
    ) -> None:
        activity_mocks.dispatch.side_effect = ApplicationError(
            "Retry after rate limit",
            type=UserError.ERROR_TYPE,
            non_retryable=False,
            next_retry_delay=timedelta(seconds=7.5),
        )

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                self._x1_input(mock_run_action_input, max_attempts=3, user_attempt=1),
                mock_role,
            )

        app_err = exc_info.value
        assert app_err.non_retryable is True
        assert app_err.next_retry_delay is None
        marker = extract_workflow_user_retry_marker(app_err)
        assert marker is not None
        assert marker.retry_delay_seconds == 7.5

    @pytest.mark.anyio
    async def test_unlimited_user_retries_uses_plain_temporal_retry_without_marker(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
    ) -> None:
        """Fable's amendment: max_attempts == 0 delegates retries to Temporal."""
        activity_mocks.dispatch.side_effect = ExecutionError(
            info=_error_info("Retry forever")
        )

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                self._x1_input(mock_run_action_input, max_attempts=0, user_attempt=1),
                mock_role,
            )

        app_err = exc_info.value
        assert app_err.non_retryable is False
        assert extract_workflow_user_retry_marker(app_err) is None

    @pytest.mark.anyio
    async def test_pure_platform_retryable_error_uses_temporal_retry_without_marker(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
    ) -> None:
        activity_mocks.dispatch.side_effect = SandboxInfrastructureError(
            "sandbox cgroup unavailable"
        )

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                self._x1_input(mock_run_action_input, max_attempts=3, user_attempt=1),
                mock_role,
            )

        app_err = exc_info.value
        assert app_err.non_retryable is False
        assert extract_workflow_user_retry_marker(app_err) is None
        classification = extract_error_classification(app_err)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert classification.retry_disposition is RetryDisposition.RETRYABLE

    @pytest.mark.anyio
    async def test_mixed_retryable_for_each_charges_user_budget_with_platform_owner(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
    ) -> None:
        platform_err = ExecutionError(
            info=_error_info("sandbox crashed", loop_iteration=0),
            classification=RuntimeErrorClassification.platform(
                kind=RuntimeErrorKind.EXECUTOR_SANDBOX_INFRASTRUCTURE_FAILED,
                message="Tracecat could not run the action sandbox",
                retry_disposition=RetryDisposition.RETRYABLE,
            ),
        )
        user_err = ExecutionError(info=_error_info("bad api status", loop_iteration=1))
        activity_mocks.dispatch.side_effect = LoopExecutionError(
            [platform_err, user_err]
        )

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                self._x1_input(mock_run_action_input, max_attempts=3, user_attempt=2),
                mock_role,
            )

        app_err = exc_info.value
        assert app_err.non_retryable is True
        classification = extract_error_classification(app_err)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert classification.retry_disposition is RetryDisposition.RETRYABLE
        assert extract_workflow_user_retry_marker(app_err) is not None

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "error_factory",
        [
            pytest.param(
                lambda: EntitlementRequired("entitlement"),
                id="entitlement-required",
            ),
            pytest.param(
                lambda: SandboxWorkloadError(
                    "oom", error_code=SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED
                ),
                id="sandbox-resource-limit",
            ),
            pytest.param(
                lambda: ApplicationError("unclassified", type="CustomPlatformError"),
                id="unclassified-platform-application-error",
            ),
        ],
    )
    async def test_non_retryable_and_unclassified_platform_errors_fail_fast_without_marker(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        error_factory: Callable[[], Exception],
    ) -> None:
        activity_mocks.dispatch.side_effect = error_factory()

        with pytest.raises(ApplicationError) as exc_info:
            await ExecutorActivities.execute_action_activity(
                self._x1_input(mock_run_action_input, max_attempts=3, user_attempt=1),
                mock_role,
            )

        app_err = exc_info.value
        assert app_err.non_retryable is True
        assert extract_workflow_user_retry_marker(app_err) is None

    @pytest.mark.anyio
    async def test_high_platform_attempt_milestone_emits_counter(
        self,
        mock_run_action_input: RunActionInput,
        mock_role: Role,
        activity_mocks: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[reader])
        counter = provider.get_meter("test.executor").create_counter(
            "executor.actions.high_platform_attempts"
        )
        monkeypatch.setattr(executor_activities, "_HIGH_PLATFORM_ATTEMPTS", counter)
        activity_mocks.activity.info.return_value = MagicMock(
            attempt=10,
            task_queue="shared-action-queue",
            workflow_id="wf_1/exec_1",
            activity_id="act-1",
            start_to_close_timeout=None,
            schedule_to_close_timeout=None,
        )
        activity_mocks.dispatch.return_value = {"ok": True}

        await ExecutorActivities.execute_action_activity(
            self._x1_input(mock_run_action_input, max_attempts=3, user_attempt=1),
            mock_role,
        )

        metrics_data = reader.get_metrics_data()
        assert metrics_data is not None
        points = [
            point
            for resource_metrics in metrics_data.resource_metrics
            for scope_metrics in resource_metrics.scope_metrics
            for metric in scope_metrics.metrics
            if metric.name == "executor.actions.high_platform_attempts"
            for point in metric.data.data_points
            if isinstance(point, NumberDataPoint)
        ]
        assert len(points) == 1
        assert points[0].value == 1
        assert (points[0].attributes or {}).get("milestone") == "10"
