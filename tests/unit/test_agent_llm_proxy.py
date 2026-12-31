from __future__ import annotations

import asyncio
import contextlib
import gzip
import ssl
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, Mock

import httpcore
import httpx
import orjson
import pytest
from opentelemetry.propagate import get_global_textmap, set_global_textmap
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy.ext.asyncio import AsyncSession
from tenacity import AsyncRetrying, RetryCallState

from tracecat import config as app_config
from tracecat.agent import metrics as agent_metrics
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.diagnostics import (
    MAX_LLM_ERROR_BODY_BYTES,
    LLMErrorDiagnostics,
    ProviderConfiguration,
)
from tracecat.agent.gateway_providers import GATEWAY_PROVIDER_SPECS
from tracecat.agent.llm_routing import get_litellm_route_model
from tracecat.agent.observability import LLMGatewayLoadTracker
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.provider_key.resolution import provider_credentials_role
from tracecat.agent.sandbox import llm_proxy, llm_routing
from tracecat.agent.sandbox.llm_proxy import (
    LLMProxyError,
    LLMRoute,
    LLMRoutingPlan,
    LLMSocketProxy,
    ParsedRequest,
    _http_error_classification,
    _parse_retry_after,
    _rate_limit_wait,
    _rewrite_json_body,
    _UpstreamRateLimited,
    build_llm_routing_plan,
    create_direct_llm_http_client,
    create_disabled_cookie_jar,
    create_managed_llm_http_client,
)
from tracecat.agent.sandbox.llm_routing import materialize_routing_plan
from tracecat.agent.sandbox.llm_usage_meter import LLMUsageRecorder
from tracecat.agent.tokens import LLMRouteClaim, mint_llm_token
from tracecat.agent.usage.types import (
    LLMCallTarget,
    LLMUsageAttribution,
    LLMUsageClaim,
)
from tracecat.auth.types import Role
from tracecat.exceptions import (
    AgentProviderCredentialsNotConfiguredError,
    AgentProviderCredentialsNotFoundError,
)
from tracecat.observability.otel import (
    get_platform_tracing,
    initialize_platform_tracing,
    shutdown_platform_tracing,
)
from tracecat.outbound import OutboundHTTPTransport, create_outbound_http_client
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)


@pytest.fixture(autouse=True)
def no_rate_limit_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_proxy, "_RATE_LIMIT_BASE_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(llm_proxy, "_RATE_LIMIT_MAX_DELAY_SECONDS", 0.0)


class _FakeWriter:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self._closing = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        self._closing = True

    async def wait_closed(self) -> None:
        return None


class _FailingResponseStream(httpx.AsyncByteStream):
    def __init__(
        self,
        request: httpx.Request,
        error: type[httpx.TransportError] = httpx.ReadError,
    ) -> None:
        self._request = request
        self._error = error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        raise self._error("provider disconnected", request=self._request)
        yield b""  # pragma: no cover


def _routing_plan(
    *,
    managed_url: str = "http://litellm:4000",
    managed_provider: str = "openai",
    managed_local_provider_cleanup: bool = True,
    direct_routes: dict[str, LLMRoute] | None = None,
    direct_authorizations: dict[str, str] | None = None,
) -> LLMRoutingPlan:
    routing_plan = LLMRoutingPlan(
        managed_route=LLMRoute(
            base_url=managed_url,
            model_provider=managed_provider,
            mode="managed",
            local_provider_cleanup=managed_local_provider_cleanup,
        ),
        direct_routes=direct_routes or {},
    )
    return LLMRoutingPlan(
        managed_route=routing_plan.managed_route,
        direct_routes={
            route_key: replace(
                route, authorization=(direct_authorizations or {}).get(route_key)
            )
            for route_key, route in routing_plan.direct_routes.items()
        },
    )


def _direct_plan(
    base_url: str = "https://customer-provider.example",
    *,
    alias: str = "customer-alias",
    model_provider: str = "custom-model-provider",
    authorization: str | None = None,
    upstream_model_name: str | None = None,
    catalog_id: uuid.UUID | None = None,
) -> LLMRoutingPlan:
    return _routing_plan(
        direct_routes={
            alias: LLMRoute(
                base_url=base_url,
                model_provider=model_provider,
                upstream_model_name=upstream_model_name,
                catalog_id=catalog_id,
            )
        },
        direct_authorizations={alias: authorization} if authorization else None,
    )


_LLM_HEADERS = {
    "Content-Type": "application/json",
    "Authorization": "Bearer llm-token",
}
_HELLO = [{"role": "user", "content": "hello"}]


def _request(
    body: bytes | dict[str, object] = b'{"messages":[]}',
    *,
    method: str = "POST",
    path: str = "/v1/messages",
    headers: dict[str, str] | None = None,
) -> ParsedRequest:
    return {
        "method": method,
        "path": path,
        "route_path": path.split("?", 1)[0],
        "headers": {"Content-Type": "application/json"} if headers is None else headers,
        "body": body if isinstance(body, bytes) else orjson.dumps(body),
    }


_RATE_LIMIT_REQUEST = _request(
    {"messages": _HELLO},
    headers={**_LLM_HEADERS, "X-Request-ID": "trace-rate-limit"},
)

type _Handler = (
    Callable[[httpx.Request], httpx.Response]
    | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]
)


async def _forward(
    tmp_path: Path,
    handler: _Handler,
    request: ParsedRequest = _RATE_LIMIT_REQUEST,
    *,
    routing_plan: LLMRoutingPlan | None = None,
    rewrite_tool_use: bool = True,
    usage_attribution: LLMUsageAttribution | None = None,
    subagent_presets: Mapping[str, AgentPresetVersionRef] | None = None,
) -> tuple[str, list[LLMProxyError]]:
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=routing_plan or _routing_plan(),
        on_error=errors.append,
        rewrite_tool_use=rewrite_tool_use,
        usage_recorder=LLMUsageRecorder(usage_attribution, subagent_presets or {})
        if usage_attribution
        else None,
    )
    writer = _FakeWriter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        socket_proxy._client = client
        socket_proxy._direct_client = client
        await socket_proxy._forward_request(request, cast(asyncio.StreamWriter, writer))
    if socket_proxy._usage_recorder is not None:
        await socket_proxy._usage_recorder.drain()
    return writer.buffer.decode("utf-8"), errors


def _ok(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, headers={"Content-Type": "application/json"}, json={"ok": True}
    )


@pytest.mark.anyio
async def test_forward_request_streams_litellm_response(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ttft_logs: list[dict[str, object]] = []
    tracker = LLMGatewayLoadTracker()
    monkeypatch.setattr("tracecat.agent.sandbox.llm_proxy._proxy_load_tracker", tracker)

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "http://litellm:4000/v1/messages"
        assert request.headers["Authorization"] == "Bearer llm-token"
        payload = orjson.loads(request.content)
        assert "reasoning_effort" not in payload
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=(
                b'event: message_start\ndata: {"type":"message_start"}\n\n'
                b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
            ),
        )

    monotonic_values = iter([10.0, 10.025, 10.05, 10.075, 10.1, 10.125])
    monkeypatch.setattr(
        "tracecat.agent.sandbox.llm_proxy.time",
        SimpleNamespace(monotonic=lambda: next(monotonic_values, 10.125)),
    )

    def fake_info(message: str, **kwargs: object) -> None:
        if message == "LLM proxy first response chunk":
            ttft_logs.append(dict(kwargs))

    monkeypatch.setattr("tracecat.agent.sandbox.llm_proxy.logger.info", fake_info)
    ttft_metrics: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tracecat.agent.sandbox.llm_proxy.record_llm_ttft",
        lambda **kwargs: ttft_metrics.append(kwargs),
    )

    response_text, _ = await _forward(
        tmp_path,
        handler,
        _request({"stream": True, "messages": _HELLO}, headers=_LLM_HEADERS),
    )

    assert response_text.startswith("HTTP/1.1 200 OK")
    assert "text/event-stream" in response_text
    assert "event: message_start" in response_text
    assert "event: message_stop" in response_text
    assert len(ttft_logs) == 1
    assert ttft_logs[0]["request_counter"] == 1
    assert ttft_logs[0]["method"] == "POST"
    assert ttft_logs[0]["path"] == "/v1/messages"
    assert isinstance(ttft_logs[0]["trace_request_id"], str)
    assert ttft_logs[0]["ttft_ms"] == pytest.approx(25.0)
    # The helper builds the proxy without a backend label.
    assert ttft_metrics == [
        {"backend": "unknown", "route": "managed", "ttft_ms": pytest.approx(25.0)}
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["DELETE", "PUT", "PATCH", "CONNECT"])
async def test_forward_request_rejects_non_inference_methods(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    method: str,
) -> None:
    """The socket proxy must not forward destructive/admin methods to the gateway.

    The socket is reachable by untrusted in-jail code; inference is POST and
    catalog discovery is GET. Anything else gets a 405 without leaving the
    proxy, so host-attached gateway credentials can never drive destructive
    or administrative endpoints.
    """
    tracker = LLMGatewayLoadTracker()
    monkeypatch.setattr("tracecat.agent.sandbox.llm_proxy._proxy_load_tracker", tracker)

    forwarded: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        forwarded.append(request)
        return httpx.Response(200)

    response_text, _ = await _forward(
        tmp_path, handler, _request(b"{}", method=method, headers={})
    )

    assert forwarded == [], "denied method must not reach the gateway"
    assert response_text.startswith("HTTP/1.1 405")
    assert "HTTP method not allowed" in response_text


@pytest.mark.anyio
async def test_forward_request_returns_upstream_error_response(
    tmp_path: Path,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://litellm:4000/v1/messages/count_tokens"
        return httpx.Response(
            400,
            headers={"Content-Type": "application/json"},
            json={"error": "bad request"},
        )

    response_text, errors = await _forward(
        tmp_path,
        handler,
        _request(
            {"messages": _HELLO},
            path="/v1/messages/count_tokens",
            headers=_LLM_HEADERS,
        ),
    )

    assert response_text.startswith("HTTP/1.1 400 Bad Request")
    assert "X-Request-ID:" in response_text
    assert "bad request" in response_text
    assert errors == []


@pytest.mark.anyio
async def test_forward_request_emits_error_for_critical_upstream_http_error(
    tmp_path: Path,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://litellm:4000/v1/messages"
        return httpx.Response(
            429,
            headers={"Content-Type": "application/json"},
            json={"error": {"message": "provider quota exhausted"}},
        )

    response_text, errors = await _forward(
        tmp_path,
        handler,
        _request(
            {"messages": _HELLO},
            headers={**_LLM_HEADERS, "X-Request-ID": "trace-test-123"},
        ),
    )

    assert response_text.startswith("HTTP/1.1 429 Too Many Requests")
    assert "provider quota exhausted" in response_text
    assert len(errors) == 1
    error = errors[0]
    assert error.message == "LLM requests are temporarily rate limited; retry later"
    assert "provider quota exhausted" not in error.message
    assert error.classification.owner is RuntimeErrorOwner.PLATFORM
    assert error.classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED
    assert error.classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
async def test_forward_request_classifies_connect_failure_as_platform(
    tmp_path: Path,
) -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("gateway unavailable", request=request)

    _, errors = await _forward(tmp_path, handler, _request())

    # Nothing was sent, so the managed route retries the connect once.
    assert attempts == 2
    assert len(errors) == 1
    assert errors[0].classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_GATEWAY_UNAVAILABLE
    )
    assert errors[0].classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
async def test_forward_request_classifies_connect_timeout_as_gateway_unavailable(
    tmp_path: Path,
) -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectTimeout("connect timed out", request=request)

    _, errors = await _forward(tmp_path, handler, _request())

    assert attempts == 2
    assert len(errors) == 1
    assert errors[0].classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_GATEWAY_UNAVAILABLE
    )
    assert errors[0].classification.retry_disposition is RetryDisposition.RETRYABLE


_ROUTE_FAILURE_ATTRIBUTION = pytest.mark.parametrize(
    ("direct", "expected_owner", "expected_kind"),
    [
        (
            False,
            RuntimeErrorOwner.PLATFORM,
            RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED,
        ),
        (True, RuntimeErrorOwner.USER, RuntimeErrorKind.AGENT_EXECUTION_FAILED),
    ],
)


def _direct_or_managed(direct: bool) -> tuple[ParsedRequest, LLMRoutingPlan]:
    if direct:
        return _request(b'{"model":"customer-alias","messages":[]}'), _direct_plan()
    return _request(), _routing_plan()


@pytest.mark.anyio
@_ROUTE_FAILURE_ATTRIBUTION
async def test_forward_request_classifies_error_body_read_failure_by_route(
    tmp_path: Path,
    direct: bool,
    expected_owner: RuntimeErrorOwner,
    expected_kind: RuntimeErrorKind,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            request=request,
            stream=_FailingResponseStream(request),
        )

    request, plan = _direct_or_managed(direct)
    response_text, errors = await _forward(
        tmp_path, handler, request, routing_plan=plan
    )

    assert response_text.startswith("HTTP/1.1 502 ")
    assert len(errors) == 1
    assert errors[0].classification.owner is expected_owner
    assert errors[0].classification.kind is expected_kind
    assert errors[0].classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
@_ROUTE_FAILURE_ATTRIBUTION
async def test_forward_request_does_not_write_second_response_after_body_failure(
    tmp_path: Path,
    direct: bool,
    expected_owner: RuntimeErrorOwner,
    expected_kind: RuntimeErrorKind,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Length": "100"},
            request=request,
            stream=_FailingResponseStream(request),
        )

    request, plan = _direct_or_managed(direct)
    response_text, errors = await _forward(
        tmp_path, handler, request, routing_plan=plan
    )

    assert response_text.startswith("HTTP/1.1 200 OK")
    assert response_text.count("HTTP/1.1") == 1
    assert len(errors) == 1
    assert errors[0].classification.owner is expected_owner
    assert errors[0].classification.kind is expected_kind
    assert errors[0].classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["connect", "timeout"])
async def test_forward_request_classifies_direct_transport_failure(
    tmp_path: Path,
    failure: str,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://customer-provider.example/v1/messages"
        if failure == "connect":
            raise httpx.ConnectError("provider unavailable", request=request)
        raise httpx.ReadTimeout("provider timed out", request=request)

    request, plan = _direct_or_managed(True)
    _, errors = await _forward(tmp_path, handler, request, routing_plan=plan)

    assert len(errors) == 1
    assert errors[0].classification.owner is RuntimeErrorOwner.USER
    assert errors[0].classification.kind is (
        RuntimeErrorKind.AGENT_LLM_READ_TIMEOUT
        if failure == "timeout"
        else RuntimeErrorKind.AGENT_EXECUTION_FAILED
    )
    assert errors[0].classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
async def test_write_stream_response_emits_error_after_headers_sent(
    tmp_path: Path,
) -> None:
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    writer = _FakeWriter()

    async def broken_stream() -> AsyncIterator[bytes]:
        yield b'event: message_start\ndata: {"type":"message_start"}\n\n'
        raise RuntimeError("provider stream disconnected")

    await socket_proxy._write_response(
        cast(asyncio.StreamWriter, writer),
        status_code=200,
        reason_phrase="OK",
        headers={"Content-Type": "text/event-stream"},
        body_chunks=broken_stream(),
        trace_request_id="trace-test-456",
        route_path="/v1/messages",
    )

    response_text = writer.buffer.decode("utf-8")
    assert response_text.startswith("HTTP/1.1 200 OK")
    assert "event: error" in response_text
    assert "provider stream disconnected" in response_text
    assert [error.message for error in errors] == [
        "LLM stream failed: provider stream disconnected"
    ]
    assert errors[0].classification.owner is RuntimeErrorOwner.PLATFORM
    assert errors[0].classification.kind is RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error_type", "kind", "owner"),
    [
        (
            "throttling_error",
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
            RuntimeErrorOwner.USER,
        ),
        (
            "rate_limit_error",
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
            RuntimeErrorOwner.PLATFORM,
        ),
        (
            "budget_exceeded",
            RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED,
            RuntimeErrorOwner.USER,
        ),
        (
            "tracecat_llm_deployment_unavailable",
            RuntimeErrorKind.AGENT_LLM_GATEWAY_UNAVAILABLE,
            RuntimeErrorOwner.PLATFORM,
        ),
    ],
)
async def test_write_stream_response_classifies_typed_upstream_error_event(
    tmp_path: Path,
    error_type: str,
    kind: RuntimeErrorKind,
    owner: RuntimeErrorOwner,
) -> None:
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    writer = _FakeWriter()
    error_event = b"event: error\ndata: " + orjson.dumps(
        {
            "type": "error",
            "error": {"type": error_type, "message": "synthetic provider error"},
        }
    )

    async def upstream() -> AsyncIterator[bytes]:
        yield b'event: message_start\ndata: {"type":"message_start"}\n\n'
        yield error_event + b"\n\n"

    await socket_proxy._write_response(
        cast(asyncio.StreamWriter, writer),
        status_code=200,
        reason_phrase="OK",
        headers={"Content-Type": "text/event-stream"},
        body_chunks=llm_proxy._rewrite_sse_stream(
            upstream(), llm_proxy._sse_rewriter()
        ),
        trace_request_id="trace-test-upstream-error",
        route_path="/v1/messages",
    )

    assert writer.buffer.count(b"event: error") == 1
    assert error_event in writer.buffer
    assert [error.message for error in errors] == [
        "LLM stream failed: synthetic provider error"
    ]
    assert errors[0].classification.kind is kind
    assert errors[0].classification.owner is owner


@pytest.mark.anyio
async def test_write_stream_response_forwards_untyped_upstream_error_event(
    tmp_path: Path,
) -> None:
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    writer = _FakeWriter()
    error_event = (
        b'event: error\ndata: {"type":"error","error":'
        b'{"type":"overloaded_error","message":"synthetic"}}\n\n'
    )

    async def upstream() -> AsyncIterator[bytes]:
        yield error_event

    await socket_proxy._write_response(
        cast(asyncio.StreamWriter, writer),
        status_code=200,
        reason_phrase="OK",
        headers={"Content-Type": "text/event-stream"},
        body_chunks=llm_proxy._rewrite_sse_stream(
            upstream(), llm_proxy._sse_rewriter()
        ),
        trace_request_id="trace-test-overloaded",
        route_path="/v1/messages",
    )

    assert writer.buffer.endswith(error_event)
    assert errors == []


@pytest.mark.anyio
async def test_write_stream_response_surfaces_friendly_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "tracecat.agent.sandbox.llm_proxy.app_config.TRACECAT__LLM_PROXY_READ_TIMEOUT",
        600.0,
    )
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    writer = _FakeWriter()

    async def timed_out_stream() -> AsyncIterator[bytes]:
        yield b'event: message_start\ndata: {"type":"message_start"}\n\n'
        raise httpx.ReadTimeout("")

    await socket_proxy._write_response(
        cast(asyncio.StreamWriter, writer),
        status_code=200,
        reason_phrase="OK",
        headers={"Content-Type": "text/event-stream"},
        body_chunks=timed_out_stream(),
        trace_request_id="trace-test-timeout",
        route_path="/v1/messages",
    )

    expected_message = (
        "Model response timed out after 10 minutes without receiving data. "
        "Please retry the agent execution."
    )
    response_text = writer.buffer.decode("utf-8")
    assert response_text.startswith("HTTP/1.1 200 OK")
    assert "event: error" in response_text
    assert expected_message in response_text
    assert [error.message for error in errors] == [expected_message]
    assert errors[0].classification.owner is RuntimeErrorOwner.PLATFORM
    assert errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_READ_TIMEOUT


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["disconnect", "timeout"])
async def test_write_stream_response_keeps_direct_transport_failure_retryable(
    tmp_path: Path,
    failure: str,
) -> None:
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    writer = _FakeWriter()

    async def broken_stream() -> AsyncIterator[bytes]:
        yield b'event: message_start\ndata: {"type":"message_start"}\n\n'
        request = httpx.Request("POST", "https://customer-provider.example")
        if failure == "timeout":
            raise httpx.ReadTimeout("provider timed out", request=request)
        raise httpx.ReadError("provider disconnected", request=request)

    await socket_proxy._write_response(
        cast(asyncio.StreamWriter, writer),
        status_code=200,
        reason_phrase="OK",
        headers={"Content-Type": "text/event-stream"},
        body_chunks=broken_stream(),
        trace_request_id="trace-test-direct-transport",
        route_path="/v1/messages",
        route_is_direct=True,
    )

    assert len(errors) == 1
    assert errors[0].classification.owner is RuntimeErrorOwner.USER
    assert errors[0].classification.kind is (
        RuntimeErrorKind.AGENT_LLM_READ_TIMEOUT
        if failure == "timeout"
        else RuntimeErrorKind.AGENT_EXECUTION_FAILED
    )
    assert errors[0].classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize("content_type", ["application/json", "text/event-stream"])
async def test_write_response_ignores_transport_failure_after_client_disconnect(
    tmp_path: Path,
    content_type: str,
) -> None:
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    writer = _FakeWriter()

    async def disconnected_stream() -> AsyncIterator[bytes]:
        writer.close()
        request = httpx.Request("POST", "http://litellm:4000/v1/messages")
        raise httpx.ReadError("provider disconnected", request=request)
        yield b""  # pragma: no cover

    await socket_proxy._write_response(
        cast(asyncio.StreamWriter, writer),
        status_code=200,
        reason_phrase="OK",
        headers={"Content-Type": content_type},
        body_chunks=disconnected_stream(),
        trace_request_id="trace-test-client-disconnect",
        route_path="/v1/messages",
    )

    assert writer.buffer.count(b"HTTP/1.1") == 1
    assert errors == []


@pytest.mark.anyio
async def test_forward_request_strips_authorization_for_passthrough_upstream(
    tmp_path: Path,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://customer-litellm.example/v1/messages"
        assert "authorization" not in request.headers
        return _ok(request)

    response_text, _ = await _forward(
        tmp_path,
        handler,
        _request({"model": "customer-alias", "messages": _HELLO}, headers=_LLM_HEADERS),
        routing_plan=_direct_plan("https://customer-litellm.example"),
    )

    assert response_text.startswith("HTTP/1.1 200 OK")


def test_direct_route_strips_version_suffix(tmp_path: Path) -> None:
    """Passthrough strips a trailing /vN from the stored base_url so it does
    not collide with the /v1/... path the SDK clients emit."""
    routing_plan = _direct_plan("https://customer-litellm.example/v1/")

    assert (
        routing_plan.direct_routes["customer-alias"].base_url
        == "https://customer-litellm.example"
    )


def test_routing_plan_uses_managed_route_for_non_string_model() -> None:
    routing_plan = _direct_plan("https://customer-litellm.example")

    assert (
        routing_plan.resolve({"model": "customer-alias"}) is routing_plan.managed_route
    )


def test_managed_route_url_preserves_path(tmp_path: Path) -> None:
    """Non-passthrough talks to internal LiteLLM at a known host root and must
    not have any path segment trimmed."""
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(managed_url="http://litellm:4000/v1"),
    )

    assert socket_proxy.routing_plan.managed_route.base_url == "http://litellm:4000/v1"


@pytest.mark.anyio
async def test_passthrough_does_not_double_prefix_version_in_request_url(
    tmp_path: Path,
) -> None:
    """Customer base_url ending in /v1 + client path /v1/messages must not
    produce /v1/v1/messages, which the upstream rejects with 404."""
    received_urls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        received_urls.append(str(request.url))
        return _ok(request)

    await _forward(
        tmp_path,
        handler,
        _request({"model": "customer-alias", "messages": _HELLO}, headers=_LLM_HEADERS),
        routing_plan=_direct_plan("https://customer-litellm.example/v1"),
    )

    assert received_urls == ["https://customer-litellm.example/v1/messages"], (
        f"expected single /v1 prefix, got {received_urls[0]!r} — "
        "double-prefix causes upstream 404 'model not found'"
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("direct_alias", "upstream_model_name", "managed_model", "expected_direct"),
    [
        pytest.param(
            "customer-alias",
            None,
            "openai/gpt-5-mini::tracecat-subagent::analyst",
            (
                "https://customer-litellm.example/v1/messages",
                "Bearer sk-customer",
                "customer-alias",
            ),
            id="root-direct-subagent-gateway",
        ),
        pytest.param(
            "child-alias::tracecat-subagent::analyst",
            "child-alias",
            "openai/gpt-5-mini::tracecat-subagent::critic",
            (
                "https://customer-litellm.example/v1/messages",
                "Bearer sk-customer",
                "child-alias",
            ),
            id="subagent-direct-other-subagent-gateway",
        ),
    ],
)
async def test_passthrough_routes_only_exact_direct_model_key(
    tmp_path: Path,
    direct_alias: str,
    upstream_model_name: str | None,
    managed_model: str,
    expected_direct: tuple[str, str, str],
) -> None:
    """Only the exact passthrough model key bypasses managed LiteLLM; a
    passthrough subagent gets its own route, independent of other subagents."""
    received: list[tuple[str, str | None, str | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = orjson.loads(request.content)
        received.append(
            (
                str(request.url),
                request.headers.get("authorization"),
                payload.get("model"),
            )
        )
        return _ok(request)

    plan = _direct_plan(
        "https://customer-litellm.example/v1",
        alias=direct_alias,
        authorization="Bearer sk-customer",
        upstream_model_name=upstream_model_name,
    )
    for model in (direct_alias, managed_model):
        await _forward(
            tmp_path,
            handler,
            _request({"model": model, "messages": _HELLO}, headers=_LLM_HEADERS),
            routing_plan=plan,
        )

    assert received == [
        expected_direct,
        ("http://litellm:4000/v1/messages", "Bearer llm-token", managed_model),
    ]


_ANTHROPIC_ONLY_FIELDS: dict[str, object] = {
    "anthropic_beta": ["prompt-caching-2024-07-31"],
    "context_management": {"strategy": "summarize"},
    "output_config": {"task_budget": 2048},
    "output_format": {"type": "json_schema"},
}


@pytest.mark.anyio
async def test_forward_request_preserves_anthropic_fields_for_anthropic_upstream(
    tmp_path: Path,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://customer-litellm.example/v1/messages"
        payload = orjson.loads(request.content)
        assert payload["messages"] == _HELLO
        assert payload["thinking"] == {"type": "enabled", "budget_tokens": 1024}
        assert payload["reasoning_effort"] == "high"
        for field, value in _ANTHROPIC_ONLY_FIELDS.items():
            assert payload[field] == value
        return _ok(request)

    response_text, _ = await _forward(
        tmp_path,
        handler,
        _request(
            {
                "model": "claude-direct",
                "messages": _HELLO,
                "thinking": {"type": "enabled", "budget_tokens": 1024},
                "reasoning_effort": "high",
                **_ANTHROPIC_ONLY_FIELDS,
            },
            headers={"Content-Type": "application/json", "Content-Length": "112"},
        ),
        routing_plan=_direct_plan(
            "https://customer-litellm.example",
            alias="claude-direct",
            model_provider="anthropic",
        ),
    )

    assert response_text.startswith("HTTP/1.1 200 OK")


@pytest.mark.anyio
@pytest.mark.parametrize("local_provider_cleanup", [True, False])
async def test_managed_route_anthropic_only_field_cleanup(
    tmp_path: Path,
    local_provider_cleanup: bool,
) -> None:
    """Managed routes strip Anthropic-only fields locally unless the gateway
    owns provider cleanup."""

    path = "/v1/chat/completions" if local_provider_cleanup else "/v1/messages"

    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"http://litellm:4000{path}"
        payload = orjson.loads(request.content)
        for field, value in _ANTHROPIC_ONLY_FIELDS.items():
            if local_provider_cleanup:
                assert field not in payload
            else:
                assert payload[field] == value
        return _ok(request)

    response_text, _ = await _forward(
        tmp_path,
        handler,
        _request(
            {
                "model": "openai/gpt-5-mini::tracecat-subagent::analyst",
                "messages": _HELLO,
                **_ANTHROPIC_ONLY_FIELDS,
            },
            path=path,
            headers=_LLM_HEADERS,
        ),
        routing_plan=_routing_plan(
            managed_local_provider_cleanup=local_provider_cleanup
        ),
    )

    assert response_text.startswith("HTTP/1.1 200 OK")


@pytest.mark.anyio
async def test_forward_request_injects_passthrough_api_key_as_bearer_authorization(
    tmp_path: Path,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer sk-customer"
        return _ok(request)

    response_text, _ = await _forward(
        tmp_path,
        handler,
        _request({"model": "customer-alias", "messages": _HELLO}, headers=_LLM_HEADERS),
        routing_plan=_direct_plan(
            "https://customer-litellm.example", authorization="Bearer sk-customer"
        ),
    )

    assert response_text.startswith("HTTP/1.1 200 OK")


@pytest.mark.anyio
async def test_forward_request_short_circuits_event_logging_batch(
    tmp_path: Path,
) -> None:
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
    )
    writer = _FakeWriter()

    await socket_proxy._forward_request(
        {
            "method": "POST",
            "path": "/api/event_logging/batch",
            "route_path": "/api/event_logging/batch",
            "headers": {"Content-Type": "application/json"},
            "body": b"{}",
        },
        cast(asyncio.StreamWriter, writer),
    )

    response_text = writer.buffer.decode("utf-8")
    assert response_text.startswith("HTTP/1.1 204 No Content")


@pytest.mark.anyio
async def test_stop_closes_http_client_and_removes_socket(tmp_path: Path) -> None:
    socket_path = tmp_path / "llm.sock"
    socket_path.touch()
    socket_proxy = LLMSocketProxy(
        socket_path=socket_path,
        routing_plan=_routing_plan(),
    )
    socket_proxy._client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(204, request=request),
        )
    )

    await socket_proxy.stop()

    assert socket_proxy._client is None
    assert not socket_path.exists()


def _custom_provider_route() -> LLMRoute:
    return LLMRoute(
        base_url="https://customer-gateway.example",
        model_provider="custom-model-provider",
    )


def test_direct_route_drops_anthropic_beta_header() -> None:
    route = _custom_provider_route()
    request = route.prepare_forward_request(
        path="/v1/messages",
        headers={
            "Content-Type": "application/json",
            "anthropic-beta": (
                "claude-code-20250219,interleaved-thinking-2025-05-14,"
                "advanced-tool-use-2025-11-20"
            ),
        },
        body=b"{}",
        data={},
    )
    assert "anthropic-beta" not in request.headers
    assert request.headers["Content-Type"] == "application/json"


def test_anthropic_route_preserves_beta_header() -> None:
    route = LLMRoute(
        base_url="https://customer-gateway.example",
        model_provider="anthropic",
    )
    request = route.prepare_forward_request(
        path="/v1/messages",
        headers={"anthropic-beta": "advanced-tool-use-2025-11-20"},
        body=b"{}",
        data={},
    )
    assert request.headers["anthropic-beta"] == "advanced-tool-use-2025-11-20"


def test_direct_route_forwards_tools_untouched() -> None:
    # Tool defs flow raw, including tool-search fields like defer_loading —
    # verified tolerated by LiteLLM and Ollama Anthropic-compat endpoints.
    route = _custom_provider_route()
    data = {
        "model": "claude-4-6-sonnet",
        "tools": [
            {
                "name": "mcp__tracecat-registry__core__cases__list_cases",
                "description": "List cases",
                "input_schema": {"type": "object"},
                "defer_loading": True,
            }
        ],
    }
    request = route.prepare_forward_request(
        path="/v1/messages",
        headers={},
        body=orjson.dumps(data),
        data=data,
    )
    forwarded = orjson.loads(request.body)
    assert forwarded["tools"] == data["tools"]


def test_direct_route_forwards_messages_untouched() -> None:
    # Message content is never rewritten — tool_reference blocks flow raw
    # (verified tolerated by LiteLLM and Ollama Anthropic-compat endpoints).
    route = _custom_provider_route()
    data = {
        "model": "claude-4-6-sonnet",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_01",
                        "content": [
                            {
                                "type": "tool_reference",
                                "tool_name": "mcp__tracecat-registry__core__cases__list_cases",
                            },
                            {"type": "text", "text": "1 result"},
                        ],
                    }
                ],
            },
            {"role": "assistant", "content": "ok"},
        ],
    }
    request = route.prepare_forward_request(
        path="/v1/messages",
        headers={},
        body=orjson.dumps(data),
        data=data,
    )
    forwarded = orjson.loads(request.body)
    assert forwarded["messages"] == data["messages"]


def test_anthropic_route_preserves_tool_reference_blocks_and_tool_fields() -> None:
    route = LLMRoute(
        base_url="https://customer-gateway.example",
        model_provider="anthropic",
    )
    data = {
        "model": "claude-direct",
        "tools": [{"name": "t", "input_schema": {}, "defer_loading": True}],
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_01",
                        "content": [{"type": "tool_reference", "tool_name": "t"}],
                    }
                ],
            }
        ],
    }
    request = route.prepare_forward_request(
        path="/v1/messages",
        headers={},
        body=orjson.dumps(data),
        data=data,
    )
    assert orjson.loads(request.body) == data


@pytest.mark.anyio
@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("body_started", [True, False])
@pytest.mark.parametrize("content_type", ["text/event-stream", "application/json"])
async def test_read_timeout_records_safe_body_timing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    direct: bool,
    body_started: bool,
    content_type: str,
) -> None:
    monkeypatch.setattr(
        "tracecat.agent.sandbox.llm_proxy.app_config.TRACECAT__LLM_PROXY_READ_TIMEOUT",
        300.0,
    )
    errors: list[LLMProxyError] = []
    proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    log = Mock()
    monkeypatch.setattr("tracecat.agent.sandbox.llm_proxy.logger", log)
    now = 12.0
    monkeypatch.setattr("tracecat.agent.sandbox.llm_proxy.time.monotonic", lambda: now)

    async def stalled_body() -> AsyncIterator[bytes]:
        nonlocal now
        yield b""  # Empty chunks must not count as response data.
        if body_started:
            yield b"synthetic response content"
        now = 312.0
        raise httpx.ReadTimeout("synthetic sensitive diagnostic")

    writer = _FakeWriter()
    await proxy._write_response(
        cast(asyncio.StreamWriter, writer),
        status_code=200,
        reason_phrase="OK",
        headers={"Content-Type": content_type},
        body_chunks=stalled_body(),
        started_at=10.0,
        route_path="/v1/messages",
        route_is_direct=direct,
    )

    timeout_log = next(
        call
        for call in log.warning.call_args_list
        if call.args == ("LLM upstream read timed out",)
    )
    assert timeout_log.kwargs == {
        "route": "direct" if direct else "managed",
        "phase": "response_body",
        "read_timeout_seconds": 300.0,
        "response_body_started": body_started,
        "first_body_chunk_ms": 2000.0 if body_started else None,
        "time_since_last_chunk_ms": 300000.0 if body_started else None,
        "elapsed_ms": 302000.0,
    }
    assert len(errors) == 1
    assert errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_READ_TIMEOUT
    assert errors[0].classification.owner is (
        RuntimeErrorOwner.USER if direct else RuntimeErrorOwner.PLATFORM
    )
    assert errors[0].classification.retry_disposition is RetryDisposition.RETRYABLE
    assert "synthetic sensitive diagnostic" not in str(errors)
    assert "synthetic sensitive diagnostic" not in str(log.warning.call_args_list)
    assert writer.buffer.count(b"HTTP/1.1") == 1


@pytest.mark.anyio
@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("error_response", [True, False])
async def test_read_timeout_before_headers_records_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    direct: bool,
    error_response: bool,
) -> None:
    log = Mock()
    monkeypatch.setattr("tracecat.agent.sandbox.llm_proxy.logger", log)

    class StalledErrorBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"partial error body"
            raise httpx.ReadTimeout("synthetic sensitive diagnostic")

    async def handler(request: httpx.Request) -> httpx.Response:
        if error_response:
            return httpx.Response(503, stream=StalledErrorBody())
        raise httpx.ReadTimeout("synthetic sensitive diagnostic", request=request)

    response_text, errors = await _forward(
        tmp_path,
        handler,
        _request(b'{"model":"synthetic-model"}', headers={}),
        routing_plan=_direct_plan("https://provider.example", alias="synthetic-model")
        if direct
        else _routing_plan(),
    )
    timeout_log = next(
        call
        for call in log.warning.call_args_list
        if call.args == ("LLM upstream read timed out",)
    )
    assert timeout_log.kwargs["route"] == ("direct" if direct else "managed")
    assert timeout_log.kwargs["phase"] == (
        "error_body" if error_response else "response_headers"
    )
    assert timeout_log.kwargs["response_body_started"] is (
        None if error_response else False
    )
    assert timeout_log.kwargs["first_body_chunk_ms"] is None
    assert len(errors) == 1
    assert errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_READ_TIMEOUT
    assert errors[0].classification.owner is (
        RuntimeErrorOwner.USER if direct else RuntimeErrorOwner.PLATFORM
    )
    assert "synthetic sensitive diagnostic" not in str(errors)
    assert response_text.startswith("HTTP/1.1 504")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status_code", "error_type", "direct", "kind", "owner", "retryable"),
    [
        (
            401,
            "tracecat_llm_token_invalid",
            False,
            RuntimeErrorKind.AGENT_LLM_GATEWAY_AUTH_FAILED,
            RuntimeErrorOwner.PLATFORM,
            False,
        ),
        (
            401,
            "tracecat_llm_provider_auth_failed",
            False,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            403,
            "tracecat_llm_model_not_enabled",
            False,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            403,
            "tracecat_llm_provider_subscription_required",
            False,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            403,
            "tracecat_llm_provider_role_denied",
            False,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            401,
            "tracecat_llm_token_invalid",
            True,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            429,
            "budget_exceeded",
            False,
            RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            400,
            "budget_exceeded",
            False,
            RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            429,
            "budget_exceeded",
            True,
            RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            503,
            "tracecat_llm_budget_unavailable",
            False,
            RuntimeErrorKind.AGENT_LLM_BUDGET_UNAVAILABLE,
            RuntimeErrorOwner.PLATFORM,
            True,
        ),
        (
            503,
            "tracecat_llm_budget_unavailable",
            True,
            RuntimeErrorKind.AGENT_EXECUTION_FAILED,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            429,
            "rate_limit_error",
            False,
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
            RuntimeErrorOwner.PLATFORM,
            True,
        ),
        (
            429,
            "throttling_error",
            False,
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
            RuntimeErrorOwner.USER,
            True,
        ),
        (
            429,
            "cooldown",
            False,
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
            RuntimeErrorOwner.PLATFORM,
            True,
        ),
        (
            401,
            "auth_error",
            False,
            RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED,
            RuntimeErrorOwner.PLATFORM,
            True,
        ),
        (
            500,
            "tracecat_llm_token_invalid",
            False,
            RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED,
            RuntimeErrorOwner.PLATFORM,
            True,
        ),
        (
            504,
            "api_error",
            False,
            RuntimeErrorKind.AGENT_EXECUTOR_TIMED_OUT,
            RuntimeErrorOwner.PLATFORM,
            True,
        ),
        (
            403,
            "api_error",
            True,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            429,
            "rate_limit_error",
            True,
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
            RuntimeErrorOwner.USER,
            True,
        ),
        (
            503,
            "api_error",
            True,
            RuntimeErrorKind.AGENT_EXECUTION_FAILED,
            RuntimeErrorOwner.USER,
            False,
        ),
        (
            408,
            "api_error",
            True,
            RuntimeErrorKind.AGENT_EXECUTION_FAILED,
            RuntimeErrorOwner.USER,
            True,
        ),
        (
            504,
            "api_error",
            True,
            RuntimeErrorKind.AGENT_EXECUTION_FAILED,
            RuntimeErrorOwner.USER,
            True,
        ),
    ],
)
async def test_structured_gateway_http_attribution(
    tmp_path: Path,
    status_code: int,
    error_type: str,
    direct: bool,
    kind: RuntimeErrorKind,
    owner: RuntimeErrorOwner,
    retryable: bool,
) -> None:
    # Deliberately misleading text must never select classification, and
    # credential-shaped data must never enter durable failure text.
    body = orjson.dumps(
        {
            "error": {
                "type": error_type,
                "message": "budget_exceeded invalid JWT Bearer synthetic-secret",
            }
        }
    )
    response_text, errors = await _forward(
        tmp_path,
        lambda request: httpx.Response(status_code, content=body),
        _request(b'{"model":"synthetic-model"}', headers={}),
        routing_plan=_direct_plan("https://provider.example", alias="synthetic-model")
        if direct
        else _routing_plan(),
    )
    assert len(errors) == 1
    assert errors[0].classification.kind is kind
    assert errors[0].classification.owner is owner
    assert errors[0].classification.retry_disposition is (
        RetryDisposition.RETRYABLE if retryable else RetryDisposition.NON_RETRYABLE
    )
    assert "synthetic-secret" not in errors[0].message
    # SDK still receives the upstream HTTP response.
    assert body.decode() in response_text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "failure"),
    [
        ("/models", "auth"),
        ("/v1/models?limit=10", "rate_limit"),
        ("/models", "connect"),
        ("/v1/models?limit=10", "headers_timeout"),
        ("/models", "body_timeout"),
    ],
)
async def test_failed_discovery_does_not_consume_generation_failure_callback(
    tmp_path: Path,
    path: str,
    failure: str,
) -> None:
    errors: list[LLMProxyError] = []

    class StalledBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"data":'
            raise httpx.ReadTimeout("synthetic discovery timeout")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                401, json={"error": {"type": "tracecat_llm_token_invalid"}}
            )
        if failure == "connect":
            raise httpx.ConnectError("synthetic connection failure")
        if failure == "headers_timeout":
            raise httpx.ReadTimeout("synthetic discovery timeout")
        if failure == "body_timeout":
            return httpx.Response(200, stream=StalledBody())
        return httpx.Response(
            401 if failure == "auth" else 429, json={"error": "synthetic failure"}
        )

    proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        proxy._client = client
        proxy._direct_client = client
        await proxy._forward_request(
            {
                "method": "GET",
                "path": path,
                "route_path": path.split("?", 1)[0],
                "headers": {},
                "body": b"",
            },
            cast(asyncio.StreamWriter, _FakeWriter()),
        )
        assert errors == []
        await proxy._forward_request(
            {
                "method": "POST",
                "path": "/v1/messages",
                "route_path": "/v1/messages",
                "headers": {},
                "body": b"{}",
            },
            cast(asyncio.StreamWriter, _FakeWriter()),
        )
    assert len(errors) == 1
    assert (
        errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_GATEWAY_AUTH_FAILED
    )


@pytest.mark.parametrize(
    ("body", "expected_kind"),
    [
        (
            b'{"error":{"code":"insufficient_quota"}}',
            RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED,
        ),
        (
            b'{"error":{"type":"insufficient_quota"}}',
            RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED,
        ),
        (
            b'{"error":{"message":"budget_exceeded insufficient_quota"}}',
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
        ),
        (
            b'{"error":{"type":["budget_exceeded"]}}',
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
        ),
        (b"budget_exceeded", RuntimeErrorKind.AGENT_LLM_RATE_LIMITED),
        (b"", RuntimeErrorKind.AGENT_LLM_RATE_LIMITED),
    ],
)
def test_budget_classification_requires_structured_evidence(
    body: bytes,
    expected_kind: RuntimeErrorKind,
) -> None:
    assert (
        _http_error_classification(429, route_is_direct=True, body=body).kind
        is expected_kind
    )


@pytest.mark.parametrize(
    ("status_code", "direct", "body", "model", "kind", "retryable", "message"),
    [
        pytest.param(
            400,
            False,
            b'{"error":{"type":"BadRequestError","message":"secret-ish detail"}}',
            "vendor/example-model",
            RuntimeErrorKind.AGENT_EXECUTION_FAILED,
            False,
            "LLM provider rejected the request (HTTP 400, BadRequestError) "
            "for model vendor/example-model",
            id="safe-detail",
        ),
        pytest.param(
            400,
            False,
            b'{"error":{"type":"invalid_request_error","code":"unsupported_parameter"}}',
            None,
            RuntimeErrorKind.AGENT_EXECUTION_FAILED,
            False,
            "LLM provider rejected the request (HTTP 400, unsupported_parameter)",
            id="code-over-type",
        ),
        pytest.param(
            400,
            False,
            b'{"error":{"type":"sk-live-abc def with spaces!"}}',
            None,
            RuntimeErrorKind.AGENT_EXECUTION_FAILED,
            False,
            "LLM provider rejected the request (HTTP 400)",
            id="unsafe-token-dropped",
        ),
        pytest.param(
            503,
            False,
            b"",
            None,
            RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED,
            True,
            "Unclassified agent executor error: LLM gateway returned HTTP 503",
            id="managed-unclassified-no-body",
        ),
        pytest.param(
            504,
            True,
            b"",
            None,
            RuntimeErrorKind.AGENT_EXECUTION_FAILED,
            True,
            "LLM provider rejected the request (HTTP 504)",
            id="direct-timeout-status-retryable",
        ),
    ],
)
def test_generic_http_error_message(
    status_code: int,
    direct: bool,
    body: bytes,
    model: str | None,
    kind: RuntimeErrorKind,
    retryable: bool,
    message: str,
) -> None:
    classification = _http_error_classification(
        status_code, route_is_direct=direct, body=body, model=model
    )

    assert classification.kind is kind
    assert classification.retry_disposition is (
        RetryDisposition.RETRYABLE if retryable else RetryDisposition.NON_RETRYABLE
    )
    assert classification.message == message


@pytest.mark.parametrize(
    ("status_code", "error_type", "direct", "kind", "owner"),
    [
        pytest.param(
            500,
            "tracecat_llm_provider_unavailable",
            False,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_UNAVAILABLE,
            RuntimeErrorOwner.USER,
            id="managed-500-provider",
        ),
        pytest.param(
            502,
            "tracecat_llm_provider_unavailable",
            False,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_UNAVAILABLE,
            RuntimeErrorOwner.USER,
            id="managed-502-provider",
        ),
        pytest.param(
            503,
            "tracecat_llm_provider_unavailable",
            False,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_UNAVAILABLE,
            RuntimeErrorOwner.USER,
            id="managed-503-provider",
        ),
        pytest.param(
            503,
            "tracecat_llm_deployment_unavailable",
            False,
            RuntimeErrorKind.AGENT_LLM_GATEWAY_UNAVAILABLE,
            RuntimeErrorOwner.PLATFORM,
            id="managed-503-router-cooldown",
        ),
        pytest.param(
            502,
            None,
            False,
            RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED,
            RuntimeErrorOwner.PLATFORM,
            id="managed-502-untyped-stays-unclassified",
        ),
        pytest.param(
            504,
            "tracecat_llm_provider_unavailable",
            False,
            RuntimeErrorKind.AGENT_EXECUTOR_TIMED_OUT,
            RuntimeErrorOwner.PLATFORM,
            id="managed-504-still-timeout",
        ),
        pytest.param(
            500,
            None,
            False,
            RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED,
            RuntimeErrorOwner.PLATFORM,
            id="managed-500-untyped-gateway-bug",
        ),
        pytest.param(
            503,
            "tracecat_llm_provider_unavailable",
            True,
            RuntimeErrorKind.AGENT_EXECUTION_FAILED,
            RuntimeErrorOwner.USER,
            id="direct-503-unchanged",
        ),
    ],
)
def test_managed_5xx_classification(
    status_code: int,
    error_type: str | None,
    direct: bool,
    kind: RuntimeErrorKind,
    owner: RuntimeErrorOwner,
) -> None:
    error: dict[str, str] = {"message": "Bearer synthetic-secret upstream detail"}
    if error_type is not None:
        error["type"] = error_type
    classification = _http_error_classification(
        status_code, route_is_direct=direct, body=orjson.dumps({"error": error})
    )

    assert classification.kind is kind
    assert classification.owner is owner
    assert "synthetic-secret" not in classification.message
    if not direct:
        assert classification.retry_disposition is RetryDisposition.RETRYABLE


def test_managed_unclassified_http_error_keeps_gateway_message() -> None:
    classification = _http_error_classification(
        500,
        route_is_direct=False,
        body=orjson.dumps(
            {
                "error": {
                    "type": "None",
                    "message": "Catalog row abc is not enabled for this workspace "
                    "Bearer synthetic-secret",
                }
            }
        ),
    )

    assert classification.kind is RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert classification.message.startswith(
        "Unclassified agent executor error: LLM gateway returned HTTP 500: "
        "Catalog row abc is not enabled for this workspace"
    )
    assert "synthetic-secret" not in classification.message


@pytest.mark.parametrize("oversized", [False, True])
def test_error_classification_bounds_json_parsing(
    monkeypatch: pytest.MonkeyPatch, oversized: bool
) -> None:
    body = b'{"error":{"code":"insufficient_quota"}}'.ljust(
        MAX_LLM_ERROR_BODY_BYTES + int(oversized), b" "
    )
    parse = Mock(wraps=orjson.loads)
    monkeypatch.setattr(orjson, "loads", parse)

    classification = _http_error_classification(429, route_is_direct=False, body=body)

    if oversized:
        parse.assert_not_called()
        assert classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED
    else:
        parse.assert_called_once_with(body)
        assert classification.kind is RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("configuration", "direct", "failure"),
    [
        ("builtin", False, "auth"),
        ("custom", True, "auth"),
        ("custom", False, "budget"),
        ("builtin", True, "rate"),
        ("builtin", False, "connect"),
        ("custom", True, "connect"),
        ("custom", False, "headers_timeout"),
        ("builtin", True, "body_timeout"),
    ],
)
async def test_llm_metadata_follows_selected_route_on_all_failure_phases(
    tmp_path: Path,
    configuration: Literal["builtin", "custom"],
    direct: bool,
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tracecat.config.TRACECAT__SERVICE_KEY", "synthetic-signing-key-for-tests-only"
    )

    class StalledBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"data: {}\n\n"
            raise httpx.ReadTimeout("synthetic timeout")

    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "connect":
            raise httpx.ConnectError("synthetic failure")
        if failure == "headers_timeout":
            raise httpx.ReadTimeout("synthetic timeout")
        if failure == "body_timeout":
            return httpx.Response(
                200, headers={"Content-Type": "text/event-stream"}, stream=StalledBody()
            )
        return httpx.Response(
            401 if failure == "auth" else 429,
            json={
                "error": {
                    "type": "budget_exceeded"
                    if failure == "budget"
                    else "tracecat_llm_token_invalid"
                    if failure == "auth"
                    else "rate_limit_error"
                }
            },
        )

    selected_route = LLMRoute(
        base_url="https://provider.example",
        model_provider="custom-model-provider"
        if configuration == "custom"
        else "openai",
        mode="direct" if direct else "managed",
    )
    plan = LLMRoutingPlan(
        managed_route=LLMRoute(
            base_url="http://gateway", model_provider="root-provider", mode="managed"
        ),
        direct_routes={"synthetic-model": selected_route} if direct else {},
    )
    token = mint_llm_token(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        model="synthetic-root",
        provider="openai",
        usage=LLMUsageClaim(),
        routes={
            "synthetic-model": LLMRouteClaim(
                model="synthetic-model",
                provider=(
                    "openai" if configuration == "custom" else "custom-model-provider"
                )
                if direct
                else selected_route.model_provider,
            )
        },
    )
    _, errors = await _forward(
        tmp_path,
        handler,
        _request(
            b'{"model":"synthetic-model"}', headers={"Authorization": f"Bearer {token}"}
        ),
        routing_plan=plan,
    )
    assert len(errors) == 1
    classification = errors[0].classification
    assert errors[0].diagnostic == LLMErrorDiagnostics(
        route="direct" if direct else "managed", provider_configuration=configuration
    )
    assert "provider.example" not in classification.model_dump_json()
    assert "synthetic-model" not in classification.model_dump_json()
    if failure in {"headers_timeout", "body_timeout"}:
        assert classification.owner is (
            RuntimeErrorOwner.USER if direct else RuntimeErrorOwner.PLATFORM
        )
        assert classification.kind is RuntimeErrorKind.AGENT_LLM_READ_TIMEOUT


@pytest.fixture
def short_socket_path() -> Iterator[Path]:
    # pytest's per-test directory can exceed macOS's Unix socket path limit.
    with TemporaryDirectory() as directory:
        yield Path(directory) / "llm.sock"


@pytest.mark.anyio
@pytest.mark.parametrize("fail_on_cancel", [False, True])
async def test_stop_cancels_stream_before_closing_client(
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_on_cancel: bool,
) -> None:
    errors: list[LLMProxyError] = []
    reading = asyncio.Event()
    stream_closed = asyncio.Event()
    client_closed = asyncio.Event()

    class BlockingStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"data: ready\n\n"
            reading.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if fail_on_cancel:
                    # Some transports surface a read error during cancellation.
                    raise httpx.ReadError("stream closed during teardown") from None
                raise

        async def aclose(self) -> None:
            assert not client_closed.is_set()
            stream_closed.set()

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=BlockingStream(),
            )

        async def aclose(self) -> None:
            assert stream_closed.is_set()
            client_closed.set()

    client = httpx.AsyncClient(transport=Transport())
    client_kwargs: list[dict[str, object]] = []

    def make_client(**kwargs: object) -> httpx.AsyncClient:
        client_kwargs.append(kwargs)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    proxy = LLMSocketProxy(short_socket_path, _routing_plan(), errors.append)
    await proxy.start()
    reader, writer = await asyncio.open_unix_connection(proxy.socket_path)
    try:
        # Managed connections must expire before LiteLLM's 5s uvicorn keep-alive.
        limits = client_kwargs[0]["limits"]
        assert isinstance(limits, httpx.Limits)
        assert limits.keepalive_expiry is not None
        assert limits.keepalive_expiry < 5.0
        writer.write(b"POST /v1/messages HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        await asyncio.wait_for(reading.wait(), timeout=30)
        await asyncio.wait_for(proxy.stop(), timeout=30)
        response = await asyncio.wait_for(reader.read(), timeout=30)
        assert b"data: ready" in response
        assert b"event: error" not in response
        assert errors == []
        assert stream_closed.is_set()
        assert client_closed.is_set()
        assert not proxy._connection_tasks
        assert not proxy.socket_path.exists()
        await proxy.stop()
    finally:
        writer.close()
        await writer.wait_closed()
        await proxy.stop()


@pytest.mark.anyio
async def test_stop_closes_connection_canceled_before_handler_starts(
    tmp_path: Path,
) -> None:
    proxy = LLMSocketProxy(tmp_path / "llm.sock", _routing_plan())
    writer = _FakeWriter()
    proxy._accept_connection(asyncio.StreamReader(), cast(asyncio.StreamWriter, writer))

    await proxy.stop()

    assert writer.is_closing()
    assert not proxy._connection_tasks


@pytest.mark.anyio
async def test_restart_reports_active_stream_failure(short_socket_path: Path) -> None:
    errors: list[LLMProxyError] = []
    proxy = LLMSocketProxy(short_socket_path, _routing_plan(), errors.append)
    for _ in range(2):
        await proxy.start()
        try:
            writer = _FakeWriter()
            await proxy._write_response(
                cast(asyncio.StreamWriter, writer),
                status_code=200,
                reason_phrase="OK",
                headers={"Content-Type": "text/event-stream"},
                body_chunks=_FailingResponseStream(
                    httpx.Request("POST", "http://example.com"), httpx.ReadTimeout
                ),
                route_path="/v1/messages",
            )
            assert b"event: error" in writer.buffer
        finally:
            await proxy.stop()

    assert len(errors) == 2
    assert all(
        error.classification.owner == RuntimeErrorOwner.PLATFORM for error in errors
    )


def _tls_context(client: httpx.AsyncClient) -> ssl.SSLContext | None:
    transport = client._transport
    assert isinstance(transport, httpx.AsyncHTTPTransport)
    return transport._pool._ssl_context  # ty: ignore[missing-union-attribute]


@pytest.mark.anyio
async def test_proxy_clients_share_one_tls_context(short_socket_path: Path) -> None:
    """Both upstream clients reuse the process TLS context; the direct client
    is built on first use, keeps the outbound guard, and is closed by stop()."""
    context = llm_proxy._upstream_ssl_context()
    proxy = LLMSocketProxy(short_socket_path, _direct_plan())
    await proxy.start()
    try:
        managed = proxy._client
        assert managed is not None
        assert proxy._direct_client is None
        direct = proxy._direct_client_for_request()
        assert proxy._direct_client_for_request() is direct
        assert isinstance(direct._transport, OutboundHTTPTransport)
        assert direct.timeout == managed.timeout
        assert _tls_context(managed) is context
        assert _tls_context(direct) is context
    finally:
        await proxy.stop()
    assert direct.is_closed
    assert proxy._direct_client is None

    # A restarted proxy reuses the same context rather than reloading CAs.
    await proxy.start()
    try:
        assert proxy._client is not None
        assert _tls_context(proxy._client) is context
    finally:
        await proxy.stop()


@pytest.mark.anyio
async def test_stop_without_direct_client_closes_managed_client(
    short_socket_path: Path,
) -> None:
    """stop() must tolerate a direct client that was never created."""
    proxy = LLMSocketProxy(short_socket_path, _routing_plan())
    await proxy.start()
    managed = proxy._client
    await proxy.stop()
    assert managed is not None and managed.is_closed
    assert proxy._direct_client is None
    assert not proxy.socket_path.exists()


@pytest.mark.anyio
async def test_direct_client_is_created_only_for_direct_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Managed traffic never builds the direct client; direct traffic builds it
    once and passes the shared TLS context."""
    created: list[dict[str, object]] = []
    proxy = LLMSocketProxy(tmp_path / "llm.sock", _direct_plan())
    async with httpx.AsyncClient(transport=httpx.MockTransport(_ok)) as upstream:

        def make_direct_client(**kwargs: object) -> httpx.AsyncClient:
            created.append(kwargs)
            return upstream

        monkeypatch.setattr(
            llm_proxy, "create_outbound_http_client", make_direct_client
        )
        proxy._client = upstream
        for model in ("synthetic-managed", "synthetic-managed"):
            await proxy._forward_request(
                _request({"model": model}, headers=_LLM_HEADERS),
                cast(asyncio.StreamWriter, _FakeWriter()),
            )
        assert created == []
        assert proxy._direct_client is None

        for _ in range(2):
            await proxy._forward_request(
                _request({"model": "customer-alias"}, headers=_LLM_HEADERS),
                cast(asyncio.StreamWriter, _FakeWriter()),
            )
        assert len(created) == 1
        assert created[0]["verify"] is llm_proxy._upstream_ssl_context()
        assert proxy._direct_client is upstream


@pytest.mark.anyio
async def test_successful_managed_request_skips_diagnostic_token_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verify = Mock(
        side_effect=AssertionError("Success must not decode diagnostic tokens")
    )
    monkeypatch.setattr("tracecat.agent.sandbox.llm_proxy.verify_llm_token", verify)
    await _forward(
        tmp_path,
        lambda request: httpx.Response(200, content=b"ok"),
        _request(
            b'{"model":"synthetic-model"}',
            headers={"Authorization": "Bearer synthetic-token"},
        ),
        routing_plan=LLMRoutingPlan(
            managed_route=LLMRoute(
                base_url="http://gateway", model_provider="openai", mode="managed"
            ),
            direct_routes={},
        ),
    )
    verify.assert_not_called()


def _read_tool_use_response(streaming: bool) -> tuple[bytes, str]:
    """Return an upstream Messages response with a malformed Read input."""
    bad_input = {"file_path": "/skills/demo/references/api.md", "pages": ""}
    if streaming:
        upstream_body = (
            b'event: content_block_start\ndata: {"type":"content_block_start",'
            b'"index":0,"content_block":{"type":"tool_use","id":"toolu_1",'
            b'"name":"Read","input":{}}}\n\n'
            b'event: content_block_delta\ndata: {"type":"content_block_delta",'
            b'"index":0,"delta":{"type":"input_json_delta","partial_json":'
            + orjson.dumps(orjson.dumps(bad_input).decode())
            + b"}}\n\n"
            b'event: content_block_stop\ndata: {"type":"content_block_stop",'
            b'"index":0}\n\n'
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        )
        content_type = "text/event-stream"
    else:
        upstream_body = orjson.dumps(
            {
                "type": "message",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Read",
                        "input": bad_input,
                    }
                ],
            }
        )
        content_type = "application/json"
    return upstream_body, content_type


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [True, False])
async def test_forward_request_normalizes_read_tool_use_before_sandbox(
    tmp_path: Path, streaming: bool
) -> None:
    """Malformed Read inputs are fixed in the response the CLI validates."""
    upstream_body, content_type = _read_tool_use_response(streaming)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": content_type}, content=upstream_body
        )

    response_text, _ = await _forward(
        tmp_path, handler, _request({"stream": streaming, "messages": []})
    )

    head, _, body = response_text.encode().partition(b"\r\n\r\n")
    assert b"HTTP/1.1 200" in head
    assert b'"pages"' not in body
    assert b"/skills/demo/references/api.md" in body
    if not streaming:
        assert b"Content-Length" not in head
        payload = orjson.loads(body)
        assert payload["content"][0]["input"] == {
            "file_path": "/skills/demo/references/api.md"
        }


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [True, False])
async def test_forward_request_skips_tool_use_rewrite_when_disabled(
    tmp_path: Path, streaming: bool
) -> None:
    """Runtimes other than Claude Code receive upstream responses unchanged."""
    upstream_body, content_type = _read_tool_use_response(streaming)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": content_type}, content=upstream_body
        )

    response_text, _ = await _forward(
        tmp_path,
        handler,
        _request({"stream": streaming, "messages": []}),
        rewrite_tool_use=False,
    )

    head, _, body = response_text.encode().partition(b"\r\n\r\n")
    assert b"HTTP/1.1 200" in head
    assert body == upstream_body


@pytest.mark.anyio
async def test_forward_request_drops_stale_encoding_when_rewrite_disabled(
    tmp_path: Path,
) -> None:
    """Decoded JSON bodies must not keep the upstream compression headers."""
    upstream_body, content_type = _read_tool_use_response(streaming=False)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": content_type, "Content-Encoding": "gzip"},
            content=gzip.compress(upstream_body),
        )

    response_text, _ = await _forward(
        tmp_path,
        handler,
        _request({"stream": False, "messages": []}),
        rewrite_tool_use=False,
    )

    head, _, body = response_text.encode().partition(b"\r\n\r\n")
    assert b"HTTP/1.1 200" in head
    assert b"content-encoding" not in head.lower()
    assert b"content-length" not in head.lower()
    assert body == upstream_body


@pytest.mark.anyio
async def test_forward_request_classifies_stream_errors_when_rewrite_disabled(
    tmp_path: Path,
) -> None:
    """Turning off tool rewrites must not hide typed stream failures."""
    error_event = (
        b'event: error\ndata: {"type":"error","error":'
        b'{"type":"budget_exceeded","message":"synthetic"}}\n\n'
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, content=error_event
        )

    response_text, errors = await _forward(
        tmp_path,
        handler,
        _request({"stream": True, "messages": []}),
        rewrite_tool_use=False,
    )

    assert response_text.encode().endswith(error_event)
    assert [error.classification.kind for error in errors] == [
        RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED
    ]


@pytest.mark.anyio
async def test_rewrite_json_body_passes_through_oversized_bodies() -> None:
    chunk = b"x" * (1024 * 1024)
    chunks = [chunk] * 12

    async def source() -> AsyncIterator[bytes]:
        for item in chunks:
            yield item

    out = [piece async for piece in _rewrite_json_body(source())]

    assert b"".join(out) == b"".join(chunks)
    # 11 chunks are flushed as one buffered piece; the 12th streams through.
    assert len(out) == 2


@pytest.mark.anyio
async def test_forward_request_retries_rate_limited_request_until_success(
    tmp_path: Path,
) -> None:
    bodies: list[bytes] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        if len(bodies) < 3:
            return httpx.Response(429, json={"error": {"type": "rate_limit_error"}})
        return httpx.Response(200, json={"ok": True})

    response_text, errors = await _forward(tmp_path, handler)

    assert response_text.startswith("HTTP/1.1 200 OK")
    assert '"ok":true' in response_text
    assert "rate_limit_error" not in response_text
    assert errors == []
    assert len(bodies) == 3
    assert len(set(bodies)) == 1


@pytest.mark.anyio
async def test_forward_request_emits_rate_limit_after_bounded_retries(
    tmp_path: Path,
) -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # A pooled socket the gateway closed on its keep-alive timer.
            raise httpx.RemoteProtocolError(
                "Server disconnected without sending a response.", request=request
            )
        return httpx.Response(429, json={"error": {"type": "rate_limit_error"}})

    response_text, errors = await _forward(tmp_path, handler)

    # The pre-header connection drop is retried without using rate-limit budget.
    assert attempts == llm_proxy._MANAGED_RATE_LIMIT_MAX_ATTEMPTS + 1
    assert response_text.startswith("HTTP/1.1 429 Too Many Requests")
    assert response_text.count("HTTP/1.1") == 1
    assert len(errors) == 1
    assert errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED


@pytest.mark.anyio
async def test_forward_request_keeps_direct_rate_limit_budget(
    tmp_path: Path,
) -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, json={"error": {"type": "rate_limit_error"}})

    _, errors = await _forward(
        tmp_path,
        handler,
        _request({"model": "customer-alias", "messages": _HELLO}, headers=_LLM_HEADERS),
        routing_plan=_direct_plan(),
    )

    assert attempts == llm_proxy._RATE_LIMIT_MAX_ATTEMPTS
    assert len(errors) == 1
    assert errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED


@pytest.mark.anyio
async def test_forward_request_bounds_managed_rate_limit_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(llm_proxy, "_RATE_LIMIT_MAX_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(llm_proxy, "_MANAGED_RATE_LIMIT_MAX_WAIT_SECONDS", 0.025)
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            429,
            json={
                "error": {"type": "throttling_error", "message": "x", "retry_after": 1}
            },
        )

    _, errors = await _forward(tmp_path, handler)

    # Each wait is capped at 10ms, so the 25ms budget stops after three waits.
    assert attempts == 4
    assert len(errors) == 1
    assert errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED


@pytest.mark.anyio
async def test_forward_request_retries_connection_drop_after_rate_limit_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(llm_proxy, "_RATE_LIMIT_MAX_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(llm_proxy, "_MANAGED_RATE_LIMIT_MAX_WAIT_SECONDS", 0.025)
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            return httpx.Response(
                429,
                json={
                    "error": {
                        "type": "throttling_error",
                        "message": "x",
                        "retry_after": 1,
                    }
                },
            )
        if attempts == 4:
            # The rate-limit wait budget is spent; the drop has its own retry.
            raise httpx.ConnectError("connection refused", request=request)
        return _ok(request)

    response_text, errors = await _forward(tmp_path, handler)

    assert attempts == 5
    assert response_text.startswith("HTTP/1.1 200 OK")
    assert errors == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("headers", "body_retry_after", "expected"),
    [
        ({}, 7, "7"),
        ({}, 2.5, "2.5"),
        ({"Retry-After": "3"}, 7, "3"),
        ({}, "7", None),
        ({}, True, None),
        ({}, None, None),
    ],
)
async def test_forward_request_reads_managed_gateway_retry_after(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    body_retry_after: object,
    expected: str | None,
) -> None:
    hints: list[str | None] = []

    def record_wait(retry_state: RetryCallState) -> float:
        outcome = retry_state.outcome
        error = outcome.exception() if outcome is not None else None
        assert isinstance(error, _UpstreamRateLimited)
        hints.append(error.retry_after)
        return 0.0

    monkeypatch.setattr(llm_proxy, "_rate_limit_wait", record_wait)
    error: dict[str, object] = {"type": "throttling_error", "message": "x"}
    if body_retry_after is not None:
        error["retry_after"] = body_retry_after
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers=headers, json={"error": error})
        return _ok(request)

    response_text, errors = await _forward(tmp_path, handler)

    assert response_text.startswith("HTTP/1.1 200 OK")
    assert errors == []
    assert hints == [expected]


@pytest.mark.anyio
async def test_forward_request_ignores_body_retry_after_on_direct_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hints: list[str | None] = []

    def record_wait(retry_state: RetryCallState) -> float:
        outcome = retry_state.outcome
        error = outcome.exception() if outcome is not None else None
        assert isinstance(error, _UpstreamRateLimited)
        hints.append(error.retry_after)
        return 0.0

    monkeypatch.setattr(llm_proxy, "_rate_limit_wait", record_wait)
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                json={"error": {"type": "rate_limit_error", "retry_after": 7}},
            )
        return _ok(request)

    await _forward(
        tmp_path,
        handler,
        _request({"model": "customer-alias", "messages": _HELLO}, headers=_LLM_HEADERS),
        routing_plan=_direct_plan(),
    )

    assert hints == [None]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        (429, {"error": {"code": "insufficient_quota"}}),
        (429, {"error": {"type": "budget_exceeded"}}),
        (401, {"error": {"type": "auth_error"}}),
        (500, {"error": {"type": "internal"}}),
    ],
)
async def test_forward_request_does_not_retry_non_rate_limit_failures(
    tmp_path: Path,
    status_code: int,
    body: dict[str, object],
) -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(status_code, json=body)

    _, errors = await _forward(tmp_path, handler)

    assert attempts == 1
    assert len(errors) == 1
    assert errors[0].classification.kind is not RuntimeErrorKind.AGENT_LLM_RATE_LIMITED


@pytest.mark.anyio
async def test_forward_request_relays_gateway_budget_refusal_as_final(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"x-should-retry": "false"},
            json={"error": {"type": "budget_exceeded"}},
        )

    output, errors = await _forward(tmp_path, handler)

    assert output.startswith("HTTP/1.1 429")
    # The sandbox's SDK client reads this header and does not retry.
    assert "x-should-retry: false\r\n" in output
    assert errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED


def _rate_limited_retry_state(
    attempt_number: int, retry_after: str | None
) -> RetryCallState:
    retry_state = RetryCallState(AsyncRetrying(), None, (), {})
    retry_state.attempt_number = attempt_number
    error = _UpstreamRateLimited(retry_after)
    retry_state.set_exception((type(error), error, None))
    return retry_state


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [
        ("3", 3.0),
        ("0.5", 0.5),
        ("600", 20.0),
        ("0", 0.0),
    ],
)
def test_rate_limit_wait_honors_capped_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str,
    expected: float,
) -> None:
    monkeypatch.setattr(llm_proxy, "_RATE_LIMIT_MAX_DELAY_SECONDS", 20.0)

    assert _parse_retry_after(retry_after) == expected
    assert _rate_limit_wait(_rate_limited_retry_state(1, retry_after)) == expected


@pytest.mark.parametrize(
    "retry_after", [None, "Wed, 21 Oct 2015 07:28:00 GMT", "-1", "nan", "inf"]
)
def test_rate_limit_wait_falls_back_to_jittered_backoff(
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str | None,
) -> None:
    monkeypatch.setattr(llm_proxy, "_RATE_LIMIT_BASE_DELAY_SECONDS", 1.0)
    monkeypatch.setattr(llm_proxy, "_RATE_LIMIT_MAX_DELAY_SECONDS", 20.0)

    assert _parse_retry_after(retry_after) is None
    assert 1.0 <= _rate_limit_wait(_rate_limited_retry_state(1, retry_after)) <= 1.5
    assert 4.0 <= _rate_limit_wait(_rate_limited_retry_state(3, retry_after)) <= 4.5
    assert _rate_limit_wait(_rate_limited_retry_state(10, retry_after)) == 20.0


_SSE_MESSAGE_START = b'event: message_start\ndata: {"type":"message_start"}\n\n'
_SSE_MESSAGE_STOP = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'


class _CutSSEStream(httpx.AsyncByteStream):
    """SSE body that dies after its first event, like a gateway pod going away."""

    def __init__(self, error: type[httpx.TransportError]) -> None:
        self._error = error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _SSE_MESSAGE_START
        raise self._error("peer closed connection without sending complete message")


@pytest.mark.anyio
@pytest.mark.parametrize("error", [httpx.RemoteProtocolError, httpx.ReadError])
async def test_managed_stream_cut_after_headers_ends_stream_for_runtime_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: type[httpx.TransportError],
) -> None:
    """A managed mid-stream cut is not fatal and reaches the runtime as EOF.

    The Claude Code CLI recovers on its own from a clean EOF (re-stream, or keep
    completed blocks and continue). The fatal callback would cancel the turn
    first, and an SSE error event would force a non-streaming fallback.
    """
    log = Mock()
    monkeypatch.setattr("tracecat.agent.sandbox.llm_proxy.logger", log)
    upstream_request_ids: list[str | None] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        upstream_request_ids.append(request.headers.get("x-request-id"))
        return httpx.Response(
            200,
            headers={
                "Content-Type": "text/event-stream",
                "X-Tracecat-Gateway": "litellm-0/42",
            },
            stream=_CutSSEStream(error),
        )

    response_text, errors = await _forward(
        tmp_path,
        handler,
        _request({"stream": True, "messages": _HELLO}, headers=_LLM_HEADERS),
    )

    # The partial response already reached the runtime: no transparent retry.
    assert len(upstream_request_ids) == 1
    assert response_text.startswith("HTTP/1.1 200 OK")
    assert response_text.count("HTTP/1.1") == 1
    # The forwarded events end cleanly: nothing is appended after the cut.
    assert response_text.endswith(_SSE_MESSAGE_START.decode())
    assert "event: error" not in response_text
    assert errors == []

    stream_log = next(
        call
        for call in log.warning.call_args_list
        if call.args
        == (
            "LLM stream interrupted after headers sent, ending stream "
            "for runtime recovery",
        )
    )
    trace_request_id = upstream_request_ids[0]
    assert trace_request_id is not None
    assert f"X-Request-ID: {trace_request_id}" in response_text
    assert stream_log.kwargs["error_type"] == error.__name__
    assert stream_log.kwargs["route"] == "managed"
    assert stream_log.kwargs["trace_request_id"] == trace_request_id
    assert stream_log.kwargs["response_bytes"] == len(_SSE_MESSAGE_START)
    assert stream_log.kwargs["sse_events"] == 1
    assert stream_log.kwargs["saw_message_stop"] is False
    assert stream_log.kwargs["gateway_identity"] == "litellm-0/42"
    # Gateway pod and pid stay out of the in-jail runtime's response.
    assert "litellm-0/42" not in response_text
    assert stream_log.kwargs["stream_duration_ms"] >= 0
    # Progress fields stay content-free.
    assert "hello" not in str(log.mock_calls)


_PROVIDER_DROP_EVENT = (
    b"event: error\ndata: "
    + orjson.dumps(
        {
            "type": "error",
            "error": {
                "type": "tracecat_llm_provider_unavailable",
                "message": "The LLM provider is temporarily unavailable; retry later",
            },
        }
    )
    + b"\n\n"
)
_SSE_MESSAGE_STOP = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'


async def _write_managed_stream(
    socket_proxy: LLMSocketProxy,
    events: list[bytes],
    *,
    cut: type[httpx.TransportError] | None = None,
) -> bytes:
    """Stream ``events`` through the proxy once; optionally cut the body after."""

    async def upstream() -> AsyncIterator[bytes]:
        for event in events:
            yield event
        if cut is not None:
            raise cut("peer closed connection without sending complete message")

    writer = _FakeWriter()
    rewriter = llm_proxy._sse_rewriter()
    await socket_proxy._write_response(
        cast(asyncio.StreamWriter, writer),
        status_code=200,
        reason_phrase="OK",
        headers={"Content-Type": "text/event-stream"},
        body_chunks=llm_proxy._rewrite_sse_stream(upstream(), rewriter),
        trace_request_id="trace-test-stream-drop",
        route_path="/v1/messages",
        stream_rewriter=rewriter,
    )
    return bytes(writer.buffer)


@pytest.mark.anyio
async def test_provider_stream_drop_recovers_then_fails_as_provider_unavailable(
    tmp_path: Path,
) -> None:
    """A provider mid-stream drop ends the stream cleanly, up to the bound.

    The gateway's typed error is held back so the Claude Code CLI sees a clean
    EOF and re-streams. Once the recoveries run out, the event is forwarded and
    the turn fails with the provider's own classification.
    """
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )

    for _ in range(llm_proxy._MAX_STREAM_RECOVERIES):
        body = await _write_managed_stream(
            socket_proxy, [_SSE_MESSAGE_START, _PROVIDER_DROP_EVENT]
        )
        assert body.endswith(_SSE_MESSAGE_START)
        assert b"event: error" not in body
        assert errors == []

    body = await _write_managed_stream(
        socket_proxy, [_SSE_MESSAGE_START, _PROVIDER_DROP_EVENT]
    )

    assert body.endswith(_SSE_MESSAGE_START + _PROVIDER_DROP_EVENT)
    assert len(errors) == 1
    classification = errors[0].classification
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_PROVIDER_UNAVAILABLE
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
async def test_completed_stream_resets_stream_recoveries(tmp_path: Path) -> None:
    """The bound counts drops in a row; a completed response starts it over."""
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )

    for _ in range(llm_proxy._MAX_STREAM_RECOVERIES):
        await _write_managed_stream(
            socket_proxy, [_SSE_MESSAGE_START, _PROVIDER_DROP_EVENT]
        )
    await _write_managed_stream(socket_proxy, [_SSE_MESSAGE_START, _SSE_MESSAGE_STOP])
    for _ in range(llm_proxy._MAX_STREAM_RECOVERIES):
        body = await _write_managed_stream(
            socket_proxy, [_SSE_MESSAGE_START, _PROVIDER_DROP_EVENT]
        )
        assert b"event: error" not in body

    assert errors == []


@pytest.mark.anyio
async def test_completed_json_response_resets_stream_recoveries(
    tmp_path: Path,
) -> None:
    """A successful non-streaming model call also ends the run of drops."""
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )

    for _ in range(llm_proxy._MAX_STREAM_RECOVERIES):
        await _write_managed_stream(
            socket_proxy, [_SSE_MESSAGE_START, _PROVIDER_DROP_EVENT]
        )
    await socket_proxy._write_response(
        cast(asyncio.StreamWriter, _FakeWriter()),
        status_code=200,
        reason_phrase="OK",
        headers={"Content-Type": "application/json"},
        body_chunks=[b'{"type":"message","content":[]}'],
        method="POST",
        route_path="/v1/messages",
    )
    body = await _write_managed_stream(
        socket_proxy, [_SSE_MESSAGE_START, _PROVIDER_DROP_EVENT]
    )

    assert b"event: error" not in body
    assert errors == []


@pytest.mark.anyio
async def test_managed_stream_cut_fails_as_stream_interrupted_after_recoveries(
    tmp_path: Path,
) -> None:
    """Gateway connection cuts share the bound and fail as platform-owned."""
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )

    for _ in range(llm_proxy._MAX_STREAM_RECOVERIES):
        body = await _write_managed_stream(
            socket_proxy, [_SSE_MESSAGE_START], cut=httpx.ReadError
        )
        assert b"event: error" not in body
        assert errors == []

    body = await _write_managed_stream(
        socket_proxy, [_SSE_MESSAGE_START], cut=httpx.ReadError
    )

    assert b"event: error" in body
    assert b"peer closed connection" not in body
    assert len(errors) == 1
    classification = errors[0].classification
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_STREAM_INTERRUPTED
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
async def test_held_error_classifies_even_when_a_later_error_follows(
    tmp_path: Path,
) -> None:
    """A second error event in the same chunk cannot replace the held one."""
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    socket_proxy._stream_recoveries = llm_proxy._MAX_STREAM_RECOVERIES
    overloaded_event = (
        b'event: error\ndata: {"type":"error","error":'
        b'{"type":"overloaded_error","message":"synthetic"}}\n\n'
    )

    body = await _write_managed_stream(
        socket_proxy, [_SSE_MESSAGE_START, _PROVIDER_DROP_EVENT + overloaded_event]
    )

    assert body.endswith(_PROVIDER_DROP_EVENT)
    assert len(errors) == 1
    assert (
        errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_PROVIDER_UNAVAILABLE
    )


@pytest.mark.anyio
async def test_drop_after_completed_tool_call_is_not_recovered(
    tmp_path: Path,
) -> None:
    """The CLI would run a kept tool call without message_stop; fail instead."""
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    tool_block = (
        b"event: content_block_start\ndata: "
        + orjson.dumps(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "mcp__tracecat-registry__core__http_request",
                    "input": {},
                },
            }
        )
        + b"\n\nevent: content_block_stop\ndata: "
        + orjson.dumps({"type": "content_block_stop", "index": 0})
        + b"\n\n"
    )

    body = await _write_managed_stream(
        socket_proxy, [_SSE_MESSAGE_START, tool_block, _PROVIDER_DROP_EVENT]
    )

    assert body.endswith(_PROVIDER_DROP_EVENT)
    assert len(errors) == 1
    assert (
        errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_PROVIDER_UNAVAILABLE
    )


@pytest.mark.anyio
async def test_other_typed_stream_errors_are_not_recovered(tmp_path: Path) -> None:
    """Only provider drops re-stream; gateway capacity errors still fail at once."""
    errors: list[LLMProxyError] = []
    socket_proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=_routing_plan(),
        on_error=errors.append,
    )
    deployment_event = (
        b"event: error\ndata: "
        + orjson.dumps(
            {
                "type": "error",
                "error": {
                    "type": "tracecat_llm_deployment_unavailable",
                    "message": "synthetic",
                },
            }
        )
        + b"\n\n"
    )

    body = await _write_managed_stream(
        socket_proxy, [_SSE_MESSAGE_START, deployment_event]
    )

    assert body.endswith(deployment_event)
    assert len(errors) == 1
    assert (
        errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_GATEWAY_UNAVAILABLE
    )


@pytest.mark.anyio
async def test_direct_stream_cut_after_headers_keeps_user_attribution(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_CutSSEStream(httpx.RemoteProtocolError),
        )

    request, plan = _direct_or_managed(True)
    _, errors = await _forward(tmp_path, handler, request, routing_plan=plan)

    assert len(errors) == 1
    assert errors[0].classification.kind is RuntimeErrorKind.AGENT_EXECUTION_FAILED
    assert errors[0].classification.owner is RuntimeErrorOwner.USER


@pytest.mark.anyio
async def test_completed_stream_logs_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = Mock()
    monkeypatch.setattr("tracecat.agent.sandbox.llm_proxy.logger", log)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=_SSE_MESSAGE_START + _SSE_MESSAGE_STOP,
        )

    _, errors = await _forward(
        tmp_path,
        handler,
        _request(
            {"stream": True, "messages": _HELLO},
            headers={**_LLM_HEADERS, "X-Request-ID": "trace-complete"},
        ),
    )

    assert errors == []
    finished = next(
        call
        for call in log.info.call_args_list
        if call.args == ("LLM proxy stream finished",)
    )
    assert finished.kwargs["trace_request_id"] == "trace-complete"
    assert finished.kwargs["response_bytes"] == len(
        _SSE_MESSAGE_START + _SSE_MESSAGE_STOP
    )
    assert finished.kwargs["sse_events"] == 2
    assert finished.kwargs["saw_message_stop"] is True
    assert finished.kwargs["gateway_identity"] is None


@pytest.mark.anyio
async def test_forward_request_retries_managed_connect_error_once(
    tmp_path: Path,
) -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # A gateway pod that stopped listening before endpoints updated.
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json={"ok": True})

    response_text, errors = await _forward(tmp_path, handler)

    assert attempts == 2
    assert response_text.startswith("HTTP/1.1 200 OK")
    assert errors == []


@pytest.mark.anyio
async def test_forward_request_retries_managed_connect_timeout_once(
    tmp_path: Path,
) -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectTimeout("connect timed out", request=request)
        return httpx.Response(200, json={"ok": True})

    response_text, errors = await _forward(tmp_path, handler)

    assert attempts == 2
    assert response_text.startswith("HTTP/1.1 200 OK")
    assert errors == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error_type", [httpx.ConnectError, httpx.ConnectTimeout], ids=["connect", "timeout"]
)
async def test_forward_request_does_not_retry_direct_connect_failure(
    tmp_path: Path,
    error_type: type[httpx.TransportError],
) -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise error_type("connect failed", request=request)

    request, plan = _direct_or_managed(True)
    _, errors = await _forward(tmp_path, handler, request, routing_plan=plan)

    assert attempts == 1
    assert len(errors) == 1
    assert errors[0].classification.owner is RuntimeErrorOwner.USER


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("direct", "inbound_headers", "expected"),
    [
        (False, {}, "generated"),
        (False, {"x-request-id": "trace-inbound"}, "trace-inbound"),
        # Oversized or unsafe runtime-chosen IDs are replaced, not forwarded.
        (False, {"x-request-id": "t" * 129}, "generated"),
        (False, {"x-request-id": "trace id\twith spaces"}, "generated"),
        (True, {}, None),
    ],
)
async def test_forward_request_sends_trace_request_id_to_gateway(
    tmp_path: Path,
    direct: bool,
    inbound_headers: dict[str, str],
    expected: str | None,
) -> None:
    sent: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get_list("x-request-id"))
        return _ok(request)

    request, plan = _direct_or_managed(direct)
    request = cast(
        ParsedRequest, {**request, "headers": {**_LLM_HEADERS, **inbound_headers}}
    )
    response_text, _ = await _forward(tmp_path, handler, request, routing_plan=plan)

    if expected is None:
        assert sent == [[]]
    elif expected == "generated":
        assert len(sent[0]) == 1
        assert sent[0][0] != inbound_headers.get("x-request-id")
        assert str(uuid.UUID(sent[0][0])) == sent[0][0]
        assert f"X-Request-ID: {sent[0][0]}" in response_text
    else:
        assert sent == [[expected]]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "root_provider, child_provider, root_configuration, child_configuration",
    [
        ("openai", "custom-model-provider", "builtin", "custom"),
        ("custom-model-provider", "anthropic", "custom", "builtin"),
    ],
)
async def test_routing_plan_derives_diagnostics_from_root_and_subagent_providers(
    root_provider: str,
    child_provider: str,
    root_configuration: ProviderConfiguration,
    child_configuration: ProviderConfiguration,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = SandboxAgentConfig(
        model_name="synthetic-root", model_provider=root_provider
    )
    subagents = [
        SandboxSubagentConfig(
            alias="synthetic-child",
            description="Synthetic child",
            prompt="Synthetic prompt",
            model_route="synthetic-child-route",
            config=SandboxAgentConfig(
                # The signed token, not a reconstructed config index, is authoritative.
                model_name="synthetic-model",
                model_provider=root_provider,
            ),
            mcp_auth_token="synthetic-token",
        )
    ]
    monkeypatch.setattr(
        app_config, "TRACECAT__SERVICE_KEY", "synthetic-signing-key-for-tests-only"
    )
    token = mint_llm_token(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        model="synthetic-root",
        provider=root_provider,
        usage=LLMUsageClaim(),
        routes={
            "synthetic-child-route": LLMRouteClaim(
                model="synthetic-model", provider=child_provider
            )
        },
    )
    plan = build_llm_routing_plan(config, subagents)
    headers = {"authorization": f"Bearer {token}"}
    # Materialization preserves transport selection.
    plan = await materialize_routing_plan(plan, None)
    assert plan.error_diagnostics(
        get_litellm_route_model(
            model_provider=root_provider, model_name="synthetic-root"
        ),
        headers,
    ) == LLMErrorDiagnostics(route="managed", provider_configuration=root_configuration)
    assert plan.error_diagnostics(
        "synthetic-child-route", headers
    ) == LLMErrorDiagnostics(
        route="managed", provider_configuration=child_configuration
    )
    assert plan.error_diagnostics("unrecognized-route", headers) == LLMErrorDiagnostics(
        route="managed", provider_configuration=root_configuration
    )
    assert (
        plan.error_diagnostics(None, headers).provider_configuration
        == root_configuration
    )

    selected = plan.resolve("synthetic-child-route")
    assert selected is plan.managed_route
    assert not selected.local_provider_cleanup
    for model in (None, "unrecognized-route", 123):
        assert plan.resolve(model) is plan.managed_route
        assert (
            plan.error_diagnostics(model, headers).provider_configuration
            == root_configuration
        )
    body = b'{"model":"synthetic-child-route","thinking":{"type":"enabled"}}'
    request = selected.prepare_forward_request(
        path="/v1/messages",
        headers={"Authorization": "Bearer synthetic-token"},
        body=body,
        data=orjson.loads(body),
    )
    assert request.url == plan.managed_route.forward_url("/v1/messages")
    assert request.headers["Authorization"] == "Bearer synthetic-token"
    assert request.body == body


@pytest.mark.anyio
async def test_routing_plan_invalid_diagnostic_token_does_not_block_forwarding(
    tmp_path: Path,
) -> None:
    plan = build_llm_routing_plan(
        SandboxAgentConfig(model_name="synthetic-model", model_provider="openai")
    )
    assert plan.error_diagnostics(
        "synthetic-model", {"Authorization": "Bearer synthetic-invalid-token"}
    ) == LLMErrorDiagnostics(route="managed")
    assert plan.resolve("synthetic-model") is plan.managed_route

    response_text, errors = await _forward(
        tmp_path,
        lambda request: httpx.Response(500, json={"error": {"type": "synthetic"}}),
        _request(
            b'{"model":"synthetic-model"}',
            headers={"Authorization": "Bearer synthetic-invalid-token"},
        ),
        routing_plan=plan,
    )
    assert response_text.startswith("HTTP/1.1 500")
    assert len(errors) == 1


def test_routing_plan_keys_the_smallest_context_window_by_request_model() -> None:
    def subagent(
        alias: str,
        model_name: str,
        max_input_tokens: int | None,
        route: str | None = None,
    ) -> SandboxSubagentConfig:
        return SandboxSubagentConfig(
            alias=alias,
            description="Child.",
            prompt="Child.",
            config=SandboxAgentConfig(model_name=model_name, model_provider="openai", max_input_tokens=max_input_tokens),
            mcp_auth_token="synthetic-token",
            model_route=route,
        )  # fmt: skip

    plan = build_llm_routing_plan(
        SandboxAgentConfig(
            model_name="synthetic-shared",
            model_provider="openai",
            max_input_tokens=5000,
        ),
        [
            subagent("small", "synthetic-shared", 1000),
            subagent("unsized", "synthetic-shared", None),
            subagent("large", "synthetic-shared", 9000),
            subagent("scoped", "synthetic-child", 2000, "synthetic-child-route"),
            subagent("unsized-own", "synthetic-unsized", None),
        ],
    )

    shared = get_litellm_route_model(
        model_provider="openai", model_name="synthetic-shared"
    )
    assert plan.max_input_tokens_by_model == {
        shared: 1000,
        "synthetic-child-route": 2000,
    }


_HI = {"role": "user", "content": "hello"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("max_input_tokens", "messages", "message"),
    [
        pytest.param(200_000, [_HI, {"role": "assistant", "content": "hi"}, _HI],
                     "The prompt exceeds the model's context window of 200,000 tokens; start a new session or reduce the input", id="catalog-window"),
        pytest.param(None, [_HI, {"role": "assistant", "content": "hi"}, _HI],
                     "The prompt exceeds the model's context window; start a new session or reduce the input", id="no-catalog-window"),
        # The first call overflowing means the window cannot fit the agent itself.
        pytest.param(32_768, [_HI], "The model's context window of 32,768 tokens is too small for this agent's instructions and tools; choose a model with a larger window or reduce instructions and tools", id="first-call"),
    ],
)  # fmt: skip
async def test_context_window_overflow_names_the_model_limit(
    tmp_path: Path,
    max_input_tokens: int | None,
    messages: list[dict[str, str]],
    message: str,
) -> None:
    plan = await materialize_routing_plan(
        build_llm_routing_plan(
            SandboxAgentConfig(
                model_name="synthetic-model",
                # No LiteLLM route prefix, so the request model is the route key.
                model_provider="synthetic-provider",
                max_input_tokens=max_input_tokens,
            )
        ),
        None,
    )

    response_text, errors = await _forward(
        tmp_path,
        lambda request: httpx.Response(
            400, json={"error": {"type": "tracecat_llm_context_window_exceeded"}}
        ),
        _request(orjson.dumps({"model": "synthetic-model", "messages": messages})),
        routing_plan=plan,
    )

    assert response_text.startswith("HTTP/1.1 400")
    [error] = errors
    classification = error.classification
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_CONTEXT_WINDOW_EXCEEDED
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.message == message


def test_direct_openai_context_length_code_is_a_context_window_overflow() -> None:
    classification = _http_error_classification(
        400,
        route_is_direct=True,
        body=orjson.dumps(
            {
                "error": {
                    "type": "invalid_request_error",
                    "code": "context_length_exceeded",
                }
            }
        ),
        model="synthetic-model",
        max_input_tokens=32_768,
    )

    assert classification.kind is RuntimeErrorKind.AGENT_LLM_CONTEXT_WINDOW_EXCEEDED
    assert "32,768 tokens" in classification.message


@pytest.fixture
def span_exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    # Initialization replaces the process-global propagator; restore it after.
    propagator = get_global_textmap()
    shutdown_platform_tracing()
    monkeypatch.setattr(app_config, "TRACECAT__PLATFORM_OTEL_ENABLED", True)
    exporter = InMemorySpanExporter()
    initialize_platform_tracing("tracecat-test", exporter=exporter)
    yield exporter
    shutdown_platform_tracing()
    set_global_textmap(propagator)


def _upstream_spans(exporter: InMemorySpanExporter) -> list[ReadableSpan]:
    return [
        span
        for span in exporter.get_finished_spans()
        if span.name == "tracecat.agent.llm_proxy.upstream"
    ]


@pytest.mark.anyio
async def test_upstream_span_records_streamed_response_without_content(
    tmp_path: Path,
    span_exporter: InMemorySpanExporter,
) -> None:
    """One client span per upstream request carries the trace request ID,
    status, sizes, stream timings and a first-byte event, but no URL,
    credential or content."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=httpx.ByteStream(_SSE_MESSAGE_START + _SSE_MESSAGE_STOP),
        )

    _, errors = await _forward(
        tmp_path,
        handler,
        _request(
            {"stream": True, "messages": _HELLO},
            path="/v1/messages?beta=true",
            headers={**_LLM_HEADERS, "X-Request-ID": "trace-span"},
        ),
    )

    assert errors == []
    [span] = _upstream_spans(span_exporter)
    assert span.kind is SpanKind.CLIENT
    assert span.status.status_code is StatusCode.UNSET
    attributes = dict(span.attributes or {})
    ttft_ms = attributes.pop("tracecat.agent.llm_proxy.response.ttft_ms")
    stream_duration_ms = attributes.pop(
        "tracecat.agent.llm_proxy.response.stream_duration_ms"
    )
    assert isinstance(ttft_ms, float)
    assert isinstance(stream_duration_ms, float)
    assert 0 <= ttft_ms <= stream_duration_ms
    assert attributes == {
        "http.request.method": "POST",
        "http.route": "/v1/messages",
        "tracecat.agent.llm_proxy.route": "managed",
        "tracecat.agent.llm_proxy.trace_request_id": "trace-span",
        "tracecat.agent.llm_proxy.attempt": 1,
        "http.response.status_code": 200,
        "http.response.body.size": len(_SSE_MESSAGE_START + _SSE_MESSAGE_STOP),
        "tracecat.agent.llm_proxy.response.chunks": 1,
        "tracecat.agent.llm_proxy.response.sse_events": 2,
        "tracecat.agent.llm_proxy.response.saw_message_stop": True,
    }
    [event] = span.events
    assert event.name == "tracecat.agent.llm_proxy.first_byte"
    assert span.start_time is not None
    assert span.end_time is not None
    assert span.start_time <= event.timestamp <= span.end_time
    exported = str(span.to_json())
    for secret in ("hello", "llm-token", "litellm", "message_start"):
        assert secret not in exported


@pytest.mark.anyio
async def test_upstream_span_per_rate_limited_attempt(
    tmp_path: Path,
    span_exporter: InMemorySpanExporter,
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("connection refused", request=request)
        if attempts == 2:
            return httpx.Response(429, json={"error": {"type": "rate_limit_error"}})
        return _ok(request)

    _, errors = await _forward(tmp_path, handler)

    assert errors == []
    spans = _upstream_spans(span_exporter)
    assert [
        (span.attributes or {})["tracecat.agent.llm_proxy.attempt"] for span in spans
    ] == [1, 2, 3]
    assert [
        (span.attributes or {})["tracecat.agent.llm_proxy.trace_request_id"]
        for span in spans
    ] == ["trace-rate-limit"] * 3
    dropped, limited, ok = spans
    assert dropped.status.status_code is StatusCode.ERROR
    assert (dropped.attributes or {})["error.type"] == "ConnectError"
    assert "http.response.status_code" not in (dropped.attributes or {})
    assert limited.status.status_code is StatusCode.ERROR
    assert (limited.attributes or {})["error.type"] == "429"
    assert (limited.attributes or {})["http.response.status_code"] == 429
    assert ok.status.status_code is StatusCode.UNSET
    assert "error.type" not in (ok.attributes or {})
    # JSON responses are not streams, so they carry no stream timings.
    assert "tracecat.agent.llm_proxy.response.ttft_ms" not in (ok.attributes or {})
    assert "tracecat.agent.llm_proxy.response.stream_duration_ms" not in (
        ok.attributes or {}
    )


@pytest.mark.anyio
async def test_upstream_span_fails_on_stream_cut_after_headers(
    tmp_path: Path,
    span_exporter: InMemorySpanExporter,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_CutSSEStream(httpx.RemoteProtocolError),
        )

    _, errors = await _forward(
        tmp_path,
        handler,
        _request({"stream": True, "messages": _HELLO}, headers=_LLM_HEADERS),
    )

    # The cut is recovered by the runtime, but the upstream call still failed.
    assert errors == []
    [span] = _upstream_spans(span_exporter)
    attributes = span.attributes or {}
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description is None
    assert attributes["error.type"] == "RemoteProtocolError"
    assert attributes["http.response.status_code"] == 200
    assert attributes["tracecat.agent.llm_proxy.response.chunks"] == 1
    assert isinstance(attributes["tracecat.agent.llm_proxy.response.ttft_ms"], float)
    assert isinstance(
        attributes["tracecat.agent.llm_proxy.response.stream_duration_ms"], float
    )
    assert attributes["tracecat.agent.llm_proxy.response.sse_events"] == 1
    assert attributes["tracecat.agent.llm_proxy.response.saw_message_stop"] is False
    assert [event.name for event in span.events] == [
        "tracecat.agent.llm_proxy.first_byte"
    ]
    assert "peer closed" not in str(span.to_json())


@pytest.mark.anyio
async def test_upstream_span_joins_the_trace_the_proxy_started_in(
    short_socket_path: Path,
    span_exporter: InMemorySpanExporter,
) -> None:
    """Connection handlers inherit the context of `start()`, so upstream spans
    are children of the agent run span that started the proxy."""
    tracing = get_platform_tracing()
    assert tracing is not None
    proxy = LLMSocketProxy(short_socket_path, _routing_plan())
    with tracing.tracer("test").start_as_current_span("agent-run") as parent:
        await proxy.start()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_ok)) as client:
        proxy._client = client
        reader, writer = await asyncio.open_unix_connection(proxy.socket_path)
        try:
            writer.write(b"POST /v1/messages HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), timeout=30)
        finally:
            writer.close()
            await writer.wait_closed()
            await proxy.stop()

    assert response.startswith(b"HTTP/1.1 200 OK")
    [span] = _upstream_spans(span_exporter)
    assert span.parent is not None
    assert span.parent.span_id == parent.get_span_context().span_id
    assert span.context is not None
    assert span.context.trace_id == parent.get_span_context().trace_id


def test_importing_llm_proxy_does_not_load_agent_service() -> None:
    """Importing llm_proxy must not eagerly pull in AgentManagementService."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, tracecat.agent.sandbox.llm_proxy; "
                "assert 'tracecat.agent.service' not in sys.modules; "
                "assert 'tracecat.agent.sandbox.llm_routing' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


async def _send_unix_post(
    socket_path: Path,
    body: bytes,
    *,
    authorization: str,
) -> bytes:
    reader, writer = await asyncio.open_unix_connection(socket_path)
    try:
        request = (
            b"POST /v1/messages HTTP/1.1\r\n"
            b"Host: localhost\r\n"
            b"Content-Type: application/json\r\n"
            + f"Authorization: {authorization}\r\n".encode("ascii")
            + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
            + body
        )
        writer.write(request)
        await writer.drain()
        return await asyncio.wait_for(reader.read(), timeout=30)
    finally:
        writer.close()
        await writer.wait_closed()


class _MockHTTPTransport(httpx.AsyncHTTPTransport):
    """In-memory AsyncHTTPTransport test double with verified TLS context."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        super().__init__(verify=llm_proxy._upstream_ssl_context())
        self._handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return self._handler(request)


class _MockOutboundTransport(OutboundHTTPTransport):
    """In-memory OutboundHTTPTransport test double for direct-route unit tests."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        super().__init__()
        self._handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return self._handler(request)


@pytest.mark.anyio
async def test_shared_client_factories_produce_stateless_clients() -> None:
    """Factory helpers build stateless, cross-tenant-safe managed and direct clients."""
    custom_limits = httpx.Limits(
        max_connections=250,
        max_keepalive_connections=40,
        keepalive_expiry=3.5,
    )
    custom_timeout = httpx.Timeout(connect=3.0, read=90.0, write=10.0, pool=15.0)
    managed = create_managed_llm_http_client(
        limits=custom_limits, timeout=custom_timeout
    )
    direct = create_direct_llm_http_client(limits=custom_limits, timeout=custom_timeout)
    try:
        assert managed.auth is None
        assert direct.auth is None
        assert managed.follow_redirects is False
        assert direct.follow_redirects is False
        assert managed.timeout == custom_timeout
        assert direct.timeout == custom_timeout
        assert _tls_context(managed) is llm_proxy._upstream_ssl_context()
        assert _tls_context(direct) is llm_proxy._upstream_ssl_context()
        assert isinstance(direct._transport, OutboundHTTPTransport)
        assert direct._transport._origin is None
        assert direct._trust_env is False

        # Direct mutation of the disabled cookie jar must remain a no-op.
        managed.cookies.set("session", "leak", domain="gateway.local")
        direct.cookies.set("session", "leak", domain="api.example.com")
        assert len(managed.cookies) == 0
        assert len(direct.cookies) == 0
    finally:
        await managed.aclose()
        await direct.aclose()


@pytest.mark.anyio
async def test_injected_clients_survive_stop_and_restart(
    short_socket_path: Path,
) -> None:
    """Injected managed and direct clients are never closed by proxy.stop()."""
    managed = create_managed_llm_http_client()
    direct = create_direct_llm_http_client()
    try:
        proxy = LLMSocketProxy(
            short_socket_path,
            _direct_plan(),
            managed_client=managed,
            direct_client=direct,
        )
        for _ in range(2):
            await proxy.start()
            assert proxy._client is managed
            assert proxy._direct_client is direct
            assert proxy._direct_client_for_request() is direct
            await proxy.stop()
            assert not managed.is_closed
            assert not direct.is_closed
            assert proxy._client is None
            assert proxy._direct_client is None
    finally:
        await managed.aclose()
        await direct.aclose()


@pytest.mark.anyio
async def test_partial_injection_closes_only_owned_client(
    short_socket_path: Path,
) -> None:
    """When only one client is injected, stop() closes only the proxy-owned client."""
    shared_managed = create_managed_llm_http_client()
    shared_direct = create_direct_llm_http_client()
    try:
        # Inject managed only: lazy direct client is owned and closed on stop().
        proxy_a = LLMSocketProxy(
            short_socket_path,
            _direct_plan(),
            managed_client=shared_managed,
        )
        await proxy_a.start()
        assert proxy_a._direct_client is None
        owned_direct = proxy_a._direct_client_for_request()
        assert owned_direct is not shared_direct
        await proxy_a.stop()
        assert not shared_managed.is_closed
        assert owned_direct.is_closed

        # Inject direct only: managed client is owned and closed on stop().
        proxy_b = LLMSocketProxy(
            short_socket_path,
            _direct_plan(),
            direct_client=shared_direct,
        )
        await proxy_b.start()
        owned_managed = proxy_b._client
        assert owned_managed is not None
        assert proxy_b._direct_client is shared_direct
        await proxy_b.stop()
        assert owned_managed.is_closed
        assert not shared_direct.is_closed
    finally:
        await shared_managed.aclose()
        await shared_direct.aclose()


@pytest.mark.anyio
async def test_two_proxies_share_one_pool_without_cross_tenant_leak() -> None:
    """Two concurrent proxies share one managed and one direct client pool cleanly.

    Stopping one proxy leaves the shared clients open for the other proxy, and
    per-request Authorization headers stay isolated per tenant.
    """
    seen_managed: list[tuple[str, str | None]] = []
    seen_direct: list[tuple[str, str | None]] = []

    def managed_handler(request: httpx.Request) -> httpx.Response:
        seen_managed.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, json={"route": "managed"})

    def direct_handler(request: httpx.Request) -> httpx.Response:
        seen_direct.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, json={"route": "direct"})

    managed_transport = _MockHTTPTransport(managed_handler)
    direct_transport = _MockOutboundTransport(direct_handler)
    shared_managed = httpx.AsyncClient(
        transport=managed_transport,
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    )
    shared_direct = httpx.AsyncClient(
        transport=direct_transport,
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    )
    plan_a = LLMRoutingPlan(
        managed_route=LLMRoute(
            base_url="http://gateway", model_provider="anthropic", mode="managed"
        ),
        direct_routes={
            "tenant-a-model": LLMRoute(
                base_url="https://provider.example.com/v1",
                model_provider="custom-model-provider",
                authorization="Bearer direct-key-tenant-a",
            )
        },
    )
    plan_b = LLMRoutingPlan(
        managed_route=LLMRoute(
            base_url="http://gateway", model_provider="anthropic", mode="managed"
        ),
        direct_routes={
            "tenant-b-model": LLMRoute(
                base_url="https://provider.example.com/v1",
                model_provider="custom-model-provider",
                authorization="Bearer direct-key-tenant-b",
            )
        },
    )

    try:
        with TemporaryDirectory() as directory:
            sock_a = Path(directory) / "a.sock"
            sock_b = Path(directory) / "b.sock"
            proxy_a = LLMSocketProxy(
                sock_a,
                plan_a,
                managed_client=shared_managed,
                direct_client=shared_direct,
            )
            proxy_b = LLMSocketProxy(
                sock_b,
                plan_b,
                managed_client=shared_managed,
                direct_client=shared_direct,
            )
            await proxy_a.start()
            await proxy_b.start()
            try:
                assert proxy_a._client is proxy_b._client is shared_managed
                assert proxy_a._direct_client is proxy_b._direct_client is shared_direct

                resp_a_managed = await _send_unix_post(
                    sock_a,
                    b'{"model":"managed-model"}',
                    authorization="Bearer managed-token-a",
                )
                resp_a_direct = await _send_unix_post(
                    sock_a,
                    b'{"model":"tenant-a-model"}',
                    authorization="Bearer managed-token-a",
                )
                assert resp_a_managed.startswith(b"HTTP/1.1 200 OK")
                assert resp_a_direct.startswith(b"HTTP/1.1 200 OK")

                # Stopping proxy A must not affect proxy B's shared pool.
                await proxy_a.stop()
                assert not shared_managed.is_closed
                assert not shared_direct.is_closed

                resp_b_managed = await _send_unix_post(
                    sock_b,
                    b'{"model":"managed-model"}',
                    authorization="Bearer managed-token-b",
                )
                resp_b_direct = await _send_unix_post(
                    sock_b,
                    b'{"model":"tenant-b-model"}',
                    authorization="Bearer managed-token-b",
                )
                assert resp_b_managed.startswith(b"HTTP/1.1 200 OK")
                assert resp_b_direct.startswith(b"HTTP/1.1 200 OK")
            finally:
                await proxy_a.stop()
                await proxy_b.stop()

        assert seen_managed == [
            ("http://gateway/v1/messages", "Bearer managed-token-a"),
            ("http://gateway/v1/messages", "Bearer managed-token-b"),
        ]
        assert seen_direct == [
            ("https://provider.example.com/v1/messages", "Bearer direct-key-tenant-a"),
            ("https://provider.example.com/v1/messages", "Bearer direct-key-tenant-b"),
        ]
        assert not shared_managed.is_closed
        assert not shared_direct.is_closed
    finally:
        await shared_managed.aclose()
        await shared_direct.aclose()


@pytest.mark.anyio
async def test_two_proxies_share_real_httpcore_connection_pools() -> None:
    """Two proxies built from the shared factories reuse identical underlying pools."""
    shared_managed = create_managed_llm_http_client()
    shared_direct = create_direct_llm_http_client()
    try:
        with TemporaryDirectory() as directory:
            proxy_a = LLMSocketProxy(
                Path(directory) / "a.sock",
                _direct_plan(),
                managed_client=shared_managed,
                direct_client=shared_direct,
            )
            proxy_b = LLMSocketProxy(
                Path(directory) / "b.sock",
                _direct_plan(),
                managed_client=shared_managed,
                direct_client=shared_direct,
            )
            await proxy_a.start()
            await proxy_b.start()
            try:
                assert proxy_a._client is not None and proxy_b._client is not None
                assert (
                    proxy_a._direct_client is not None
                    and proxy_b._direct_client is not None
                )
                assert isinstance(proxy_a._client._transport, httpx.AsyncHTTPTransport)
                assert isinstance(proxy_b._client._transport, httpx.AsyncHTTPTransport)
                assert (
                    proxy_a._client._transport._pool is proxy_b._client._transport._pool
                )
                assert isinstance(
                    proxy_a._direct_client._transport, OutboundHTTPTransport
                )
                assert isinstance(
                    proxy_b._direct_client._transport, OutboundHTTPTransport
                )
                assert (
                    proxy_a._direct_client._transport._pool
                    is proxy_b._direct_client._transport._pool
                )
            finally:
                await proxy_a.stop()
                await proxy_b.stop()
    finally:
        await shared_managed.aclose()
        await shared_direct.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("route_kind", ["managed", "direct"])
async def test_shared_client_does_not_persist_set_cookie_between_requests(
    route_kind: Literal["managed", "direct"],
) -> None:
    """An upstream Set-Cookie on tenant A's response must never reach tenant B."""
    observed_cookies: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed_cookies.append(request.headers.get("cookie"))
        return httpx.Response(
            200,
            headers={"Set-Cookie": "session=tenant-a-secret; Path=/; HttpOnly"},
            json={"ok": True},
        )

    transport: httpx.AsyncBaseTransport = (
        _MockHTTPTransport(handler)
        if route_kind == "managed"
        else _MockOutboundTransport(handler)
    )
    shared_client = httpx.AsyncClient(
        transport=transport,
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    )
    if route_kind == "managed":
        plan = _routing_plan()
        body = b'{"model":"managed-model"}'
        managed_client = shared_client
        direct_client = None
    else:
        plan = _direct_plan()
        body = b'{"model":"customer-alias"}'
        managed_client = None
        direct_client = shared_client

    try:
        with TemporaryDirectory() as directory:
            sock_a = Path(directory) / "a.sock"
            sock_b = Path(directory) / "b.sock"
            proxy_a = LLMSocketProxy(
                sock_a,
                plan,
                managed_client=managed_client,
                direct_client=direct_client,
            )
            proxy_b = LLMSocketProxy(
                sock_b,
                plan,
                managed_client=managed_client,
                direct_client=direct_client,
            )
            await proxy_a.start()
            await proxy_b.start()
            try:
                resp_a = await _send_unix_post(
                    sock_a, body, authorization="Bearer token-a"
                )
                resp_b = await _send_unix_post(
                    sock_b, body, authorization="Bearer token-b"
                )
                assert resp_a.startswith(b"HTTP/1.1 200 OK")
                assert resp_b.startswith(b"HTTP/1.1 200 OK")
            finally:
                await proxy_a.stop()
                await proxy_b.stop()

        assert observed_cookies == [None, None]
        assert len(shared_client.cookies) == 0
    finally:
        await shared_client.aclose()


@pytest.mark.anyio
async def test_owned_client_does_not_persist_set_cookie_between_requests(
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even without injection, LLMSocketProxy disables cookies on its owned client."""
    observed_cookies: list[str | None] = []
    real_async_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        observed_cookies.append(request.headers.get("cookie"))
        return httpx.Response(
            200,
            headers={"Set-Cookie": "sid=should-not-stick; Path=/"},
            json={"ok": True},
        )

    def make_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("verify", None)
        kwargs.pop("limits", None)
        return real_async_client(
            transport=httpx.MockTransport(handler),
            **kwargs,
        )

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    proxy = LLMSocketProxy(short_socket_path, _routing_plan())
    await proxy.start()
    try:
        for _ in range(2):
            response = await _send_unix_post(
                short_socket_path,
                b'{"model":"managed-model"}',
                authorization="Bearer token",
            )
            assert response.startswith(b"HTTP/1.1 200 OK")
        assert proxy._client is not None
        assert len(proxy._client.cookies) == 0
    finally:
        await proxy.stop()

    assert observed_cookies == [None, None]


@pytest.mark.anyio
async def test_injected_client_validation_rejects_stateful_or_unguarded_clients(
    tmp_path: Path,
) -> None:
    """LLMSocketProxy fails closed when an injected client can leak state or bypass SSRF."""
    sock = tmp_path / "llm.sock"
    plan = _direct_plan()

    async with httpx.AsyncClient() as default_cookie_client:
        with pytest.raises(ValueError, match="disable cookies"):
            LLMSocketProxy(sock, plan, managed_client=default_cookie_client)

    async with httpx.AsyncClient(
        auth=("user", "pass"), cookies=create_disabled_cookie_jar()
    ) as auth_client:
        with pytest.raises(ValueError, match="client-level auth"):
            LLMSocketProxy(sock, plan, managed_client=auth_client)

    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer leaked"},
        cookies=create_disabled_cookie_jar(),
    ) as header_client:
        with pytest.raises(ValueError, match="extra default headers"):
            LLMSocketProxy(sock, plan, managed_client=header_client)

    async with httpx.AsyncClient(
        params={"api_key": "secret"}, cookies=create_disabled_cookie_jar()
    ) as params_client:
        with pytest.raises(ValueError, match="default query parameters"):
            LLMSocketProxy(sock, plan, managed_client=params_client)

    async with httpx.AsyncClient(
        base_url="https://tenant-a.example.com", cookies=create_disabled_cookie_jar()
    ) as base_url_client:
        with pytest.raises(ValueError, match="base_url"):
            LLMSocketProxy(sock, plan, managed_client=base_url_client)

    async with httpx.AsyncClient(
        follow_redirects=True, cookies=create_disabled_cookie_jar()
    ) as redirect_client:
        with pytest.raises(ValueError, match="follow_redirects=False"):
            LLMSocketProxy(sock, plan, managed_client=redirect_client)

    # A managed client (plain AsyncHTTPTransport) must never be accepted as direct_client.
    async with create_managed_llm_http_client() as managed_client:
        with pytest.raises(ValueError, match="OutboundHTTPTransport"):
            LLMSocketProxy(sock, plan, direct_client=managed_client)

    # Any custom non-OutboundHTTPTransport (even non-AsyncHTTPTransport) must also be refused.
    class _CustomTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=_CustomTransport(),
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    ) as custom_direct_client:
        with pytest.raises(ValueError, match="OutboundHTTPTransport"):
            LLMSocketProxy(sock, plan, direct_client=custom_direct_client)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_ok),
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    ) as mock_direct_client:
        with pytest.raises(ValueError, match="OutboundHTTPTransport"):
            LLMSocketProxy(sock, plan, direct_client=mock_direct_client)

    # Managed clients also reject custom transports and mounts (no fail-open TLS bypass).
    async with httpx.AsyncClient(
        transport=_CustomTransport(),
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    ) as custom_managed_client:
        with pytest.raises(ValueError, match="AsyncHTTPTransport"):
            LLMSocketProxy(sock, plan, managed_client=custom_managed_client)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_ok),
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    ) as mock_managed_client:
        with pytest.raises(ValueError, match="AsyncHTTPTransport"):
            LLMSocketProxy(sock, plan, managed_client=mock_managed_client)

    async with httpx.AsyncClient(
        mounts={"https://": httpx.AsyncHTTPTransport(verify=False)},
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    ) as mounted_managed_client:
        with pytest.raises(ValueError, match="TLS certificate and hostname"):
            LLMSocketProxy(sock, plan, managed_client=mounted_managed_client)

    async with httpx.AsyncClient(
        mounts={"https://": _CustomTransport()},
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    ) as custom_mounted_managed_client:
        with pytest.raises(ValueError, match="AsyncHTTPTransport"):
            LLMSocketProxy(sock, plan, managed_client=custom_mounted_managed_client)

    # An origin-bound outbound client cannot be shared across routes.
    async with create_outbound_http_client(
        origin_url="https://tenant-a.example.com",
        cookies=create_disabled_cookie_jar(),
    ) as origin_bound_client:
        with pytest.raises(ValueError, match="origin_url"):
            LLMSocketProxy(sock, plan, direct_client=origin_bound_client)

    # A tunnel-proxied outbound client skips OutboundNetworkBackend and cannot be shared.
    async with create_outbound_http_client(
        tunnel_proxy="http://127.0.0.1:8888",
        cookies=create_disabled_cookie_jar(),
    ) as tunneled_client:
        with pytest.raises(ValueError, match="OutboundNetworkBackend"):
            LLMSocketProxy(sock, plan, direct_client=tunneled_client)

    # Disabling TLS verification on either shared client is refused.
    async with httpx.AsyncClient(
        verify=False, cookies=create_disabled_cookie_jar()
    ) as unverified_managed:
        with pytest.raises(ValueError, match="TLS certificate and hostname"):
            LLMSocketProxy(sock, plan, managed_client=unverified_managed)

    async with create_outbound_http_client(
        verify=False, cookies=create_disabled_cookie_jar()
    ) as unverified_direct:
        with pytest.raises(ValueError, match="TLS certificate and hostname"):
            LLMSocketProxy(sock, plan, direct_client=unverified_direct)

    # Non-positive concurrency caps are rejected.
    async with create_managed_llm_http_client() as valid_managed:
        with pytest.raises(ValueError, match="positive integer"):
            LLMSocketProxy(
                sock, plan, managed_client=valid_managed, max_concurrent_requests=0
            )

    # Closed clients are rejected both at construction and on start().
    closed_client = create_managed_llm_http_client()
    await closed_client.aclose()
    with pytest.raises(ValueError, match="already closed"):
        LLMSocketProxy(sock, plan, managed_client=closed_client)

    closing_later = create_managed_llm_http_client()
    proxy = LLMSocketProxy(sock, plan, managed_client=closing_later)
    await closing_later.aclose()
    with pytest.raises(ValueError, match="already closed"):
        await proxy.start()


@pytest.mark.anyio
async def test_start_failure_closes_owned_client_but_preserves_injected_client(
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If unix socket bind fails in start(), owned clients close and injected ones survive."""

    async def fail_unix_server(*_args: object, **_kwargs: object) -> asyncio.Server:
        raise OSError("bind failed")

    monkeypatch.setattr(asyncio, "start_unix_server", fail_unix_server)

    # Injected client survives failed start().
    shared = create_managed_llm_http_client()
    try:
        proxy_shared = LLMSocketProxy(
            short_socket_path, _routing_plan(), managed_client=shared
        )
        with pytest.raises(OSError, match="bind failed"):
            await proxy_shared.start()
        assert not shared.is_closed
        assert proxy_shared._client is None
    finally:
        await shared.aclose()

    # Owned client is closed on failed start().
    created: list[httpx.AsyncClient] = []
    real_factory = llm_proxy.create_managed_llm_http_client

    def track_factory() -> httpx.AsyncClient:
        client = real_factory()
        created.append(client)
        return client

    monkeypatch.setattr(llm_proxy, "create_managed_llm_http_client", track_factory)
    proxy_owned = LLMSocketProxy(short_socket_path, _routing_plan())
    with pytest.raises(OSError, match="bind failed"):
        await proxy_owned.start()
    assert len(created) == 1
    assert created[0].is_closed
    assert proxy_owned._client is None


@pytest.mark.anyio
async def test_create_managed_llm_http_client_passes_validation_with_env_proxies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Managed shared clients honor HTTPS_PROXY and NO_PROXY mounts and pass validation."""
    sock = tmp_path / "llm.sock"
    plan = _routing_plan()

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    async with create_managed_llm_http_client() as proxied_managed:
        assert proxied_managed._mounts
        proxy = LLMSocketProxy(sock, plan, managed_client=proxied_managed)
        assert proxy._injected_managed_client is proxied_managed


@pytest.mark.anyio
async def test_create_direct_llm_http_client_refuses_tunnel_proxy_env(
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared direct factory refuses TRACECAT__TUNNEL_PROXY_URL while proxy-owned
    direct clients continue to honor the tunnel."""
    monkeypatch.setenv("TRACECAT__TUNNEL_PROXY_URL", "http://127.0.0.1:8888")
    with pytest.raises(RuntimeError, match="TRACECAT__TUNNEL_PROXY_URL"):
        create_direct_llm_http_client()

    proxy = LLMSocketProxy(short_socket_path, _direct_plan())
    await proxy.start()
    try:
        owned_direct = proxy._direct_client_for_request()
        assert isinstance(owned_direct._transport, OutboundHTTPTransport)
        assert isinstance(owned_direct._transport._pool, httpcore.AsyncHTTPProxy)
        assert len(owned_direct.cookies) == 0
        assert owned_direct.follow_redirects is False
    finally:
        await proxy.stop()
    assert owned_direct.is_closed


@pytest.mark.anyio
async def test_stopping_one_shared_proxy_does_not_interrupt_sibling_active_stream() -> (
    None
):
    """Stopping proxy A while proxy B holds an active stream on the shared client
    leaves proxy B's stream running to completion with zero errors."""
    b_first_chunk_sent = asyncio.Event()
    allow_b_finish = asyncio.Event()
    errors_a: list[LLMProxyError] = []
    errors_b: list[LLMProxyError] = []

    class _ControlledStream(httpx.AsyncByteStream):
        def __init__(self, hold: bool) -> None:
            self._hold = hold

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"event: message_start\ndata: {}\n\n"
            if self._hold:
                b_first_chunk_sent.set()
                await allow_b_finish.wait()
            yield b"event: message_stop\ndata: {}\n\n"

    class _OverlapTransport(httpx.AsyncHTTPTransport):
        def __init__(self) -> None:
            super().__init__(verify=llm_proxy._upstream_ssl_context())

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            hold = request.headers.get("authorization") == "Bearer token-b"
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=_ControlledStream(hold=hold),
            )

    shared = httpx.AsyncClient(
        transport=_OverlapTransport(),
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    )
    try:
        with TemporaryDirectory() as directory:
            sock_a = Path(directory) / "a.sock"
            sock_b = Path(directory) / "b.sock"
            proxy_a = LLMSocketProxy(
                sock_a, _routing_plan(), errors_a.append, managed_client=shared
            )
            proxy_b = LLMSocketProxy(
                sock_b, _routing_plan(), errors_b.append, managed_client=shared
            )
            await proxy_a.start()
            await proxy_b.start()
            try:
                b_task = asyncio.create_task(
                    _send_unix_post(
                        sock_b,
                        b'{"model":"managed-model","stream":true}',
                        authorization="Bearer token-b",
                    )
                )
                await asyncio.wait_for(b_first_chunk_sent.wait(), timeout=30)

                resp_a = await _send_unix_post(
                    sock_a,
                    b'{"model":"managed-model","stream":true}',
                    authorization="Bearer token-a",
                )
                assert resp_a.startswith(b"HTTP/1.1 200 OK")

                # Stop proxy A while proxy B's upstream stream is still open.
                await proxy_a.stop()
                assert not shared.is_closed

                allow_b_finish.set()
                resp_b = await asyncio.wait_for(b_task, timeout=30)
                assert resp_b.startswith(b"HTTP/1.1 200 OK")
                assert b"event: message_start" in resp_b
                assert b"event: message_stop" in resp_b
                assert b"event: error" not in resp_b
                assert errors_a == []
                assert errors_b == []
            finally:
                allow_b_finish.set()
                await proxy_a.stop()
                await proxy_b.stop()
    finally:
        await shared.aclose()


@pytest.mark.anyio
async def test_shared_proxy_enforces_per_proxy_concurrency_cap() -> None:
    """A shared proxy caps concurrent in-flight requests per slice so one tenant
    cannot exhaust a pod-wide shared pool and starve sibling proxies."""
    in_flight_a = 0
    two_active_on_a = asyncio.Event()
    release_a = asyncio.Event()
    errors_a: list[LLMProxyError] = []

    class _BlockingTransport(httpx.AsyncHTTPTransport):
        def __init__(self) -> None:
            super().__init__(verify=llm_proxy._upstream_ssl_context())

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight_a
            if request.headers.get("authorization") == "Bearer token-a":
                in_flight_a += 1
                if in_flight_a == 2:
                    two_active_on_a.set()
                await release_a.wait()
            return httpx.Response(200, json={"ok": True})

    shared = httpx.AsyncClient(
        transport=_BlockingTransport(),
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    )
    try:
        with TemporaryDirectory() as directory:
            sock_a = Path(directory) / "a.sock"
            sock_b = Path(directory) / "b.sock"
            proxy_a = LLMSocketProxy(
                sock_a,
                _routing_plan(),
                errors_a.append,
                managed_client=shared,
                max_concurrent_requests=2,
            )
            proxy_b = LLMSocketProxy(
                sock_b,
                _routing_plan(),
                managed_client=shared,
            )
            owned_proxy = LLMSocketProxy(
                Path(directory) / "owned.sock", _routing_plan()
            )
            assert proxy_a._max_concurrent_requests == 2
            assert proxy_b._max_concurrent_requests is None
            assert owned_proxy._max_concurrent_requests is None

            await proxy_a.start()
            await proxy_b.start()
            try:
                t1 = asyncio.create_task(
                    _send_unix_post(
                        sock_a, b'{"model":"m"}', authorization="Bearer token-a"
                    )
                )
                t2 = asyncio.create_task(
                    _send_unix_post(
                        sock_a, b'{"model":"m"}', authorization="Bearer token-a"
                    )
                )
                await asyncio.wait_for(two_active_on_a.wait(), timeout=30)

                # Proxy A's 3rd concurrent request is rejected locally with 429.
                resp_capped = await _send_unix_post(
                    sock_a, b'{"model":"m"}', authorization="Bearer token-a"
                )
                assert resp_capped.startswith(b"HTTP/1.1 429 ")
                assert b"Retry-After: 1\r\n" in resp_capped
                assert errors_a == []

                # Sibling proxy B still succeeds through the shared client.
                resp_b = await _send_unix_post(
                    sock_b, b'{"model":"m"}', authorization="Bearer token-b"
                )
                assert resp_b.startswith(b"HTTP/1.1 200 OK")

                # Releasing proxy A's in-flight requests restores its capacity.
                release_a.set()
                resp_1, resp_2 = await asyncio.wait_for(
                    asyncio.gather(t1, t2), timeout=2
                )
                assert resp_1.startswith(b"HTTP/1.1 200 OK")
                assert resp_2.startswith(b"HTTP/1.1 200 OK")
                resp_after = await _send_unix_post(
                    sock_a, b'{"model":"m"}', authorization="Bearer token-a"
                )
                assert resp_after.startswith(b"HTTP/1.1 200 OK")
            finally:
                release_a.set()
                await proxy_a.stop()
                await proxy_b.stop()
    finally:
        await shared.aclose()


_USAGE_STREAM = (
    b'event: message_start\ndata: {"type":"message_start",'
    b'"message":{"usage":{"input_tokens":5,"output_tokens":1}}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)
_ROOT_ATTRIBUTION = LLMUsageAttribution(
    session_id=uuid.uuid4(),
    workspace_id=uuid.uuid4(),
    organization_id=uuid.uuid4(),
    run_id=uuid.uuid4(),
    agent_preset_id=uuid.uuid4(),
    agent_preset_version_id=uuid.uuid4(),
)
_SUBAGENT_PRESET = AgentPresetVersionRef(
    preset_id=uuid.uuid4(), preset_version_id=uuid.uuid4()
)
_CHILD_SESSION_ID = uuid.uuid4()
_CHILD_USAGE = LLMUsageClaim(
    run_id=uuid.uuid4(),
    agent_preset_id=uuid.uuid4(),
    agent_preset_version_id=uuid.uuid4(),
)
_CHILD_ATTRIBUTION = _CHILD_USAGE.attribution(
    session_id=_CHILD_SESSION_ID,
    workspace_id=_ROOT_ATTRIBUTION.workspace_id,
    organization_id=_ROOT_ATTRIBUTION.organization_id,
)


def _caller_token(
    *,
    session_id: uuid.UUID,
    workspace_id: uuid.UUID = _ROOT_ATTRIBUTION.workspace_id,
    organization_id: uuid.UUID = _ROOT_ATTRIBUTION.organization_id,
    ttl_seconds: int | None = None,
) -> str:
    return mint_llm_token(
        workspace_id=workspace_id,
        organization_id=organization_id,
        session_id=session_id,
        model="direct-model",
        provider="openai",
        usage=_CHILD_USAGE,
        ttl_seconds=ttl_seconds,
    )


async def _recorded_direct_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authorization: str | None,
) -> tuple[LLMUsageAttribution, LLMCallTarget]:
    recorded: list[tuple[LLMUsageAttribution, LLMCallTarget]] = []

    async def record(
        attribution: LLMUsageAttribution, *, target: LLMCallTarget, **_: object
    ) -> None:
        recorded.append((attribution, target))

    monkeypatch.setattr(
        "tracecat.agent.sandbox.llm_usage_meter.record_llm_usage", record
    )
    headers = {"Content-Type": "application/json"}
    if authorization is not None:
        headers["Authorization"] = authorization
    await _forward(
        tmp_path,
        lambda _: httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, content=_USAGE_STREAM
        ),
        _request({"model": "direct-model", "stream": True}, headers=headers),
        routing_plan=_direct_plan(
            "https://provider.example",
            alias="direct-model",
            authorization="Bearer byo-direct-key",
        ),
        usage_attribution=_ROOT_ATTRIBUTION,
        subagent_presets={"direct-model": _SUBAGENT_PRESET},
    )
    [call] = recorded
    return call


@pytest.fixture
def usage_metric_reader(monkeypatch: pytest.MonkeyPatch) -> InMemoryMetricReader:
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("tracecat.agent")
    monkeypatch.setattr(
        agent_metrics, "_instruments", agent_metrics._Instruments.create(meter)
    )
    return reader


def _attribution_fallback_points(
    reader: InMemoryMetricReader,
) -> list[NumberDataPoint]:
    metrics_data = reader.get_metrics_data()
    if metrics_data is None:
        return []
    return [
        point
        for resource in metrics_data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "agent.usage.attribution_fallbacks"
        for point in metric.data.data_points
        if isinstance(point, NumberDataPoint)
    ]


def _patch_credentials(
    monkeypatch: pytest.MonkeyPatch, provider_credentials: AsyncMock
) -> list[tuple[uuid.UUID | None, uuid.UUID | None]]:
    """Resolve each route to a key and endpoint named after its preset."""
    requests: list[tuple[uuid.UUID | None, uuid.UUID | None]] = []

    async def resolve(
        provider: str,
        *,
        preset_id: uuid.UUID | None,
        catalog_id: uuid.UUID | None,
        **_: object,
    ) -> dict[str, str]:
        requests.append((catalog_id, preset_id))
        spec = GATEWAY_PROVIDER_SPECS[provider]
        return {
            spec.api_key_key: f"sk-{preset_id}",
            spec.base_url_key: f"https://{preset_id}.example.com/v1",
            spec.passthrough_key: "true",
        }

    @contextlib.asynccontextmanager
    async def with_session(_role: Role) -> AsyncIterator[Any]:
        yield SimpleNamespace(session=None, role=None)

    monkeypatch.setattr(
        llm_routing.AgentManagementService, "with_session", with_session
    )
    provider_credentials.side_effect = resolve
    return requests


def _direct_route_config(
    provider: str, catalog_id: uuid.UUID | None, preset_id: uuid.UUID | None = None
) -> SandboxAgentConfig:
    return SandboxAgentConfig(
        model_name="synthetic-root",
        model_provider=provider,
        catalog_id=catalog_id,
        base_url="https://stale.example.com/v1",
        passthrough=True,
        preset_id=preset_id,
    )


_EXECUTOR_ROLE = Role(type="service", service_id="tracecat-agent-executor")


@pytest.mark.anyio
async def test_materialize_resolves_each_route_key_and_endpoint_for_its_preset(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_catalog_id, child_catalog_id = uuid.uuid4(), uuid.uuid4()
    root_preset_id, child_preset_id = uuid.uuid4(), uuid.uuid4()
    subagents = [
        SandboxSubagentConfig(
            alias="synthetic-child",
            description="Synthetic child",
            prompt="Synthetic prompt",
            model_route="synthetic-child-route",
            config=_direct_route_config("litellm", child_catalog_id, child_preset_id),
            mcp_auth_token="synthetic-token",
        )
    ]
    requests = _patch_credentials(monkeypatch, provider_credentials)

    plan = await materialize_routing_plan(
        build_llm_routing_plan(
            _direct_route_config("litellm", root_catalog_id, root_preset_id), subagents
        ),
        _EXECUTOR_ROLE,
    )

    assert sorted(requests, key=str) == sorted(
        [(root_catalog_id, root_preset_id), (child_catalog_id, child_preset_id)],
        key=str,
    )
    # A key rebound mid-run is sent only to its own endpoint.
    for route_key, preset_id in (
        ("synthetic-root", root_preset_id),
        ("synthetic-child-route", child_preset_id),
    ):
        route = plan.direct_routes[route_key]
        assert (route.base_url, route.authorization) == (
            f"https://{preset_id}.example.com",
            f"Bearer sk-{preset_id}",
        )


@pytest.mark.anyio
async def test_materialize_sends_the_custom_provider_current_model_name(
    monkeypatch: pytest.MonkeyPatch, provider_credentials: AsyncMock
) -> None:
    """A custom provider secret renaming its model applies on the next turn."""
    provider_credentials.return_value = {
        "CUSTOM_MODEL_PROVIDER_BASE_URL": "https://current.example.com/v1",
        "CUSTOM_MODEL_PROVIDER_MODEL_NAME": "current-model",
        "CUSTOM_MODEL_PROVIDER_PASSTHROUGH": "true",
    }

    @contextlib.asynccontextmanager
    async def with_session(_role: Role) -> AsyncIterator[Any]:
        yield SimpleNamespace(session=None, role=None)

    monkeypatch.setattr(
        llm_routing.AgentManagementService, "with_session", with_session
    )
    plan = build_llm_routing_plan(
        _direct_route_config("custom-model-provider", None), []
    )
    plan.direct_routes["synthetic-root"] = replace(
        plan.direct_routes["synthetic-root"], upstream_model_name="stale-model"
    )

    materialized = await materialize_routing_plan(plan, _EXECUTOR_ROLE)

    route = materialized.direct_routes["synthetic-root"]
    assert (route.base_url, route.upstream_model_name) == (
        "https://current.example.com",
        "current-model",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("authorization", "expected_attribution", "expected_preset", "expected_reason"),
    [
        pytest.param(
            lambda: f"Bearer   {_caller_token(session_id=_CHILD_SESSION_ID)}  ",
            _CHILD_ATTRIBUTION,
            None,
            None,
            id="extra-whitespace",
        ),
        pytest.param(
            lambda: None,
            _ROOT_ATTRIBUTION,
            _SUBAGENT_PRESET,
            "missing",
            id="missing",
        ),
        pytest.param(
            lambda: "Bearer not-a-jwt",
            _ROOT_ATTRIBUTION,
            _SUBAGENT_PRESET,
            "invalid_or_expired",
            id="invalid",
        ),
        pytest.param(
            lambda: "Bearer   ",
            _ROOT_ATTRIBUTION,
            _SUBAGENT_PRESET,
            "invalid_or_expired",
            id="blank-bearer",
        ),
        pytest.param(
            lambda: "Basic dXNlcjpwYXNz",
            _ROOT_ATTRIBUTION,
            _SUBAGENT_PRESET,
            "unsupported_scheme",
            id="non-bearer",
        ),
        pytest.param(
            lambda: f"Bearer {_caller_token(session_id=uuid.uuid4(), ttl_seconds=-60)}",
            _ROOT_ATTRIBUTION,
            _SUBAGENT_PRESET,
            "invalid_or_expired",
            id="expired",
        ),
        pytest.param(
            lambda: (
                "Bearer "
                + _caller_token(session_id=uuid.uuid4(), workspace_id=uuid.uuid4())
            ),
            _ROOT_ATTRIBUTION,
            _SUBAGENT_PRESET,
            "tenant_mismatch",
            id="other-workspace",
        ),
        pytest.param(
            lambda: (
                "Bearer "
                + _caller_token(session_id=uuid.uuid4(), organization_id=uuid.uuid4())
            ),
            _ROOT_ATTRIBUTION,
            _SUBAGENT_PRESET,
            "tenant_mismatch",
            id="other-organization",
        ),
    ],
)
async def test_direct_call_attribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    usage_metric_reader: InMemoryMetricReader,
    authorization: Callable[[], str | None],
    expected_attribution: LLMUsageAttribution,
    expected_preset: AgentPresetVersionRef | None,
    expected_reason: str | None,
) -> None:
    attribution, target = await _recorded_direct_call(
        tmp_path, monkeypatch, authorization()
    )

    assert attribution == expected_attribution
    assert target.subagent_preset == expected_preset
    points = _attribution_fallback_points(usage_metric_reader)
    if expected_reason is None:
        assert points == []
    else:
        [point] = points
        assert point.value == 1
        assert dict(point.attributes or {}) == {"reason": expected_reason}


@pytest.mark.anyio
async def test_unmetered_direct_call_does_not_count_attribution_fallback(
    tmp_path: Path,
    usage_metric_reader: InMemoryMetricReader,
) -> None:
    await _forward(
        tmp_path,
        lambda _: httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=orjson.dumps({"input_tokens": 50}),
        ),
        _request(
            {"model": "direct-model"},
            path="/v1/messages/count_tokens",
            headers={"Content-Type": "application/json"},
        ),
        routing_plan=_direct_plan("https://provider.example", alias="direct-model"),
        usage_attribution=_ROOT_ATTRIBUTION,
    )

    assert _attribution_fallback_points(usage_metric_reader) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "header_names",
    [
        pytest.param(("Authorization", "Authorization"), id="same-case"),
        pytest.param(("authorization", "Authorization"), id="mixed-case"),
    ],
)
async def test_proxy_rejects_duplicate_authorization_headers(
    short_socket_path: Path,
    header_names: tuple[str, str],
) -> None:
    upstream_called = False

    def fail_if_called(_: httpx.Request) -> httpx.Response:
        nonlocal upstream_called
        upstream_called = True
        return httpx.Response(200)

    body = orjson.dumps({"model": "direct-model", "stream": True})
    raw_http = (
        b"POST /v1/messages HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"Content-Type: application/json\r\n"
        + f"{header_names[0]}: Bearer tok-a\r\n".encode("ascii")
        + f"{header_names[1]}: Bearer tok-b\r\n".encode("ascii")
        + f"Content-Length: {len(body)}\r\n".encode("ascii")
        + b"Connection: close\r\n\r\n"
        + body
    )

    proxy = LLMSocketProxy(
        socket_path=short_socket_path,
        routing_plan=_direct_plan("https://provider.example", alias="direct-model"),
        usage_recorder=LLMUsageRecorder(_ROOT_ATTRIBUTION, {}),
    )
    await proxy.start()
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(fail_if_called)
        ) as upstream_client:
            proxy._client = upstream_client
            proxy._direct_client = upstream_client
            reader, writer = await asyncio.open_unix_connection(str(short_socket_path))
            writer.write(raw_http)
            await writer.drain()
            response = await reader.read()
            writer.close()
            await writer.wait_closed()
    finally:
        await proxy.stop()

    assert response.startswith(b"HTTP/1.1 400 ")
    assert b"Duplicate Authorization header" in response
    assert not upstream_called


_WEB_SEARCH = {
    "thinking": {"type": "disabled"},
    "tool_choice": {"type": "tool", "name": "web_search"},
}
_CLI_DEFAULT = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "level", "fields", "expected"),
    [
        # The CLI sends its default effort, since it has no minimal effort.
        ("/v1/messages", ReasoningLevel.MINIMAL, _CLI_DEFAULT, {"reasoning_effort": "minimal"}),
        ("/v1/messages/count_tokens", ReasoningLevel.MINIMAL, _CLI_DEFAULT, {"reasoning_effort": None}),
        # The CLI's web search forces its tool, which thinking would reject.
        ("/v1/messages", ReasoningLevel.HIGH, _WEB_SEARCH, {**_WEB_SEARCH, "output_config": None}),
    ],
    ids=["messages", "count-tokens-unchanged", "web-search-unchanged"],
)  # fmt: skip
async def test_forward_request_restates_reasoning_level_except_on_side_requests(
    tmp_path: Path,
    path: str,
    level: ReasoningLevel,
    fields: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    received: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        received.append(orjson.loads(request.content))
        return _ok(request)

    plan = replace(
        _routing_plan(managed_local_provider_cleanup=False),
        reasoning_by_model={"gpt-5": level},
    )
    await _forward(
        tmp_path,
        handler,
        _request(
            {"model": "gpt-5", "messages": _HELLO, **fields},
            path=path,
            headers=_LLM_HEADERS,
        ),
        routing_plan=plan,
    )

    [payload] = received
    assert {key: payload.get(key) for key in expected} == expected


@pytest.mark.anyio
async def test_direct_route_without_credentials_raises_instead_of_sending_no_key(
    provider_credentials: AsyncMock,
) -> None:
    """A direct route with no catalog row and no key fails before any call is sent."""
    resolve = provider_credentials
    resolve.side_effect = AgentProviderCredentialsNotConfiguredError(
        "No openai credentials"
    )
    route = LLMRoute(base_url="https://api.openai.com", model_provider="openai")

    with pytest.raises(AgentProviderCredentialsNotFoundError):
        await route.resolve_upstream(
            Mock(spec=AsyncSession),
            role=provider_credentials_role(
                workspace_id=uuid.uuid4(), organization_id=uuid.uuid4()
            ),
        )
    assert resolve.await_args is not None
    assert resolve.await_args.kwargs["catalog_id"] is None
