"""Failure classification through the managed gateway's actual endpoint."""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import AsyncMock

import httpx
import litellm
import orjson
import pytest
import yaml
from fastapi import Response
from litellm.exceptions import (
    APIConnectionError,
    AuthenticationError,
    BadGatewayError,
    InternalServerError,
    MidStreamFallbackError,
    PermissionDeniedError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout,
)
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.llms.vertex_ai.vertex_llm_base import VertexBase
from litellm.proxy._types import ProxyException, UserAPIKeyAuth
from litellm.proxy.anthropic_endpoints.endpoints import anthropic_response
from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
from litellm.proxy.common_utils.user_api_key_cache import UserApiKeyCache
from litellm.proxy.utils import ProxyLogging
from litellm.router import Router
from litellm.types.router import RouterRateLimitError
from openai import AsyncOpenAI
from starlette.requests import Request
from starlette.responses import JSONResponse

from tracecat.agent.gateway import TracecatCallbackHandler
from tracecat.agent.sandbox import llm_proxy
from tracecat.agent.sandbox.llm_proxy import (
    LLMProxyError,
    LLMRoute,
    LLMRoutingPlan,
    LLMSocketProxy,
    ParsedRequest,
    _error_object_retry_after,
    _http_error_classification,
)
from tracecat.outbound import OutboundRequestDenied
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)


@pytest.fixture(autouse=True)
def gateway_callbacks(monkeypatch: pytest.MonkeyPatch) -> ProxyLogging:
    # Exercise the real dispatcher too: it catches exceptions raised by hooks
    # and returns them, which the Anthropic endpoint currently ignores.
    proxy_logging = ProxyLogging(user_api_key_cache=UserApiKeyCache())
    proxy_logging.alert_types = []
    monkeypatch.setattr(litellm, "callbacks", [TracecatCallbackHandler()])
    # Router registration also mutates these process-global callback lists.
    for name in (
        "success_callback",
        "failure_callback",
        "_async_success_callback",
        "_async_failure_callback",
    ):
        monkeypatch.setattr(litellm, name, [])
    monkeypatch.setattr("litellm.proxy.proxy_server.proxy_logging_obj", proxy_logging)
    return proxy_logging


async def _anthropic_failure(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> JSONResponse:
    monkeypatch.setattr(
        "litellm.proxy.anthropic_endpoints.endpoints._read_request_body",
        AsyncMock(return_value={"model": "synthetic-model", "stream": True}),
    )
    monkeypatch.setattr(
        ProxyBaseLLMRequestProcessing,
        "base_process_llm_request",
        AsyncMock(side_effect=error),
    )
    request = Request(
        {"type": "http", "method": "POST", "path": "/v1/messages", "headers": []}
    )
    response = await anthropic_response(Response(), request, UserAPIKeyAuth())
    assert isinstance(response, JSONResponse)
    return response


async def _gateway_failure(
    error: Exception,
    *,
    endpoint: Literal["anthropic", "openai"],
    proxy_logging: ProxyLogging,
    monkeypatch: pytest.MonkeyPatch,
) -> JSONResponse:
    if endpoint == "anthropic":
        return await _anthropic_failure(error, monkeypatch)
    processor = ProxyBaseLLMRequestProcessing(data={})
    with pytest.raises(ProxyException) as failure:
        await processor._handle_llm_api_exception(
            error, UserAPIKeyAuth(), proxy_logging
        )
    return JSONResponse(
        status_code=int(failure.value.code),
        content={"error": failure.value.to_dict()},
        headers=failure.value.headers or None,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", ["anthropic", "openai"])
@pytest.mark.parametrize("cooldown_list", [[], ["synthetic-sensitive-deployment"]])
async def test_router_unavailability_is_not_provider_throttling_or_auth(
    endpoint: Literal["anthropic", "openai"],
    cooldown_list: list[str],
    gateway_callbacks: ProxyLogging,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RouterRateLimitError(
        model="synthetic-sensitive-model",
        cooldown_time=5,
        enable_pre_call_checks=False,
        cooldown_list=cooldown_list,
    )
    failure = await _gateway_failure(
        error,
        endpoint=endpoint,
        proxy_logging=gateway_callbacks,
        monkeypatch=monkeypatch,
    )
    assert failure.status_code == 503
    body = bytes(failure.body)
    assert orjson.loads(body)["error"]["type"] == "tracecat_llm_deployment_unavailable"
    assert b"synthetic-sensitive" not in body
    classification = _http_error_classification(503, route_is_direct=False, body=body)
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_GATEWAY_UNAVAILABLE
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", ["anthropic", "openai"])
@pytest.mark.parametrize(
    "next_key",
    ["synthetic-invalid-key", "synthetic-other-key", "synthetic-rotated-key"],
)
async def test_provider_auth_cooldown_does_not_establish_next_callers_auth_failure(
    endpoint: Literal["anthropic", "openai"],
    next_key: str,
    gateway_callbacks: ProxyLogging,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Explicit deployments can enter cooldown in the pinned LiteLLM version;
    # the bundled config disables cooldowns. Exercise the real router because
    # it drops the auth exception on subsequent requests.
    router = Router(
        model_list=[
            {
                "model_name": "synthetic-route",
                "litellm_params": {"model": "openai/gpt-4o-mini"},
            }
        ],
        num_retries=0,
        retry_after=0,
    )
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            401,
            request=request,
            json={
                "error": {
                    "message": "Incorrect API key provided: synthetic-sensitive-key",
                    "type": "invalid_request_error",
                    "code": "invalid_api_key",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
        client = AsyncOpenAI(
            api_key="synthetic-invalid-key", http_client=http_client, max_retries=0
        )
        with pytest.raises(AuthenticationError) as auth_failure:
            await router.acompletion(
                model="synthetic-route",
                messages=[{"role": "user", "content": "synthetic prompt"}],
                client=client,
            )

        # Run LiteLLM's actual failure callback synchronously rather than race
        # its background logging task before the next request.
        assert router.deployment_callback_on_failure(
            kwargs={
                "exception": auth_failure.value,
                "litellm_params": {"model_info": {"id": router.get_model_ids()[0]}},
            },
            completion_response=None,
            start_time=None,
            end_time=None,
        )
        first = await _gateway_failure(
            auth_failure.value,
            endpoint=endpoint,
            proxy_logging=gateway_callbacks,
            monkeypatch=monkeypatch,
        )
        first_body = bytes(first.body)
        assert first.status_code == 401
        assert b"synthetic-sensitive" not in first_body
        auth_classification = _http_error_classification(
            401, route_is_direct=False, body=first_body
        )
        assert (
            auth_classification.kind is RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED
        )
        assert auth_classification.owner is RuntimeErrorOwner.USER
        assert auth_classification.retry_disposition is RetryDisposition.NON_RETRYABLE

        client = AsyncOpenAI(api_key=next_key, http_client=http_client, max_retries=0)
        with pytest.raises(RouterRateLimitError) as cooldown_failure:
            await router.acompletion(
                model="synthetic-route",
                messages=[{"role": "user", "content": "synthetic prompt"}],
                client=client,
            )
        assert calls == 1  # The next credential was never sent to the provider.

    failure = await _gateway_failure(
        cooldown_failure.value,
        endpoint=endpoint,
        proxy_logging=gateway_callbacks,
        monkeypatch=monkeypatch,
    )
    assert failure.status_code == 503
    body = bytes(failure.body)
    assert b"synthetic-sensitive" not in body
    classification = _http_error_classification(503, route_is_direct=False, body=body)
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_GATEWAY_UNAVAILABLE
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_anthropic_endpoint_preserves_provider_auth_classification(
    status_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = httpx.Response(
        status_code,
        request=httpx.Request("POST", "https://provider.example.invalid/v1/messages"),
    )
    error_class = AuthenticationError if status_code == 401 else PermissionDeniedError
    error = error_class(
        message="synthetic-sensitive-detail",
        llm_provider="synthetic-provider",
        model="synthetic-model",
        response=response,
    )

    failure = await _anthropic_failure(error, monkeypatch)

    assert failure.status_code == status_code
    body = bytes(failure.body)
    classification = _http_error_classification(
        status_code, route_is_direct=False, body=body
    )
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert b"synthetic-sensitive-detail" not in body


@pytest.mark.anyio
async def test_egress_denial_is_not_provider_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = httpx.Response(
        403,
        request=httpx.Request("POST", "https://provider.example.invalid/v1/messages"),
    )
    error = PermissionDeniedError(
        message="Host is not allowed",
        llm_provider="synthetic-provider",
        model="synthetic-model",
        response=response,
    )
    # LiteLLM wraps our egress denial (a 403) in PermissionDeniedError.
    error.__cause__ = OutboundRequestDenied("Host is not allowed")

    failure = await _anthropic_failure(error, monkeypatch)

    classification = _http_error_classification(
        failure.status_code, route_is_direct=False, body=bytes(failure.body)
    )
    assert classification.kind is not RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider_headers", "expected"),
    [
        ({"retry-after": "37"}, "37"),
        ({"retry-after": "1.2"}, "2"),
        ({"retry-after-ms": "1500", "retry-after": "60"}, "2"),
        ({"retry-after": "86400"}, "300"),
        ({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}, None),
        ({"retry-after": "0"}, None),
        ({"retry-after": "nan"}, None),
        ({}, None),
    ],
)
async def test_provider_rate_limit_carries_numeric_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    provider_headers: dict[str, str],
    expected: str | None,
) -> None:
    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://provider.invalid"),
        headers={**provider_headers, "set-cookie": "synthetic-sensitive-cookie"},
    )
    error = RateLimitError(
        message="synthetic-sensitive-detail",
        llm_provider="synthetic-provider",
        model="synthetic-model",
        response=response,
    )

    failure = await _anthropic_failure(error, monkeypatch)

    assert failure.status_code == 429
    body = bytes(failure.body)
    assert b"synthetic-sensitive" not in body
    assert "set-cookie" not in failure.headers
    assert orjson.loads(body)["error"]["type"] == "throttling_error"
    assert _error_object_retry_after(body) == expected
    classification = _http_error_classification(429, route_is_direct=False, body=body)
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED


@pytest.mark.anyio
async def test_mid_stream_wrapped_rate_limit_carries_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://provider.invalid"),
        headers={"retry-after": "9"},
    )
    throttle = RateLimitError(
        message="synthetic-sensitive-detail",
        llm_provider="synthetic-provider",
        model="synthetic-model",
        response=response,
    )

    failure = await _anthropic_failure(_mid_stream_wrap(throttle), monkeypatch)

    assert failure.status_code == 429
    body = bytes(failure.body)
    assert orjson.loads(body)["error"]["type"] == "throttling_error"
    assert _error_object_retry_after(body) == "9"


@pytest.mark.anyio
@pytest.mark.parametrize("quota_exceeded", [True, False])
async def test_anthropic_endpoint_distinguishes_provider_quota_from_throttling(
    quota_exceeded: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://provider.example.invalid/v1/messages"),
        json={
            "error": {
                "code": "insufficient_quota"
                if quota_exceeded
                else "rate_limit_exceeded"
            }
        },
    )
    error = RateLimitError(
        message="synthetic-sensitive-detail",
        llm_provider="synthetic-provider",
        model="synthetic-model",
    )
    error.__cause__ = httpx.HTTPStatusError(
        "synthetic-sensitive-detail", request=response.request, response=response
    )

    failure = await _anthropic_failure(error, monkeypatch)

    assert failure.status_code == 429
    body = bytes(failure.body)
    classification = _http_error_classification(429, route_is_direct=False, body=body)
    if quota_exceeded:
        assert classification.kind is RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED
        assert classification.owner is RuntimeErrorOwner.USER
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        assert b"synthetic-sensitive-detail" not in body
    else:
        assert classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED
        assert classification.owner is RuntimeErrorOwner.USER
        assert classification.retry_disposition is RetryDisposition.RETRYABLE
        assert b"synthetic-sensitive-detail" not in body
        assert b"LLM provider rate limit exceeded; retry later" in body


def _provider_rate_limit(*, quota_exceeded: bool = False) -> RateLimitError:
    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://provider.example.invalid/v1/chat"),
        json={
            "error": {
                "code": "insufficient_quota"
                if quota_exceeded
                else "rate_limit_exceeded"
            }
        },
    )
    error = RateLimitError(
        message="synthetic-sensitive-detail",
        llm_provider="synthetic-provider",
        model="synthetic-model",
    )
    error.__cause__ = httpx.HTTPStatusError(
        "synthetic-sensitive-detail", request=response.request, response=response
    )
    return error


def _mid_stream_wrap(error: Exception) -> MidStreamFallbackError:
    # The shape LiteLLM's stream wrapper raises when a provider fails before
    # the first content chunk; it copies the wrapped error's status code.
    return MidStreamFallbackError(
        message=str(error),
        model="synthetic-model",
        llm_provider="synthetic-provider",
        original_exception=error,
        is_pre_first_chunk=True,
    )


def _wrapped_anthropic_stream_429() -> MidStreamFallbackError:
    # LiteLLM's Anthropic passthrough wraps a pre-content 429 SSE error event
    # in a generic APIError, so only the status code marks it as throttling.
    return _mid_stream_wrap(
        litellm.exceptions.APIError(
            status_code=429,
            message="synthetic-sensitive-detail",
            llm_provider="anthropic",
            model="synthetic-model",
        )
    )


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", ["anthropic", "openai"])
@pytest.mark.parametrize(
    ("error", "kind", "retry_disposition"),
    [
        pytest.param(
            _provider_rate_limit(),
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
            RetryDisposition.RETRYABLE,
            id="ordinary-429",
        ),
        pytest.param(
            _mid_stream_wrap(_provider_rate_limit()),
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
            RetryDisposition.RETRYABLE,
            id="mid-stream-wrapped-429",
        ),
        pytest.param(
            _wrapped_anthropic_stream_429(),
            RuntimeErrorKind.AGENT_LLM_RATE_LIMITED,
            RetryDisposition.RETRYABLE,
            id="mid-stream-wrapped-anthropic-429",
        ),
        pytest.param(
            _mid_stream_wrap(_provider_rate_limit(quota_exceeded=True)),
            RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED,
            RetryDisposition.NON_RETRYABLE,
            id="mid-stream-wrapped-quota",
        ),
    ],
)
async def test_provider_throttling_is_user_owned_even_when_wrapped_mid_stream(
    endpoint: Literal["anthropic", "openai"],
    error: Exception,
    kind: RuntimeErrorKind,
    retry_disposition: RetryDisposition,
    gateway_callbacks: ProxyLogging,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider 429 is the workspace's throttling, however LiteLLM wraps it.

    MidStreamFallbackError subclasses ServiceUnavailableError; classifying it by
    type alone reported customer throttling as a platform provider outage.
    """
    failure = await _gateway_failure(
        error,
        endpoint=endpoint,
        proxy_logging=gateway_callbacks,
        monkeypatch=monkeypatch,
    )

    assert failure.status_code == 429
    body = bytes(failure.body)
    assert b"synthetic-sensitive" not in body
    assert b"tracecat_llm_provider_unavailable" not in body
    classification = _http_error_classification(429, route_is_direct=False, body=body)
    assert classification.kind is kind
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.retry_disposition is retry_disposition


@pytest.mark.anyio
async def test_retry_does_not_inherit_an_earlier_provider_quota_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            request=request,
            json={
                "error": {
                    "message": "synthetic provider failure",
                    "type": "requests",
                    "code": "insufficient_quota"
                    if calls == 1
                    else "rate_limit_exceeded",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
        client = AsyncOpenAI(
            api_key="synthetic-key", http_client=http_client, max_retries=0
        )

        async def call_model() -> None:
            await litellm.acompletion(
                model="openai/synthetic-model",
                messages=[{"role": "user", "content": "synthetic prompt"}],
                client=client,
                num_retries=0,
            )

        try:
            await call_model()
        except RateLimitError:
            # LiteLLM also retries inside its exception handler. The SDK hides
            # this earlier failure with `raise ... from None`, but Python still
            # retains it in __context__ for a naive chain walker to discover.
            with pytest.raises(RateLimitError) as retry_failure:
                await call_model()
        else:
            pytest.fail("Expected the initial quota failure")

    assert calls == 2
    failure = await _anthropic_failure(retry_failure.value, monkeypatch)
    assert failure.status_code == 429
    classification = _http_error_classification(
        429,
        route_is_direct=False,
        body=bytes(failure.body),
    )
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error_type,status_code,expected_kind",
    [
        (
            "tracecat_llm_token_invalid",
            401,
            RuntimeErrorKind.AGENT_LLM_GATEWAY_AUTH_FAILED,
        ),
        (
            "tracecat_llm_provider_auth_failed",
            401,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED,
        ),
        (
            "tracecat_llm_model_not_enabled",
            403,
            RuntimeErrorKind.AGENT_CONFIGURATION_INVALID,
        ),
        (
            "tracecat_llm_provider_subscription_required",
            403,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED,
        ),
        (
            "tracecat_llm_provider_role_denied",
            403,
            RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED,
        ),
        ("budget_exceeded", 429, RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED),
    ],
)
async def test_anthropic_endpoint_preserves_gateway_error_codes(
    monkeypatch: pytest.MonkeyPatch,
    error_type: str,
    status_code: int,
    expected_kind: RuntimeErrorKind,
) -> None:
    error = ProxyException(
        message="Synthetic gateway failure",
        type=error_type,
        param=None,
        code=status_code,
    )
    response = await _anthropic_failure(error, monkeypatch)
    assert response.status_code == status_code
    body = bytes(response.body)
    assert orjson.loads(body)["error"]["type"] == error_type
    assert (
        _http_error_classification(status_code, route_is_direct=False, body=body).kind
        is expected_kind
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "wrapped", [False, True], ids=["ordinary", "mid-stream-wrapped"]
)
async def test_mid_stream_provider_rate_limit_is_a_typed_sse_error(
    wrapped: bool,
    gateway_callbacks: ProxyLogging,
) -> None:
    async def provider_stream():
        yield b'event: message_start\ndata: {"type":"message_start"}\n\n'
        error = _provider_rate_limit()
        raise _mid_stream_wrap(error) if wrapped else error

    stream = ProxyBaseLLMRequestProcessing.async_sse_data_generator(
        response=provider_stream(),
        user_api_key_dict=UserAPIKeyAuth(),
        request_data={"model": "synthetic-model"},
        proxy_logging_obj=gateway_callbacks,
    )
    chunks = [chunk async for chunk in stream]

    error_event = chunks[-1]
    assert error_event.startswith("event: error\ndata: ")
    payload = orjson.loads(error_event.removeprefix("event: error\ndata: "))
    assert payload == {
        "type": "error",
        "error": {
            "type": "throttling_error",
            "message": "LLM provider rate limit exceeded; retry later",
        },
    }
    assert "synthetic-sensitive-detail" not in error_event
    classification = _http_error_classification(
        429, route_is_direct=False, body=orjson.dumps(payload)
    )
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
async def test_mid_stream_wrapped_provider_outage_is_user_owned_sse_error(
    gateway_callbacks: ProxyLogging,
) -> None:
    async def provider_stream():
        yield b'event: message_start\ndata: {"type":"message_start"}\n\n'
        raise _mid_stream_wrap(
            InternalServerError(
                "synthetic-sensitive-detail", "synthetic-provider", "synthetic-model"
            )
        )

    stream = ProxyBaseLLMRequestProcessing.async_sse_data_generator(
        response=provider_stream(),
        user_api_key_dict=UserAPIKeyAuth(),
        request_data={"model": "synthetic-model"},
        proxy_logging_obj=gateway_callbacks,
    )
    chunks = [chunk async for chunk in stream]

    error_event = chunks[-1]
    assert "synthetic-sensitive-detail" not in error_event
    payload = orjson.loads(error_event.removeprefix("event: error\ndata: "))
    assert payload["error"]["type"] == "tracecat_llm_provider_unavailable"
    # The socket proxy maps this SSE error type to 502 (_STREAM_ERROR_STATUS_CODES).
    classification = _http_error_classification(
        502, route_is_direct=False, body=orjson.dumps(payload)
    )
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_PROVIDER_UNAVAILABLE
    assert classification.owner is RuntimeErrorOwner.USER


def _provider_outage(kind: str) -> Exception:
    detail = "synthetic-sensitive-detail"
    match kind:
        case "connection":
            return APIConnectionError(detail, "synthetic-provider", "synthetic-model")
        case "internal":
            return InternalServerError(detail, "synthetic-provider", "synthetic-model")
        case "bad_gateway":
            return BadGatewayError(detail, "synthetic-provider", "synthetic-model")
        case "unavailable":
            return ServiceUnavailableError(
                detail, "synthetic-provider", "synthetic-model"
            )
        case "mid_stream":
            return MidStreamFallbackError(
                detail, model="synthetic-model", llm_provider="synthetic-provider"
            )
        case "mid_stream_internal":
            return _mid_stream_wrap(
                InternalServerError(detail, "synthetic-provider", "synthetic-model")
            )
        case "reraised_read_error":
            return httpx.ReadError(detail)
        case "reraised_remote_protocol_error":
            return httpx.RemoteProtocolError(detail)
        case _:
            raise AssertionError(kind)


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", ["anthropic", "openai"])
@pytest.mark.parametrize(
    ("outage", "status_code"),
    [
        ("connection", 500),
        ("internal", 500),
        ("bad_gateway", 502),
        ("unavailable", 503),
        ("mid_stream", 503),
        ("mid_stream_internal", 500),
        ("reraised_read_error", 502),
        ("reraised_remote_protocol_error", 502),
    ],
)
async def test_provider_outage_is_typed_provider_unavailable(
    endpoint: Literal["anthropic", "openai"],
    outage: str,
    status_code: int,
    gateway_callbacks: ProxyLogging,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = await _gateway_failure(
        _provider_outage(outage),
        endpoint=endpoint,
        proxy_logging=gateway_callbacks,
        monkeypatch=monkeypatch,
    )

    assert failure.status_code == status_code
    body = bytes(failure.body)
    assert b"synthetic-sensitive" not in body
    assert orjson.loads(body)["error"]["type"] == "tracecat_llm_provider_unavailable"
    classification = _http_error_classification(
        status_code, route_is_direct=False, body=body
    )
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_PROVIDER_UNAVAILABLE
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
@pytest.mark.parametrize(
    "timeout",
    [
        Timeout("synthetic timeout", "synthetic-model", "synthetic-provider"),
        httpx.ReadTimeout("synthetic timeout"),
    ],
)
async def test_provider_timeout_is_not_relabelled_as_outage(
    timeout: Exception,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = await _anthropic_failure(timeout, monkeypatch)

    body = bytes(failure.body)
    assert b"tracecat_llm_provider_unavailable" not in body


_LITELLM_CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "tracecat" / "agent" / "litellm_config.yaml"
)


def _router_from_gateway_config() -> Router:
    config = yaml.safe_load(_LITELLM_CONFIG_PATH.read_text(encoding="utf-8"))
    return Router(
        model_list=config["model_list"],
        **(config.get("router_settings") or {}),
    )


@pytest.mark.anyio
async def test_litellm_config_disables_router_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _router_from_gateway_config()
    assert router.num_retries == 0

    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def record_sleep(delay: float, *args: object, **kwargs: object) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)

    calls = 0

    def respond_429(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            request=request,
            headers={"retry-after": "3"},
            json={
                "error": {
                    "message": "rate limited",
                    "type": "rate_limit_error",
                    "code": "rate_limit_exceeded",
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond_429)
    ) as http_client:
        client = AsyncOpenAI(
            api_key="synthetic-key", http_client=http_client, max_retries=0
        )
        with pytest.raises(RateLimitError):
            await router.acompletion(
                model="openai/gpt-4o-mini",
                messages=[{"role": "user", "content": "synthetic prompt"}],
                client=client,
            )

    assert calls == 1
    assert sleeps == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("model", "extra_kwargs"),
    [
        pytest.param(
            "openai/gpt-4o-mini",
            {"api_key": "synthetic-key"},
            id="openai",
        ),
        pytest.param(
            "anthropic/claude-sonnet-4-5",
            {"api_key": "synthetic-key"},
            id="anthropic",
        ),
        pytest.param(
            "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            {
                "aws_access_key_id": "AKIAIOSFODNN7EXAMPLE",
                "aws_secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                "aws_region_name": "us-east-1",
            },
            id="bedrock",
        ),
        pytest.param(
            "vertex_ai/gemini-2.5-flash",
            {"vertex_project": "synthetic-project", "vertex_location": "us-central1"},
            id="vertex_ai",
        ),
    ],
)
async def test_litellm_config_router_makes_one_attempt_across_providers(
    model: str,
    extra_kwargs: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _router_from_gateway_config()
    calls = 0

    def respond_429(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            request=request,
            headers={"retry-after": "1"},
            json={"error": {"type": "rate_limit_error", "message": "rate limited"}},
        )

    mock_transport = httpx.MockTransport(respond_429)
    monkeypatch.setattr(
        AsyncHTTPHandler,
        "create_async_transport",
        staticmethod(lambda *a, **kw: mock_transport),
    )
    monkeypatch.setattr(
        AsyncHTTPHandler,
        "_create_async_transport",
        staticmethod(lambda *a, **kw: mock_transport),
    )
    monkeypatch.setattr(
        AsyncHTTPHandler,
        "create_client",
        lambda self, *a, **kw: httpx.AsyncClient(transport=mock_transport),
    )

    async def fake_vertex_token(
        self: object, *args: object, **kwargs: object
    ) -> tuple[str, str]:
        return ("synthetic-token", "synthetic-project")

    monkeypatch.setattr(VertexBase, "_ensure_access_token_async", fake_vertex_token)
    real_sleep = asyncio.sleep

    async def fast_sleep(delay: float, *args: object, **kwargs: object) -> None:
        del delay
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    litellm.in_memory_llm_clients_cache.flush_cache()
    handler = AsyncHTTPHandler()
    monkeypatch.setattr(litellm, "module_level_aclient", handler)
    try:
        with pytest.raises(RateLimitError):
            await router.acompletion(
                model=model,
                messages=[{"role": "user", "content": "synthetic prompt"}],
                **extra_kwargs,
            )
    finally:
        await handler.close()
        litellm.in_memory_llm_clients_cache.flush_cache()

    assert calls == 1


@pytest.mark.anyio
@pytest.mark.parametrize("route_type", ["acompletion", "aresponses"])
@pytest.mark.parametrize(
    ("provider_headers", "expected_header"),
    [
        ({"retry-after": "37"}, "37"),
        ({"retry-after": "1.2"}, "2"),
        ({"retry-after-ms": "1500", "retry-after": "60"}, "2"),
        ({"retry-after": "86400"}, "300"),
        ({"retry-after": "0"}, None),
        ({"retry-after": "-5"}, None),
        ({"retry-after": "nan"}, None),
        ({"retry-after": "inf"}, None),
        ({"retry-after": "synthetic-junk-value"}, None),
        ({}, None),
    ],
)
async def test_openai_and_responses_rate_limit_preserves_retry_after_header(
    route_type: str,
    provider_headers: dict[str, str],
    expected_header: str | None,
    gateway_callbacks: ProxyLogging,
) -> None:
    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://provider.invalid/v1/responses"),
        headers={**provider_headers, "set-cookie": "synthetic-sensitive-cookie"},
    )
    error = RateLimitError(
        message="synthetic-sensitive-detail",
        llm_provider="openai",
        model="synthetic-model",
        response=response,
    )
    processor = ProxyBaseLLMRequestProcessing(data={"model": "synthetic-model"})
    processor.route_type = route_type

    with pytest.raises(ProxyException) as failure:
        await processor.handle_llm_api_exception(
            e=error,
            user_api_key_dict=UserAPIKeyAuth(),
            proxy_logging_obj=gateway_callbacks,
        )

    assert int(failure.value.code) == 429
    headers = {k.lower(): v for k, v in (failure.value.headers or {}).items()}
    assert "set-cookie" not in headers
    assert "synthetic-sensitive" not in str(failure.value.message)
    assert "synthetic-junk-value" not in str(failure.value.message)
    assert headers.get("retry-after") == expected_header


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", ["anthropic", "openai"])
async def test_provider_rate_limit_parses_future_http_date_and_chained_response(
    endpoint: Literal["anthropic", "openai"],
    gateway_callbacks: ProxyLogging,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    future_date = format_datetime(
        datetime.now(UTC) + timedelta(seconds=42), usegmt=True
    )
    chained_response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://provider.invalid/v1/messages"),
        headers={"retry-after": future_date},
    )
    chained_error = RateLimitError(
        message="synthetic-sensitive-detail",
        llm_provider="openai",
        model="synthetic-model",
    )
    chained_error.__cause__ = httpx.HTTPStatusError(
        "synthetic-sensitive-detail",
        request=chained_response.request,
        response=chained_response,
    )

    failure = await _gateway_failure(
        chained_error,
        endpoint=endpoint,
        proxy_logging=gateway_callbacks,
        monkeypatch=monkeypatch,
    )

    assert failure.status_code == 429
    raw_value = (
        _error_object_retry_after(bytes(failure.body))
        if endpoint == "anthropic"
        else failure.headers.get("retry-after")
    )
    assert raw_value is not None
    assert 39 <= int(raw_value) <= 43

    far_future = format_datetime(datetime.now(UTC) + timedelta(days=2), usegmt=True)
    far_response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://provider.invalid/v1/messages"),
        headers={"retry-after": far_future},
    )
    far_error = RateLimitError(
        message="synthetic-sensitive-detail",
        llm_provider="openai",
        model="synthetic-model",
        response=far_response,
    )
    far_failure = await _gateway_failure(
        far_error,
        endpoint=endpoint,
        proxy_logging=gateway_callbacks,
        monkeypatch=monkeypatch,
    )
    far_value = (
        _error_object_retry_after(bytes(far_failure.body))
        if endpoint == "anthropic"
        else far_failure.headers.get("retry-after")
    )
    assert far_value == "300"


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", ["anthropic", "openai"])
async def test_provider_quota_and_budget_429_never_carry_retry_after(
    endpoint: Literal["anthropic", "openai"],
    gateway_callbacks: ProxyLogging,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quota_response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://provider.invalid/v1/chat"),
        headers={"retry-after": "45", "retry-after-ms": "45000"},
        json={"error": {"code": "insufficient_quota"}},
    )
    quota_error = RateLimitError(
        message="synthetic-sensitive-detail",
        llm_provider="openai",
        model="synthetic-model",
        response=quota_response,
    )
    quota_error.__cause__ = httpx.HTTPStatusError(
        "synthetic-sensitive-detail",
        request=quota_response.request,
        response=quota_response,
    )

    quota_failure = await _gateway_failure(
        quota_error,
        endpoint=endpoint,
        proxy_logging=gateway_callbacks,
        monkeypatch=monkeypatch,
    )
    assert quota_failure.status_code == 429
    assert "retry-after" not in quota_failure.headers
    assert "retry-after-ms" not in quota_failure.headers
    assert _error_object_retry_after(bytes(quota_failure.body)) is None

    budget_error = ProxyException(
        message="Workspace budget exceeded",
        type="budget_exceeded",
        param=None,
        code=429,
        headers={"Retry-After": "45", "Retry-After-Ms": "45000"},
    )
    budget_failure = await _gateway_failure(
        budget_error,
        endpoint=endpoint,
        proxy_logging=gateway_callbacks,
        monkeypatch=monkeypatch,
    )
    assert budget_failure.status_code == 429
    assert "retry-after" not in budget_failure.headers
    assert "retry-after-ms" not in budget_failure.headers
    assert _error_object_retry_after(bytes(budget_failure.body)) is None


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", ["anthropic", "openai"])
async def test_proxy_and_gateway_produce_single_retry_sequence(
    tmp_path: Path,
    endpoint: Literal["anthropic", "openai"],
    gateway_callbacks: ProxyLogging,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = _router_from_gateway_config()
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def record_sleep(delay: float, *args: object, **kwargs: object) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)

    class _Writer:
        def __init__(self) -> None:
            self.buffer = bytearray()

        def write(self, data: bytes) -> None:
            self.buffer.extend(data)

        async def drain(self) -> None:
            return None

        def is_closing(self) -> bool:
            return False

    async def run_scenario(
        retry_after_header: str, *, succeed_on_second: bool
    ) -> tuple[int, str, list[LLMProxyError]]:
        upstream_calls = 0

        def upstream_handler(request: httpx.Request) -> httpx.Response:
            nonlocal upstream_calls
            upstream_calls += 1
            if succeed_on_second and upstream_calls == 2:
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "id": "chatcmpl-1",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "gpt-4o-mini",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "ok"},
                                "finish_reason": "stop",
                            }
                        ],
                    },
                )
            return httpx.Response(
                429,
                request=request,
                headers={"retry-after": retry_after_header},
                json={
                    "error": {
                        "message": "rate limited",
                        "type": "rate_limit_error",
                        "code": "rate_limit_exceeded",
                    }
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(upstream_handler)
        ) as upstream_http:
            openai_client = AsyncOpenAI(
                api_key="synthetic-key", http_client=upstream_http, max_retries=0
            )

            async def gateway_handler(request: httpx.Request) -> httpx.Response:
                try:
                    await router.acompletion(
                        model="openai/gpt-4o-mini",
                        messages=[{"role": "user", "content": "synthetic prompt"}],
                        client=openai_client,
                    )
                except RateLimitError as exc:
                    failure = await _gateway_failure(
                        exc,
                        endpoint=endpoint,
                        proxy_logging=gateway_callbacks,
                        monkeypatch=monkeypatch,
                    )
                    return httpx.Response(
                        failure.status_code,
                        request=request,
                        headers=dict(failure.headers),
                        content=bytes(failure.body),
                    )
                return httpx.Response(200, request=request, json={"ok": True})

            errors: list[LLMProxyError] = []
            plan = LLMRoutingPlan(
                managed_route=LLMRoute(
                    base_url="http://litellm:4000",
                    model_provider="openai",
                    mode="managed",
                ),
                direct_routes={},
            )
            proxy = LLMSocketProxy(
                socket_path=tmp_path / f"llm-{endpoint}-{retry_after_header}.sock",
                routing_plan=plan,
                on_error=errors.append,
                rewrite_tool_use=False,
            )
            writer = _Writer()
            req: ParsedRequest = {
                "method": "POST",
                "path": "/v1/messages"
                if endpoint == "anthropic"
                else "/v1/chat/completions",
                "route_path": "/v1/messages"
                if endpoint == "anthropic"
                else "/v1/chat/completions",
                "headers": {"Content-Type": "application/json"},
                "body": b'{"model":"gpt-4o-mini","messages":[]}',
            }
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(gateway_handler)
            ) as gateway_http:
                proxy._client = gateway_http
                await proxy._forward_request(req, cast(asyncio.StreamWriter, writer))
        return upstream_calls, writer.buffer.decode("utf-8"), errors

    # Retry-After: 35 fits in 60s budget -> 1 sleep of 35s, 2 upstream calls total.
    calls, response_text, errors = await run_scenario("35", succeed_on_second=True)
    assert calls == 2
    assert sleeps == [35.0]
    assert response_text.startswith("HTTP/1.1 200 OK")
    assert errors == []

    # Retry-After: 90 exceeds 60s budget -> 1 upstream call total, 0 sleeps, header forwarded.
    sleeps.clear()
    calls, response_text, errors = await run_scenario("90", succeed_on_second=False)
    assert calls == 1
    assert sleeps == []
    assert response_text.startswith("HTTP/1.1 429 Too Many Requests")
    assert "retry-after: 90\r\n" in response_text.lower()
    assert len(errors) == 1
    assert errors[0].classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED
    assert llm_proxy._MANAGED_RATE_LIMIT_MAX_WAIT_SECONDS == 60.0
