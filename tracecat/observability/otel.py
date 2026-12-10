"""Platform-owned OpenTelemetry tracing and metrics.

This module intentionally does not read or reuse tenant-configurable agent OTel
settings. Platform services export to the operator-controlled OTLP endpoint.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from threading import Lock
from typing import TYPE_CHECKING, Final, Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import sentry_sdk
from opentelemetry import context as otel_context
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.propagate import set_global_textmap
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    MetricReader,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.sdk.trace.sampling import Sampler
from opentelemetry.trace import Link, Span, SpanKind, Status, StatusCode, TraceFlags
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import Attributes
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from temporalio.api.common.v1 import Payload
from temporalio.contrib.opentelemetry import (
    TracingInterceptor,
    TracingWorkflowInboundInterceptor,
)
from temporalio.exceptions import ApplicationError, ApplicationErrorCategory
from temporalio.worker import WorkflowInboundInterceptor, WorkflowInterceptorClassInput

from tracecat import __version__, config
from tracecat.middleware.request import (
    RAW_USER_AGENT_MAX_LENGTH,
    normalize_user_agent,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

logger = logging.getLogger(__name__)

TRACE_ID_HEADER: Final = "X-Trace-ID"
# Set by the Temporal SDK on every workflow command span.
_TEMPORAL_RUN_ID_ATTRIBUTE: Final = "temporalRunID"
# Name the sampler sees for the per-run root decision of a headerless run.
_HEADERLESS_RUN_SPAN_NAME: Final = "RunWorkflow"
TRACE_SAMPLED_HEADER: Final = "X-Trace-Sampled"

_EXCLUDED_FASTAPI_URLS: Final = ",".join(
    (
        r"^https?://[^/]+/?$",
        r".*/health(?:/.*)?$",
        r".*/metrics$",
        r".*/ready$",
        r".*/readiness$",
    )
)

# OpenTelemetry treats an empty capture list as permission to fall back to
# OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_* environment variables.
# A non-empty never-match pattern keeps platform tracing's no-header contract
# intact even when those variables are set globally by an operator.
_NEVER_CAPTURE_HTTP_HEADER: Final = r"(?!)"
_REDACTED_HTTP_PATH: Final = "/[REDACTED]"
_REDACTED_ATTRIBUTE_VALUE: Final = "[REDACTED]"
_TRACE_CONTEXT_PROPAGATOR: Final = TraceContextTextMapPropagator()
_TEMPORAL_FAILURE_TYPE: Final = "temporal.failure"
_PLATFORM_INSTRUMENTATION_NAME: Final = "tracecat.platform"

type _TraceCarrier = dict[str, list[str] | str]
# Platform span attributes; UUIDs and StrEnums are stringified on the way in.
type _PlatformAttributes = Mapping[str, str | int | bool | UUID | StrEnum | None]


class _TemporalInputWithHeaders(Protocol):
    headers: Mapping[str, Payload]


class _CompletedWorkflowSpanInput(Protocol):
    @property
    def context(self) -> Mapping[str, list[str] | str]: ...

    @property
    def name(self) -> str: ...

    @property
    def attributes(self) -> Attributes: ...

    @property
    def time_ns(self) -> int: ...

    @property
    def link_context(self) -> Mapping[str, list[str] | str] | None: ...

    @property
    def exception(self) -> Exception | None: ...

    @property
    def kind(self) -> SpanKind: ...

    @property
    def parent_missing(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class PlatformTracing:
    """Process-level platform tracing runtime."""

    service_name: str
    tracer_provider: TracerProvider

    def tracer(self, instrumentation_name: str) -> trace.Tracer:
        """Return a tracer backed by this process's provider."""
        return self.tracer_provider.get_tracer(
            instrumentation_name,
            schema_url=None,
        )


_runtime: PlatformTracing | None = None
_runtime_lock = Lock()
_meter_provider: MeterProvider | None = None


def platform_otel_collector_env() -> dict[str, str]:
    """Return only credential-free endpoint routing for the local relay.

    Executor processes may use this endpoint only when it is an internal
    gateway that owns any upstream collector credentials.
    """
    keys = (
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    )
    return {key: value for key in keys if (value := os.environ.get(key))}


def initialize_platform_tracing(
    service_name: str,
    *,
    exporter: SpanExporter | None = None,
) -> PlatformTracing | None:
    """Initialize disabled-by-default platform tracing for one process.

    Passing an exporter is intended for tests and uses synchronous exporting so
    assertions do not depend on background batch timing.
    """
    global _runtime

    if not config.TRACECAT__PLATFORM_OTEL_ENABLED:
        return None

    with _runtime_lock:
        if _runtime is not None:
            if _runtime.service_name != service_name:
                logger.warning(
                    "Platform tracing already initialized for %s; ignoring %s",
                    _runtime.service_name,
                    service_name,
                )
            return _runtime

        provider: TracerProvider | None = None
        try:
            provider = TracerProvider(
                resource=Resource.create(
                    {
                        "service.name": service_name,
                        "service.namespace": "tracecat",
                        "service.version": __version__,
                        "deployment.environment.name": config.TRACECAT__APP_ENV,
                    }
                )
            )
            if exporter is None:
                provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
            else:
                provider.add_span_processor(SimpleSpanProcessor(exporter))

            # Baggage is deliberately excluded from the platform propagation
            # contract so arbitrary caller-provided values do not cross service
            # and Temporal boundaries.
            set_global_textmap(_TRACE_CONTEXT_PROPAGATOR)
            _runtime = PlatformTracing(
                service_name=service_name,
                tracer_provider=provider,
            )
        except Exception:
            logger.exception(
                "Platform tracing initialization failed; continuing without tracing"
            )
            if provider is not None:
                provider.shutdown()
            return None

        logger.info("Platform tracing initialized for %s", service_name)
        return _runtime


def get_platform_tracing() -> PlatformTracing | None:
    """Return the initialized process tracing runtime, if any."""
    return _runtime


def shutdown_platform_tracing(*, timeout_millis: int = 5_000) -> None:
    """Flush and shut down tracing without affecting process shutdown."""
    global _runtime

    with _runtime_lock:
        runtime, _runtime = _runtime, None

    if runtime is None:
        return

    try:
        runtime.tracer_provider.force_flush(timeout_millis=timeout_millis)
    except Exception:
        logger.exception("Failed to flush platform traces during shutdown")
    try:
        runtime.tracer_provider.shutdown()
    except Exception:
        logger.exception("Failed to shut down platform tracing")


def _otlp_metric_exporter() -> OTLPMetricExporter | None:
    """Export to the configured metrics or base endpoint, else beside traces.

    Deployments may set only the traces endpoint; metrics then go to the same
    collector's ``/v1/metrics``. None when that path cannot be derived.
    """
    traces_endpoint = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    if (
        os.environ.get("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT")
        or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        or not traces_endpoint
    ):
        return OTLPMetricExporter()
    url = urlsplit(traces_endpoint)
    path = url.path.rstrip("/")
    if not path.endswith("/v1/traces"):
        logger.warning("No OTLP metrics endpoint is set or derivable; metrics are off")
        return None
    path = path.removesuffix("/v1/traces") + "/v1/metrics"
    return OTLPMetricExporter(endpoint=url._replace(path=path).geturl())


def initialize_platform_metrics(
    *, reader: MetricReader | None = None
) -> MeterProvider | None:
    """Export platform metrics from this process alongside platform tracing.

    Call after ``initialize_platform_tracing``; metrics stay off when tracing
    is. Each process adds its own ``service.instance.id`` so cumulative series
    from replicas of one service stay distinct. Passing a reader is intended
    for tests.
    """
    global _meter_provider

    runtime = get_platform_tracing()
    if runtime is None:
        return None

    with _runtime_lock:
        if _meter_provider is not None:
            return _meter_provider
        try:
            if reader is None:
                if (exporter := _otlp_metric_exporter()) is None:
                    return None
                reader = PeriodicExportingMetricReader(exporter)
            provider = MeterProvider(
                resource=runtime.tracer_provider.resource.merge(
                    Resource({"service.instance.id": str(uuid4())})
                ),
                metric_readers=[reader],
            )
            metrics.set_meter_provider(provider)
            if metrics.get_meter_provider() is not provider:
                # The global provider can be set once; another owner got there
                # first, so platform instruments report through its exporter.
                provider.shutdown()
                logger.warning(
                    "A MeterProvider is already installed; platform metrics use it"
                )
                return None
        except Exception:
            logger.exception(
                "Platform metrics initialization failed; continuing without metrics"
            )
            return None
        _meter_provider = provider

    logger.info("Platform metrics initialized for %s", runtime.service_name)
    return provider


def shutdown_platform_metrics(*, timeout_millis: int = 5_000) -> None:
    """Flush and shut down metrics without affecting process shutdown."""
    global _meter_provider

    with _runtime_lock:
        provider, _meter_provider = _meter_provider, None

    if provider is None:
        return

    try:
        provider.shutdown(timeout_millis=timeout_millis)
    except Exception:
        logger.exception("Failed to shut down platform metrics")


def temporal_tracing_interceptor() -> TracingInterceptor | None:
    """Create the Temporal interceptor backed by the platform provider."""
    runtime = get_platform_tracing()
    if runtime is None:
        return None
    return _TraceContextOnlyTracingInterceptor(
        tracer=runtime.tracer("tracecat.temporal"),
        sampler=runtime.tracer_provider.sampler,
        always_create_workflow_spans=True,
    )


class _TraceContextOnlyWorkflowTracingInterceptor(TracingWorkflowInboundInterceptor):
    """Extract and inject trace context without persisting OTel baggage."""

    def __init__(self, next_interceptor: WorkflowInboundInterceptor) -> None:
        super().__init__(next_interceptor)
        self.text_map_propagator = _TRACE_CONTEXT_PROPAGATOR


class _TraceContextOnlyTracingInterceptor(TracingInterceptor):
    """Temporal tracing with a trace-only carrier and sanitized failures."""

    def __init__(
        self,
        *,
        tracer: trace.Tracer,
        sampler: Sampler,
        always_create_workflow_spans: bool,
    ) -> None:
        super().__init__(
            tracer=tracer,
            always_create_workflow_spans=always_create_workflow_spans,
        )
        self._sampler = sampler
        self.text_map_propagator = _TRACE_CONTEXT_PROPAGATOR

    @contextmanager
    def _start_as_current_span(
        self,
        name: str,
        *,
        attributes: Attributes,
        input_with_headers: _TemporalInputWithHeaders | None = None,
        # Only the SDK's Nexus handler interceptor passes this; Tracecat
        # registers no Nexus services, so there is no context to propagate.
        input_with_ctx: object | None = None,
        kind: SpanKind,
        context: otel_context.Context | None = None,
    ) -> Iterator[None]:
        """Create a Temporal span without exporting exception content."""
        token = otel_context.attach(context) if context else None
        try:
            with self.tracer.start_as_current_span(
                name,
                attributes=attributes,
                kind=kind,
                context=context,
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                if input_with_headers:
                    input_with_headers.headers = self._context_to_headers(
                        input_with_headers.headers
                    )
                try:
                    yield None
                except Exception as exc:
                    if (
                        not isinstance(exc, ApplicationError)
                        or exc.category != ApplicationErrorCategory.BENIGN
                    ):
                        span.set_status(Status(status_code=StatusCode.ERROR))
                        span.set_attribute("error.type", _TEMPORAL_FAILURE_TYPE)
                    raise
        finally:
            if token and context is otel_context.get_current():
                otel_context.detach(token)

    def _completed_workflow_span(
        self, params: _CompletedWorkflowSpanInput
    ) -> _TraceCarrier | None:
        """Export workflow failures without messages or stack traces."""
        if params.parent_missing:
            if not self._always_create_workflow_spans:
                return None
            span_context = self._headerless_run_context(params)
        else:
            span_context = self.text_map_propagator.extract(params.context)
        links: Sequence[Link] = []
        if params.link_context:
            link_span = trace.get_current_span(
                self.text_map_propagator.extract(params.link_context)
            )
            if link_span is not trace.INVALID_SPAN:
                links = [Link(link_span.get_span_context())]

        span = self.tracer.start_span(
            params.name,
            span_context,
            attributes=params.attributes,
            links=links,
            start_time=params.time_ns,
            kind=params.kind,
        )
        span_context = trace.set_span_in_context(span, span_context)
        if params.exception:
            span.set_status(Status(status_code=StatusCode.ERROR))
            span.set_attribute("error.type", _TEMPORAL_FAILURE_TYPE)
        span.end(end_time=params.time_ns)

        carrier: _TraceCarrier = {}
        self.text_map_propagator.inject(carrier, span_context)
        return carrier

    def _headerless_run_context(
        self, params: _CompletedWorkflowSpanInput
    ) -> otel_context.Context:
        """Parent every span of a headerless run under one synthetic context.

        Runs started by Temporal itself (schedules) carry no trace header, so
        the SDK would make each workflow command span its own root and one run
        would fragment into many traces. The parent is derived from the run ID,
        so it is identical across replays and cache evictions, and it is never
        exported: the run shows as one trace whose root is deliberately absent.
        The configured sampler makes a single root decision per run so the whole
        run is kept or dropped together.
        """
        run_id = (params.attributes or {}).get(_TEMPORAL_RUN_ID_ATTRIBUTE)
        if not isinstance(run_id, str) or not run_id:
            return self.text_map_propagator.extract(params.context)
        digest = hashlib.sha256(f"tracecat.temporal.run:{run_id}".encode()).digest()
        trace_id = int.from_bytes(digest[:16], "big") or 1
        span_id = int.from_bytes(digest[16:24], "big") or 1
        # An explicit empty parent context forces a root decision; ``None``
        # would let the parent-based sampler inherit whatever span happens to
        # be current on the worker thread.
        sampling = self._sampler.should_sample(
            otel_context.Context(),
            trace_id,
            _HEADERLESS_RUN_SPAN_NAME,
            kind=SpanKind.SERVER,
        )
        parent = trace.NonRecordingSpan(
            trace.SpanContext(
                trace_id=trace_id,
                span_id=span_id,
                is_remote=True,
                trace_flags=TraceFlags(
                    TraceFlags.SAMPLED
                    if sampling.decision.is_sampled()
                    else TraceFlags.DEFAULT
                ),
                trace_state=sampling.trace_state,
            )
        )
        return trace.set_span_in_context(parent, otel_context.Context())

    def workflow_interceptor_class(
        self, input: WorkflowInterceptorClassInput
    ) -> type[TracingWorkflowInboundInterceptor]:
        super().workflow_interceptor_class(input)
        return _TraceContextOnlyWorkflowTracingInterceptor


def set_current_span_attributes(attributes: _PlatformAttributes) -> None:
    """Attach safe platform attributes to the current recording span.

    ``None`` values are dropped and UUIDs and StrEnums are stringified to a
    plain ``str``, so callers can pass their identifiers straight through.
    """
    span = trace.get_current_span()
    if not span.is_recording():
        return
    for key, value in attributes.items():
        if value is not None:
            span.set_attribute(
                key, str(value) if isinstance(value, UUID | StrEnum) else value
            )


@contextmanager
def platform_span(
    name: str,
    *,
    attributes: _PlatformAttributes | None = None,
) -> Iterator[Span | None]:
    """Create a sanitized child span beneath the active platform trace."""
    runtime = get_platform_tracing()
    if runtime is None:
        yield None
        return

    with runtime.tracer(_PLATFORM_INSTRUMENTATION_NAME).start_as_current_span(
        name,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        if attributes:
            set_current_span_attributes(attributes)
        try:
            yield span
        except BaseException as exc:
            span.set_status(Status(status_code=StatusCode.ERROR))
            span.set_attribute("error.type", type(exc).__name__)
            raise


def record_platform_span(
    name: str,
    *,
    start_time_ns: int,
    end_time_ns: int,
    parent: Span | None = None,
    attributes: Mapping[str, str] | None = None,
) -> None:
    """Record a finished span from timestamps measured elsewhere.

    For work timed where no span can be open while it runs, such as phases in
    a sandboxed runner, or cleanup that must not depend on tracing. The span
    is a child of ``parent``, or of the active span when none is given.

    Callers record after the work has finished, so a tracing fault is logged
    and never raised: it must not turn finished work into a failure or replace
    an error already propagating.
    """
    runtime = get_platform_tracing()
    if runtime is None:
        return

    try:
        span = runtime.tracer(_PLATFORM_INSTRUMENTATION_NAME).start_span(
            name,
            context=trace.set_span_in_context(parent) if parent is not None else None,
            start_time=start_time_ns,
            attributes=attributes,
            record_exception=False,
            set_status_on_exception=False,
        )
        span.end(end_time=end_time_ns)
    except Exception:
        logger.warning("Failed to record platform span %s", name, exc_info=True)


def current_trace_id() -> str | None:
    """Return the active trace ID, or ``None`` when no valid span is active."""
    span_context = trace.get_current_span().get_span_context()
    if not span_context.is_valid:
        return None

    return f"{span_context.trace_id:032x}"


def _normalized_scope_user_agent(scope: Scope) -> str | None:
    """Return the bounded client family/version, never the raw header."""
    for name, value in scope.get("headers", ()):
        if name.lower() == b"user-agent":
            return normalize_user_agent(
                value[:RAW_USER_AGENT_MAX_LENGTH].decode("latin-1")
            )
    return None


def _sanitize_server_span(span: Span, scope: Scope) -> None:
    """Replace raw URLs with a credential-safe route template."""
    # Sentry's outer ASGI wrapper reports after this span has ended. Save
    # identifiers on its request isolation scope while the span is available.
    # Non-recording (unsampled) spans still provide useful correlation IDs.
    span_context = span.get_span_context()
    client = sentry_sdk.get_client()
    if span_context.is_valid and client.is_active() and client.options.get("dsn"):
        sentry_sdk.set_context(
            "tracecat_otel",
            {
                "trace_id": f"{span_context.trace_id:032x}",
                "span_id": f"{span_context.span_id:016x}",
            },
        )
    if not span.is_recording():
        return
    route_path = getattr(scope.get("route"), "path", None)
    path = route_path if isinstance(route_path, str) else _REDACTED_HTTP_PATH
    span.set_attribute("http.target", path)
    span.set_attribute("http.url", path)
    span.set_attribute("url.full", path)
    span.set_attribute("url.path", path)
    # ASGI instrumentation emits User-Agent as a standard semantic attribute,
    # independently of its configurable request-header capture list.
    span.set_attribute("http.user_agent", _REDACTED_ATTRIBUTE_VALUE)
    span.set_attribute("user_agent.original", _REDACTED_ATTRIBUTE_VALUE)
    if user_agent := _normalized_scope_user_agent(scope):
        span.set_attribute("user_agent.name", user_agent)
    if scope.get("query_string"):
        span.set_attribute("url.query", _REDACTED_ATTRIBUTE_VALUE)


class TraceResponseHeadersMiddleware:
    """Expose the active server trace identifier on HTTP responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_trace_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                span = trace.get_current_span()
                # FastAPI resolves the route before starting the response, so
                # this is the first safe point to replace the request hook's
                # redacted placeholder with the parameterized route template.
                _sanitize_server_span(span, scope)
                span_context = span.get_span_context()
                if span_context.is_valid:
                    headers = MutableHeaders(scope=message)
                    headers[TRACE_ID_HEADER] = f"{span_context.trace_id:032x}"
                    sampled = bool(span_context.trace_flags & TraceFlags.SAMPLED)
                    headers[TRACE_SAMPLED_HEADER] = str(sampled).lower()
            await send(message)

        await self.app(scope, receive, send_with_trace_headers)


def instrument_fastapi_app(
    app: FastAPI, *, service_name: str
) -> PlatformTracing | None:
    """Initialize and instrument a FastAPI application when tracing is enabled."""
    runtime = initialize_platform_tracing(service_name)
    if runtime is None:
        return None

    app.add_middleware(TraceResponseHeadersMiddleware)
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=runtime.tracer_provider,
        excluded_urls=_EXCLUDED_FASTAPI_URLS,
        server_request_hook=_sanitize_server_span,
        http_capture_headers_server_request=[_NEVER_CAPTURE_HTTP_HEADER],
        http_capture_headers_server_response=[_NEVER_CAPTURE_HTTP_HEADER],
        exclude_spans=["receive", "send"],
    )
    return runtime
