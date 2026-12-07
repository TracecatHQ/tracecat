"""Show an agent its context use against its window after each tool call.

Every runtime renders the same text so agents behave alike on any harness.
Runtimes must deliver it as harness context, never inside a tool result:
models ignore instructions found in tool output.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tracecat.agent.usage.parsers import merge_messages_usage, usage_from_messages

# Static, so the cached prompt prefix survives across turns.
AGENT_RUN_LIMITS_SYSTEM_PROMPT = (
    "After each tool call you get a status line with what remains of your "
    "budget or context window. Fit the work to it: when it is tight, do the "
    "most important work first, and always leave room to write your final answer."
)


def context_status(used_tokens: int, window_tokens: int) -> str:
    """Render context use against a window."""
    remaining = max(window_tokens - used_tokens, 0)
    return (
        f"Context: {used_tokens:,} of {window_tokens:,} tokens used; "
        f"{remaining:,} remaining."
    )


class ContextMeter:
    """Track the root agent's context use from its Messages stream events."""

    def __init__(self, window_tokens: int) -> None:
        self._window = window_tokens
        self._used: int | None = None
        # Raw provider usage of the call streaming now.
        self._call_usage: dict[str, Any] = {}

    def observe(self, event: Mapping[str, Any]) -> None:
        """Consume one root stream event."""
        if event.get("type") == "message_start":
            self._call_usage = {}
        if not merge_messages_usage(self._call_usage, event):
            return
        usage = usage_from_messages(self._call_usage)
        used = (
            usage.input_tokens
            + usage.cache_read_tokens
            + usage.cache_write_tokens
            + usage.output_tokens
        )
        # Gateway calls open with zero usage; keep the last real reading.
        if used > 0:
            self._used = used

    def status(self) -> str | None:
        """Return the context line once a call has reported usage."""
        if self._used is None:
            return None
        return context_status(self._used, self._window)
