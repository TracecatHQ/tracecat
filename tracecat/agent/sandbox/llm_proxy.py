"""LLM socket proxy for agent executor.

This module provides a Unix socket server that runs on the host side and
proxies HTTP traffic from the sandboxed runtime to the selected LLM backend.
The socket is mounted into NSJail so the runtime can reach the host-side
backend without direct network access.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import math
import os
import re
import ssl
import time
import uuid
from collections.abc import AsyncIterable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict
from uuid import uuid4

import httpcore
import httpx
import orjson
from fastapi import HTTPException
from opentelemetry.trace import INVALID_SPAN, Span, SpanKind, StatusCode
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception_type,
    wait_exponential_jitter,
)

from tracecat import config as app_config
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import keep_only_output_config_effort
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
    AgentModelUnpricedError,
    AgentPreparationError,
    AgentSandboxValidationError,
)
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.diagnostics import (
    LLMErrorDiagnostics,
    parse_bounded_error_body,
    provider_configuration_for,
)
from tracecat.agent.error_policy import (
    agent_executor_protocol_failed,
    agent_executor_timed_out,
    agent_executor_unclassified,
    agent_llm_budget_exceeded,
    agent_llm_context_window_exceeded,
    agent_llm_gateway_auth_failed,
    agent_llm_gateway_unavailable,
    agent_llm_gateway_unreachable,
    agent_llm_model_not_enabled,
    agent_llm_provider_auth_failed,
    agent_llm_provider_rejected_request,
    agent_llm_provider_role_denied,
    agent_llm_provider_subscription_required,
    agent_llm_provider_unavailable,
    agent_llm_rate_limited,
    agent_llm_read_timeout,
    agent_llm_stream_interrupted,
    invalid_agent_configuration,
    user_agent_execution_failed,
)
from tracecat.agent.gateway_providers import (
    CUSTOM_MODEL_PROVIDER_SLUG,
    GatewayProviderRuntimeConfig,
    resolve_gateway_provider_config,
)
from tracecat.agent.llm_routing import (
    get_agent_request_model,
    get_subagent_request_model,
    strip_provider_model_prefix,
)
from tracecat.agent.metrics import UNKNOWN_LABEL, record_llm_ttft
from tracecat.agent.observability import get_load_tracker
from tracecat.agent.provider_key import resolution
from tracecat.agent.provider_key.types import CredentialChecks
from tracecat.agent.sandbox.llm_reasoning import (
    with_gateway_reasoning_level,
    with_reasoning_level,
)
from tracecat.agent.sandbox.llm_usage_meter import (
    LLMUsageRecorder,
    is_metered_route_path,
    metered_body,
    prepare_metered_request,
)
from tracecat.agent.sandbox.shim_entrypoint import HTTPRequestError, read_http_request
from tracecat.agent.sandbox.tool_use_rewrite import (
    MESSAGES_PATH,
    ToolUseStreamRewriter,
    sanitize_messages_response_body,
)
from tracecat.agent.tokens import verify_llm_token
from tracecat.agent.usage.budget import RunBudget
from tracecat.agent.usage.types import LLMCallTarget, LLMUsage
from tracecat.exceptions import TracecatAuthorizationError
from tracecat.logger import logger
from tracecat.network import DisallowedUrlError
from tracecat.observability.otel import get_platform_tracing
from tracecat.observability.sentry import capture_activity_failure
from tracecat.observability.types import PlatformErrorCapture, ProxyFailureContext
from tracecat.outbound import (
    OutboundHTTPTransport,
    OutboundNetworkBackend,
    create_outbound_http_client,
    tunnel_proxy_url,
)
from tracecat.runtime.errors import RuntimeErrorClassification, RuntimeErrorKind

if TYPE_CHECKING:
    import urllib.request

    from sqlalchemy.ext.asyncio import AsyncSession

    from tracecat.auth.types import Role

# Strip a trailing "/vN" segment (with optional trailing slash) from a
# passthrough upstream URL. The contract for stored ``base_url`` is the
# OpenAI-compatible "/v1" form (so catalog discovery can hit
# ``{base_url}/models`` → ``/v1/models``). In passthrough mode the SDK
# clients such as the Claude Code SDK emit fully-qualified paths like
# ``/v1/messages``, so we strip the version suffix from direct route ``base_url``
# to avoid producing ``/v1/v1/messages``, which the upstream rejects with
# a 404 "model not found".
_PASSTHROUGH_VERSION_SUFFIX_RE = re.compile(r"/v\d+/?$")
_SAFE_ERROR_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
# The jailed runtime chooses inbound trace IDs; only short tokens are logged and
# forwarded so the gateway can join on the exact value. Keep in sync with the
# gateway's cap in ``tracecat.agent.gateway``.
_SAFE_TRACE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

# Socket filename (created in job's socket directory)
LLM_SOCKET_NAME = "llm.sock"

# Maximum request body size (10 MB) - prevents memory exhaustion DoS
MAX_BODY_SIZE = 10 * 1024 * 1024

# Non-critical endpoints that should not trigger fatal errors on failure.
_NON_CRITICAL_PATHS = frozenset(
    {
        "/api/event_logging/batch",
        "/v1/messages/count_tokens",
    }
)

# User-friendly error messages by status code
_ALLOWED_HTTP_METHODS = frozenset({"GET", "POST"})
"""Methods the jailed runtime may use through the LLM socket proxy.

Inference is POST and provider/catalog discovery is GET. Rejecting
DELETE/PUT/PATCH/CONNECT/etc. prevents in-jail code from exercising gateway
administration or destructive endpoints with the host-attached credentials.
"""

_POST_PATH_ALLOWLIST = frozenset(
    {
        "/v1/messages",
        "/v1/messages/count_tokens",
        "/v1/responses",
        "/v1/chat/completions",
        "/v1/completions",
        "/v1/embeddings",
        "/api/event_logging/batch",
    }
)
"""POST paths the jailed Claude runtime may send through the proxy.

Covers inference, token counting, OpenAI-compatible passthrough routes, and
the CLI's event-log batching. Every other POST path is rejected before the
gateway so jailed code cannot reach administrative or billing endpoints
with the host-attached credentials.
"""

_GET_PATH_ALLOWLIST = frozenset({"/v1/models", "/models"})
"""GET paths the jailed runtime may use: provider/model discovery only."""

_ERROR_MESSAGES = {
    400: "Invalid request to LLM provider",
    401: "Authentication failed - check your API credentials",
    403: "Access denied - check your API permissions",
    404: "Model not found - check your model configuration",
    405: "HTTP method not allowed by the LLM socket proxy",
    413: "Content Too Large",
    431: "Request Header Fields Too Large",
    429: "Rate limit exceeded - please try again later",
    500: "LLM provider internal error",
    502: "LLM provider unavailable",
    503: "LLM provider temporarily unavailable",
    504: "LLM provider request timed out",
    529: "LLM provider is overloaded - please try again shortly",
}
_proxy_load_tracker = get_load_tracker("llm_socket_proxy")
# Upstream throttling is retried before any response bytes reach the runtime.
_RATE_LIMIT_MAX_ATTEMPTS = 4
# Managed providers throttle per minute (e.g. Azure TPM), so a few seconds of
# backoff cannot outlast the window. Bound managed retries by attempts and by
# cumulative wait instead.
_MANAGED_RATE_LIMIT_MAX_ATTEMPTS = 8
_MANAGED_RATE_LIMIT_MAX_WAIT_SECONDS = 60.0
_RATE_LIMIT_BASE_DELAY_SECONDS = 1.0
# Caps both backoff and upstream Retry-After so one request cannot stall a turn.
_RATE_LIMIT_MAX_DELAY_SECONDS = 20.0
# Expire pooled managed connections before LiteLLM's uvicorn keep-alive (5s)
# closes them, so a request is never sent on a socket the gateway is closing.
_MANAGED_KEEPALIVE_EXPIRY_SECONDS = 4.0
_TRACE_REQUEST_ID_HEADER = "x-request-id"
# Optional gateway pod/worker identity a managed gateway may return; logged so
# an interrupted stream can be attributed to the gateway process that served it.
_GATEWAY_IDENTITY_HEADER = "x-tracecat-gateway"
_MAX_GATEWAY_IDENTITY_CHARS = 128
# Managed streams that drop mid-response in a row and still end cleanly so the
# Claude Code CLI re-streams the model call. The next drop fails the turn with
# its own classification. One recovery keeps the CLI from reaching its own
# third attempt, a non-streaming request whose answer never reaches live
# stream consumers (chat UI, Slack).
_MAX_STREAM_RECOVERIES = 1
_PROVIDER_UNAVAILABLE_ERROR_TYPE = "tracecat_llm_provider_unavailable"
_TRACER_NAME = "tracecat.agent.llm_proxy"
_UPSTREAM_SPAN_NAME = "tracecat.agent.llm_proxy.upstream"
_FIRST_BYTE_EVENT = "tracecat.agent.llm_proxy.first_byte"
_ANTHROPIC_ONLY_FIELDS = (
    "anthropic_beta",
    "context_management",
    "output_format",
)


# Beta headers are opt-ins the model never sees; headerless requests are the
# vanilla-client default, so the header is dropped for non-Anthropic upstreams.
# Bodies keep their other fields apart from the Anthropic-only top-level fields
# above (tool_search wire artifacts like defer_loading/tool_reference are
# tolerated by Anthropic-compatible gateways — verified against LiteLLM and
# Ollama).
def _drop_anthropic_beta_header(headers: dict[str, str]) -> dict[str, str]:
    """Remove the anthropic-beta header for non-Anthropic upstreams."""
    return {
        key: value for key, value in headers.items() if key.lower() != "anthropic-beta"
    }


def _format_timeout_duration(seconds: float) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        minutes = seconds / 60
        unit = "minute" if minutes == 1 else "minutes"
        return f"{minutes:g} {unit}"
    unit = "second" if seconds == 1 else "seconds"
    return f"{seconds:g} {unit}"


def _log_read_timeout(
    *,
    route_is_direct: bool,
    phase: Literal["response_headers", "response_body", "error_body"],
    started_at: float | None,
    first_chunk_at: float | None = None,
    last_chunk_at: float | None = None,
) -> None:
    """Record timing evidence without upstream URLs or request/response content."""
    now = time.monotonic()
    logger.warning(
        "LLM upstream read timed out",
        route="direct" if route_is_direct else "managed",
        phase=phase,
        read_timeout_seconds=app_config.TRACECAT__LLM_PROXY_READ_TIMEOUT,
        # aread() buffers error bodies internally; partial progress is unknown.
        response_body_started=(
            None if phase == "error_body" else first_chunk_at is not None
        ),
        first_body_chunk_ms=(
            (first_chunk_at - started_at) * 1000
            if first_chunk_at is not None and started_at is not None
            else None
        ),
        time_since_last_chunk_ms=(
            (now - last_chunk_at) * 1000 if last_chunk_at is not None else None
        ),
        elapsed_ms=(now - started_at) * 1000 if started_at is not None else None,
    )


class ParsedRequest(TypedDict):
    method: str
    path: str
    # ``path`` without its query string, for route matching.
    route_path: str
    headers: dict[str, str]
    body: bytes


class _StreamProgress(TypedDict):
    """Privacy-safe progress of one streamed response, for log fields."""

    route: Literal["managed", "direct"]
    trace_request_id: str | None
    stream_duration_ms: float | None
    response_bytes: int
    sse_events: int | None
    saw_message_stop: bool | None
    gateway_identity: str | None


@dataclass(frozen=True, slots=True)
class LLMProxyError:
    """One terminal proxy error with source-owned runtime attribution."""

    message: str
    classification: RuntimeErrorClassification
    diagnostic: LLMErrorDiagnostics | None = None
    sentry_capture: PlatformErrorCapture | None = None


def _error_object_strings(body: bytes) -> tuple[str | None, str | None]:
    """Read the machine-readable ``error.type`` and ``error.code`` of a body.

    Args:
        body: Raw upstream error body.

    Returns:
        The ``type`` and ``code`` strings, each None when absent or when the
        body does not carry a JSON object ``error`` member.
    """
    payload = parse_bounded_error_body(body)
    if not isinstance(payload, dict):
        return None, None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None, None
    error_type = error.get("type")
    error_code = error.get("code")
    return (
        error_type if isinstance(error_type, str) else None,
        error_code if isinstance(error_code, str) else None,
    )


def _error_object_message(body: bytes) -> str | None:
    """Read the human-readable ``error.message`` of a body, if present."""
    payload = parse_bounded_error_body(body)
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    message = error.get("message")
    return message if isinstance(message, str) else None


def _error_object_retry_after(body: bytes) -> str | None:
    """Read the managed gateway's numeric ``error.retry_after`` hint, if present."""
    payload = parse_bounded_error_body(body)
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    retry_after = error.get("retry_after")
    if isinstance(retry_after, bool) or not isinstance(retry_after, int | float):
        return None
    return str(retry_after)


def _managed_unclassified(status_code: int, body: bytes) -> RuntimeErrorClassification:
    detail = f"LLM gateway returned HTTP {status_code}"
    if message := _error_object_message(body):
        detail = f"{detail}: {message}"
    return agent_executor_unclassified(detail=detail)


def _safe_error_token(value: str | None) -> str | None:
    if value is not None and _SAFE_ERROR_TOKEN_RE.fullmatch(value):
        return value
    return None


def _is_first_session_call(request_body: bytes) -> bool:
    """Return whether a JSON LLM request has no prior assistant turn in its conversation."""
    if not request_body:
        return False
    try:
        payload = orjson.loads(request_body)
    except orjson.JSONDecodeError:
        return False
    if not isinstance(payload, dict) or payload.get("previous_response_id"):
        return False
    turns = payload.get("messages")
    if not isinstance(turns, list):
        turns = payload.get("input")
    if not isinstance(turns, list) or not turns:
        return False
    return not any(
        isinstance(item, dict) and item.get("role") == "assistant" for item in turns
    )


def _http_error_classification(
    status_code: int,
    *,
    route_is_direct: bool,
    body: bytes = b"",
    model: str | None = None,
    max_input_tokens: int | None = None,
    first_call: bool = False,
) -> RuntimeErrorClassification:
    # Only machine-readable fields participate in classification. Never infer
    # budget or auth origin from provider messages (which can contain secrets).
    error_type, error_code = _error_object_strings(body)
    if status_code == 400 and (
        error_type == "tracecat_llm_context_window_exceeded"
        or error_code == "context_length_exceeded"
    ):
        return agent_llm_context_window_exceeded(
            max_input_tokens=max_input_tokens,
            first_call=first_call,
        )
    is_auth_status = status_code in {401, 403}
    if not route_is_direct and is_auth_status:
        if error_type == "tracecat_llm_token_invalid":
            return agent_llm_gateway_auth_failed()
        if error_type == "tracecat_llm_provider_auth_failed":
            return agent_llm_provider_auth_failed()
        if error_type == "tracecat_llm_model_not_enabled":
            return agent_llm_model_not_enabled()
        if error_type == "tracecat_llm_provider_subscription_required":
            return agent_llm_provider_subscription_required()
        if error_type == "tracecat_llm_provider_role_denied":
            return agent_llm_provider_role_denied()
    if status_code in {400, 429} and error_type == AgentModelUnpricedError.wire_type:
        return AgentModelUnpricedError.classify()
    if status_code in {400, 429} and error_type in {
        AgentBudgetExceededError.wire_type,
        "insufficient_quota",
    }:
        return AgentBudgetExceededError.classify()
    if status_code == 429 and error_code == "insufficient_quota":
        return agent_llm_budget_exceeded()
    if is_auth_status:
        if route_is_direct:
            return agent_llm_provider_auth_failed()
        return _managed_unclassified(status_code, body)
    if status_code == 429:
        # The gateway types throttling_error only for a provider rate limit on
        # the workspace's own credentials. Other managed 429s stay platform's.
        return agent_llm_rate_limited(
            user_owned=route_is_direct or error_type == "throttling_error"
        )
    if route_is_direct:
        return agent_llm_provider_rejected_request(
            status_code=status_code,
            model=model,
            error_type=_safe_error_token(error_type),
            error_code=_safe_error_token(error_code),
            retryable=status_code in {408, 504},
        )
    if status_code in {408, 504}:
        return agent_executor_timed_out()
    if error_type == "tracecat_llm_provider_unavailable" and status_code >= 500:
        return agent_llm_provider_unavailable(status_code=status_code)
    if error_type == "tracecat_llm_deployment_unavailable" and status_code >= 500:
        return agent_llm_gateway_unavailable(status_code=status_code)
    if status_code >= 500:
        return _managed_unclassified(status_code, body)
    return agent_llm_provider_rejected_request(
        status_code=status_code,
        model=model,
        error_type=_safe_error_token(error_type),
        error_code=_safe_error_token(error_code),
    )


class _UpstreamRateLimited(Exception):
    """Internal retry signal for a throttled upstream response."""

    def __init__(self, retry_after: str | None) -> None:
        super().__init__("LLM upstream rate limited")
        self.retry_after = retry_after


class _UpstreamConnectionDropped(Exception):
    """Internal retry signal for a managed connection lost before response headers."""

    def __init__(self, error: httpx.TransportError) -> None:
        super().__init__("LLM upstream connection dropped before response headers")
        self.error = error


def _parse_retry_after(value: str | None) -> float | None:
    """Capped numeric ``Retry-After`` seconds; None for http-dates or junk."""
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, _RATE_LIMIT_MAX_DELAY_SECONDS)


def _rate_limit_wait(retry_state: RetryCallState) -> float:
    """Honor upstream ``Retry-After``, else jittered exponential backoff."""
    outcome = retry_state.outcome
    error = outcome.exception() if outcome is not None else None
    if isinstance(error, _UpstreamConnectionDropped):
        return 0.0
    if isinstance(error, _UpstreamRateLimited):
        retry_after = _parse_retry_after(error.retry_after)
        if retry_after is not None:
            return retry_after
    return wait_exponential_jitter(
        initial=_RATE_LIMIT_BASE_DELAY_SECONDS,
        max=_RATE_LIMIT_MAX_DELAY_SECONDS,
        jitter=_RATE_LIMIT_BASE_DELAY_SECONDS / 2,
    )(retry_state)


def _transport_error_classification(
    error: httpx.TransportError,
    *,
    route_is_direct: bool,
) -> RuntimeErrorClassification:
    if isinstance(error, httpx.ReadTimeout):
        return agent_llm_read_timeout(error, user_owned=route_is_direct)
    if route_is_direct:
        return user_agent_execution_failed(error, retryable=True)
    if isinstance(error, httpx.ConnectError | httpx.ConnectTimeout):
        return agent_llm_gateway_unreachable(error)
    if isinstance(error, httpx.TimeoutException):
        return agent_executor_timed_out(error)
    return agent_executor_unclassified(error)


def _is_managed_stream_interruption(error: Exception, *, route_is_direct: bool) -> bool:
    """Whether a managed gateway connection dropped mid-body."""
    return not route_is_direct and isinstance(
        error, httpx.RemoteProtocolError | httpx.ReadError
    )


def _is_recoverable_stream_drop(
    error: Exception,
    *,
    route_is_direct: bool,
    rewriter: ToolUseStreamRewriter | None,
) -> bool:
    """Whether a managed stream broke in a way a fresh model call can recover.

    Either the gateway connection dropped mid-body, or the gateway reported that
    the provider dropped the stream (a typed ``provider_unavailable`` SSE error).
    A drop after a completed tool call is not recovered: the CLI would keep and
    run that call without ever seeing ``message_stop``, which stalls the
    approval flow for gated tools.
    """
    if rewriter is None or rewriter.completed_tool_use:
        return False
    if _is_managed_stream_interruption(error, route_is_direct=route_is_direct):
        return True
    return (
        not route_is_direct
        and isinstance(error, _UpstreamStreamError)
        and error.error_type == _PROVIDER_UNAVAILABLE_ERROR_TYPE
    )


def _stream_transport_error_classification(
    error: httpx.TransportError,
    *,
    route_is_direct: bool,
) -> RuntimeErrorClassification:
    """Classify a transport failure after response headers reached the runtime."""
    if _is_managed_stream_interruption(error, route_is_direct=route_is_direct):
        return agent_llm_stream_interrupted(error)
    return _transport_error_classification(error, route_is_direct=route_is_direct)


def _transport_proxy_error(
    error: httpx.TransportError,
    *,
    route_is_direct: bool,
    fallback_message: str,
    diagnostic: LLMErrorDiagnostics | None,
) -> LLMProxyError:
    """Build the terminal proxy error for one upstream transport failure.

    Read timeouts carry their own source-owned message; every other transport
    failure surfaces the caller's site-specific text.

    Args:
        error: Transport failure raised while talking to the upstream.
        route_is_direct: Whether the request bypassed the managed gateway.
        fallback_message: Message to surface for non-read-timeout failures.
        diagnostic: Safe route context for the selected request route.

    Returns:
        Terminal proxy error with message, classification, and diagnostic.
    """
    classification = _transport_error_classification(
        error, route_is_direct=route_is_direct
    )
    return LLMProxyError(
        message=(
            classification.message
            if isinstance(error, httpx.ReadTimeout)
            else fallback_message
        ),
        classification=classification,
        diagnostic=diagnostic,
    )


@dataclass(frozen=True, slots=True)
class LLMForwardRequest:
    """Prepared upstream request after route-specific handling.

    Attributes:
        url: Full upstream URL for the selected route.
        headers: Headers to send upstream.
        body: Request body to send upstream.
    """

    url: str
    headers: dict[str, str]
    body: bytes


def _json_body_and_headers(
    data: dict[str, Any], headers: dict[str, str]
) -> tuple[bytes, dict[str, str]]:
    """Serialize ``data`` as the body, with a ``Content-Length`` that matches it."""
    body = orjson.dumps(data)
    headers = {
        key: value for key, value in headers.items() if key.lower() != "content-length"
    }
    headers["Content-Length"] = str(len(body))
    return body, headers


@dataclass(frozen=True, slots=True)
class LLMRoute:
    """One upstream target the proxy can forward a request to.

    The executor builds logical routes from agent configs, materializes direct
    routes with credentials before proxy startup, then the socket proxy selects
    a route and asks it to prepare the outbound request.

    Attributes:
        base_url: Host root for the upstream. Direct routes are normalized to
            remove a trailing OpenAI version segment such as `/v1`.
        model_provider: Provider behind the route.
        upstream_model_name: Optional provider-facing model name to send
            upstream when the local route key is synthetic.
        mode: `managed` preserves managed gateway auth; `direct` applies
            passthrough auth behavior.
        catalog_id: Optional provider catalog row used to resolve direct
            route credentials.
        preset_id: Preset whose bound provider key a direct route uses.
        authorization: Optional materialized Authorization header value. Hidden
            from repr so credentials are not logged through dataclass rendering.
        local_provider_cleanup: Whether this route can safely apply
            provider-specific body cleanup before forwarding. Shared managed
            routes defer that cleanup to the gateway, which selects the
            request's provider from the signed token.
    """

    base_url: str
    model_provider: str
    upstream_model_name: str | None = None
    mode: Literal["managed", "direct"] = "direct"
    catalog_id: uuid.UUID | None = None
    preset_id: uuid.UUID | None = None
    credential_id: uuid.UUID | None = None
    authorization: str | None = field(default=None, repr=False)
    local_provider_cleanup: bool = True

    @property
    def error_diagnostics(self) -> LLMErrorDiagnostics:
        """Return safe configuration context for this selected request route."""
        return LLMErrorDiagnostics(
            route=self.mode,
            provider_configuration=provider_configuration_for(self.model_provider),
        )

    @property
    def is_direct(self) -> bool:
        """Return whether this route bypasses the managed gateway.

        Returns:
            True when the route forwards directly to a provider endpoint.
        """
        return self.mode == "direct"

    async def resolve_upstream(
        self, session: AsyncSession, *, role: Role
    ) -> GatewayProviderRuntimeConfig | None:
        """Resolve this direct route's provider key and endpoint together.

        Resolves as the managed gateway does: without a catalog row, never the
        organization's credentials. A bound key never falls back.

        Returns:
            None for a managed route or a provider without a gateway endpoint.

        Raises:
            AgentProviderCredentialsNotFoundError: The credentials do not resolve.
            AgentSandboxValidationError: The model is not available to the
                workspace.
        """
        if not self.is_direct:
            return None
        provider = self.model_provider or CUSTOM_MODEL_PROVIDER_SLUG
        try:
            resolved = await resolution.resolve_provider_credentials(
                session,
                role=role,
                provider=provider,
                preset_id=self.preset_id,
                catalog_id=self.catalog_id,
                checks=CredentialChecks(),
            )
        except TracecatAuthorizationError as exc:
            raise AgentSandboxValidationError(
                f"Model provider {provider} is not available for this workspace."
            ) from exc
        runtime = resolve_gateway_provider_config(provider, resolved.values)
        if runtime is None or resolved.key_id is None:
            return runtime
        return replace(runtime, credential_id=resolved.key_id)

    def forward_url(self, path: str) -> str:
        """Build the upstream URL for a sandbox request path.

        Args:
            path: Request path emitted by the sandbox SDK.

        Returns:
            Full upstream URL for this route.
        """
        return f"{self.base_url}{path}"

    def forward_headers(self, headers: dict[str, str]) -> dict[str, str]:
        """Build outbound headers for this route.

        Managed routes preserve the sandbox's managed gateway Authorization
        header. Direct routes remove that managed token; materialized direct
        routes add their resolved provider Authorization header.

        Args:
            headers: Parsed inbound request headers from the sandbox.

        Returns:
            Headers to forward upstream.
        """
        excluded_headers = {"host", "connection", "transfer-encoding"}
        if self.is_direct:
            excluded_headers.add("authorization")
        forwarded = {
            key: value
            for key, value in headers.items()
            if key.lower() not in excluded_headers
        }
        if self._applies_provider_cleanup:
            forwarded = _drop_anthropic_beta_header(forwarded)
        return forwarded

    def forward_body_and_headers(
        self,
        *,
        body: bytes,
        data: dict[str, Any] | None,
        headers: dict[str, str],
        reasoning: ReasoningLevel | None = None,
    ) -> tuple[bytes, dict[str, str]]:
        """Build outbound body and headers for this route.

        Direct routes know the destination provider locally, so they can remove
        fields that only Anthropic accepts before forwarding to non-Anthropic
        providers. Managed routes only do this when the route represents a
        single known provider; synthetic gateway routes defer provider cleanup to
        LiteLLM.

        Args:
            body: Raw inbound request body.
            data: Parsed JSON body, if the request body was a JSON object.
            headers: Current outbound headers.
            reasoning: Reasoning of the agent sending this Messages request, if
                known.

        Returns:
            Body bytes and headers to forward upstream.
        """
        if data is None:
            return body, headers

        forward_data = self._forward_data(data, reasoning)
        if forward_data is None:
            return body, headers
        return _json_body_and_headers(forward_data, headers)

    @property
    def _applies_provider_cleanup(self) -> bool:
        """Whether this route rewrites requests down to the whitelisted surface."""
        return self.local_provider_cleanup and self.model_provider != "anthropic"

    def _target_model_name(self, data: dict[str, Any]) -> str:
        """Return the unprefixed model name this direct route sends upstream."""
        if self.upstream_model_name:
            return self.upstream_model_name
        raw_model = data.get("model")
        return (
            strip_provider_model_prefix(raw_model, self.model_provider)
            if isinstance(raw_model, str)
            else ""
        )

    def _forward_data(
        self, data: dict[str, Any], reasoning: ReasoningLevel | None
    ) -> dict[str, Any] | None:
        """Return rewritten request JSON, or None when the original can pass through."""
        # Each branch returns a copy.
        if reasoning is not None:
            forward_data = (
                with_reasoning_level(
                    data,
                    reasoning,
                    provider=self.model_provider,
                    model=self._target_model_name(data),
                )
                if self.is_direct
                else with_gateway_reasoning_level(data, reasoning)
            )
        else:
            forward_data = dict(data)
        if self.upstream_model_name is not None:
            forward_data["model"] = self.upstream_model_name
        if self._applies_provider_cleanup:
            for field_name in _ANTHROPIC_ONLY_FIELDS:
                forward_data.pop(field_name, None)
            keep_only_output_config_effort(forward_data)
        return forward_data if forward_data != data else None

    def prepare_forward_request(
        self,
        *,
        path: str,
        headers: dict[str, str],
        body: bytes,
        data: dict[str, Any] | None,
        reasoning: ReasoningLevel | None = None,
    ) -> LLMForwardRequest:
        """Prepare a sandbox request for this route's upstream.

        The proxy's job is to pick the route. The route's job is to shape the
        outbound URL, headers, auth, and provider-specific request body.

        Args:
            path: Request path emitted by the sandbox SDK.
            headers: Parsed inbound request headers from the sandbox.
            body: Raw inbound request body.
            data: Parsed JSON body, if the request body was a JSON object.
            reasoning: Reasoning of the agent sending this Messages request, if
                known.

        Returns:
            Prepared request for the upstream HTTP client.
        """
        body, headers = self.forward_body_and_headers(
            body=body,
            data=data,
            headers=headers,
            reasoning=reasoning,
        )
        headers = self.forward_headers(headers)
        if self.is_direct and self.authorization:
            headers["Authorization"] = self.authorization
        return LLMForwardRequest(
            url=self.forward_url(path),
            headers=headers,
            body=body,
        )


@dataclass(frozen=True, slots=True)
class LLMRoutingPlan:
    """Choose managed-gateway or direct-passthrough transport for each request.

    The proxy does not know whether a model belongs to a root agent or a
    subagent. ``build_llm_routing_plan`` converts agent configs into this
    table before the sandbox starts.

    Managed requests go through LiteLLM, where the signed token supplies the
    provider, model, and credential configuration. Passthrough requests go
    directly to their configured endpoint. The destination is chosen before
    sending the request; a failed direct request is not retried through LiteLLM.

    Attributes:
        managed_route: Shared LiteLLM destination for non-passthrough requests.
            Model selection happens in the gateway.
        direct_routes: Direct passthrough routes keyed by exact request model.
    """

    managed_route: LLMRoute
    direct_routes: dict[str, LLMRoute]
    max_input_tokens_by_model: dict[str, int] = field(default_factory=dict)
    """Context window of each agent's model, keyed by exact request model."""
    reasoning_by_model: dict[str, ReasoningLevel] = field(default_factory=dict)
    """Reasoning of each agent, keyed by exact request model."""

    def __post_init__(self) -> None:
        # Direct routes are stored in catalog-friendly OpenAI-compatible form
        # (`.../v1`) but forwarded against SDK-emitted paths (`/v1/messages`).
        # Normalize them once when the plan is built so request forwarding does
        # not need to care about URL shape.
        object.__setattr__(
            self,
            "direct_routes",
            {
                model_key: _normalize_direct_route(route)
                for model_key, route in self.direct_routes.items()
            },
        )

    def _lookup_by_model[T](
        self, mapping: dict[str, T], request_model: object
    ) -> T | None:
        return mapping.get(request_model) if isinstance(request_model, str) else None

    def max_input_tokens_for(self, request_model: object) -> int | None:
        """Return the context window of the agent that sends ``request_model``."""
        return self._lookup_by_model(self.max_input_tokens_by_model, request_model)

    def reasoning_for(self, request_model: object) -> ReasoningLevel | None:
        """Return the reasoning of the agent that sends ``request_model``."""
        return self._lookup_by_model(self.reasoning_by_model, request_model)

    def resolve(self, request_model: object) -> LLMRoute:
        """Return the route for one request model.

        Args:
            request_model: Raw model value from the request body, if present.

        Returns:
            Route for request forwarding.
        """
        if isinstance(request_model, str) and (
            route := self.direct_routes.get(request_model)
        ):
            return route
        return self.managed_route

    def error_diagnostics(
        self, request_model: object, headers: dict[str, str]
    ) -> LLMErrorDiagnostics:
        """Derive provider context using the gateway's token selection rules."""
        route = self.resolve(request_model)
        if route.is_direct:
            return route.error_diagnostics
        authorization = next(
            (value for key, value in headers.items() if key.lower() == "authorization"),
            "",
        )
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer":
            return LLMErrorDiagnostics(route="managed")
        try:
            claims = verify_llm_token(token)
        except ValueError:
            # Optional diagnostics must not replace the gateway's auth error.
            return LLMErrorDiagnostics(route="managed")
        selected = (
            claims.routes.get(request_model) if isinstance(request_model, str) else None
        )
        provider = selected.provider if selected else claims.provider
        return LLMErrorDiagnostics(
            route="managed", provider_configuration=provider_configuration_for(provider)
        )


def _normalize_passthrough_base_url(base_url: str) -> str:
    trimmed = base_url.rstrip("/")
    return _PASSTHROUGH_VERSION_SUFFIX_RE.sub("", trimmed)


def _normalize_direct_route(route: LLMRoute) -> LLMRoute:
    """Normalize direct passthrough routes to host roots.

    Stored provider URLs use OpenAI-compatible `/v1` form for catalog
    discovery. Runtime SDK requests already include `/v1/...` paths, so direct
    passthrough routes must strip the trailing version segment.

    Args:
        route: Direct route to normalize.

    Returns:
        Equivalent direct route with a normalized `base_url`.
    """
    return replace(
        route,
        base_url=_normalize_passthrough_base_url(route.base_url),
        mode="direct",
    )


def build_llm_routing_plan(
    config: SandboxAgentConfig,
    subagents: Sequence[SandboxSubagentConfig] = (),
) -> LLMRoutingPlan:
    """Build the socket proxy routing table from each agent's model config.

    Each agent's passthrough setting determines its transport. Managed
    requests use the shared LiteLLM gateway, which selects the model and
    provider from the signed token. Passthrough requests use an exact-model
    route with their own endpoint, credentials, and upstream model name.
    Root and subagent requests follow the same rules.

    Args:
        config: Root agent model config.
        subagents: Subagents that share the root agent's proxy.

    Returns:
        Routing plan for the host-side LLM socket proxy.

    Raises:
        AgentPreparationError: If a passthrough agent has no resolved base URL.
    """
    # Keep all root/subagent semantics on the caller side. The proxy only
    # receives model-key routes and does not know which agent emitted them.
    max_input_tokens_by_model, reasoning_by_model = _per_model_agent_facts(
        config, subagents
    )
    return LLMRoutingPlan(
        managed_route=LLMRoute(
            base_url=app_config.TRACECAT__LITELLM_BASE_URL.rstrip("/"),
            model_provider=config.model_provider,
            mode="managed",
            # Managed subagent requests use synthetic LiteLLM route keys, so
            # the proxy should let LiteLLM do provider-specific body cleanup.
            local_provider_cleanup=not subagents,
        ),
        direct_routes=_direct_passthrough_routes(config, subagents),
        max_input_tokens_by_model=max_input_tokens_by_model,
        reasoning_by_model=reasoning_by_model,
    )


def _per_model_agent_facts(
    config: SandboxAgentConfig,
    subagents: Sequence[SandboxSubagentConfig],
) -> tuple[dict[str, int], dict[str, ReasoningLevel]]:
    """Key each agent's context window and reasoning by the model string its requests send.

    Agents sharing a request model share a route: the window keeps the smallest limit,
    and conflicting reasoning levels leave thinking fields as the runtime sent them.
    """
    agents = [(get_agent_request_model(config), config)] + [
        (get_subagent_request_model(subagent), subagent.config)
        for subagent in subagents
    ]
    windows: dict[str, int] = {}
    levels: dict[str, set[ReasoningLevel]] = {}
    reasoning: dict[str, ReasoningLevel] = {}
    for request_model, agent_config in agents:
        if (max_input_tokens := agent_config.max_input_tokens) is not None:
            windows[request_model] = min(
                windows.get(request_model, max_input_tokens), max_input_tokens
            )
        levels.setdefault(request_model, set()).add(agent_config.reasoning_effort)
    for request_model, model_levels in levels.items():
        if len(model_levels) == 1:
            reasoning[request_model] = next(iter(model_levels))
    return windows, reasoning


def _direct_passthrough_routes(
    config: SandboxAgentConfig,
    subagents: Sequence[SandboxSubagentConfig],
) -> dict[str, LLMRoute]:
    """Build direct passthrough routes from each agent's own model config.

    Each entry is keyed by the exact model string the runtime will send in
    the request body. The proxy can then make a local routing decision
    without needing to know which agent produced the request.

    A single execution can include a passthrough root agent and multiple
    passthrough subagents. Passthrough requests go straight to their
    provider endpoint instead of through managed LiteLLM, so the shared
    proxy needs one direct route per exact runtime model key rather than
    one global passthrough destination. Agents without passthrough need no
    entry here; their requests use the managed route.

    Returns:
        Direct passthrough routes keyed by request model.
    """
    routes: dict[str, LLMRoute] = {}
    if config.passthrough:
        routes[get_agent_request_model(config)] = _direct_passthrough_route(
            config.base_url,
            model_provider=config.model_provider,
            catalog_id=config.catalog_id,
            preset_id=config.preset_id,
        )

    for subagent in subagents:
        subagent_config = subagent.config
        if not subagent_config.passthrough:
            continue
        # Subagents usually send a synthetic scoped model key. If that subagent
        # is passthrough, the scoped key should direct-route to its own gateway.
        routes[get_subagent_request_model(subagent)] = _direct_passthrough_route(
            subagent_config.base_url,
            model_provider=subagent_config.model_provider,
            catalog_id=subagent_config.catalog_id,
            preset_id=subagent_config.preset_id,
            upstream_model_name=subagent_config.model_name,
        )
    return routes


def _direct_passthrough_route(
    base_url: str | None,
    *,
    model_provider: str,
    catalog_id: uuid.UUID | None,
    preset_id: uuid.UUID | None,
    upstream_model_name: str | None = None,
) -> LLMRoute:
    """Create one direct passthrough route.

    Args:
        base_url: Resolved provider base URL.
        model_provider: Provider behind the direct route.
        catalog_id: Optional provider catalog row for credentials.
        preset_id: Preset whose bound provider key the route uses.
        upstream_model_name: Optional model name to send to the upstream.

    Returns:
        Direct route for the model config.

    Raises:
        AgentPreparationError: If passthrough is enabled without a
            resolved base URL.
    """
    if base_url is None:
        raise AgentPreparationError(
            "Model provider passthrough requires a resolved base_url."
        )
    return LLMRoute(
        base_url=base_url,
        model_provider=model_provider,
        catalog_id=catalog_id,
        preset_id=preset_id,
        upstream_model_name=upstream_model_name,
    )


async def _rewrite_json_body(
    chunks: AsyncIterable[bytes],
) -> AsyncIterable[bytes]:
    """Buffer a JSON response up to ``MAX_BODY_SIZE`` and rewrite it.

    Larger bodies are passed through untouched: everything buffered so far is
    flushed and the remaining chunks stream as they arrive.
    """
    body = bytearray()
    iterator = aiter(chunks)
    async for chunk in iterator:
        body.extend(chunk)
        if len(body) > MAX_BODY_SIZE:
            yield bytes(body)
            async for rest in iterator:
                yield rest
            return
    yield sanitize_messages_response_body(bytes(body))


_STREAM_ERROR_STATUS_CODES = {
    AgentBudgetExceededError.wire_type: AgentBudgetExceededError.status_code,
    "insufficient_quota": 429,
    AgentModelUnpricedError.wire_type: AgentModelUnpricedError.status_code,
    "rate_limit_error": 429,
    "throttling_error": 429,
    "tracecat_llm_deployment_unavailable": 503,
    "tracecat_llm_provider_unavailable": 502,
}


class _UpstreamStreamError(Exception):
    """A typed upstream SSE ``error`` event, held back from the client.

    ``event`` is the raw SSE event. The proxy forwards it only when the stream
    is not recovered.
    """

    def __init__(
        self, error: dict[str, Any], *, status_code: int, event: bytes
    ) -> None:
        super().__init__(str(error.get("message", "")))
        self.status_code = status_code
        self.error_type = str(error.get("type"))
        self.body = orjson.dumps({"type": "error", "error": error})
        self.event = event


def _sse_rewriter(*, rewrite_read: bool = True) -> ToolUseStreamRewriter:
    """Build the stream rewriter that holds back typed upstream error events."""
    return ToolUseStreamRewriter(
        rewrite_read=rewrite_read,
        held_error_types=frozenset(_STREAM_ERROR_STATUS_CODES),
    )


async def _rewrite_sse_stream(
    chunks: AsyncIterable[bytes],
    rewriter: ToolUseStreamRewriter,
) -> AsyncIterable[bytes]:
    async for chunk in chunks:
        if out := rewriter.feed(chunk):
            yield out
        held = rewriter.held_error
        if held is not None and (event := rewriter.held_error_event) is not None:
            raise _UpstreamStreamError(
                held,
                status_code=_STREAM_ERROR_STATUS_CODES[str(held.get("type"))],
                event=event,
            )
    if out := rewriter.flush():
        yield out


def _load_fields() -> dict[str, int]:
    snapshot = _proxy_load_tracker.snapshot()
    return {
        "active_proxy_connections": snapshot.active_connections,
        "active_proxy_requests": snapshot.active_requests,
        "proxy_peak_active_connections": snapshot.peak_active_connections,
        "proxy_peak_active_requests": snapshot.peak_active_requests,
    }


def _get_or_create_trace_request_id(headers: dict[str, str]) -> str:
    """Return a safe incoming trace ID header or generate a new one."""
    for key, value in headers.items():
        if (
            key.lower() == _TRACE_REQUEST_ID_HEADER
            and _SAFE_TRACE_REQUEST_ID_RE.fullmatch(value)
        ):
            return value
    return str(uuid4())


def _with_trace_request_id(
    headers: dict[str, str], trace_request_id: str
) -> dict[str, str]:
    """Return upstream headers carrying exactly one trace ID header."""
    forwarded = {
        key: value
        for key, value in headers.items()
        if key.lower() != _TRACE_REQUEST_ID_HEADER
    }
    forwarded["X-Request-ID"] = trace_request_id
    return forwarded


@dataclass(slots=True)
class _UpstreamTrace:
    """What one upstream response relayed, recorded on its client span.

    Spans carry status codes, exception type names, the route mode, the trace
    request ID, byte and chunk counts, and stream timings and progress: never
    credentials, URLs, headers, bodies, or exception messages.
    """

    span: Span
    chunks: int = 0
    size: int = 0

    def response(self, status_code: int) -> None:
        """Record the upstream status; 4xx and 5xx fail the span."""
        self.span.set_attribute("http.response.status_code", status_code)
        if status_code >= 400:
            self.span.set_status(StatusCode.ERROR)
            self.span.set_attribute("error.type", str(status_code))

    def observe(self, chunk: bytes) -> None:
        """Count a chunk relayed to the runtime and mark the first one."""
        if not chunk:
            return
        if not self.chunks:
            self.span.add_event(_FIRST_BYTE_EVENT)
        self.chunks += 1
        self.size += len(chunk)

    def first_chunk(self, ttft_ms: float) -> None:
        """Record the time to the first streamed chunk, as logged in ``ttft_ms``.

        The first chunk can be stream metadata such as ``message_start`` rather
        than a token. Like the log line, it counts from when the proxy received
        the request, so it includes earlier attempts and their backoff.
        """
        self.span.set_attribute("tracecat.agent.llm_proxy.response.ttft_ms", ttft_ms)

    def stream_ended(self, progress: _StreamProgress) -> None:
        """Record how long the stream ran and how far it got.

        Like the log line, the duration counts from when the proxy received the
        request, so it includes earlier attempts and their backoff. SSE event
        counts and ``message_stop`` are known only for ``/v1/messages`` streams,
        which pass through the tool-use rewriter.
        """
        attributes = {
            "tracecat.agent.llm_proxy.response.stream_duration_ms": progress[
                "stream_duration_ms"
            ],
            "tracecat.agent.llm_proxy.response.sse_events": progress["sse_events"],
            "tracecat.agent.llm_proxy.response.saw_message_stop": progress[
                "saw_message_stop"
            ],
        }
        # OTel drops None attribute values with a warning.
        self.span.set_attributes(
            {key: value for key, value in attributes.items() if value is not None}
        )

    def fail(self, exc: Exception) -> None:
        """Fail the span with the exception's type name, never its message."""
        if isinstance(exc, _UpstreamRateLimited):
            # The 429 status is already recorded.
            return
        if isinstance(exc, _UpstreamConnectionDropped):
            exc = exc.error
        self.span.set_status(StatusCode.ERROR)
        self.span.set_attribute("error.type", type(exc).__name__)


@contextmanager
def _upstream_span(
    *,
    method: str,
    route_path: str,
    route_is_direct: bool,
    trace_request_id: str,
    attempt: int,
) -> Iterator[_UpstreamTrace]:
    """Hold a client span over one upstream attempt until its response is relayed.

    The span is a child of the context the proxy was started in, so it joins
    the agent run's trace. A cancellation is not recorded as its error.
    """
    tracing = get_platform_tracing()
    if tracing is None:
        yield _UpstreamTrace(INVALID_SPAN)
        return
    with tracing.tracer(_TRACER_NAME).start_as_current_span(
        _UPSTREAM_SPAN_NAME,
        kind=SpanKind.CLIENT,
        attributes={
            "http.request.method": method,
            "http.route": route_path,
            "tracecat.agent.llm_proxy.route": "direct"
            if route_is_direct
            else "managed",
            "tracecat.agent.llm_proxy.trace_request_id": trace_request_id,
            "tracecat.agent.llm_proxy.attempt": attempt,
        },
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        upstream = _UpstreamTrace(span)
        try:
            yield upstream
        except Exception as exc:
            upstream.fail(exc)
            raise
        finally:
            span.set_attributes(
                {
                    "http.response.body.size": upstream.size,
                    "tracecat.agent.llm_proxy.response.chunks": upstream.chunks,
                }
            )


def _is_non_critical_request(method: str | None, route_path: str) -> bool:
    return route_path in _NON_CRITICAL_PATHS or (
        method == "GET" and route_path in _GET_PATH_ALLOWLIST
    )


@cache
def _upstream_ssl_context() -> ssl.SSLContext:
    """Load the CA bundle once per process instead of per client per proxy start.

    Same settings as HTTPX's default ``verify=True``, including the
    ``SSL_CERT_FILE``/``SSL_CERT_DIR`` overrides. Both upstream clients stay on
    HTTP/1.1, so HTTPcore's per-connection ALPN setting is identical for every
    connection sharing this context.
    """
    return httpx.create_ssl_context(verify=True, trust_env=True)


_ALLOWED_SHARED_CLIENT_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "connection",
        "user-agent",
    }
)


class _RejectAllCookiesPolicy(http.cookiejar.DefaultCookiePolicy):
    """Cookie policy that refuses to store or return any cookie."""

    def set_ok(
        self,
        cookie: http.cookiejar.Cookie,
        request: urllib.request.Request,
    ) -> bool:
        return False

    def return_ok(
        self,
        cookie: http.cookiejar.Cookie,
        request: urllib.request.Request,
    ) -> bool:
        return False

    def domain_return_ok(
        self,
        domain: str,
        request: urllib.request.Request,
    ) -> bool:
        return False

    def path_return_ok(
        self,
        path: str,
        request: urllib.request.Request,
    ) -> bool:
        return False


class _DisabledCookieJar(http.cookiejar.CookieJar):
    """Stateless cookie jar that never persists or attaches cookies.

    HTTPX extracts ``Set-Cookie`` headers into ``client.cookies`` on every
    response. Sharing a default jar across requests or tenants would replay one
    slice's cookies onto another slice's requests.
    """

    def __init__(self) -> None:
        super().__init__(policy=_RejectAllCookiesPolicy())

    def extract_cookies(self, response: Any, request: Any) -> None:
        return

    def add_cookie_header(self, request: Any) -> None:
        return

    def set_cookie(self, cookie: http.cookiejar.Cookie) -> None:
        return


def create_disabled_cookie_jar() -> http.cookiejar.CookieJar:
    """Return a stateless cookie jar suitable for shared LLM proxy clients."""
    return _DisabledCookieJar()


def _upstream_timeout() -> httpx.Timeout:
    """Return the upstream timeout configuration for LLM proxy HTTP clients."""
    return httpx.Timeout(
        connect=app_config.TRACECAT__LLM_GATEWAY_CONNECT_TIMEOUT_SECONDS,
        read=app_config.TRACECAT__LLM_PROXY_READ_TIMEOUT,
        write=app_config.TRACECAT__LLM_GATEWAY_WRITE_TIMEOUT_SECONDS,
        pool=app_config.TRACECAT__LLM_GATEWAY_POOL_TIMEOUT_SECONDS,
    )


def _managed_limits() -> httpx.Limits:
    """Return the default managed gateway connection pool limits."""
    return httpx.Limits(
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=_MANAGED_KEEPALIVE_EXPIRY_SECONDS,
    )


def create_managed_llm_http_client(
    *,
    limits: httpx.Limits | None = None,
    timeout: httpx.Timeout | None = None,
) -> httpx.AsyncClient:
    """Build a stateless HTTP client for managed LLM gateway traffic.

    Safe to share across concurrent ``LLMSocketProxy`` instances and tenants:
    cookies are disabled, redirects are not followed, and no client-level auth
    or extra default headers are set.
    """
    return httpx.AsyncClient(
        timeout=timeout or _upstream_timeout(),
        limits=limits or _managed_limits(),
        verify=_upstream_ssl_context(),
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    )


def create_direct_llm_http_client(
    *,
    limits: httpx.Limits | None = None,
    timeout: httpx.Timeout | None = None,
) -> httpx.AsyncClient:
    """Build a stateless outbound-guarded HTTP client for direct LLM routes.

    Uses ``create_outbound_http_client`` with the process TLS context, no
    origin binding, ``trust_env=False``, and a disabled cookie jar. Direct
    routes carry credentials per request and use no per-route proxy or TLS
    overrides, so one pool can safely be shared across tenants in a pod.

    When ``TRACECAT__TUNNEL_PROXY_URL`` is configured, injecting callers must
    fall back to per-proxy owned clients (omit ``direct_client``) rather than
    sharing one direct client across tenants.

    Raises:
        RuntimeError: If ``TRACECAT__TUNNEL_PROXY_URL`` is set in the process
            environment, since a workspace tunnel proxy must never be shared
            across tenants.
    """
    if tunnel_proxy_url() is not None:
        raise RuntimeError(
            "Shared direct LLM HTTP client cannot be created while "
            "TRACECAT__TUNNEL_PROXY_URL is set"
        )
    resolved_timeout = timeout or _upstream_timeout()
    if limits is not None:
        return create_outbound_http_client(
            timeout=resolved_timeout,
            verify=_upstream_ssl_context(),
            cookies=create_disabled_cookie_jar(),
            follow_redirects=False,
            limits=limits,
        )
    return create_outbound_http_client(
        timeout=resolved_timeout,
        verify=_upstream_ssl_context(),
        cookies=create_disabled_cookie_jar(),
        follow_redirects=False,
    )


def _assert_verified_ssl_context(ssl_context: object) -> None:
    """Require an SSLContext that verifies peer certificates and hostnames."""
    if (
        not isinstance(ssl_context, ssl.SSLContext)
        or ssl_context.verify_mode != ssl.CERT_REQUIRED
        or not ssl_context.check_hostname
    ):
        raise ValueError(
            "Shared LLM HTTP client must enforce TLS certificate and "
            "hostname verification"
        )


def _validate_managed_transport(transport: httpx.AsyncBaseTransport) -> None:
    """Verify one managed-client transport (primary or mount) enforces TLS."""
    if not isinstance(transport, httpx.AsyncHTTPTransport):
        raise ValueError(
            "Shared managed LLM HTTP client must use httpx.AsyncHTTPTransport "
            "(use create_managed_llm_http_client)"
        )
    pool = transport._pool
    if not isinstance(pool, httpcore.AsyncConnectionPool):
        raise ValueError(
            "Shared LLM HTTP client must use a verified AsyncConnectionPool"
        )
    _assert_verified_ssl_context(pool._ssl_context)
    if (
        isinstance(pool, httpcore.AsyncHTTPProxy)
        and pool._proxy_ssl_context is not None
    ):
        _assert_verified_ssl_context(pool._proxy_ssl_context)


def _validate_shared_client(client: httpx.AsyncClient, *, is_direct: bool) -> None:
    """Ensure an injected HTTP client cannot leak state across tenants or bypass egress checks."""
    if client.is_closed:
        raise ValueError("Shared LLM HTTP client is already closed")
    if client.auth is not None:
        raise ValueError("Shared LLM HTTP client must not configure client-level auth")
    if client.follow_redirects:
        raise ValueError("Shared LLM HTTP client must set follow_redirects=False")
    if client.params:
        raise ValueError(
            "Shared LLM HTTP client must not configure default query parameters"
        )
    if str(client.base_url):
        raise ValueError("Shared LLM HTTP client must not bind a base_url")
    extra_headers = sorted(
        {
            key.lower()
            for key in client.headers
            if key.lower() not in _ALLOWED_SHARED_CLIENT_HEADERS
        }
    )
    if extra_headers:
        raise ValueError(
            "Shared LLM HTTP client must not set extra default headers: "
            + ", ".join(extra_headers)
        )
    if not isinstance(client.cookies.jar, _DisabledCookieJar) or client.cookies:
        raise ValueError(
            "Shared LLM HTTP client must disable cookies "
            "(use create_managed_llm_http_client, create_direct_llm_http_client, "
            "or create_disabled_cookie_jar)"
        )
    transport = client._transport
    if is_direct:
        if client._mounts:
            raise ValueError(
                "Shared direct LLM HTTP client must not configure transport mounts"
            )
        if not isinstance(transport, OutboundHTTPTransport):
            raise ValueError(
                "Shared direct LLM HTTP client must use OutboundHTTPTransport "
                "(use create_direct_llm_http_client)"
            )
        if transport._origin is not None:
            raise ValueError("Shared direct LLM HTTP client must not bind origin_url")
        pool = transport._pool
        if not isinstance(pool, httpcore.AsyncConnectionPool):
            raise ValueError(
                "Shared LLM HTTP client must use a verified AsyncConnectionPool"
            )
        _assert_verified_ssl_context(pool._ssl_context)
        if isinstance(pool, httpcore.AsyncHTTPProxy) or not isinstance(
            pool._network_backend, OutboundNetworkBackend
        ):
            raise ValueError(
                "Shared direct LLM HTTP client must use OutboundNetworkBackend "
                "(tunnel-proxied transports cannot be shared across tenants)"
            )
        return

    _validate_managed_transport(transport)
    for mounted_transport in client._mounts.values():
        if mounted_transport is not None:
            _validate_managed_transport(mounted_transport)


class LLMSocketProxy:
    """Unix socket proxy that forwards HTTP traffic to the LLM gateway.

    Runs on the host side as part of the agent executor. The socket is
    mounted into the NSJail sandbox where the SandboxSocketBridge connects
    to it.
    """

    def __init__(
        self,
        socket_path: Path,
        routing_plan: LLMRoutingPlan,
        on_error: Callable[[LLMProxyError], None] | None = None,
        *,
        rewrite_tool_use: bool = True,
        backend: str | None = None,
        managed_client: httpx.AsyncClient | None = None,
        direct_client: httpx.AsyncClient | None = None,
        max_concurrent_requests: int | None = None,
        usage_recorder: LLMUsageRecorder | None = None,
        run_budget: RunBudget | None = None,
    ):
        """Initialize the LLM socket proxy.

        Args:
            socket_path: Path where the Unix socket will be created.
            routing_plan: Request routing plan. Direct passthrough routes should
                already have their route credentials materialized.
            on_error: Callback invoked when an error (e.g., auth failure) is detected.
            rewrite_tool_use: Whether to normalize Claude Code tool inputs in
                ``/v1/messages`` responses. Runtimes other than Claude Code
                should turn this off to receive upstream response bodies
                unchanged. Stream error detection runs either way.
            backend: ``backend`` label for proxy metrics, from
                ``tracecat.agent.metrics.backend_label``. Unset is labelled
                unknown.
            managed_client: Optional shared stateless HTTP client for managed
                gateway requests, built with ``create_managed_llm_http_client``.
                The caller retains ownership; ``stop()`` does not close it.
            direct_client: Optional shared stateless outbound-guarded HTTP client
                for direct passthrough requests, built with
                ``create_direct_llm_http_client``. The caller retains ownership;
                ``stop()`` does not close it.
            max_concurrent_requests: Optional opt-in cap on concurrent in-flight
                upstream requests for this proxy instance. Defaults to ``None``
                (unbounded) in all cases; callers sharing a pod-wide pool should
                size ``httpx.Limits`` on the shared clients and only set this
                when they want an explicit per-proxy HTTP 429 limit.
            usage_recorder: Records direct calls' token usage against the
                agent session. Unset records nothing; the gateway records
                managed calls.
        """
        if managed_client is not None:
            _validate_shared_client(managed_client, is_direct=False)
        if direct_client is not None:
            _validate_shared_client(direct_client, is_direct=True)
        if max_concurrent_requests is not None and max_concurrent_requests <= 0:
            raise ValueError("max_concurrent_requests must be a positive integer")
        self.socket_path = socket_path
        self.routing_plan = routing_plan
        self.rewrite_tool_use = rewrite_tool_use
        self.backend = backend or UNKNOWN_LABEL
        self._injected_managed_client = managed_client
        self._injected_direct_client = direct_client
        self._owns_client = managed_client is None
        self._owns_direct_client = direct_client is None
        self._max_concurrent_requests = max_concurrent_requests
        self._active_upstream_requests = 0
        self._server: asyncio.Server | None = None
        self._client: httpx.AsyncClient | None = None
        self._direct_client: httpx.AsyncClient | None = None
        self._connection_tasks: set[asyncio.Task[None]] = set()
        self._stopping = False
        self._on_error = on_error
        self._error_emitted = False  # Only call callback once
        # Consecutive mid-stream drops ended cleanly for runtime recovery.
        self._stream_recoveries = 0
        self._usage_recorder = usage_recorder
        self._run_budget = run_budget

    async def start(self) -> None:
        """Start the Unix socket server.

        Creates the socket file and begins accepting connections.
        The socket permissions are set to 0o600 for security.
        """
        if self._injected_managed_client is not None:
            _validate_shared_client(self._injected_managed_client, is_direct=False)
        if self._injected_direct_client is not None:
            _validate_shared_client(self._injected_direct_client, is_direct=True)

        # Ensure parent directory exists
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)

        # Remove existing socket file if present
        if self.socket_path.exists():
            self.socket_path.unlink()

        created_client = False
        if self._injected_managed_client is not None:
            self._client = self._injected_managed_client
            self._owns_client = False
        else:
            self._client = create_managed_llm_http_client()
            self._owns_client = True
            created_client = True

        if self._injected_direct_client is not None:
            self._direct_client = self._injected_direct_client
            self._owns_direct_client = False
        else:
            self._direct_client = None
            self._owns_direct_client = True

        self._stopping = False
        self._error_emitted = False
        self._stream_recoveries = 0
        self._active_upstream_requests = 0

        # Start Unix socket server
        try:
            self._server = await asyncio.start_unix_server(
                self._accept_connection,
                path=str(self.socket_path),
            )
            # Set socket permissions (owner only)
            os.chmod(self.socket_path, 0o600)
        except BaseException:
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()
                self._server = None
            if created_client and self._client is not None:
                await self._client.aclose()
            self._client = None
            self._direct_client = None
            raise

        logger.info(
            "LLM socket proxy started",
            socket_path=str(self.socket_path),
            **_load_fields(),
        )

    async def stop(self) -> None:
        """Stop the Unix socket server and clean up."""
        self._stopping = True
        if self._server:
            self._server.close()

        # Stop readers before closing their shared upstream client. Closing the
        # client first can turn normal teardown into a fatal transport error.
        tasks = tuple(self._connection_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        if self._server:
            await self._server.wait_closed()
            self._server = None

        if self._usage_recorder is not None:
            await self._usage_recorder.drain()

        if self._client is not None:
            if self._owns_client:
                await self._client.aclose()
            self._client = None
        if self._direct_client is not None:
            if self._owns_direct_client:
                await self._direct_client.aclose()
            self._direct_client = None

        # Remove socket file
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass

        logger.info("LLM socket proxy stopped")

    def _direct_client_for_request(self) -> httpx.AsyncClient:
        """Return the direct-route client, creating it on first use.

        Most runs only use the managed route, so they never build this client.
        Proxy-owned direct clients honor ``TRACECAT__TUNNEL_PROXY_URL`` when set.
        """
        if self._client is None:
            raise RuntimeError("LLM proxy client is not initialized")
        if self._direct_client is None:
            self._direct_client = create_outbound_http_client(
                timeout=self._client.timeout,
                verify=_upstream_ssl_context(),
                cookies=create_disabled_cookie_jar(),
                follow_redirects=False,
            )
            self._owns_direct_client = True
        return self._direct_client

    async def _iter_body_chunks(
        self,
        chunks: AsyncIterable[bytes] | list[bytes],
    ) -> AsyncIterable[bytes]:
        if isinstance(chunks, list):
            for chunk in chunks:
                yield chunk
            return
        async for chunk in chunks:
            yield chunk

    def _emit_error(
        self,
        message: str,
        classification: RuntimeErrorClassification,
        *,
        diagnostic: LLMErrorDiagnostics | None = None,
        error: Exception | None = None,
        context: ProxyFailureContext | None = None,
    ) -> None:
        """Emit error via callback (only once)."""
        self._emit_proxy_error(
            LLMProxyError(
                message=message,
                classification=classification,
                diagnostic=diagnostic,
            ),
            source_error=error,
            context=context,
        )

    def _emit_proxy_error(
        self,
        error: LLMProxyError,
        *,
        source_error: Exception | None = None,
        context: ProxyFailureContext | None = None,
    ) -> None:
        """Emit one terminal proxy error via callback (only once)."""
        if not self._stopping and not self._error_emitted:
            self._error_emitted = True
            if source_error is not None:
                classification = error.classification.model_copy(
                    update={"cause_type": type(source_error).__name__}
                )
                error = replace(error, classification=classification)
                if self._on_error:
                    error = replace(
                        error,
                        sentry_capture=capture_activity_failure(
                            source_error,
                            classification,
                            existing_capture=error.sentry_capture,
                            proxy_context=context,
                            diagnostics=(error.diagnostic,) if error.diagnostic else (),
                        ),
                    )
            logger.error("LLM proxy error", error=error.message, **_load_fields())
            if self._on_error:
                self._on_error(error)

    @staticmethod
    def _is_client_disconnect_error(exc: Exception) -> bool:
        """Return True for expected writer-close errors during teardown."""
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return True
        if isinstance(exc, RuntimeError):
            message = str(exc).lower()
            return "handler is closed" in message or "transport closed" in message
        return False

    def _accept_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        # Register synchronously so stop also owns handlers not yet scheduled.
        if self._stopping:
            writer.close()
            return
        task = asyncio.create_task(self._handle_connection(reader, writer))
        self._connection_tasks.add(task)

        def connection_done(task: asyncio.Task[None]) -> None:
            self._connection_tasks.discard(task)
            # A task canceled before its first step never reaches its finally.
            writer.close()

        task.add_done_callback(connection_done)

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle an incoming connection from the sandbox LLM bridge.

        Reads HTTP requests and forwards them to the selected backend, streaming
        responses back through the socket.
        """
        _proxy_load_tracker.begin_connection()

        try:
            # Parse the HTTP request
            request = await self._parse_http_request(reader)
            if not request:
                return

            # Forward to the selected backend and stream response back
            await self._forward_request(request, writer)

        except HTTPRequestError as exc:
            await self._write_error_response(
                writer,
                status_code=exc.status_code,
                detail=str(exc),
                request_counter=0,
                trace_request_id=str(uuid4()),
            )
        except asyncio.IncompleteReadError:
            logger.debug("Client disconnected during request")
        except ConnectionError:
            # Transport closed during shutdown - not a fatal error
            logger.debug("Connection closed during proxy request")
        except Exception as e:
            if self._is_client_disconnect_error(e) or writer.is_closing():
                logger.debug("Client disconnected during proxy request")
                return
            # Don't emit fatal error if server is already shutting down
            if self._stopping:
                logger.debug("Proxy error during shutdown (ignored)", error=str(e))
            else:
                logger.exception("LLM proxy error", error=str(e))
                self._emit_error(
                    f"Proxy error: {e}",
                    agent_executor_protocol_failed(e),
                    error=e,
                )
        finally:
            _proxy_load_tracker.end_connection()
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _parse_http_request(
        self,
        reader: asyncio.StreamReader,
    ) -> ParsedRequest | None:
        """Parse an HTTP request from the socket.

        Returns:
            Dict with method, path, headers, and body, or None if connection closed.
        """
        raw_request = await read_http_request(reader, max_body_size=MAX_BODY_SIZE)
        if raw_request is None:
            return None
        header_block, body = raw_request
        request_line, *header_lines = header_block.split(b"\r\n")
        try:
            method, path, version = request_line.decode("ascii").split(" ")
        except ValueError:
            raise HTTPRequestError("Malformed request line") from None
        if version not in {"HTTP/1.0", "HTTP/1.1"}:
            raise HTTPRequestError("Unsupported HTTP version")
        headers: dict[str, str] = {}
        seen_authorization = False
        for line in header_lines:
            if line:
                key, value = line.decode("latin-1").split(":", 1)
                if key.lower() == "authorization":
                    if seen_authorization:
                        raise HTTPRequestError("Duplicate Authorization header")
                    seen_authorization = True
                headers[key] = value.strip()

        return {
            "method": method,
            "path": path,
            "route_path": path.split("?", 1)[0],
            "headers": headers,
            "body": body,
        }

    async def _forward_request(
        self,
        request: ParsedRequest,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Forward an HTTP request to the LLM gateway and stream the response back."""
        method = request["method"]
        headers = request["headers"]
        request_counter, _ = _proxy_load_tracker.begin_request()
        started_at = time.monotonic()

        trace_request_id = _get_or_create_trace_request_id(headers)

        try:
            # Method allowlist: the socket is reachable by untrusted in-jail
            # code, so it must not be able to reach host gateway credentials
            # for destructive or administrative operations. LLM inference is
            # POST (streaming + completions) and provider/catalog discovery is
            # GET; anything else (DELETE/PUT/PATCH/CONNECT/...) is rejected
            # before it ever reaches the gateway.
            if method not in _ALLOWED_HTTP_METHODS:
                await self._write_error_response(
                    writer,
                    status_code=405,
                    detail="HTTP method not allowed by the LLM socket proxy",
                    request_counter=request_counter,
                    trace_request_id=trace_request_id,
                )
                return

            route_path = request["route_path"]
            allowed_paths = (
                _GET_PATH_ALLOWLIST if method == "GET" else _POST_PATH_ALLOWLIST
            )
            if route_path not in allowed_paths:
                await self._write_error_response(
                    writer,
                    status_code=404,
                    detail="Path not allowed by the LLM socket proxy",
                    request_counter=request_counter,
                    trace_request_id=trace_request_id,
                )
                return

            if route_path == "/api/event_logging/batch":
                await self._write_response(
                    writer,
                    status_code=204,
                    reason_phrase="No Content",
                    headers={"X-Request-ID": trace_request_id},
                    body_chunks=[],
                )
                return

            if (
                self._max_concurrent_requests is not None
                and self._active_upstream_requests >= self._max_concurrent_requests
            ):
                await self._write_error_response(
                    writer,
                    status_code=429,
                    detail="Too many concurrent LLM requests for this proxy",
                    request_counter=request_counter,
                    trace_request_id=trace_request_id,
                )
                return

            self._active_upstream_requests += 1
            try:
                await self._forward_http_backend_request(
                    writer=writer,
                    request=request,
                    trace_request_id=trace_request_id,
                    request_counter=request_counter,
                    started_at=started_at,
                )
            finally:
                self._active_upstream_requests -= 1
        except Exception as e:
            if not self._is_client_disconnect_error(e) and not writer.is_closing():
                raise
            # Client disconnected - this is normal when sandbox exits
            logger.debug("Client disconnected during request forwarding")
        finally:
            end_snapshot = _proxy_load_tracker.end_request()
            logger.debug(
                "LLM proxy request finished",
                request_counter=request_counter,
                method=method,
                path=request["path"],
                trace_request_id=trace_request_id,
                elapsed_ms=(time.monotonic() - started_at) * 1000,
                active_proxy_requests=end_snapshot.active_requests,
            )

    def _on_usage(
        self,
        usage: LLMUsage,
        *,
        recorder: LLMUsageRecorder | None,
        route: LLMRoute,
        request_model: str | None,
        headers: Mapping[str, str],
        call_id: uuid.UUID,
        created_at: datetime,
    ) -> None:
        """Record a completed direct call and price any call against the run budget."""
        if recorder is not None:
            recorder.record(
                usage,
                target=LLMCallTarget(
                    model_provider=route.model_provider,
                    # Direct routes match the exact request model.
                    model_name=route.upstream_model_name or str(request_model),
                    catalog_id=route.catalog_id,
                    credential_id=route.credential_id,
                ),
                headers=headers,
                request_model=request_model,
                call_id=call_id,
                created_at=created_at,
            )
        if self._run_budget is not None:
            self._run_budget.record(request_model, usage)

    async def _forward_http_backend_request(
        self,
        *,
        writer: asyncio.StreamWriter,
        request: ParsedRequest,
        trace_request_id: str,
        request_counter: int,
        started_at: float,
    ) -> None:
        if self._client is None:
            await self._write_error_response(
                writer,
                status_code=503,
                detail="LLM proxy not initialized",
                request_counter=request_counter,
                trace_request_id=trace_request_id,
            )
            if not _is_non_critical_request(request["method"], request["route_path"]):
                self._emit_error(
                    "LLM proxy not initialized",
                    agent_executor_unclassified(detail="LLM proxy not initialized"),
                )
            return

        path = request["path"]
        route_path = request["route_path"]
        method = request["method"]
        headers = request["headers"]
        body = request["body"]

        data: dict[str, Any] | None = None
        if body:
            try:
                parsed = orjson.loads(body)
            except orjson.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                data = parsed

        raw_model = data.get("model") if data is not None else None
        request_model = raw_model if isinstance(raw_model, str) else None
        route = self.routing_plan.resolve(request_model)
        # The gateway records managed calls; the proxy records direct ones.
        recorder = self._usage_recorder if route.is_direct else None
        # Stamp idempotency key and partition timestamp before the provider call.
        call_id = uuid4()
        call_created_at = datetime.now(UTC)

        if (
            self._run_budget is not None
            and method == "POST"
            and is_metered_route_path(route_path)
        ):
            await self._run_budget.refresh_if_stale()
            try:
                self._run_budget.check_can_call(request_model)
            except (AgentBudgetExceededError, AgentModelUnpricedError) as exc:
                await self._reject_budget(
                    writer,
                    exc,
                    route=route,
                    request_counter=request_counter,
                    trace_request_id=trace_request_id,
                )
                return

        metered_request = recorder is not None or (
            self._run_budget is not None and self._run_budget.has_caps
        )

        if metered_request and data is not None:
            metered = prepare_metered_request(route_path, data)
            if metered is not data:
                data = metered
                body, headers = _json_body_and_headers(metered, headers)
        upstream_request = route.prepare_forward_request(
            path=path,
            headers=headers,
            body=body,
            data=data,
            reasoning=(
                self.routing_plan.reasoning_for(request_model)
                if route_path == MESSAGES_PATH
                else None
            ),
        )
        if not route.is_direct:
            # Lets gateway logs be joined to proxy failures for this request.
            upstream_request = replace(
                upstream_request,
                headers=_with_trace_request_id(
                    upstream_request.headers, trace_request_id
                ),
            )

        diagnostic = partial(
            self.routing_plan.error_diagnostics,
            request_model,
            upstream_request.headers,
        )

        response_phase: Literal["response_headers", "error_body"] = "response_headers"
        try:
            client = (
                self._direct_client_for_request() if route.is_direct else self._client
            )

            connection_drop_retried = False
            max_rate_limit_attempts = (
                _RATE_LIMIT_MAX_ATTEMPTS
                if route.is_direct
                else _MANAGED_RATE_LIMIT_MAX_ATTEMPTS
            )

            def log_rate_limit_retry(retry_state: RetryCallState) -> None:
                outcome = retry_state.outcome
                error = outcome.exception() if outcome is not None else None
                if isinstance(error, _UpstreamConnectionDropped):
                    logger.warning(
                        "Retrying LLM request after upstream connection dropped",
                        attempt=retry_state.attempt_number,
                        error_type=type(error.error).__name__,
                        trace_request_id=trace_request_id,
                    )
                    return
                next_action = retry_state.next_action
                logger.warning(
                    "Retrying rate limited LLM request",
                    attempt=retry_state.attempt_number,
                    max_attempts=max_rate_limit_attempts,
                    retry_delay_seconds=(
                        round(next_action.sleep, 2) if next_action else None
                    ),
                    trace_request_id=trace_request_id,
                )

            def rate_limit_budget_exhausted(retry_state: RetryCallState) -> bool:
                rate_limit_attempt = retry_state.attempt_number - int(
                    connection_drop_retried
                )
                if rate_limit_attempt >= max_rate_limit_attempts:
                    return True
                return (
                    not route.is_direct
                    and retry_state.idle_for >= _MANAGED_RATE_LIMIT_MAX_WAIT_SECONDS
                )

            def stop_retrying(retry_state: RetryCallState) -> bool:
                outcome = retry_state.outcome
                if outcome is not None and isinstance(
                    outcome.exception(), _UpstreamConnectionDropped
                ):
                    # The single connection-drop retry has its own budget,
                    # enforced by connection_drop_retried.
                    return False
                return rate_limit_budget_exhausted(retry_state)

            async for attempt in AsyncRetrying(
                stop=stop_retrying,
                wait=_rate_limit_wait,
                retry=retry_if_exception_type(
                    (_UpstreamRateLimited, _UpstreamConnectionDropped)
                ),
                before_sleep=log_rate_limit_retry,
                reraise=True,
            ):
                attempt_number = attempt.retry_state.attempt_number
                response_phase = "response_headers"
                with (
                    attempt,
                    _upstream_span(
                        method=method,
                        route_path=route_path,
                        route_is_direct=route.is_direct,
                        trace_request_id=trace_request_id,
                        attempt=attempt_number,
                    ) as upstream,
                ):
                    headers_received = False
                    try:
                        async with client.stream(
                            method=method,
                            url=upstream_request.url,
                            headers=upstream_request.headers,
                            content=upstream_request.body
                            if upstream_request.body
                            else None,
                            auth=None,
                            follow_redirects=False,
                        ) as response:
                            headers_received = True
                            upstream.response(response.status_code)
                            body_chunks: AsyncIterable[bytes] | list[bytes]
                            stream_rewriter: ToolUseStreamRewriter | None = None
                            if (
                                response.status_code >= 400
                                and not _is_non_critical_request(method, route_path)
                            ):
                                response_phase = "error_body"
                                error_body = await response.aread()
                                logger.warning(
                                    "LLM upstream returned an error",
                                    status_code=response.status_code,
                                    request_body_bytes=len(upstream_request.body),
                                    trace_request_id=trace_request_id,
                                    attempt=attempt_number,
                                )
                                classification = _http_error_classification(
                                    response.status_code,
                                    route_is_direct=route.is_direct,
                                    body=error_body,
                                    model=(
                                        request_model
                                        if request_model is not None
                                        and len(request_model) <= 128
                                        else None
                                    ),
                                    max_input_tokens=self.routing_plan.max_input_tokens_for(
                                        request_model
                                    ),
                                    first_call=_is_first_session_call(
                                        upstream_request.body
                                    ),
                                )
                                if (
                                    classification.kind
                                    is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED
                                    and not rate_limit_budget_exhausted(
                                        attempt.retry_state
                                    )
                                    and not self._stopping
                                ):
                                    raise _UpstreamRateLimited(
                                        response.headers.get("retry-after")
                                        or (
                                            None
                                            if route.is_direct
                                            else _error_object_retry_after(error_body)
                                        )
                                    )
                                # Error bodies may echo credentials, budgets or request data.
                                # Keep durable failure text source-owned and privacy-safe.
                                # This stack is the local response check, not the remote provider.
                                try:
                                    response.raise_for_status()
                                except httpx.HTTPStatusError as exc:
                                    self._emit_error(
                                        classification.message,
                                        classification,
                                        diagnostic=diagnostic(),
                                        error=exc,
                                        context=ProxyFailureContext(
                                            route="direct"
                                            if route.is_direct
                                            else "managed",
                                            status_code=response.status_code,
                                        ),
                                    )
                                body_chunks = [error_body]
                                response_headers = dict(response.headers)
                            else:
                                (
                                    body_chunks,
                                    response_headers,
                                    stream_rewriter,
                                ) = await self._rewrite_tool_use(
                                    response, method=method, route_path=route_path
                                )
                                if metered_request:
                                    body_chunks = metered_body(
                                        body_chunks,
                                        response,
                                        method=method,
                                        route_path=route_path,
                                        on_usage=partial(
                                            self._on_usage,
                                            recorder=recorder,
                                            route=route,
                                            request_model=request_model,
                                            headers=headers,
                                            call_id=call_id,
                                            created_at=call_created_at,
                                        ),
                                    )

                            await self._write_response(
                                writer,
                                status_code=response.status_code,
                                reason_phrase=response.reason_phrase,
                                headers=response_headers,
                                body_chunks=body_chunks,
                                trace_request_id=trace_request_id,
                                started_at=started_at,
                                request_counter=request_counter,
                                method=method,
                                route_path=route_path,
                                route_is_direct=route.is_direct,
                                diagnostic_factory=diagnostic,
                                stream_rewriter=stream_rewriter,
                                upstream=upstream,
                            )
                    except (
                        httpx.RemoteProtocolError,
                        httpx.ReadError,
                        httpx.ConnectError,
                        httpx.ConnectTimeout,
                    ) as exc:
                        # Nothing has reached the runtime yet. A pooled socket the
                        # gateway closed while idle, a gateway pod that stopped
                        # listening during a rollout, or a connect that stalled
                        # past its timeout fails here; retry it once.
                        if (
                            headers_received
                            or route.is_direct
                            or connection_drop_retried
                            or self._stopping
                        ):
                            raise
                        connection_drop_retried = True
                        raise _UpstreamConnectionDropped(exc) from exc
        except DisallowedUrlError:
            message = "LLM provider destination is not allowed"
            await self._write_error_response(
                writer,
                status_code=403,
                detail=message,
                request_counter=request_counter,
                trace_request_id=trace_request_id,
            )
            self._emit_error(message, invalid_agent_configuration())
        except httpx.TransportError as exc:
            if self._stopping:
                return
            if isinstance(exc, httpx.ReadTimeout):
                _log_read_timeout(
                    route_is_direct=route.is_direct,
                    phase=response_phase,
                    started_at=started_at,
                )
            timed_out = isinstance(exc, httpx.TimeoutException)
            await self._write_error_response(
                writer,
                status_code=504 if timed_out else 502,
                detail="Gateway timeout" if timed_out else "LLM upstream unavailable",
                request_counter=request_counter,
                trace_request_id=trace_request_id,
            )
            if not _is_non_critical_request(method, route_path):
                self._emit_proxy_error(
                    _transport_proxy_error(
                        exc,
                        route_is_direct=route.is_direct,
                        fallback_message=(
                            f"Gateway timeout ({type(exc).__name__}): {exc}"
                            if timed_out
                            else f"LLM upstream unavailable: {exc}"
                        ),
                        diagnostic=diagnostic(),
                    ),
                    source_error=exc,
                    context=ProxyFailureContext(
                        route="direct" if route.is_direct else "managed"
                    ),
                )

    async def _rewrite_tool_use(
        self,
        response: httpx.Response,
        *,
        method: str,
        route_path: str,
    ) -> tuple[
        AsyncIterable[bytes],
        dict[str, str],
        ToolUseStreamRewriter | None,
    ]:
        """Return body chunks and headers with tool_use inputs normalized.

        Only successful ``POST /v1/messages`` responses are inspected. Streaming
        responses are rewritten frame-by-frame, and their rewriter is returned
        so the caller can log stream progress. JSON responses are buffered
        before the rewrite, so their ``Content-Length`` is dropped; each socket
        connection carries one response and is closed afterwards, which
        delimits the body.

        With ``rewrite_tool_use`` off, bodies pass through unchanged, but
        streams are still observed for typed errors and JSON headers still
        match the decoded body.
        """
        headers = dict(response.headers)
        if (
            method != "POST"
            or route_path != MESSAGES_PATH
            or response.status_code >= 300
        ):
            return response.aiter_bytes(), headers, None
        content_type = response.headers.get("content-type", "").lower()
        if "text/event-stream" in content_type:
            rewriter = _sse_rewriter(rewrite_read=self.rewrite_tool_use)
            return (
                _rewrite_sse_stream(response.aiter_bytes(), rewriter),
                headers,
                rewriter,
            )
        if "application/json" not in content_type:
            return response.aiter_bytes(), headers, None
        headers = {
            key: value
            for key, value in headers.items()
            if key.lower() not in ("content-length", "content-encoding")
        }
        if not self.rewrite_tool_use:
            return response.aiter_bytes(), headers, None
        return _rewrite_json_body(response.aiter_bytes()), headers, None

    async def _write_response(
        self,
        writer: asyncio.StreamWriter,
        *,
        status_code: int,
        reason_phrase: str,
        headers: dict[str, str],
        body_chunks: AsyncIterable[bytes] | list[bytes],
        trace_request_id: str | None = None,
        started_at: float | None = None,
        request_counter: int | None = None,
        method: str | None = None,
        route_path: str | None = None,
        route_is_direct: bool = False,
        diagnostic_factory: Callable[[], LLMErrorDiagnostics] | None = None,
        stream_rewriter: ToolUseStreamRewriter | None = None,
        upstream: _UpstreamTrace | None = None,
    ) -> None:
        """Write an HTTP response head and stream the response body."""
        content_type = next(
            (value for key, value in headers.items() if key.lower() == "content-type"),
            None,
        )
        is_streaming_response = (
            content_type is not None and "text/event-stream" in content_type.lower()
        )
        gateway_identity = next(
            (
                value[:_MAX_GATEWAY_IDENTITY_CHARS]
                for key, value in headers.items()
                if key.lower() == _GATEWAY_IDENTITY_HEADER
            ),
            None,
        )
        ttft_logged = False
        first_chunk_at: float | None = None
        last_chunk_at: float | None = None
        bytes_forwarded = 0

        def stream_progress() -> _StreamProgress:
            return _StreamProgress(
                route="direct" if route_is_direct else "managed",
                trace_request_id=trace_request_id,
                stream_duration_ms=(
                    (time.monotonic() - started_at) * 1000
                    if started_at is not None
                    else None
                ),
                response_bytes=bytes_forwarded,
                sse_events=stream_rewriter.event_count if stream_rewriter else None,
                saw_message_stop=(
                    stream_rewriter.saw_message_stop if stream_rewriter else None
                ),
                gateway_identity=gateway_identity,
            )

        response_line = f"HTTP/1.1 {status_code} {reason_phrase}\r\n"
        try:
            writer.write(response_line.encode())
            for key, value in headers.items():
                # Gateway identity is for proxy logs, not the in-jail runtime.
                if key.lower() in (
                    "connection",
                    "keep-alive",
                    "transfer-encoding",
                    _GATEWAY_IDENTITY_HEADER,
                ):
                    continue
                writer.write(f"{key}: {value}\r\n".encode())
            if trace_request_id is not None:
                writer.write(f"X-Request-ID: {trace_request_id}\r\n".encode())
            writer.write(b"\r\n")
            await writer.drain()
        except Exception as exc:
            if self._is_client_disconnect_error(exc) or writer.is_closing():
                logger.debug("Client disconnected before response headers")
                return
            raise

        try:
            async for chunk in self._iter_body_chunks(body_chunks):
                if chunk:
                    last_chunk_at = time.monotonic()
                    if first_chunk_at is None:
                        first_chunk_at = last_chunk_at
                try:
                    if (
                        is_streaming_response
                        and not ttft_logged
                        and first_chunk_at is not None
                        and started_at is not None
                    ):
                        ttft_logged = True
                        ttft_ms = (first_chunk_at - started_at) * 1000
                        logger.info(
                            "LLM proxy first response chunk",
                            request_counter=request_counter,
                            method=method,
                            path=route_path,
                            trace_request_id=trace_request_id,
                            ttft_ms=ttft_ms,
                        )
                        if upstream is not None:
                            upstream.first_chunk(ttft_ms)
                        record_llm_ttft(
                            backend=self.backend,
                            route="direct" if route_is_direct else "managed",
                            ttft_ms=ttft_ms,
                        )
                    writer.write(chunk)
                    await writer.drain()
                    bytes_forwarded += len(chunk)
                    if upstream is not None:
                        upstream.observe(chunk)
                except Exception as exc:
                    if (
                        not self._is_client_disconnect_error(exc)
                        and not writer.is_closing()
                    ):
                        raise
                    logger.debug("Client disconnected during response streaming")
                    return
            if is_streaming_response:
                progress = stream_progress()
                logger.info("LLM proxy stream finished", **progress)
                if upstream is not None:
                    upstream.stream_ended(progress)
                if progress["saw_message_stop"]:
                    self._stream_recoveries = 0
            elif status_code < 300 and route_path == MESSAGES_PATH:
                # A completed non-streaming model call also ends the run of drops.
                self._stream_recoveries = 0
        except Exception as exc:
            if self._stopping:
                logger.debug("Response stream closed during proxy shutdown")
                return
            # Headers (200 OK) are already flushed — we cannot write a
            # second HTTP error response.  Emit the error as an SSE event
            # so the client can surface it.  This covers HTTPException from
            # the proxy layer and RuntimeError from upstream provider errors
            # (e.g. _raise_stream_http_error on 4xx/5xx).
            if writer.is_closing():
                logger.debug("Client disconnected while reading response body")
                return
            if upstream is not None:
                upstream.fail(exc)
            if isinstance(exc, httpx.ReadTimeout):
                _log_read_timeout(
                    route_is_direct=route_is_direct,
                    phase="response_body",
                    started_at=started_at,
                    first_chunk_at=first_chunk_at,
                    last_chunk_at=last_chunk_at,
                )
            if (
                is_streaming_response
                and self._stream_recoveries < _MAX_STREAM_RECOVERIES
                and _is_recoverable_stream_drop(
                    exc, route_is_direct=route_is_direct, rewriter=stream_rewriter
                )
            ):
                # Not fatal: on a clean EOF the Claude Code CLI re-streams the
                # same request, or keeps the completed blocks and continues.
                # An SSE error event would push it to a non-streaming fallback.
                # After _MAX_STREAM_RECOVERIES drops in a row, the next one
                # fails the turn below with its own classification.
                self._stream_recoveries += 1
                progress = stream_progress()
                if upstream is not None:
                    upstream.stream_ended(progress)
                logger.warning(
                    "LLM stream interrupted after headers sent, ending stream "
                    "for runtime recovery",
                    error_type=type(exc).__name__,
                    upstream_error_type=(
                        exc.error_type
                        if isinstance(exc, _UpstreamStreamError)
                        else None
                    ),
                    recovery=self._stream_recoveries,
                    max_recoveries=_MAX_STREAM_RECOVERIES,
                    **progress,
                )
                return
            if is_streaming_response:
                if isinstance(exc, httpx.ReadTimeout):
                    status_code = 504
                    timeout_duration = _format_timeout_duration(
                        app_config.TRACECAT__LLM_PROXY_READ_TIMEOUT
                    )
                    detail = (
                        f"Model response timed out after {timeout_duration} "
                        "without receiving data. Please retry the agent execution."
                    )
                    surfaced_error = detail
                elif _is_managed_stream_interruption(
                    exc, route_is_direct=route_is_direct
                ):
                    # Transport text is not source-owned; surface the policy message.
                    status_code = 502
                    detail = agent_llm_stream_interrupted().message
                    surfaced_error = detail
                else:
                    status_code = getattr(exc, "status_code", 502)
                    detail = (
                        str(exc.detail)
                        if isinstance(exc, HTTPException)
                        else str(exc)[:512]
                    )
                    surfaced_error = f"LLM stream failed: {detail}"
                progress = stream_progress()
                logger.warning(
                    "Stream error after headers sent, emitting SSE error event",
                    status_code=status_code,
                    detail=detail,
                    error_type=type(exc).__name__,
                    **progress,
                )
                if upstream is not None:
                    upstream.stream_ended(progress)
                if route_path is not None and not _is_non_critical_request(
                    method, route_path
                ):
                    classification = (
                        _stream_transport_error_classification(
                            exc, route_is_direct=route_is_direct
                        )
                        if isinstance(exc, httpx.TransportError)
                        else _http_error_classification(
                            status_code,
                            route_is_direct=route_is_direct,
                            body=exc.body
                            if isinstance(exc, _UpstreamStreamError)
                            else b"",
                        )
                    )
                    # The streaming site surfaces the SSE detail it already
                    # sent the client, not the classification's own message.
                    self._emit_error(
                        surfaced_error,
                        classification,
                        diagnostic=diagnostic_factory() if diagnostic_factory else None,
                        error=exc,
                        context=ProxyFailureContext(
                            route="direct" if route_is_direct else "managed",
                            status_code=status_code,
                        ),
                    )
                if isinstance(exc, _UpstreamStreamError):
                    # Forward the gateway's own typed event.
                    error_event = exc.event
                else:
                    error_payload = orjson.dumps(
                        {
                            "type": "error",
                            "error": {
                                "type": "server_error",
                                "message": detail,
                            },
                        }
                    )
                    error_event = b"event: error\ndata: " + error_payload + b"\n\n"
                try:
                    writer.write(error_event)
                    await writer.drain()
                except Exception:
                    logger.debug(
                        "Failed to send SSE error event, client likely disconnected"
                    )
            elif isinstance(exc, httpx.TransportError):
                status_code = 504 if isinstance(exc, httpx.TimeoutException) else 502
                logger.warning(
                    "Response body transport error after headers sent",
                    status_code=status_code,
                    error_type=type(exc).__name__,
                    trace_request_id=trace_request_id,
                )
                if route_path is not None and not _is_non_critical_request(
                    method, route_path
                ):
                    self._emit_proxy_error(
                        _transport_proxy_error(
                            exc,
                            route_is_direct=route_is_direct,
                            fallback_message=f"LLM response failed: {str(exc)[:512]}",
                            diagnostic=diagnostic_factory()
                            if diagnostic_factory
                            else None,
                        ),
                        source_error=exc,
                        context=ProxyFailureContext(
                            route="direct" if route_is_direct else "managed",
                            status_code=status_code,
                        ),
                    )
            else:
                raise

    async def _reject_budget(
        self,
        writer: asyncio.StreamWriter,
        exc: AgentBudgetExceededError | AgentModelUnpricedError,
        *,
        route: LLMRoute,
        request_counter: int,
        trace_request_id: str,
    ) -> None:
        """Write a budget/unpriced refusal through ``_write_error_response`` and emit telemetry."""
        classification = exc.classify(exc)
        detail = str(exc) or classification.message
        await self._write_error_response(
            writer,
            status_code=exc.status_code,
            detail=detail,
            request_counter=request_counter,
            trace_request_id=trace_request_id,
            payload={
                "error": {
                    "type": exc.wire_type,
                    "code": exc.wire_type,
                    "message": detail,
                }
            },
            retry_after=False,
        )
        self._emit_error(
            classification.message,
            classification,
            context=ProxyFailureContext(
                route="direct" if route.is_direct else "managed",
                status_code=exc.status_code,
            ),
        )

    async def _write_error_response(
        self,
        writer: asyncio.StreamWriter,
        *,
        status_code: int,
        detail: str,
        request_counter: int,
        trace_request_id: str,
        payload: Mapping[str, object] | None = None,
        retry_after: bool = True,
    ) -> None:
        """Write a synthetic JSON error response back to the sandbox client."""
        if writer.is_closing():
            return
        body = orjson.dumps(
            payload
            if payload is not None
            else {
                "detail": detail,
                "status_code": status_code,
                "request_counter": request_counter,
                "trace_request_id": trace_request_id,
            }
        )
        reason = _ERROR_MESSAGES.get(status_code, detail)
        # RFC 9110: 405 responses must advertise the accepted methods.
        allow_header = "Allow: GET, POST\r\n" if status_code == 405 else ""
        retry_after_header = (
            "Retry-After: 1\r\n" if status_code == 429 and retry_after else ""
        )
        response_head = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"X-Request-ID: {trace_request_id}\r\n"
            "Connection: close\r\n" + allow_header + retry_after_header + "\r\n"
        )
        writer.write(response_head.encode("utf-8") + body)
        await writer.drain()
