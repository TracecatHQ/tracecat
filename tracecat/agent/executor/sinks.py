"""Opens the event sink an agent turn writes to."""

from __future__ import annotations

import uuid

from sqlalchemy.exc import SQLAlchemyError

from tracecat.agent.channels.legacy.sinks.resolve import build_legacy_channel_sink
from tracecat.agent.stream.sinks import SessionEventSink, open_stream_sink
from tracecat.logger import logger


async def open_session_event_sink(
    *,
    session_id: uuid.UUID,
    workspace_id: uuid.UUID,
    stream_id: uuid.UUID | None,
) -> SessionEventSink:
    """Open the session's Redis stream, fanned out to its external channel if any.

    Args:
        session_id: The agent session producing events.
        workspace_id: The session's workspace.
        stream_id: The per-turn stream identity shared with readers.

    Returns:
        A Redis sink, or a fanout sink when the session is bound to a
        configured external channel.
    """
    try:
        legacy_sink = await build_legacy_channel_sink(
            session_id=session_id, workspace_id=workspace_id
        )
    except SQLAlchemyError as e:
        logger.warning(
            "Failed to resolve external channel sink; falling back to Redis",
            session_id=session_id,
            workspace_id=workspace_id,
            error=str(e),
        )
        legacy_sink = None

    return await open_stream_sink(
        session_id=session_id,
        workspace_id=workspace_id,
        stream_id=stream_id,
        extra_sinks=() if legacy_sink is None else (legacy_sink,),
    )
