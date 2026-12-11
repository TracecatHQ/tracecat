"""Fixed one-minute windows counted in Redis.

Redis being down fails open: these caps guard against runaway loops, and
refusing every request during an outage would cost more than they save.
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Final

from tracecat.logger import logger
from tracecat.redis.client import get_redis_client

WINDOW_SECONDS: Final = 60
_REDIS_TIMEOUT_SECONDS: Final = 1.0


async def count_in_window(key_prefix: str, *, limit: int) -> int | None:
    """Count one request in the current window for ``key_prefix``.

    Args:
        key_prefix: Names the counter; the window number is appended.
        limit: Requests allowed per window.

    Returns:
        ``None`` if within ``limit`` (or Redis is unavailable), else the
        seconds until the window resets.
    """
    now = time.time()
    window = int(now // WINDOW_SECONDS)
    key = f"{key_prefix}:{window}"
    try:
        async with asyncio.timeout(_REDIS_TIMEOUT_SECONDS):
            redis_client = await get_redis_client()
            client = await redis_client._get_client()
            pipe = client.pipeline()
            pipe.incr(key)
            pipe.expire(key, WINDOW_SECONDS * 2, nx=True)
            count, _ = await pipe.execute()
    except Exception as e:
        logger.warning(
            "Rate cap unavailable, allowing",
            key_prefix=key_prefix.split(":", 1)[0],
            error_type=type(e).__name__,
        )
        return None
    if int(count) <= limit:
        return None
    return max(1, math.ceil((window + 1) * WINDOW_SECONDS - now))
