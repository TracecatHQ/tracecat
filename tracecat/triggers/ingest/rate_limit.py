"""Per-source cap on ingested notifications, v1's only loop guard.

A fixed one-minute window counted in Redis, the same scheme as the MCP token
endpoint's per-source cap. Redis being down fails open: the cap guards
against runaway loops, and refusing every event during a Redis outage would
cost more than it saves.
"""

from __future__ import annotations

import uuid

from tracecat import config
from tracecat.redis.rate_limit import count_in_window as count_key_in_window


async def check_source_rate(source_id: uuid.UUID) -> int | None:
    """Count one notification against the source's cap.

    Returns:
        ``None`` if within the cap, else the seconds until the window resets.
    """
    return await count_in_window(
        source_id,
        counter="rate",
        limit=config.TRACECAT__TRIGGERS_INGEST_RATE_LIMIT_PER_MINUTE,
    )


async def count_in_window(
    source_id: uuid.UUID, *, counter: str, limit: int
) -> int | None:
    """Count one request in the source's current window for ``counter``.

    Args:
        source_id: The event source.
        counter: Names the window in Redis, so each counter has its own budget.
        limit: Requests allowed per window.

    Returns:
        ``None`` if within ``limit``, else the seconds until the window resets.
    """
    return await count_key_in_window(
        f"triggers:ingest:{counter}:{source_id}", limit=limit
    )
