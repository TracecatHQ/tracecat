"""Per-sender cap on queued messages.

It stops an agent or workflow stuck in a loop from flooding inboxes. The
count is a fixed one-minute window in Redis that fails open.
"""

from __future__ import annotations

import uuid
from typing import Final

from tracecat.exceptions import TracecatException
from tracecat.redis.rate_limit import count_in_window

MESSAGES_PER_MINUTE: Final = 30


class MessageRateLimitError(TracecatException):
    """The sender queued too many messages in the current window."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(
            f"Too many messages from this sender; retry in {retry_after} seconds"
        )
        self.retry_after = retry_after


async def check_message_rate(workspace_id: uuid.UUID, sender: str) -> None:
    """Count one message against the sender's cap in the workspace.

    Args:
        workspace_id: The workspace the message is sent in.
        sender: A stable key for the sender, such as ``user:<id>``.

    Raises:
        MessageRateLimitError: The sender is over the cap.
    """
    retry_after = await count_in_window(
        f"notifications:messages:{workspace_id}:{sender}",
        limit=MESSAGES_PER_MINUTE,
    )
    if retry_after is not None:
        raise MessageRateLimitError(retry_after)
