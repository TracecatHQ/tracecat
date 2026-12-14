"""Failure classification through the managed gateway's actual endpoint."""

import asyncio
from collections.abc import AsyncIterable
from pathlib import Path
from typing import Literal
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
from litellm.proxy._types import ProxyException, UserAPIKeyAuth
from litellm.proxy.anthropic_endpoints.endpoints import anthropic_response
from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
from litellm.proxy.common_utils.user_api_key_cache import UserApiKeyCache
from litellm.proxy.utils import ProxyLogging
from litellm.router import Router
from litellm.types.router import RouterRateLimitError
from openai import APIError as OpenAIAPIError
from openai import AsyncOpenAI
from starlette.requests import Request
from starlette.responses import JSONResponse

from tracecat.agent.gateway import TracecatCallbackHandler
from tracecat.agent.sandbox.llm_proxy import (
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
        ({"retry-after": "37"}, 37.0),
        ({"retry-after": "1.2"}, 2.0),
        ({"retry-after-ms": "1500", "retry-after": "60"}, 2.0),
        ({"retry-after": "86400"}, 300.0),
        ({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}, None),
        ({"retry-after": "0"}, None),
        ({"retry-after": "nan"}, None),
        ({}, None),
    ],
)
async def test_provider_rate_limit_carries_numeric_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    provider_headers: dict[str, str],
    expected: float | None,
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
    assert _error_object_retry_after(body) == 9.0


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


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("route", "model", "status", "expected_calls"),
    [
        ("messages", "anthropic/claude-sonnet-4-5", 429, 1),
        ("messages", "anthropic/claude-sonnet-4-5", 500, 3),
        ("messages", "anthropic/claude-sonnet-4-5", 503, 3),
        ("messages", "anthropic/claude-sonnet-4-5", 529, 3),
        ("completion", "openai/gpt-4o-mini", 429, 1),
        ("completion", "openai/gpt-4o-mini", 500, 3),
        ("responses_stream", "openai/gpt-4o-mini", 429, 1),
    ],
)
async def test_litellm_config_disables_only_rate_limit_retries(
    route: Literal["messages", "completion", "responses_stream"],
    model: str,
    status: int,
    expected_calls: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = yaml.safe_load(
        (
            Path(__file__).resolve().parents[2] / "tracecat/agent/litellm_config.yaml"
        ).read_text(encoding="utf-8")
    )
    router = Router(
        model_list=config["model_list"], **(config.get("router_settings") or {})
    )
    calls = 0
    sleeps: list[float] = []

    async def fail_outbound(*args: object, **kwargs: object) -> httpx.Response:
        raise AssertionError("outbound network call escaped mock transport")

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if route == "responses_stream":
            payload = (
                b'event: response.failed\ndata: {"type":"response.failed",'
                b'"response":{"status":"failed","error":{"code":'
                b'"rate_limit_exceeded","message":"rate limited"}}}\n\n'
            )
            return httpx.Response(
                200,
                request=request,
                headers={"content-type": "text/event-stream"},
                content=payload,
            )
        headers = {"retry-after": "3"} if status == 429 else {}
        return httpx.Response(
            status,
            request=request,
            headers=headers,
            json={"error": {"type": "api_error", "message": f"status {status}"}},
        )

    mock_transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail_outbound)
    for attr in ("create_async_transport", "_create_async_transport"):
        monkeypatch.setattr(
            AsyncHTTPHandler, attr, staticmethod(lambda *a, **kw: mock_transport)
        )
    monkeypatch.setattr(
        AsyncHTTPHandler,
        "create_client",
        lambda self, *a, **kw: httpx.AsyncClient(transport=mock_transport),
    )
    real_sleep = asyncio.sleep

    async def record_sleep(delay: float, *args: object, **kwargs: object) -> None:
        if delay > 0:
            sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)

    litellm.in_memory_llm_clients_cache.flush_cache()
    handler = AsyncHTTPHandler()
    monkeypatch.setattr(litellm, "module_level_aclient", handler)
    try:
        with pytest.raises(OpenAIAPIError):
            if route == "messages":
                await router.aanthropic_messages(
                    model=model,
                    messages=[{"role": "user", "content": "synthetic prompt"}],
                    max_tokens=10,
                    api_key="synthetic-key",
                    api_base="https://synthetic.invalid",
                )
            elif route == "responses_stream":
                stream = await router.aresponses(
                    model=model,
                    input="synthetic prompt",
                    stream=True,
                    api_key="synthetic-key",
                    api_base="https://synthetic.invalid",
                )
                assert isinstance(stream, AsyncIterable)
                async for _ in stream:
                    pass
            else:
                await router.acompletion(
                    model=model,
                    messages=[{"role": "user", "content": "synthetic prompt"}],
                    api_key="synthetic-key",
                    api_base="https://synthetic.invalid",
                )
    finally:
        await handler.close()
        litellm.in_memory_llm_clients_cache.flush_cache()

    assert calls == expected_calls
    if status == 429:
        assert sleeps == []


@pytest.mark.anyio
@pytest.mark.parametrize("route_type", ["acompletion", "aresponses"])
async def test_openai_and_responses_429_carries_retry_after_only_in_header(
    route_type: str,
    gateway_callbacks: ProxyLogging,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # LiteLLM's /v1/chat/completions and /v1/responses error serializer builds the
    # body from ProxyException.to_dict() (no retry_after field), so the HTTP
    # Retry-After header is the only channel that survives these routes.
    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://provider.invalid/v1/responses"),
        headers={"set-cookie": "synthetic-sensitive-cookie"},
    )
    error = RateLimitError(
        message="synthetic-sensitive-detail",
        llm_provider="openai",
        model="synthetic-model",
        response=response,
    )
    monkeypatch.setattr(
        error, "litellm_response_headers", {"Retry-After": "37"}, raising=False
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
    assert headers.get("retry-after") == "37"
    assert "set-cookie" not in headers
    assert "retry_after" not in failure.value.to_dict()
    assert "synthetic-sensitive" not in str(failure.value.message)


@pytest.mark.anyio
async def test_anthropic_429_reads_litellm_response_headers_and_quota_omits_hint(
    gateway_callbacks: ProxyLogging,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = httpx.Request("POST", "https://provider.invalid/v1/messages")
    error = RateLimitError(
        "synthetic-sensitive",
        "anthropic",
        "synthetic-model",
        httpx.Response(429, request=req),
    )
    monkeypatch.setattr(
        error, "litellm_response_headers", {"retry-after": "19"}, raising=False
    )
    failure = await _anthropic_failure(error, monkeypatch)
    assert failure.status_code == 429
    assert "retry-after" not in failure.headers
    assert _error_object_retry_after(bytes(failure.body)) == 19.0

    quota_resp = httpx.Response(
        429,
        request=req,
        headers={"retry-after": "45"},
        json={"error": {"code": "insufficient_quota"}},
    )
    quota_err = RateLimitError(
        "synthetic-sensitive", "openai", "synthetic-model", quota_resp
    )
    quota_err.__cause__ = httpx.HTTPStatusError(
        "synthetic-sensitive", request=req, response=quota_resp
    )
    for endpoint in ("anthropic", "openai"):
        quota_failure = await _gateway_failure(
            quota_err,
            endpoint=endpoint,
            proxy_logging=gateway_callbacks,
            monkeypatch=monkeypatch,
        )
        assert quota_failure.status_code == 429
        assert "retry-after" not in quota_failure.headers
        assert _error_object_retry_after(bytes(quota_failure.body)) is None
