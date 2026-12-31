"""Record token usage of direct inference responses the LLM socket proxy relays."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Callable, Mapping
from dataclasses import replace
from datetime import datetime
from functools import partial
from typing import Any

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
    # Direct routes only: Gemini's OpenAI API leaves thinking out of completion_tokens.
    CHAT_COMPLETIONS_PATH: partial(usage_from_chat_completions, count_total_gap=True),
    COMPLETIONS_PATH: partial(usage_from_chat_completions, count_total_gap=True),
}
# Frames worth parsing: those carrying a usage object, or the Messages stop.
_METERED_FRAME = re.compile(rb'"usage"\s*:\s*\{|"message_stop"')
# How long stopping the proxy waits for in-flight usage writes.
_USAGE_RECORD_DRAIN_SECONDS = 5.0


def is_metered_request(method: str, route_path: str) -> bool:
    """Whether a request is inference whose usage the proxy records."""
    return method == "POST" and route_path in _USAGE_PARSERS


def prepare_metered_request(route_path: str, data: dict[str, Any]) -> dict[str, Any]:
    """Return ``data`` rewritten so the response reports usage the meter can settle on.

    Chat and legacy completions stream usage only in a final chunk on request.
    Callers cannot turn it off: budgets and the ledger settle on that usage.
    """
    if route_path == RESPONSES_PATH and data.get("background"):
        # A background response reports usage only to a poll this proxy never forwards.
        return {**data, "background": False}
    if route_path not in _STREAM_USAGE_ON_REQUEST or data.get("stream") is not True:
        return data
    match data.get("stream_options"):
        case None:
            return {**data, "stream_options": {"include_usage": True}}
        case dict() as options if options.get("include_usage") is not True:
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
        if not is_metered_request(method, route_path) or status_code >= 300:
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

    def reported(self) -> LLMUsage | None:
        """Usage the provider reported before the body was cut off, if any."""
        if self._overflowed or not self._usage:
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


class _UntrustedCallerToken(Exception):
    """The request's token cannot say whose call this is."""

    def __init__(self, reason: UsageAttributionFallbackReason) -> None:
        super().__init__(reason)
        self.reason = reason


def _bearer_token(headers: Mapping[str, str]) -> str:
    """Extract the bearer token from request headers, or raise ``_UntrustedCallerToken``."""
    for name, value in headers.items():
        if name.lower() == "authorization":
            scheme, _, token = value.strip().partition(" ")
            if scheme.lower() != "bearer":
                raise _UntrustedCallerToken(
                    UsageAttributionFallbackReason.UNSUPPORTED_SCHEME
                )
            return token.strip()
    raise _UntrustedCallerToken(UsageAttributionFallbackReason.MISSING)


def _verified_caller_claims(
    headers: Mapping[str, str], *, root: LLMUsageAttribution
) -> LLMTokenClaims:
    """Claims of the agent that sent this request; raises when its token cannot be trusted."""
    token = _bearer_token(headers)
    try:
        claims = verify_llm_token(token)
    except ValueError:
        raise _UntrustedCallerToken(
            UsageAttributionFallbackReason.INVALID_OR_EXPIRED
        ) from None
    if (claims.workspace_id, claims.organization_id) != (
        root.workspace_id,
        root.organization_id,
    ):
        raise _UntrustedCallerToken(UsageAttributionFallbackReason.TENANT_MISMATCH)
    return claims


class LLMUsageRecorder:
    """Charge each direct call to the agent whose token is on the request, off the response path.

    When that token cannot be trusted, charge the root session and count the fallback.

    Args:
        attribution: Root agent session fallback, and who and what ran it.
        subagent_presets: Fallback subagent presets, by the request model they send.
    """

    def __init__(
        self,
        attribution: LLMUsageAttribution,
        subagent_presets: Mapping[str, AgentPresetVersionRef],
    ) -> None:
        self._attribution = attribution
        self._subagent_presets = subagent_presets
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def attribution(self) -> LLMUsageAttribution:
        return self._attribution

    @property
    def subagent_presets(self) -> Mapping[str, AgentPresetVersionRef]:
        return self._subagent_presets

    def _record_attribution_fallback(
        self, reason: UsageAttributionFallbackReason
    ) -> None:
        record_usage_attribution_fallback(reason=reason)
        logger.warning(
            "Direct LLM call token fell back to root attribution",
            reason=reason,
            root_session_id=str(self._attribution.session_id),
        )

    def _usage_owner(
        self, headers: Mapping[str, str], request_model: object
    ) -> tuple[LLMUsageAttribution, AgentPresetVersionRef | None]:
        """Who this call is charged to: the calling agent when its token is trusted, else the root."""
        try:
            claims = _verified_caller_claims(headers, root=self._attribution)
        except _UntrustedCallerToken as untrusted:
            self._record_attribution_fallback(untrusted.reason)
            return self._attribution, self._subagent_presets.get(str(request_model))
        route = claims.routes.get(str(request_model))
        return (
            claims.usage.attribution(
                session_id=claims.session_id,
                workspace_id=claims.workspace_id,
                organization_id=claims.organization_id,
            ),
            route.agent_preset if route is not None else None,
        )

    def metered(
        self,
        chunks: AsyncIterable[bytes],
        response: httpx.Response,
        *,
        method: str,
        route_path: str,
        headers: Mapping[str, str],
        request_model: object,
        target: LLMCallTarget,
        call_id: uuid.UUID,
        created_at: datetime,
        on_usage: Callable[[LLMUsage], None] | None = None,
        on_cut_off: Callable[[], None] | None = None,
    ) -> AsyncIterable[bytes]:
        """Relay a direct response, metering inference; ``on_usage`` gets the usage.

        ``on_cut_off`` runs when the body is cut off before any usage was reported.
        """
        meter = LLMUsageMeter.for_response(
            method=method,
            route_path=route_path,
            status_code=response.status_code,
            content_type=response.headers.get("content-type", ""),
        )
        if meter is None:
            return chunks
        attribution, subagent_preset = self._usage_owner(headers, request_model)
        return self._relay(
            chunks,
            meter,
            target=replace(target, subagent_preset=subagent_preset),
            attribution=attribution,
            call_id=call_id,
            created_at=created_at,
            on_usage=on_usage,
            on_cut_off=on_cut_off,
        )

    async def _relay(
        self,
        chunks: AsyncIterable[bytes],
        meter: LLMUsageMeter,
        *,
        target: LLMCallTarget,
        attribution: LLMUsageAttribution,
        call_id: uuid.UUID,
        created_at: datetime,
        on_usage: Callable[[LLMUsage], None] | None,
        on_cut_off: Callable[[], None] | None,
    ) -> AsyncIterator[bytes]:
        finished = False
        try:
            async for chunk in chunks:
                meter.observe(chunk)
                yield chunk
            finished = True
        finally:
            # A cut-off call may still bill: count only usage the provider reported.
            usage = meter.finish() if finished else meter.reported()
            if usage is None:
                if not finished and on_cut_off is not None:
                    on_cut_off()
            else:
                if on_usage is not None:
                    on_usage(usage)
                task = asyncio.create_task(
                    record_llm_usage(
                        attribution,
                        service_id="tracecat-agent-executor",
                        target=target,
                        usage=usage,
                        call_id=call_id,
                        created_at=created_at,
                    )
                )
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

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
