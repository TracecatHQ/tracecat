from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from tracecat.agent.executor.activity import (
    probe_stdio_mcp_connection_activity,
    run_agent_activity,
)
from tracecat.agent.executor_worker import (
    get_activities as get_agent_executor_activities,
)
from tracecat.agent.mcp.activities import persist_stdio_mcp_connection_activity
from tracecat.agent.preset.activities import (
    prepare_agent_run_activity,
    resolve_agent_config_activity,
    resolve_agent_preset_config_activity,
    resolve_agent_preset_version_ref_activity,
)
from tracecat.agent.usage import partitions as usage_partitions
from tracecat.agent.worker import get_activities as get_agent_worker_activities
from tracecat.cases.durations import move as case_duration_move
from tracecat.cases.triggers import dispatcher as case_trigger_dispatcher
from tracecat.cases.triggers.dispatcher import CaseTriggerDispatcher
from tracecat.dsl.init_activities import resolve_run_limits_activity
from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
from tracecat.dsl.worker import get_activities as get_dsl_worker_activities
from tracecat.notifications import dispatcher as notification_dispatcher
from tracecat.notifications.activities import enqueue_notification_activity
from tracecat.notifications.dispatcher import NotificationDispatcher
from tracecat.search import indexing_schedule
from tracecat.search.indexing_workflow import SearchIndexDispatcher
from tracecat.tables import row_change_partitions
from tracecat.triggers import dispatcher as trigger_event_dispatcher
from tracecat.triggers import receipt_retention
from tracecat.triggers.dispatcher import TriggerEventDispatcher
from tracecat.triggers.receipt_retention import TriggerEmissionReceiptRetentionWorkflow


@pytest.fixture(autouse=True)
def worker_ready_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tracecat.executor.startup.WORKER_READY_FILE", tmp_path / "ready"
    )


@pytest.fixture(scope="session")
def minio_server() -> Iterator[None]:
    yield


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    yield


def _activity_name(activity: object) -> str:
    return getattr(activity, "__temporal_activity_definition").name


def _activity_names(activities: Sequence[object]) -> set[str]:
    return {_activity_name(activity) for activity in activities}


def test_dsl_worker_registers_preset_version_resolution_activity() -> None:
    names = _activity_names(get_dsl_worker_activities())
    assert _activity_name(resolve_agent_preset_version_ref_activity) in names
    assert _activity_name(resolve_run_limits_activity) in names
    # Workflow code queues notifications through this activity.
    assert _activity_name(enqueue_notification_activity) in names
    # Semantic-search indexing runs on the background worker instead.
    assert not {"discover_search_collections", "index_search_collection"} & names


@pytest.mark.anyio
async def test_background_worker_runs_search_and_trigger_dispatchers_on_background_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.background import worker

    shutdown_event = asyncio.Event()
    started: set[str] = set()

    def _started(name: str) -> None:
        started.add(name)
        if started == {
            "search",
            "case_triggers",
            "trigger_events",
            "notifications",
            "partitions",
            "usage_partitions",
            "receipt_retention",
        }:
            shutdown_event.set()

    schedule = AsyncMock(side_effect=lambda *_: _started("search"))
    monkeypatch.setattr(indexing_schedule, "ensure_search_schedule", schedule)
    dispatcher = AsyncMock(side_effect=lambda *_: _started("case_triggers"))
    monkeypatch.setattr(
        case_trigger_dispatcher, "ensure_case_trigger_dispatcher", dispatcher
    )
    event_dispatcher = AsyncMock(side_effect=lambda *_: _started("trigger_events"))
    monkeypatch.setattr(
        trigger_event_dispatcher,
        "ensure_trigger_event_dispatcher",
        event_dispatcher,
    )
    notifications = AsyncMock(side_effect=lambda *_: _started("notifications"))
    monkeypatch.setattr(
        notification_dispatcher, "ensure_notification_dispatcher", notifications
    )
    # Partition maintenance is a plain task, not a Temporal workflow.
    partitions = AsyncMock(side_effect=lambda *_: _started("partitions"))
    monkeypatch.setattr(row_change_partitions, "run_partition_maintenance", partitions)
    # The one-off duration move is a workflow started once; don't run it here.
    monkeypatch.setattr(
        case_duration_move, "start_move_unless_done", AsyncMock(return_value=False)
    )
    usage_partition_maintenance = AsyncMock(
        side_effect=lambda *_: _started("usage_partitions")
    )
    monkeypatch.setattr(
        usage_partitions, "run_partition_maintenance", usage_partition_maintenance
    )
    receipt_retention_schedule = AsyncMock(
        side_effect=lambda *_: _started("receipt_retention")
    )
    monkeypatch.setattr(
        receipt_retention.config,
        "TRACECAT__TRIGGER_EMISSION_RECEIPT_RETENTION_ENABLED",
        True,
    )
    monkeypatch.setattr(
        receipt_retention,
        "ensure_trigger_receipt_retention_schedule",
        receipt_retention_schedule,
    )
    captured: dict[str, object] = {}

    class _FakeWorker:
        def __init__(self, client: object, **kwargs: object) -> None:
            del client
            captured.update(kwargs)

        async def __aenter__(self) -> _FakeWorker:
            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            del exc_type, exc, tb

    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.setattr(worker.config, "TRACECAT__BACKGROUND_QUEUE", "test-bg-queue")
    monkeypatch.setattr(worker, "get_temporal_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(worker, "Worker", _FakeWorker)
    monkeypatch.setattr(worker, "close_storage_client_cache", AsyncMock())

    await asyncio.wait_for(worker.main(shutdown_event=shutdown_event), 2)

    schedule.assert_awaited_once()
    assert schedule.await_args is not None
    assert schedule.await_args.args[1] == "test-bg-queue"
    assert captured["task_queue"] == "test-bg-queue"
    dispatcher.assert_awaited_once()
    assert dispatcher.await_args is not None
    assert dispatcher.await_args.args[1] == "test-bg-queue"
    event_dispatcher.assert_awaited_once()
    assert event_dispatcher.await_args is not None
    assert event_dispatcher.await_args.args[1] == "test-bg-queue"
    notifications.assert_awaited_once()
    assert notifications.await_args is not None
    assert notifications.await_args.args[1] == "test-bg-queue"
    partitions.assert_awaited_once()
    usage_partition_maintenance.assert_awaited_once()
    receipt_retention_schedule.assert_awaited_once()
    assert receipt_retention_schedule.await_args is not None
    assert receipt_retention_schedule.await_args.args[1] == "test-bg-queue"
    workflows = cast(Sequence[type], captured["workflows"])
    assert SearchIndexDispatcher in workflows
    assert CaseTriggerDispatcher in workflows
    assert TriggerEventDispatcher in workflows
    assert TriggerEmissionReceiptRetentionWorkflow in workflows
    assert NotificationDispatcher in workflows
    assert {
        "discover_search_collections",
        "index_search_collection",
        "wait_for_case_trigger_outbox",
        "dispatch_case_trigger_outbox_batch",
        "wait_for_trigger_events",
        "dispatch_trigger_event_batch",
        "prune_trigger_emission_receipts_activity",
        "wait_for_notification_outbox",
        "dispatch_notification_outbox_batch",
    } <= _activity_names(cast(Sequence[object], captured["activities"]))


def test_agent_worker_registers_preset_resolution_activities() -> None:
    names = _activity_names(get_agent_worker_activities())
    assert _activity_name(prepare_agent_run_activity) in names
    assert _activity_name(resolve_agent_config_activity) in names
    assert _activity_name(resolve_agent_preset_config_activity) in names
    assert _activity_name(resolve_agent_preset_version_ref_activity) in names
    assert _activity_name(persist_stdio_mcp_connection_activity) in names


def test_agent_executor_worker_registers_runtime_execution_activities() -> None:
    names = _activity_names(get_agent_executor_activities())
    assert names == {
        _activity_name(run_agent_activity),
        _activity_name(probe_stdio_mcp_connection_activity),
    }


@pytest.mark.anyio
async def test_agent_worker_initializes_tracing_before_temporal_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.agent import worker

    events: list[str] = []

    def initialize_tracing(service_name: str) -> None:
        assert service_name == "tracecat-agent-worker"
        events.append("initialize_tracing")

    async def get_temporal_client() -> None:
        events.append("get_temporal_client")
        raise RuntimeError("synthetic startup failure")

    async def close_storage_cache() -> None:
        events.append("close_storage_cache")

    def shutdown_tracing() -> None:
        events.append("shutdown_tracing")

    monkeypatch.setattr(worker, "initialize_platform_tracing", initialize_tracing)
    monkeypatch.setattr(worker, "get_temporal_client", get_temporal_client)
    monkeypatch.setattr(worker, "close_storage_client_cache", close_storage_cache)
    monkeypatch.setattr(worker, "shutdown_platform_tracing", shutdown_tracing)

    with pytest.raises(RuntimeError, match="synthetic startup failure"):
        await worker.main()

    assert events == [
        "initialize_tracing",
        "get_temporal_client",
        "close_storage_cache",
        "shutdown_tracing",
    ]


@pytest.mark.anyio
async def test_agent_executor_initializes_tracing_before_runtime_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.agent import executor_worker

    events: list[str] = []

    def initialize_tracing(service_name: str) -> None:
        assert service_name == "tracecat-agent-executor"
        events.append("initialize_tracing")

    async def start_runtime_services() -> None:
        events.append("start_runtime_services")
        raise RuntimeError("synthetic startup failure")

    async def close_storage_cache() -> None:
        events.append("close_storage_cache")

    async def stop_runtime_services() -> None:
        events.append("stop_runtime_services")

    def shutdown_tracing() -> None:
        events.append("shutdown_tracing")

    monkeypatch.setattr(
        executor_worker, "initialize_platform_tracing", initialize_tracing
    )
    monkeypatch.setattr(
        executor_worker,
        "initialize_worker_sentry_from_environment",
        lambda: events.append("initialize_sentry"),
    )
    monkeypatch.setattr(
        executor_worker, "_start_runtime_services", start_runtime_services
    )
    monkeypatch.setattr(
        executor_worker, "close_storage_client_cache", close_storage_cache
    )
    monkeypatch.setattr(
        executor_worker, "_stop_runtime_services", stop_runtime_services
    )
    monkeypatch.setattr(executor_worker, "shutdown_platform_tracing", shutdown_tracing)

    with pytest.raises(RuntimeError, match="synthetic startup failure"):
        await executor_worker.main()

    assert events == [
        "initialize_tracing",
        "initialize_sentry",
        "start_runtime_services",
        "close_storage_cache",
        "stop_runtime_services",
        "shutdown_tracing",
    ]


@pytest.mark.anyio
async def test_executor_worker_continues_after_registry_cache_warmup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.executor import worker

    shutdown_event = asyncio.Event()
    warmup = AsyncMock(side_effect=OSError("transient cache failure"))
    action_runner = Mock()
    action_runner.registry_artifacts.ensure_swept = warmup
    action_gateway = Mock()
    action_gateway.start = AsyncMock()
    action_gateway.stop = AsyncMock()
    initialize_backend = AsyncMock()
    shutdown_backend = AsyncMock()
    close_storage_cache = AsyncMock()
    get_temporal_client = AsyncMock(return_value=object())
    warning = Mock()
    captured_interceptors: Sequence[object] = ()

    class _FakeWorker:
        def __init__(self, *args: object, **kwargs: object) -> None:
            nonlocal captured_interceptors
            del args
            captured_interceptors = cast(Sequence[object], kwargs["interceptors"])

        async def __aenter__(self) -> _FakeWorker:
            shutdown_event.set()
            return self

        async def __aexit__(
            self,
            exc_type: object,
            exc: object,
            tb: object,
        ) -> None:
            del exc_type, exc, tb

    monkeypatch.setattr(worker, "ActionGateway", lambda: action_gateway)
    monkeypatch.setattr(worker, "get_action_runner", lambda: action_runner)
    monkeypatch.setattr(worker, "initialize_executor_backend", initialize_backend)
    monkeypatch.setattr(worker, "shutdown_executor_backend", shutdown_backend)
    monkeypatch.setattr(worker, "close_storage_client_cache", close_storage_cache)
    monkeypatch.setattr(worker, "get_temporal_client", get_temporal_client)
    monkeypatch.setattr(worker, "Worker", _FakeWorker)
    monkeypatch.setattr(worker, "new_sandbox_runner", lambda: object())
    monkeypatch.setattr(worker.logger, "warning", warning)

    await worker.main(shutdown_event=shutdown_event)

    warmup.assert_awaited_once()
    initialize_backend.assert_awaited_once()
    get_temporal_client.assert_awaited_once()
    assert len(captured_interceptors) == 1
    assert isinstance(captured_interceptors[0], RuntimeErrorAttributionInterceptor)
    warning.assert_called_once_with(
        "Registry artifact cache warmup failed; continuing worker startup",
        error="transient cache failure",
    )
    shutdown_backend.assert_awaited_once()
    close_storage_cache.assert_awaited_once()
    action_gateway.stop.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("max_cached_workflows", [None, 200, 0])
async def test_dsl_worker_treats_empty_concurrency_env_vars_as_defaults(
    monkeypatch: pytest.MonkeyPatch, max_cached_workflows: int | None
) -> None:
    from tracecat import config
    from tracecat.dsl import worker

    # Pin the setting: the default case must not read the developer's env.
    expected_cache = 1000 if max_cached_workflows is None else max_cached_workflows
    monkeypatch.setattr(config, "TEMPORAL__MAX_CACHED_WORKFLOWS", expected_cache)

    shutdown_event = asyncio.Event()
    captured: dict[str, object] = {}

    class _FakeWorker:
        def __init__(
            self,
            client: object,
            *,
            task_queue: str,
            activities: Sequence[object],
            workflows: Sequence[type],
            workflow_runner: object,
            interceptors: Sequence[object],
            disable_eager_activity_execution: bool,
            activity_executor: ThreadPoolExecutor,
            max_concurrent_activities: int,
            max_concurrent_workflow_tasks: int,
            max_cached_workflows: int,
            graceful_shutdown_timeout: timedelta,
        ) -> None:
            del (
                client,
                activities,
                workflows,
                workflow_runner,
                disable_eager_activity_execution,
            )
            captured["interceptor_types"] = tuple(
                type(interceptor).__name__ for interceptor in interceptors
            )
            captured["task_queue"] = task_queue
            captured["threadpool_max_workers"] = activity_executor._max_workers
            captured["max_concurrent_activities"] = max_concurrent_activities
            captured["max_concurrent_workflow_tasks"] = max_concurrent_workflow_tasks
            captured["max_cached_workflows"] = max_cached_workflows
            captured["graceful_shutdown_timeout"] = graceful_shutdown_timeout

        async def __aenter__(self) -> _FakeWorker:
            shutdown_event.set()
            return self

        async def __aexit__(
            self,
            exc_type: object,
            exc: object,
            tb: object,
        ) -> None:
            del exc_type, exc, tb

    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.setenv("TEMPORAL__THREADPOOL_MAX_WORKERS", "")
    monkeypatch.setenv("TEMPORAL__MAX_CONCURRENT_ACTIVITIES", "")
    monkeypatch.setenv("TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS", "")
    monkeypatch.setenv("TEMPORAL__CLUSTER_QUEUE", "test-dsl-queue")
    monkeypatch.setattr(worker, "get_temporal_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(worker, "get_activities", lambda: [])
    monkeypatch.setattr(worker, "Worker", _FakeWorker)
    monkeypatch.setattr(worker, "new_sandbox_runner", lambda: object())
    monkeypatch.setattr(worker, "close_storage_client_cache", AsyncMock())

    await asyncio.wait_for(worker.main(shutdown_event=shutdown_event), 2)

    assert captured == {
        "task_queue": "test-dsl-queue",
        "threadpool_max_workers": 100,
        "max_concurrent_activities": 100,
        "max_concurrent_workflow_tasks": 100,
        # Unset keeps the Temporal SDK default; 0 disables the cache.
        "max_cached_workflows": expected_cache,
        "graceful_shutdown_timeout": timedelta(seconds=30),
        "interceptor_types": ("RuntimeErrorAttributionInterceptor",),
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tasks_env", "expected_workflow_tasks", "cache_env", "expected_cache"),
    [
        (None, None, None, 200),
        ("", None, "", 200),
        ("8", 8, "50", 50),
        ("1", 1, "0", 0),
    ],
    ids=["unset", "empty", "explicit", "one_task_without_cache"],
)
async def test_agent_worker_registers_interceptor_and_workflow_limits(
    monkeypatch: pytest.MonkeyPatch,
    tasks_env: str | None,
    expected_workflow_tasks: int | None,
    cache_env: str | None,
    expected_cache: int,
) -> None:
    from tracecat.agent import worker

    captured: dict[str, object] = {}
    shutdown_event = asyncio.Event()

    class _FakeWorker:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args
            captured.update(kwargs)

        async def __aenter__(self) -> _FakeWorker:
            shutdown_event.set()
            return self

        async def __aexit__(
            self,
            exc_type: object,
            exc: object,
            tb: object,
        ) -> None:
            del exc_type, exc, tb

    for name, value in (
        ("TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS", tasks_env),
        ("TEMPORAL__MAX_CACHED_WORKFLOWS", cache_env),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.setattr(worker, "get_temporal_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(worker, "get_activities", lambda: [])
    monkeypatch.setattr(worker, "Worker", _FakeWorker)
    monkeypatch.setattr(worker, "new_sandbox_runner", lambda: object())
    monkeypatch.setattr(worker, "close_storage_client_cache", AsyncMock())

    await worker.main(shutdown_event=shutdown_event)

    interceptors = cast(Sequence[object], captured["interceptors"])
    assert len(interceptors) == 1
    assert isinstance(interceptors[0], RuntimeErrorAttributionInterceptor)
    assert captured["max_concurrent_workflow_tasks"] == expected_workflow_tasks
    assert captured["max_cached_workflows"] == expected_cache


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("env_var", "value", "message"),
    [
        (
            "TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS",
            "1",
            "TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS must be at least 2",
        ),
        (
            "TEMPORAL__MAX_CACHED_WORKFLOWS",
            "-1",
            "TEMPORAL__MAX_CACHED_WORKFLOWS must be at least 0",
        ),
    ],
    ids=["single_workflow_task_slot", "negative_cache"],
)
async def test_agent_worker_rejects_invalid_workflow_limits(
    monkeypatch: pytest.MonkeyPatch, env_var: str, value: str, message: str
) -> None:
    from tracecat.agent import worker

    temporal_worker = Mock()
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.delenv("TEMPORAL__MAX_CACHED_WORKFLOWS", raising=False)
    monkeypatch.setenv(env_var, value)
    monkeypatch.setattr(worker, "get_temporal_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(worker, "get_activities", lambda: [])
    monkeypatch.setattr(worker, "Worker", temporal_worker)

    with pytest.raises(ValueError, match=message):
        await worker.main(shutdown_event=asyncio.Event())

    temporal_worker.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("env_var", "value", "message"),
    [
        (
            "TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS",
            "1",
            "TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS must be at least 2",
        ),
        (
            "TEMPORAL__MAX_CONCURRENT_ACTIVITIES",
            "0",
            "TEMPORAL__MAX_CONCURRENT_ACTIVITIES must be at least 1",
        ),
    ],
    ids=["single_workflow_task_slot", "zero_activity_slots"],
)
async def test_dsl_worker_rejects_invalid_slot_counts(
    monkeypatch: pytest.MonkeyPatch, env_var: str, value: str, message: str
) -> None:
    from tracecat import config
    from tracecat.dsl import worker

    temporal_worker = Mock()
    monkeypatch.setattr(config, "TEMPORAL__MAX_CACHED_WORKFLOWS", 1000)
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.setenv(env_var, value)
    monkeypatch.setattr(worker, "get_temporal_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(worker, "get_activities", lambda: [])
    monkeypatch.setattr(worker, "Worker", temporal_worker)

    with pytest.raises(ValueError, match=message):
        await worker.main(shutdown_event=asyncio.Event())

    temporal_worker.assert_not_called()


@pytest.mark.anyio
async def test_dsl_worker_allows_one_workflow_task_without_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two-task minimum applies only while workflow caching is on."""
    from tracecat import config
    from tracecat.dsl import worker

    shutdown_event = asyncio.Event()
    captured: dict[str, int] = {}

    class _FakeWorker:
        def __init__(
            self,
            *_args: object,
            max_concurrent_workflow_tasks: int,
            max_cached_workflows: int,
            **_kwargs: object,
        ) -> None:
            captured["max_concurrent_workflow_tasks"] = max_concurrent_workflow_tasks
            captured["max_cached_workflows"] = max_cached_workflows

        async def __aenter__(self) -> _FakeWorker:
            shutdown_event.set()
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr(config, "TEMPORAL__MAX_CACHED_WORKFLOWS", 0)
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.setenv("TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS", "1")
    monkeypatch.setattr(worker, "get_temporal_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(worker, "get_activities", lambda: [])
    monkeypatch.setattr(worker, "Worker", _FakeWorker)
    monkeypatch.setattr(worker, "new_sandbox_runner", lambda: object())
    monkeypatch.setattr(worker, "close_storage_client_cache", AsyncMock())

    await asyncio.wait_for(worker.main(shutdown_event=shutdown_event), 2)

    assert captured == {"max_concurrent_workflow_tasks": 1, "max_cached_workflows": 0}


@pytest.mark.anyio
async def test_agent_executor_worker_cleans_up_runtime_services_on_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.agent import executor_worker

    stop_mcp_server = AsyncMock()
    start_broker = AsyncMock()
    stop_broker = AsyncMock()
    start_otel_pool = Mock()
    stop_otel_pool = AsyncMock()

    monkeypatch.setattr(executor_worker, "start_claude_runtime_broker", start_broker)
    monkeypatch.setattr(executor_worker, "start_mcp_server", AsyncMock())
    monkeypatch.setattr(executor_worker, "start_otel_delivery_pool", start_otel_pool)
    monkeypatch.setattr(
        executor_worker,
        "get_temporal_client",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    monkeypatch.setattr(executor_worker, "stop_mcp_server", stop_mcp_server)
    monkeypatch.setattr(executor_worker, "stop_claude_runtime_broker", stop_broker)
    monkeypatch.setattr(executor_worker, "stop_otel_delivery_pool", stop_otel_pool)
    with pytest.raises(RuntimeError, match="boom"):
        await executor_worker.main()

    stop_mcp_server.assert_awaited_once()
    start_broker.assert_awaited_once()
    stop_broker.assert_awaited_once()
    start_otel_pool.assert_called_once()
    stop_otel_pool.assert_awaited_once()


@pytest.mark.anyio
async def test_agent_executor_worker_treats_empty_numeric_env_vars_as_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.agent import executor_worker

    captured: list[dict[str, int | str | timedelta]] = []
    shutdown_event = asyncio.Event()

    class _FakeWorker:
        def __init__(
            self,
            client: object,
            *,
            task_queue: str,
            activities: Sequence[object],
            workflow_runner: object,
            max_concurrent_activities: int,
            disable_eager_activity_execution: bool,
            activity_executor: ThreadPoolExecutor,
            max_heartbeat_throttle_interval: timedelta,
            default_heartbeat_throttle_interval: timedelta,
            graceful_shutdown_timeout: timedelta,
        ) -> None:
            del client, activities, workflow_runner, disable_eager_activity_execution
            del max_heartbeat_throttle_interval, default_heartbeat_throttle_interval
            captured.append(
                {
                    "task_queue": task_queue,
                    "max_concurrent_activities": max_concurrent_activities,
                    "threadpool_max_workers": activity_executor._max_workers,
                    "graceful_shutdown_timeout": graceful_shutdown_timeout,
                }
            )

        async def __aenter__(self) -> _FakeWorker:
            shutdown_event.set()
            return self

        async def __aexit__(
            self,
            exc_type: object,
            exc: object,
            tb: object,
        ) -> None:
            del exc_type, exc, tb

    monkeypatch.setenv("TRACECAT__AGENT_EXECUTOR_MAX_CONCURRENT_ACTIVITIES", "")
    monkeypatch.setenv("TEMPORAL__THREADPOOL_MAX_WORKERS", "")
    monkeypatch.setattr(
        executor_worker, "_start_runtime_services", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(executor_worker, "_stop_runtime_services", AsyncMock())
    monkeypatch.setattr(executor_worker, "Worker", _FakeWorker)
    monkeypatch.setattr(executor_worker, "new_sandbox_runner", lambda: object())
    monkeypatch.setattr(
        executor_worker.config,
        "TRACECAT__AGENT_EXECUTOR_QUEUE",
        "test-agent-executor-queue",
    )
    monkeypatch.setattr(
        executor_worker.config,
        "TRACECAT__AGENT_EXECUTOR_GRACEFUL_SHUTDOWN_TIMEOUT",
        3660,
    )
    await executor_worker.main(shutdown_event=shutdown_event)

    assert captured == [
        {
            "task_queue": "test-agent-executor-queue",
            "max_concurrent_activities": 1,
            "threadpool_max_workers": 100,
            "graceful_shutdown_timeout": timedelta(seconds=3660),
        },
    ]


@pytest.mark.anyio
async def test_agent_executor_worker_raises_when_runtime_service_reports_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.agent import executor_worker

    class _FakeWorker:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs

        async def __aenter__(self) -> _FakeWorker:
            return self

        async def __aexit__(
            self,
            exc_type: object,
            exc: object,
            tb: object,
        ) -> None:
            del exc_type, exc, tb

    async def fake_start_runtime_services() -> object:
        executor_worker.runtime_failure_reason = "LLM gateway became unhealthy"
        return object()

    monkeypatch.setattr(
        executor_worker, "_start_runtime_services", fake_start_runtime_services
    )
    monkeypatch.setattr(executor_worker, "_stop_runtime_services", AsyncMock())
    monkeypatch.setattr(executor_worker, "Worker", _FakeWorker)
    monkeypatch.setattr(executor_worker, "new_sandbox_runner", lambda: object())
    shutdown_event = asyncio.Event()
    shutdown_event.set()
    executor_worker.runtime_failure_reason = None

    with pytest.raises(RuntimeError, match="LLM gateway became unhealthy"):
        await executor_worker.main(shutdown_event=shutdown_event)
