"""Per-source cap on ingested notifications, v1's only loop guard.

The window and its fail-open behaviour live in ``tracecat.redis.rate_limit``.
"""

from __future__ import annotations

import uuid

from tracecat import config
from tracecat.redis.rate_limit import count_in_window


async def check_source_rate(source_id: uuid.UUID) -> int | None:
    """Count one notification against the source's cap.

    Returns:
        ``None`` if within the cap, else the seconds until the window resets.
    """
    return await count_in_window(
        f"triggers:ingest:rate:{source_id}",
        limit=config.TRACECAT__TRIGGERS_INGEST_RATE_LIMIT_PER_MINUTE,
    )
