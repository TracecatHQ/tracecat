from __future__ import annotations

import asyncio
import importlib
import os
import re
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
import pytest
from google.protobuf.duration_pb2 import Duration
from temporalio.api.enums.v1 import TaskQueueType
from temporalio.api.taskqueue.v1 import PollerInfo, TaskQueueStats
from temporalio.api.workflowservice.v1 import (
    DescribeTaskQueueRequest,
    DescribeTaskQueueResponse,
)

import tracecat.config as tracecat_config
import tracecat.observability.temporal_queue_poller as poller_module
from tracecat.observability.temporal_queue_poller import (
    MIN_TEMPORAL_SERVER_VERSION,
    QueueTarget,
    QueueType,
    TemporalQueuePoller,
    parse_poll_queues,
    start_metrics_server,
)

_METRIC_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_HELP_RE = re.compile(r"^# HELP (?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*) (?P<help>.+)$")
_TYPE_RE = re.compile(
    r"^# TYPE (?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*) (?P<kind>counter|gauge|histogram|summary|untyped)$"
)
_SAMPLE_RE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)"
    r"(?:\{(?P<labels>.*)\})?"
    r" (?P<value>[^\s]+)$"
)
_LABEL_PAIR_RE = re.compile(
    r'(?P<key>[a-zA-Z_][a-zA-Z0-9_]*)="(?P<value>(?:[^"\\]|\\[\\"n])*)"(?:,|$)'
)


@dataclass(frozen=True, slots=True)
class ParsedPrometheusText:
    """Strictly parsed Prometheus text exposition payload."""

    help_by_metric: dict[str, str]
    type_by_metric: dict[str, str]
    samples: dict[tuple[str, tuple[tuple[str, str], ...]], float]


def _unescape_prometheus_label(raw: str) -> str:
    out: list[str] = []
    idx = 0
    while idx < len(raw):
        ch = raw[idx]
        if ch != "\\":
            out.append(ch)
            idx += 1
            continue
        assert idx + 1 < len(raw), f"Dangling escape in label value {raw!r}"
        nxt = raw[idx + 1]
        if nxt == "n":
            out.append("\n")
        elif nxt in ('"', "\\"):
            out.append(nxt)
        else:
            raise AssertionError(f"Unsupported Prometheus escape \\{nxt} in {raw!r}")
        idx += 2
    return "".join(out)


def _parse_prometheus_exposition(text: str) -> ParsedPrometheusText:
    """Parse and strictly validate Prometheus text format 0.0.4."""
    assert text.endswith("\n"), "Prometheus exposition text must end with a newline"
    help_by_metric: dict[str, str] = {}
    type_by_metric: dict[str, str] = {}
    samples: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}

    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line:
            continue
        if line.startswith("# HELP "):
            match = _HELP_RE.match(line)
            assert match is not None, f"Invalid HELP line {line_no}: {line!r}"
            name = match.group("name")
            assert name not in help_by_metric, f"Duplicate HELP for {name}"
            help_by_metric[name] = match.group("help")
            continue
        if line.startswith("# TYPE "):
            match = _TYPE_RE.match(line)
            assert match is not None, f"Invalid TYPE line {line_no}: {line!r}"
            name = match.group("name")
            assert name not in type_by_metric, f"Duplicate TYPE for {name}"
            type_by_metric[name] = match.group("kind")
            continue
        assert not line.startswith("#"), f"Unexpected comment line {line_no}: {line!r}"

        match = _SAMPLE_RE.match(line)
        assert match is not None, f"Invalid sample line {line_no}: {line!r}"
        name = match.group("name")
        assert _METRIC_NAME_RE.match(name), f"Invalid metric name {name!r}"
        assert name in type_by_metric, f"Sample emitted before # TYPE for {name}"

        raw_labels = match.group("labels")
        labels: list[tuple[str, str]] = []
        if raw_labels:
            pos = 0
            while pos < len(raw_labels):
                label_match = _LABEL_PAIR_RE.match(raw_labels, pos)
                assert label_match is not None, (
                    f"Malformed labels at line {line_no}: {raw_labels!r}"
                )
                key = label_match.group("key")
                assert _LABEL_NAME_RE.match(key), f"Invalid label name {key!r}"
                labels.append(
                    (key, _unescape_prometheus_label(label_match.group("value")))
                )
                pos = label_match.end()
            assert not raw_labels.endswith(","), (
                f"Trailing comma in labels at line {line_no}: {raw_labels!r}"
            )

        value = float(match.group("value"))
        sample_key = (name, tuple(sorted(labels)))
        assert sample_key not in samples, f"Duplicate sample {sample_key}"
        samples[sample_key] = value

    return ParsedPrometheusText(
        help_by_metric=help_by_metric,
        type_by_metric=type_by_metric,
        samples=samples,
    )


class FakeWorkflowService:
    """In-memory Temporal workflow service stub for unit tests."""

    def __init__(
        self,
        handler: Callable[
            [DescribeTaskQueueRequest], Awaitable[DescribeTaskQueueResponse]
        ],
    ) -> None:
        self._handler = handler
        self.requests: list[DescribeTaskQueueRequest] = []

    async def describe_task_queue(
        self, req: DescribeTaskQueueRequest
    ) -> DescribeTaskQueueResponse:
        self.requests.append(req)
        return await self._handler(req)


def _sample_key(
    metric: str, *, namespace: str, task_queue: str, queue_type: str
) -> tuple[str, tuple[tuple[str, str], ...]]:
    return (
        metric,
        (
            ("namespace", namespace),
            ("queue_type", queue_type),
            ("task_queue", task_queue),
        ),
    )


def _make_response(
    *,
    backlog_count: int = 0,
    age_seconds: int = 0,
    age_nanos: int = 0,
    poller_count: int = 0,
) -> DescribeTaskQueueResponse:
    return DescribeTaskQueueResponse(
        pollers=[PollerInfo() for _ in range(poller_count)],
        stats=TaskQueueStats(
            approximate_backlog_count=backlog_count,
            approximate_backlog_age=Duration(seconds=age_seconds, nanos=age_nanos),
        ),
    )


@pytest.mark.anyio
async def test_non_empty_backlog_with_zero_pollers_exports_age_and_count() -> None:
    target = QueueTarget("shared-agent-queue", QueueType.WORKFLOW)
    poller = TemporalQueuePoller(namespace="prod-us", targets=[target])

    async def handler(_req: DescribeTaskQueueRequest) -> DescribeTaskQueueResponse:
        return _make_response(
            backlog_count=7,
            age_seconds=312,
            age_nanos=500_000_000,
            poller_count=0,
        )

    service = FakeWorkflowService(handler)
    await poller.poll_once(service)

    assert len(service.requests) == 1
    req = service.requests[0]
    assert req.namespace == "prod-us"
    assert req.task_queue.name == "shared-agent-queue"
    assert req.task_queue_type == TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW
    assert req.report_stats is True

    parsed = _parse_prometheus_exposition(poller.render_metrics())
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_backlog_age_seconds",
                namespace="prod-us",
                task_queue="shared-agent-queue",
                queue_type="workflow",
            )
        ]
        == 312.5
    )
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_backlog_count",
                namespace="prod-us",
                task_queue="shared-agent-queue",
                queue_type="workflow",
            )
        ]
        == 7.0
    )
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_poller_count",
                namespace="prod-us",
                task_queue="shared-agent-queue",
                queue_type="workflow",
            )
        ]
        == 0.0
    )
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_poll_errors_total",
                namespace="prod-us",
                task_queue="shared-agent-queue",
                queue_type="workflow",
            )
        ]
        == 0.0
    )


@pytest.mark.anyio
async def test_idle_queue_exports_zero_age_and_count() -> None:
    targets = [
        QueueTarget("tracecat-task-queue", QueueType.WORKFLOW),
        QueueTarget("tracecat-task-queue", QueueType.ACTIVITY),
    ]
    poller = TemporalQueuePoller(namespace="default", targets=targets)

    async def handler(req: DescribeTaskQueueRequest) -> DescribeTaskQueueResponse:
        if req.task_queue_type == TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW:
            return _make_response(backlog_count=0, age_seconds=0, poller_count=2)
        return DescribeTaskQueueResponse(stats=TaskQueueStats())

    service = FakeWorkflowService(handler)
    await poller.poll_once(service)

    parsed = _parse_prometheus_exposition(poller.render_metrics())
    for queue_type, expected_pollers in (("workflow", 2.0), ("activity", 0.0)):
        assert (
            parsed.samples[
                _sample_key(
                    "tracecat_temporal_queue_backlog_age_seconds",
                    namespace="default",
                    task_queue="tracecat-task-queue",
                    queue_type=queue_type,
                )
            ]
            == 0.0
        )
        assert (
            parsed.samples[
                _sample_key(
                    "tracecat_temporal_queue_backlog_count",
                    namespace="default",
                    task_queue="tracecat-task-queue",
                    queue_type=queue_type,
                )
            ]
            == 0.0
        )
        assert (
            parsed.samples[
                _sample_key(
                    "tracecat_temporal_queue_poller_count",
                    namespace="default",
                    task_queue="tracecat-task-queue",
                    queue_type=queue_type,
                )
            ]
            == expected_pollers
        )


@pytest.mark.anyio
async def test_rpc_error_increments_counter_and_other_queues_keep_exporting() -> None:
    bad_target = QueueTarget("broken-queue", QueueType.ACTIVITY)
    good_target = QueueTarget("healthy-queue", QueueType.WORKFLOW)
    poller = TemporalQueuePoller(
        namespace="staging",
        targets=[bad_target, good_target],
        rpc_timeout_seconds=0.05,
    )

    fail_mode = "error"

    async def handler(req: DescribeTaskQueueRequest) -> DescribeTaskQueueResponse:
        if req.task_queue.name == "broken-queue":
            if fail_mode == "error":
                raise RuntimeError("transient grpc error")
            if fail_mode == "timeout":
                await asyncio.sleep(0.5)
            return _make_response(backlog_count=2, age_seconds=45, poller_count=1)
        return _make_response(backlog_count=3, age_seconds=120, poller_count=4)

    service = FakeWorkflowService(handler)
    await poller.poll_once(service)

    parsed = _parse_prometheus_exposition(poller.render_metrics())
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_poll_errors_total",
                namespace="staging",
                task_queue="broken-queue",
                queue_type="activity",
            )
        ]
        == 1.0
    )
    assert (
        _sample_key(
            "tracecat_temporal_queue_backlog_age_seconds",
            namespace="staging",
            task_queue="broken-queue",
            queue_type="activity",
        )
        not in parsed.samples
    )
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_backlog_age_seconds",
                namespace="staging",
                task_queue="healthy-queue",
                queue_type="workflow",
            )
        ]
        == 120.0
    )
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_poll_errors_total",
                namespace="staging",
                task_queue="healthy-queue",
                queue_type="workflow",
            )
        ]
        == 0.0
    )

    # Timeout also increments poll_errors_total without crashing the loop.
    fail_mode = "timeout"
    await poller.poll_once(service)
    parsed = _parse_prometheus_exposition(poller.render_metrics())
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_poll_errors_total",
                namespace="staging",
                task_queue="broken-queue",
                queue_type="activity",
            )
        ]
        == 2.0
    )

    # Subsequent recovery populates the gauges while keeping cumulative errors.
    fail_mode = "ok"
    await poller.poll_once(service)
    parsed = _parse_prometheus_exposition(poller.render_metrics())
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_backlog_age_seconds",
                namespace="staging",
                task_queue="broken-queue",
                queue_type="activity",
            )
        ]
        == 45.0
    )
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_poll_errors_total",
                namespace="staging",
                task_queue="broken-queue",
                queue_type="activity",
            )
        ]
        == 2.0
    )

    # A later failure clears the previously cached sample instead of exporting stale gauges.
    fail_mode = "error"
    await poller.poll_once(service)
    parsed = _parse_prometheus_exposition(poller.render_metrics())
    assert (
        _sample_key(
            "tracecat_temporal_queue_backlog_age_seconds",
            namespace="staging",
            task_queue="broken-queue",
            queue_type="activity",
        )
        not in parsed.samples
    )
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_poll_errors_total",
                namespace="staging",
                task_queue="broken-queue",
                queue_type="activity",
            )
        ]
        == 3.0
    )
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_backlog_age_seconds",
                namespace="staging",
                task_queue="healthy-queue",
                queue_type="workflow",
            )
        ]
        == 120.0
    )


@pytest.mark.anyio
async def test_missing_stats_in_response_counts_as_poll_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = QueueTarget("legacy-queue", QueueType.WORKFLOW)
    poller = TemporalQueuePoller(namespace="default", targets=[target])
    error_logs: list[tuple[str, dict[str, object]]] = []

    def record_error(message: str, **kwargs: object) -> None:
        error_logs.append((message, kwargs))

    monkeypatch.setattr(poller_module.logger, "error", record_error)

    async def handler(_req: DescribeTaskQueueRequest) -> DescribeTaskQueueResponse:
        return DescribeTaskQueueResponse()

    service = FakeWorkflowService(handler)
    await poller.poll_once(service)
    await poller.poll_once(service)

    assert len(error_logs) == 1
    assert MIN_TEMPORAL_SERVER_VERSION in error_logs[0][0]
    assert (
        error_logs[0][1]["min_temporal_server_version"] == MIN_TEMPORAL_SERVER_VERSION
    )

    parsed = _parse_prometheus_exposition(poller.render_metrics())
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_poll_errors_total",
                namespace="default",
                task_queue="legacy-queue",
                queue_type="workflow",
            )
        ]
        == 2.0
    )
    assert (
        _sample_key(
            "tracecat_temporal_queue_backlog_age_seconds",
            namespace="default",
            task_queue="legacy-queue",
            queue_type="workflow",
        )
        not in parsed.samples
    )
    assert (
        _sample_key(
            "tracecat_temporal_queue_backlog_count",
            namespace="default",
            task_queue="legacy-queue",
            queue_type="workflow",
        )
        not in parsed.samples
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_response",
    [
        _make_response(backlog_count=2, age_seconds=-5),
        _make_response(backlog_count=2, age_seconds=0, age_nanos=-1),
        _make_response(backlog_count=-1, age_seconds=10),
    ],
)
async def test_malformed_stats_evict_gauge_and_count_as_poll_error(
    bad_response: DescribeTaskQueueResponse,
) -> None:
    target = QueueTarget("malformed-queue", QueueType.WORKFLOW)
    poller = TemporalQueuePoller(namespace="default", targets=[target])

    responses = [
        _make_response(backlog_count=3, age_seconds=90, poller_count=1),
        bad_response,
    ]

    async def handler(_req: DescribeTaskQueueRequest) -> DescribeTaskQueueResponse:
        return responses.pop(0)

    service = FakeWorkflowService(handler)
    await poller.poll_once(service)
    await poller.poll_once(service)

    parsed = _parse_prometheus_exposition(poller.render_metrics())
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_poll_errors_total",
                namespace="default",
                task_queue="malformed-queue",
                queue_type="workflow",
            )
        ]
        == 1.0
    )
    assert (
        _sample_key(
            "tracecat_temporal_queue_backlog_age_seconds",
            namespace="default",
            task_queue="malformed-queue",
            queue_type="workflow",
        )
        not in parsed.samples
    )
    assert (
        _sample_key(
            "tracecat_temporal_queue_backlog_count",
            namespace="default",
            task_queue="malformed-queue",
            queue_type="workflow",
        )
        not in parsed.samples
    )


@pytest.mark.anyio
async def test_run_loop_polls_periodically_until_shutdown() -> None:
    target = QueueTarget("tracecat-task-queue", QueueType.WORKFLOW)
    poller = TemporalQueuePoller(namespace="default", targets=[target])
    shutdown_event = asyncio.Event()
    calls = 0

    async def handler(_req: DescribeTaskQueueRequest) -> DescribeTaskQueueResponse:
        nonlocal calls
        calls += 1
        if calls >= 2:
            shutdown_event.set()
        return _make_response(backlog_count=calls, age_seconds=calls * 10)

    service = FakeWorkflowService(handler)
    await poller.run(service, shutdown_event, interval_seconds=0.01)

    assert calls == 2
    parsed = _parse_prometheus_exposition(poller.render_metrics())
    assert (
        parsed.samples[
            _sample_key(
                "tracecat_temporal_queue_backlog_count",
                namespace="default",
                task_queue="tracecat-task-queue",
                queue_type="workflow",
            )
        ]
        == 2.0
    )


@pytest.mark.anyio
async def test_http_metrics_and_healthz_endpoints_valid_prometheus() -> None:
    targets = [
        QueueTarget('queue-"quoted"\\slash', QueueType.WORKFLOW),
        QueueTarget("shared-action-queue", QueueType.ACTIVITY),
    ]
    poller = TemporalQueuePoller(namespace='ns-"a"\\b', targets=targets)

    async def handler(req: DescribeTaskQueueRequest) -> DescribeTaskQueueResponse:
        if req.task_queue.name == "shared-action-queue":
            return _make_response(backlog_count=4, age_seconds=15, poller_count=3)
        return _make_response(backlog_count=1, age_seconds=360, poller_count=0)

    await poller.poll_once(FakeWorkflowService(handler))

    server = await start_metrics_server(poller, host="127.0.0.1", port=0)
    try:
        assert server.sockets is not None
        port = server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        async with httpx.AsyncClient(base_url=base_url) as client:
            metrics_resp = await client.get("/metrics")
            assert metrics_resp.status_code == 200
            assert (
                metrics_resp.headers["content-type"]
                == "text/plain; version=0.0.4; charset=utf-8"
            )
            parsed = _parse_prometheus_exposition(metrics_resp.text)
            assert parsed.type_by_metric == {
                "tracecat_temporal_queue_backlog_age_seconds": "gauge",
                "tracecat_temporal_queue_backlog_count": "gauge",
                "tracecat_temporal_queue_poller_count": "gauge",
                "tracecat_temporal_queue_poll_errors_total": "counter",
            }
            assert (
                parsed.samples[
                    _sample_key(
                        "tracecat_temporal_queue_backlog_age_seconds",
                        namespace='ns-"a"\\b',
                        task_queue='queue-"quoted"\\slash',
                        queue_type="workflow",
                    )
                ]
                == 360.0
            )
            assert (
                parsed.samples[
                    _sample_key(
                        "tracecat_temporal_queue_poller_count",
                        namespace='ns-"a"\\b',
                        task_queue="shared-action-queue",
                        queue_type="activity",
                    )
                ]
                == 3.0
            )

            query_resp = await client.get("/metrics?format=prometheus")
            assert query_resp.status_code == 200
            assert query_resp.text == metrics_resp.text

            head_resp = await client.head("/metrics")
            assert head_resp.status_code == 200
            assert head_resp.content == b""
            assert int(head_resp.headers["content-length"]) == len(metrics_resp.content)

            health_resp = await client.get("/healthz")
            assert health_resp.status_code == 200
            assert health_resp.text == "ok\n"

            not_found_resp = await client.get("/does-not-exist")
            assert not_found_resp.status_code == 404

            post_resp = await client.post("/metrics")
            assert post_resp.status_code == 405
            assert post_resp.headers["allow"] == "GET, HEAD"

        # Malformed request line returns 400 cleanly.
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"BADREQUEST\r\n\r\n")
            await writer.drain()
            raw = await reader.read()
            assert raw.startswith(b"HTTP/1.1 400 Bad Request\r\n")
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()


def test_parse_poll_queues_valid_and_deduplicates() -> None:
    parsed = parse_poll_queues(
        " tracecat-task-queue:WORKFLOW , shared-action-queue:activity , "
        "tracecat-task-queue:workflow , "
    )
    assert parsed == (
        QueueTarget("tracecat-task-queue", QueueType.WORKFLOW),
        QueueTarget("shared-action-queue", QueueType.ACTIVITY),
    )


def test_parse_poll_queues_accepts_default_config() -> None:
    targets = parse_poll_queues(tracecat_config.TEMPORAL__BACKLOG_POLL_QUEUES)
    assert QueueTarget("tracecat-task-queue", QueueType.WORKFLOW) in targets
    assert QueueTarget("shared-agent-queue", QueueType.WORKFLOW) in targets
    assert QueueTarget("shared-action-queue", QueueType.ACTIVITY) in targets


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        ("", "at least one"),
        ("   ", "at least one"),
        (" , , ", "at least one"),
        ("tracecat-task-queue", "expected '<task_queue>:<workflow|activity>'"),
        (
            "tracecat-task-queue:workflow:activity",
            "expected '<task_queue>:<workflow|activity>'",
        ),
        (":workflow", "Invalid task queue name"),
        ("bad\nqueue:workflow", "Invalid task queue name"),
        ("tracecat-task-queue:", "Invalid queue type"),
        ("tracecat-task-queue:nexus", "Invalid queue type"),
    ],
)
def test_parse_poll_queues_rejects_invalid_entries(raw: str, match: str) -> None:
    with pytest.raises(ValueError, match=re.escape(match)):
        parse_poll_queues(raw)


def test_backlog_poll_config_defaults_and_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = (
        "TEMPORAL__BACKLOG_POLL_QUEUES",
        "TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS",
        "TEMPORAL__BACKLOG_POLL_METRICS_PORT",
    )
    try:
        with monkeypatch.context() as env:
            for name in names:
                env.delenv(name, raising=False)
            reloaded = importlib.reload(tracecat_config)
            assert reloaded.TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS == 30
            assert reloaded.TEMPORAL__BACKLOG_POLL_METRICS_PORT == 9000
            assert parse_poll_queues(reloaded.TEMPORAL__BACKLOG_POLL_QUEUES)

        with monkeypatch.context() as env:
            env.setenv("TEMPORAL__BACKLOG_POLL_QUEUES", "q1:workflow,q2:activity")
            env.setenv("TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS", "15")
            env.setenv("TEMPORAL__BACKLOG_POLL_METRICS_PORT", "9100")
            reloaded = importlib.reload(tracecat_config)
            assert reloaded.TEMPORAL__BACKLOG_POLL_QUEUES == "q1:workflow,q2:activity"
            assert reloaded.TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS == 15
            assert reloaded.TEMPORAL__BACKLOG_POLL_METRICS_PORT == 9100
    finally:
        importlib.reload(tracecat_config)


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS", "0"),
        ("TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS", "-1"),
        ("TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS", "abc"),
        ("TEMPORAL__BACKLOG_POLL_METRICS_PORT", "0"),
        ("TEMPORAL__BACKLOG_POLL_METRICS_PORT", "65536"),
        ("TEMPORAL__BACKLOG_POLL_METRICS_PORT", "abc"),
    ],
)
def test_backlog_poll_config_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, var: str, value: str
) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv(var, value)
            with pytest.raises(ValueError):
                importlib.reload(tracecat_config)
    finally:
        importlib.reload(tracecat_config)


def test_default_backlog_poll_queues_derive_from_configured_worker_queues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        with monkeypatch.context() as env:
            env.delenv("TEMPORAL__BACKLOG_POLL_QUEUES", raising=False)
            env.setenv("TEMPORAL__CLUSTER_QUEUE", "custom-dsl")
            env.setenv("TRACECAT__AGENT_QUEUE", "custom-agent")
            env.setenv("TRACECAT__EXECUTOR_QUEUE", "custom-action")
            env.setenv("TRACECAT__AGENT_EXECUTOR_QUEUE", "custom-agent-exec")
            env.setenv("TRACECAT__BACKGROUND_QUEUE", "custom-bg")
            reloaded = importlib.reload(tracecat_config)
            targets = parse_poll_queues(reloaded.TEMPORAL__BACKLOG_POLL_QUEUES)
            assert targets == (
                QueueTarget("custom-dsl", QueueType.WORKFLOW),
                QueueTarget("custom-dsl", QueueType.ACTIVITY),
                QueueTarget("custom-agent", QueueType.WORKFLOW),
                QueueTarget("custom-agent", QueueType.ACTIVITY),
                QueueTarget("custom-action", QueueType.WORKFLOW),
                QueueTarget("custom-action", QueueType.ACTIVITY),
                QueueTarget("custom-agent-exec", QueueType.ACTIVITY),
                QueueTarget("custom-bg", QueueType.WORKFLOW),
                QueueTarget("custom-bg", QueueType.ACTIVITY),
            )
    finally:
        importlib.reload(tracecat_config)


def test_poller_import_does_not_pull_in_db_redis_or_storage_clients() -> None:
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key in ("PATH", "HOME", "VIRTUAL_ENV", "PYTHONPATH")
    }
    probe = (
        "import sys; "
        "import tracecat.observability.temporal_queue_poller; "
        "forbidden = ("
        "'tracecat.db.engine', 'tracecat.db.models', "
        "'tracecat.redis.client', 'tracecat.storage.blob'"
        "); "
        "loaded = [m for m in sys.modules if any(m == f or m.startswith(f + '.') for f in forbidden)]; "
        "assert not loaded, loaded"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
