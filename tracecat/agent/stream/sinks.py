"""Session event sinks every agent backend writes a turn's events to."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from tracecat.agent.common.stream_types import UnifiedStreamEvent
from tracecat.agent.stream.connector import AgentStream
from tracecat.logger import logger

type SinkOperation = Callable[[SessionEventSink], Awaitable[None]]


class SessionEventSink(Protocol):
    """Sink interface for streaming a session's runtime events."""

    async def append(self, event: UnifiedStreamEvent) -> None:
        """Append a runtime stream event."""

    async def error(self, error: str) -> None:
        """Emit a terminal error."""

    async def done(self) -> None:
        """Emit a terminal completion signal."""


@dataclass(kw_only=True, slots=True)
class AgentStreamSink:
    """Redis-backed stream sink used by UI sessions."""

    stream: AgentStream

    async def append(self, event: UnifiedStreamEvent) -> None:
        await self.stream.append(event)

    async def error(self, error: str) -> None:
        await self.stream.error(error)

    async def done(self) -> None:
        await self.stream.done()


@dataclass(kw_only=True, slots=True)
class FanoutStreamSink:
    """Broadcasts stream events to multiple sinks.

    Used for external-channel sessions where we need Slack thread updates and
    Redis stream updates (for inbox/UI) in parallel.
    """

    sinks: tuple[SessionEventSink, ...]

    async def _broadcast(
        self,
        operation_name: str,
        operation: SinkOperation,
        sinks: tuple[SessionEventSink, ...] | None = None,
    ) -> None:
        targets = self.sinks if sinks is None else sinks
        failures = 0
        for sink in targets:
            try:
                await operation(sink)
            except Exception as exc:
                failures += 1
                logger.warning(
                    "Fanout stream sink target failed",
                    method=operation_name,
                    sink_type=type(sink).__name__,
                    error=str(exc),
                )
        if targets and failures == len(targets):
            raise RuntimeError(f"All fanout sinks failed for method '{operation_name}'")

    async def append(self, event: UnifiedStreamEvent) -> None:
        await self._broadcast("append", lambda sink: sink.append(event))

    async def error(self, error: str) -> None:
        await self._broadcast("error", lambda sink: sink.error(error))

    async def done(self) -> None:
        await self._broadcast("done", lambda sink: sink.done())

    async def done_external(self) -> None:
        """Complete external-channel sinks while leaving Redis open."""
        external_sinks = tuple(
            sink for sink in self.sinks if not isinstance(sink, AgentStreamSink)
        )
        await self._broadcast(
            "done_external",
            lambda sink: sink.done(),
            external_sinks,
        )


async def open_stream_sink(
    *,
    session_id: uuid.UUID,
    workspace_id: uuid.UUID,
    stream_id: uuid.UUID | None,
    extra_sinks: Sequence[SessionEventSink] = (),
) -> SessionEventSink:
    """Open the session's Redis stream sink, fanned out to `extra_sinks` if any.

    Args:
        session_id: The agent session producing events.
        workspace_id: The session's workspace.
        stream_id: The per-turn stream identity shared with readers.
        extra_sinks: Sinks that receive every event after the Redis sink.

    Returns:
        The Redis sink, or a fanout sink when `extra_sinks` is not empty.
    """
    redis_stream = await AgentStream.new(
        session_id=session_id,
        workspace_id=workspace_id,
        stream_id=stream_id,
    )
    redis_sink = AgentStreamSink(stream=redis_stream)
    if extra_sinks:
        return FanoutStreamSink(sinks=(redis_sink, *extra_sinks))
    return redis_sink
