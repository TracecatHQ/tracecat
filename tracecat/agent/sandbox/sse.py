"""Server-sent event framing for responses the LLM socket proxy relays."""

from __future__ import annotations

import re
from typing import Any

import orjson

from tracecat.agent.sandbox.shim_entrypoint import LLM_MAX_BODY_SIZE

# A blank line ends a frame: two line ends, each CRLF, LF, or CR; CRLF is one end.
_SSE_FRAME_END = re.compile(rb"(?:\r\n|\r(?!\n)|(?<!\r)\n)(?:\r\n|\r|\n)")
# A frame terminator spans at most this many bytes of an earlier chunk.
_FRAME_END_OVERLAP = 3


class SSEFrameBuffer:
    """Split relayed bytes into complete blank-line-terminated SSE frames.

    Pending bytes past ``LLM_MAX_BODY_SIZE`` are released as one opaque frame, so a
    stream without frame breaks cannot grow the buffer without bound.
    """

    __slots__ = ("_pending",)

    def __init__(self) -> None:
        self._pending = bytearray()

    def frames(self, chunk: bytes) -> list[bytes]:
        """Consume ``chunk`` and return every frame it completes."""
        search_from = max(len(self._pending) - _FRAME_END_OVERLAP, 0)
        self._pending += chunk
        frames: list[bytes] = []
        start = 0
        while (match := _SSE_FRAME_END.search(self._pending, search_from)) is not None:
            end = match.end()
            if end == len(self._pending) and self._pending.endswith(b"\r"):
                # A trailing CR may be the first half of a CRLF in the next chunk.
                break
            frames.append(bytes(self._pending[start:end]))
            start = search_from = end
        del self._pending[:start]
        if len(self._pending) > LLM_MAX_BODY_SIZE:
            frames.append(self.remainder())
        return frames

    def remainder(self) -> bytes:
        """Return and drop the bytes of an unterminated final frame."""
        pending = bytes(self._pending)
        self._pending.clear()
        return pending


def may_carry(frame: bytes, pattern: re.Pattern[bytes]) -> bool:
    """Whether ``frame``'s JSON may hold a string that ``pattern`` matches.

    A JSON string holds no raw line break, so it stays whole in the frame's
    bytes even when the data spans several ``data:`` lines; only a ``\\u``
    escape spells the same string with other bytes, so a frame with one always
    may carry it. A frame this rejects parses to nothing ``pattern`` finds.
    """
    return b"\\u" in frame or pattern.search(frame) is not None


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
