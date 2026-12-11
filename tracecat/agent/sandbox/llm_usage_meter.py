"""Record token usage of direct inference responses the LLM socket proxy relays."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterable, AsyncIterator, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

import httpx
import orjson

from tracecat.agent.metrics import (
    UsageAttributionFallbackReason,
    record_usage_attribution_fallback,
)
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.sandbox.shim_entrypoint import LLM_MAX_BODY_SIZE
from tracecat.agent.sandbox.sse import SSEFrameBuffer, sse_data
from tracecat.agent.sandbox.tool_use_rewrite import MESSAGES_PATH
from tracecat.agent.tokens import LLMTokenClaims, verify_llm_token
from tracecat.agent.usage.parsers import (
    usage_from_chat_completions,
    usage_from_messages,
    usage_from_responses,
)
from tracecat.agent.usage.service import record_llm_usage
from tracecat.agent.usage.types import LLMCallTarget, LLMUsage, LLMUsageAttribution
from tracecat.logger import logger

RESPONSES_PATH = "/v1/responses"
CHAT_COMPLETIONS_PATH = "/v1/chat/completions"
COMPLETIONS_PATH = "/v1/completions"
# OpenAI-style routes that stream usage only when the request asks for it.
_STREAM_USAGE_ON_REQUEST = frozenset({CHAT_COMPLETIONS_PATH, COMPLETIONS_PATH})


_USAGE_PARSERS: dict[str, Callable[[Mapping[str, Any]], LLMUsage]] = {
    MESSAGES_PATH: usage_from_messages,
    RESPONSES_PATH: usage_from_responses,
    CHAT_COMPLETIONS_PATH: usage_from_chat_completions,
    COMPLETIONS_PATH: usage_from_chat_completions,
}
# Frames worth parsing: those carrying a usage object, or the Messages stop.
_METERED_FRAME = re.compile(rb'"usage"\s*:\s*\{|"message_stop"')
# How long stopping the proxy waits for in-flight usage writes.
_USAGE_RECORD_DRAIN_SECONDS = 5.0


def prepare_metered_request(route_path: str, data: dict[str, Any]) -> dict[str, Any]:
    """Return ``data`` with a streaming completion asked to report usage.

    Chat and legacy completions stream usage only in a final chunk on request.
    Other routes, and callers that already chose, get ``data`` back unchanged.
    """
    if route_path not in _STREAM_USAGE_ON_REQUEST or data.get("stream") is not True:
        return data
    match data.get("stream_options"):
        case None:
            return {**data, "stream_options": {"include_usage": True}}
        case dict() as options if "include_usage" not in options:
            return {**data, "stream_options": {**options, "include_usage": True}}
        case _:
            return data


class LLMUsageMeter:
    """Observe one inference response body and report its usage once it completes.

    Usage is returned only for a response that ended cleanly with usage
    reported, so a dropped stream the runtime re-sends is never counted twice.
    """

    def __init__(self, route_path: str, *, streaming: bool) -> None:
        self._route_path = route_path
        self._streaming = streaming
        self._frames = SSEFrameBuffer()
        self._json_body = bytearray()
        self._usage: dict[str, Any] = {}
        self._completed = False
        self._overflowed = False

    @classmethod
    def for_response(
        cls,
        *,
        method: str,
        route_path: str,
        status_code: int,
        content_type: str,
    ) -> LLMUsageMeter | None:
        """Return a meter for a successful inference response, else None."""
        if method != "POST" or status_code >= 300 or route_path not in _USAGE_PARSERS:
            return None
        content_type = content_type.lower()
        if "text/event-stream" in content_type:
            streaming = True
        elif "json" in content_type:
            streaming = False
        else:
            return None
        return cls(route_path, streaming=streaming)

    def observe(self, chunk: bytes) -> None:
        """Consume relayed response bytes."""
        if self._overflowed:
            return
        if self._streaming:
            for frame in self._frames.frames(chunk):
                self._observe_frame(frame)
            return
        self._json_body += chunk
        if len(self._json_body) > LLM_MAX_BODY_SIZE:
            # Larger JSON bodies than the proxy accepts go unrecorded.
            self._json_body.clear()
            self._overflowed = True

    def finish(self) -> LLMUsage | None:
        """Return the call's usage after the upstream body ended cleanly."""
        if self._overflowed:
            return None
        if self._streaming:
            # Upstream may close after the final event without its blank line.
            self._observe_frame(self._frames.remainder())
        else:
            self._observe_json_body()
        if not self._completed:
            return None
        return _USAGE_PARSERS[self._route_path](self._usage)

    def _observe_frame(self, frame: bytes) -> None:
        if not _METERED_FRAME.search(frame):
            return
        if (payload := sse_data(frame)) is not None:
            self._observe_event(payload)

    def _observe_json_body(self) -> None:
        try:
            body = orjson.loads(self._json_body)
        except orjson.JSONDecodeError:
            return
        if isinstance(body, dict) and isinstance(usage := body.get("usage"), dict):
            self._usage = usage
            self._completed = True

    def _observe_event(self, payload: dict[str, Any]) -> None:
        if self._route_path == MESSAGES_PATH:
            self._observe_messages_event(payload)
        elif self._route_path == RESPONSES_PATH:
            self._observe_responses_event(payload)
        elif isinstance(usage := payload.get("usage"), dict):
            # Only the final chat chunk carries usage; a clean end still gates it.
            self._usage = usage
            self._completed = True

    def _observe_messages_event(self, payload: Mapping[str, Any]) -> None:
        match payload:
            case {"type": "message_start", "message": {"usage": dict() as usage}}:
                self._usage.update(usage)
            case {"type": "message_delta", "usage": dict() as usage}:
                # Delta counts are cumulative; null fields keep the start values.
                self._usage.update({k: v for k, v in usage.items() if v is not None})
            case {"type": "message_stop"}:
                self._completed = True
            case _:
                pass

    def _observe_responses_event(self, payload: Mapping[str, Any]) -> None:
        # An incomplete response, such as one cut at max_output_tokens, is billed.
        match payload:
            case {
                "type": "response.completed" | "response.incomplete",
                "response": {"usage": dict() as usage},
            }:
                self._usage = usage
                self._completed = True
            case _:
                pass


def parse_bearer_token(
    headers: Mapping[str, str],
) -> tuple[
    str | None, Literal["missing", "unsupported_scheme", "invalid_or_expired"] | None
]:
    """Extract a Bearer token from ``headers``, or return why it could not be used."""
    authorization = next(
        (value for key, value in headers.items() if key.lower() == "authorization"),
        None,
    )
    if authorization is None:
        return None, "missing"
    scheme, _, raw_token = authorization.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None, "unsupported_scheme"
    token = raw_token.strip()
    if not token:
        return None, "invalid_or_expired"
    return token, None


@dataclass(frozen=True, slots=True)
class _DirectCallRecorder:
    """Meter one direct call with its resolved attribution and preset."""

    attribution: LLMUsageAttribution
    subagent_preset: AgentPresetVersionRef | None
    _tasks: set[asyncio.Task[None]]

    def metered(
        self,
        chunks: AsyncIterable[bytes],
        response: httpx.Response,
        *,
        method: str,
        route_path: str,
        target: LLMCallTarget,
    ) -> AsyncIterable[bytes]:
        """Relay a direct response's body, metering it when it is inference."""
        meter = LLMUsageMeter.for_response(
            method=method,
            route_path=route_path,
            status_code=response.status_code,
            content_type=response.headers.get("content-type", ""),
        )
        if meter is None:
            return chunks
        resolved_target = (
            replace(target, subagent_preset=self.subagent_preset)
            if self.subagent_preset is not None
            else target
        )
        return self._relay(chunks, meter, target=resolved_target)

    async def _relay(
        self,
        chunks: AsyncIterable[bytes],
        meter: LLMUsageMeter,
        *,
        target: LLMCallTarget,
    ) -> AsyncIterator[bytes]:
        async for chunk in chunks:
            meter.observe(chunk)
            yield chunk
        if (usage := meter.finish()) is None:
            return
        task = asyncio.create_task(
            record_llm_usage(
                self.attribution,
                service_id="tracecat-agent-executor",
                target=target,
                usage=usage,
            )
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


class LLMUsageRecorder:
    """Record direct calls' usage against one agent session, off the response path.

    Args:
        attribution: Agent session, and who and what ran it, that calls count against.
        subagent_presets: Each subagent's preset, by the request model it sends.
    """

    def __init__(
        self,
        attribution: LLMUsageAttribution,
        subagent_presets: Mapping[str, AgentPresetVersionRef],
    ) -> None:
        self._attribution = attribution
        self.subagent_presets = subagent_presets
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def attribution(self) -> LLMUsageAttribution:
        return self._attribution

    def _child_claims(
        self, headers: Mapping[str, str]
    ) -> tuple[LLMTokenClaims | None, UsageAttributionFallbackReason | None]:
        token, reason = parse_bearer_token(headers)
        if token is None:
            return None, reason
        try:
            claims = verify_llm_token(token)
        except ValueError:
            return None, "invalid_or_expired"
        root = self._attribution
        if (
            claims.workspace_id != root.workspace_id
            or claims.organization_id != root.organization_id
        ):
            return None, "tenant_mismatch"
        if claims.session_id == root.session_id:
            return None, None
        return claims, None

    def caller_attribution(
        self, headers: Mapping[str, str], request_model: object
    ) -> tuple[LLMUsageAttribution, AgentPresetVersionRef | None]:
        """Resolve (attribution, subagent_preset) from a verified child bearer or root."""
        claims, reason = self._child_claims(headers)
        if claims is not None:
            return (
                claims.usage.attribution(
                    session_id=claims.session_id,
                    workspace_id=claims.workspace_id,
                    organization_id=claims.organization_id,
                ),
                None,
            )
        if reason is not None:
            record_usage_attribution_fallback(reason=reason)
            logger.warning(
                "Direct LLM call token fell back to root attribution",
                reason=reason,
                root_session_id=str(self._attribution.session_id),
            )
        return self._attribution, self.subagent_presets.get(str(request_model))

    def for_request(
        self, headers: Mapping[str, str], request_model: object
    ) -> _DirectCallRecorder:
        """Bind caller attribution and preset for one direct request."""
        attribution, subagent_preset = self.caller_attribution(headers, request_model)
        return _DirectCallRecorder(
            attribution=attribution,
            subagent_preset=subagent_preset,
            _tasks=self._tasks,
        )

    async def drain(self) -> None:
        """Wait, bounded, for in-flight usage writes."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(
            tuple(self._tasks), timeout=_USAGE_RECORD_DRAIN_SECONDS
        )
        if pending:
            logger.warning(
                "LLM usage writes still pending at proxy stop",
                pending=len(pending),
                session_id=str(self._attribution.session_id),
            )
