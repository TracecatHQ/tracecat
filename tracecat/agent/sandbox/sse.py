"""Server-sent event framing for responses the LLM socket proxy relays."""

from __future__ import annotations

import re
from typing import Any

import orjson

from tracecat.agent.sandbox.shim_entrypoint import LLM_MAX_BODY_SIZE

# SSE lines may end in CRLF, LF, or CR; a blank line ends a frame.
_SSE_FRAME_END = re.compile(rb"\r\n\r\n|\n\n|\r\r")
# A frame terminator spans at most this many bytes of an earlier chunk.
_FRAME_END_OVERLAP = 3


class SSEFrameBuffer:
    """Split relayed bytes into complete blank-line-terminated SSE frames.

    Pending bytes past ``max_pending`` are released as one opaque frame, so a
    stream without frame breaks cannot grow the buffer without bound.
    """

    __slots__ = ("_max_pending", "_pending")

    def __init__(self, max_pending: int = LLM_MAX_BODY_SIZE) -> None:
        self._pending = bytearray()
        self._max_pending = max_pending

    def frames(self, chunk: bytes) -> list[bytes]:
        """Consume ``chunk`` and return every frame it completes."""
        search_from = max(len(self._pending) - _FRAME_END_OVERLAP, 0)
        self._pending += chunk
        frames: list[bytes] = []
        start = 0
        while (match := _SSE_FRAME_END.search(self._pending, search_from)) is not None:
            frames.append(bytes(self._pending[start : match.end()]))
            start = search_from = match.end()
        del self._pending[:start]
        if len(self._pending) > self._max_pending:
            frames.append(self.remainder())
        return frames

    def remainder(self) -> bytes:
        """Return and drop the bytes of an unterminated final frame."""
        pending = bytes(self._pending)
        self._pending.clear()
        return pending


def sse_data(event: bytes) -> dict[str, Any] | None:
    """Parse the JSON ``data:`` payload of one SSE frame, if it has one."""
    data_lines = [
        line[5:].strip() for line in event.splitlines() if line.startswith(b"data:")
    ]
    if not data_lines:
        return None
    try:
        payload = orjson.loads(b"\n".join(data_lines))
    except orjson.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None
