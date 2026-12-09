"""Poll Temporal task queues via DescribeTaskQueue and export Prometheus metrics.

Run as ``python -m tracecat.observability.temporal_queue_poller``.

Configuration (read from ``tracecat.config``):
    - ``TEMPORAL__BACKLOG_POLL_QUEUES``: comma-separated
      ``<task_queue>:<queue_type>`` entries where ``<queue_type>`` is
      ``workflow`` or ``activity`` (for example,
      ``tracecat-task-queue:workflow,tracecat-task-queue:activity``).
      Surrounding whitespace is trimmed, empty comma-separated segments are
      ignored, and duplicate entries are deduplicated while preserving order.
      Malformed entries or an empty list raise ``ValueError`` at startup.
    - ``TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS``: seconds between polls
      (default ``30``).
    - ``TEMPORAL__BACKLOG_POLL_METRICS_PORT``: HTTP port serving ``/metrics``
      and ``/healthz`` (default ``9000``).
    - Standard ``TEMPORAL__*`` connection settings used by ``get_temporal_client``.

Exported Prometheus metrics (all labelled ``namespace``, ``task_queue``,
``queue_type``):
    - ``tracecat_temporal_queue_backlog_age_seconds`` (gauge)
    - ``tracecat_temporal_queue_backlog_count`` (gauge)
    - ``tracecat_temporal_queue_poller_count`` (gauge; pollers seen by the root
      partition, diagnostic — can undercount on partitioned queues)
    - ``tracecat_temporal_queue_poll_errors_total`` (counter)

Requirements:
    - Temporal Cloud or Temporal Server >= 1.28.0, which is the first server
      release that populates top-level ``DescribeTaskQueueResponse.stats`` for
      ``report_stats=True`` in default mode. Older servers (such as 1.27.x)
      only populate stats under deprecated ``ENHANCED`` mode ``versions_info``
      and are unsupported by this poller.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol
from urllib.parse import urlsplit

from temporalio.api.enums.v1 import TaskQueueType
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import (
    DescribeTaskQueueRequest,
    DescribeTaskQueueResponse,
)

from tracecat import config
from tracecat.dsl.client import get_temporal_client
from tracecat.logger import logger
from tracecat.temporal.worker_lifecycle import run_worker_entrypoint

DEFAULT_RPC_TIMEOUT_SECONDS: Final[float] = 10.0
MIN_TEMPORAL_SERVER_VERSION: Final[str] = "1.28.0"
_PROMETHEUS_CONTENT_TYPE: Final[str] = "text/plain; version=0.0.4; charset=utf-8"
_TEXT_CONTENT_TYPE: Final[str] = "text/plain; charset=utf-8"
_HTTP_MAX_HEADER_BYTES: Final[int] = 8192
_HTTP_IO_TIMEOUT_SECONDS: Final[float] = 5.0
_HTTP_MAX_CONCURRENT_REQUESTS: Final[int] = 64


class QueueType(StrEnum):
    """Temporal task queue type polled for backlog metrics."""

    WORKFLOW = "workflow"
    ACTIVITY = "activity"

    def to_temporal_enum(self) -> TaskQueueType.ValueType:
        """Convert to Temporal's protobuf ``TaskQueueType`` value."""
        if self is QueueType.WORKFLOW:
            return TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW
        return TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY


@dataclass(frozen=True, slots=True)
class QueueTarget:
    """Single ``(task_queue, queue_type)`` target to poll."""

    task_queue: str
    queue_type: QueueType


@dataclass(frozen=True, slots=True)
class QueueSample:
    """Latest observed stats from ``DescribeTaskQueue``."""

    backlog_age_seconds: float
    backlog_count: int
    poller_count: int


@dataclass(frozen=True, slots=True)
class _HttpResponse:
    status: str
    body: bytes
    content_type: str = _TEXT_CONTENT_TYPE
    head_only: bool = False
    extra_headers: tuple[str, ...] = ()


class TaskQueueDescriber(Protocol):
    """Minimal Temporal workflow-service protocol used by the backlog poller."""

    async def describe_task_queue(
        self, req: DescribeTaskQueueRequest
    ) -> DescribeTaskQueueResponse: ...


def parse_poll_queues(raw: str) -> tuple[QueueTarget, ...]:
    """Parse ``TEMPORAL__BACKLOG_POLL_QUEUES`` into deduplicated queue targets."""
    targets: list[QueueTarget] = []
    seen: set[QueueTarget] = set()
    for segment in raw.split(","):
        item = segment.strip()
        if not item:
            continue
        parts = item.split(":")
        if len(parts) != 2:
            raise ValueError(
                f"Invalid queue spec {item!r}: expected '<task_queue>:<workflow|activity>'"
            )
        task_queue, raw_type = parts[0].strip(), parts[1].strip().lower()
        if not task_queue or any(ch in task_queue for ch in ("\n", "\r", "\x00")):
            raise ValueError(
                f"Invalid task queue name in {item!r}: must be non-empty without control characters"
            )
        try:
            queue_type = QueueType(raw_type)
        except ValueError as exc:
            raise ValueError(
                f"Invalid queue type {raw_type!r} in {item!r}: expected 'workflow' or 'activity'"
            ) from exc
        target = QueueTarget(task_queue=task_queue, queue_type=queue_type)
        if target not in seen:
            seen.add(target)
            targets.append(target)

    if not targets:
        raise ValueError(
            "TEMPORAL__BACKLOG_POLL_QUEUES must contain at least one "
            "'<task_queue>:<workflow|activity>' entry"
        )
    return tuple(targets)


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(namespace: str, target: QueueTarget) -> str:
    return (
        f'namespace="{_escape_label_value(namespace)}",'
        f'task_queue="{_escape_label_value(target.task_queue)}",'
        f'queue_type="{target.queue_type.value}"'
    )


class _MissingTaskQueueStatsError(ValueError):
    """Raised when DescribeTaskQueueResponse omits top-level stats."""


def _extract_sample(response: DescribeTaskQueueResponse) -> QueueSample:
    if not response.HasField("stats"):
        raise _MissingTaskQueueStatsError(
            "DescribeTaskQueueResponse omitted top-level stats "
            f"(requires Temporal Server >= {MIN_TEMPORAL_SERVER_VERSION} or Temporal Cloud)"
        )
    stats = response.stats
    backlog_age = stats.approximate_backlog_age
    age_seconds = float(backlog_age.seconds) + float(backlog_age.nanos) / 1_000_000_000
    if not math.isfinite(age_seconds) or age_seconds < 0.0:
        raise ValueError(f"Invalid approximate_backlog_age: {age_seconds!r}")
    backlog_count = int(stats.approximate_backlog_count)
    if backlog_count < 0:
        raise ValueError(f"Invalid approximate_backlog_count: {backlog_count!r}")
    return QueueSample(
        backlog_age_seconds=age_seconds,
        backlog_count=backlog_count,
        poller_count=len(response.pollers),
    )


class TemporalQueuePoller:
    """Polls Temporal task queues and renders Prometheus exposition text."""

    def __init__(
        self,
        *,
        namespace: str,
        targets: Sequence[QueueTarget],
        rpc_timeout_seconds: float = DEFAULT_RPC_TIMEOUT_SECONDS,
    ) -> None:
        self.namespace = namespace
        self.targets: tuple[QueueTarget, ...] = tuple(targets)
        self.rpc_timeout_seconds = rpc_timeout_seconds
        self._samples: dict[QueueTarget, QueueSample] = {}
        self._errors: dict[QueueTarget, int] = dict.fromkeys(self.targets, 0)
        self._missing_stats_logged: set[QueueTarget] = set()

    async def _poll_target(
        self,
        workflow_service: TaskQueueDescriber,
        target: QueueTarget,
    ) -> None:
        request = DescribeTaskQueueRequest(
            namespace=self.namespace,
            task_queue=TaskQueue(name=target.task_queue),
            task_queue_type=target.queue_type.to_temporal_enum(),
            report_stats=True,
        )
        try:
            response = await asyncio.wait_for(
                workflow_service.describe_task_queue(request),
                timeout=self.rpc_timeout_seconds,
            )
            self._samples[target] = _extract_sample(response)
            self._missing_stats_logged.discard(target)
        except _MissingTaskQueueStatsError:
            self._samples.pop(target, None)
            self._errors[target] += 1
            if target not in self._missing_stats_logged:
                self._missing_stats_logged.add(target)
                logger.error(
                    "DescribeTaskQueueResponse omitted top-level stats; "
                    f"poller requires Temporal Server >= {MIN_TEMPORAL_SERVER_VERSION} "
                    "or Temporal Cloud",
                    namespace=self.namespace,
                    task_queue=target.task_queue,
                    queue_type=target.queue_type.value,
                    min_temporal_server_version=MIN_TEMPORAL_SERVER_VERSION,
                )
        except Exception as exc:
            self._samples.pop(target, None)
            self._errors[target] += 1
            logger.warning(
                "Failed to describe Temporal task queue",
                namespace=self.namespace,
                task_queue=target.task_queue,
                queue_type=target.queue_type.value,
                error_type=type(exc).__name__,
                error=str(exc),
            )

    async def poll_once(self, workflow_service: TaskQueueDescriber) -> None:
        """Poll every configured target once, isolating per-target RPC errors."""
        await asyncio.gather(
            *(self._poll_target(workflow_service, target) for target in self.targets)
        )

    async def run(
        self,
        workflow_service: TaskQueueDescriber,
        shutdown_event: asyncio.Event,
        *,
        interval_seconds: float,
    ) -> None:
        """Run the periodic poll loop until ``shutdown_event`` is set."""
        while not shutdown_event.is_set():
            await self.poll_once(workflow_service)
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=interval_seconds)
            except TimeoutError:
                continue

    def render_metrics(self) -> str:
        """Render current samples and error counters in Prometheus text format."""
        labels = {t: _format_labels(self.namespace, t) for t in self.targets}
        polled = [t for t in self.targets if t in self._samples]
        series: tuple[
            tuple[str, str, str, list[tuple[QueueTarget, float | int]]], ...
        ] = (
            (
                "tracecat_temporal_queue_backlog_age_seconds",
                "Approximate age in seconds of the oldest pending task on the Temporal task queue.",
                "gauge",
                [(t, self._samples[t].backlog_age_seconds) for t in polled],
            ),
            (
                "tracecat_temporal_queue_backlog_count",
                "Approximate number of pending tasks on the Temporal task queue.",
                "gauge",
                [(t, self._samples[t].backlog_count) for t in polled],
            ),
            (
                "tracecat_temporal_queue_poller_count",
                "Pollers seen by the root partition (diagnostic; can undercount on partitioned queues).",
                "gauge",
                [(t, self._samples[t].poller_count) for t in polled],
            ),
            (
                "tracecat_temporal_queue_poll_errors_total",
                "Total number of DescribeTaskQueue polling errors (RPC failures and invalid responses).",
                "counter",
                [(t, self._errors[t]) for t in self.targets],
            ),
        )
        lines: list[str] = []
        for name, help_text, kind, values in series:
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {kind}")
            lines.extend(f"{name}{{{labels[t]}}} {value}" for t, value in values)
        return "\n".join(lines) + "\n"


def _route_http_request(
    poller: TemporalQueuePoller, raw_request: bytes
) -> _HttpResponse:
    parts = raw_request.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/"):
        return _HttpResponse("400 Bad Request", b"bad request\n")
    method, raw_target, _ = parts
    if method not in ("GET", "HEAD"):
        return _HttpResponse(
            "405 Method Not Allowed",
            b"method not allowed\n",
            extra_headers=("Allow: GET, HEAD",),
        )
    try:
        path = urlsplit(raw_target).path
    except ValueError:
        return _HttpResponse("400 Bad Request", b"bad request\n")
    head_only = method == "HEAD"
    if path == "/metrics":
        return _HttpResponse(
            "200 OK",
            poller.render_metrics().encode("utf-8"),
            content_type=_PROMETHEUS_CONTENT_TYPE,
            head_only=head_only,
        )
    if path == "/healthz":
        return _HttpResponse("200 OK", b"ok\n", head_only=head_only)
    return _HttpResponse("404 Not Found", b"not found\n", head_only=head_only)


async def _write_http_response(
    writer: asyncio.StreamWriter, response: _HttpResponse
) -> None:
    headers = [
        f"HTTP/1.1 {response.status}",
        f"Content-Type: {response.content_type}",
        f"Content-Length: {len(response.body)}",
        "Connection: close",
        *response.extra_headers,
    ]
    payload = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
    if not response.head_only:
        payload += response.body
    writer.write(payload)
    await asyncio.wait_for(writer.drain(), timeout=_HTTP_IO_TIMEOUT_SECONDS)


async def _handle_http_client(
    poller: TemporalQueuePoller,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    semaphore: asyncio.Semaphore,
) -> None:
    acquired = False
    try:
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=1.0)
            acquired = True
        except TimeoutError:
            await _write_http_response(
                writer, _HttpResponse("503 Service Unavailable", b"server busy\n")
            )
            return

        try:
            raw_request = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"),
                timeout=_HTTP_IO_TIMEOUT_SECONDS,
            )
        except asyncio.IncompleteReadError:
            return
        except asyncio.LimitOverrunError:
            response = _HttpResponse(
                "431 Request Header Fields Too Large", b"request headers too large\n"
            )
        except TimeoutError:
            response = _HttpResponse("408 Request Timeout", b"request timeout\n")
        else:
            response = _route_http_request(poller, raw_request)
        await _write_http_response(writer, response)
    except (ConnectionError, OSError, TimeoutError):
        pass
    finally:
        if acquired:
            semaphore.release()
        writer.close()
        with contextlib.suppress(ConnectionError, OSError):
            await writer.wait_closed()


async def start_metrics_server(
    poller: TemporalQueuePoller,
    *,
    host: str = "0.0.0.0",
    port: int = config.TEMPORAL__BACKLOG_POLL_METRICS_PORT,
) -> asyncio.Server:
    """Start the stdlib asyncio HTTP server serving ``/metrics`` and ``/healthz``."""
    semaphore = asyncio.Semaphore(_HTTP_MAX_CONCURRENT_REQUESTS)

    async def client_connected(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await _handle_http_client(poller, reader, writer, semaphore)

    return await asyncio.start_server(
        client_connected,
        host=host,
        port=port,
        limit=_HTTP_MAX_HEADER_BYTES,
    )


async def main(shutdown_event: asyncio.Event | None = None) -> None:
    """Connect to Temporal, start the metrics server, and poll until shutdown."""
    if shutdown_event is None:
        shutdown_event = asyncio.Event()

    targets = parse_poll_queues(config.TEMPORAL__BACKLOG_POLL_QUEUES)
    interval_seconds = config.TEMPORAL__BACKLOG_POLL_INTERVAL_SECONDS
    port = config.TEMPORAL__BACKLOG_POLL_METRICS_PORT
    poller = TemporalQueuePoller(
        namespace=config.TEMPORAL__CLUSTER_NAMESPACE,
        targets=targets,
    )

    server = await start_metrics_server(poller, port=port)
    try:
        logger.info(
            "Temporal queue backlog poller HTTP server listening",
            port=port,
            namespace=poller.namespace,
            target_count=len(targets),
            interval_seconds=interval_seconds,
        )
        connect_task = asyncio.create_task(get_temporal_client())
        shutdown_task = asyncio.create_task(shutdown_event.wait())
        done, pending = await asyncio.wait(
            (connect_task, shutdown_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if shutdown_event.is_set() and connect_task not in done:
            return
        client = connect_task.result()
        await poller.run(
            client.workflow_service,
            shutdown_event,
            interval_seconds=interval_seconds,
        )
    finally:
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    run_worker_entrypoint(main)
