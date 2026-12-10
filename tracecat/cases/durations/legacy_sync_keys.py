"""Delete the Redis keys of the removed case duration sync queue.

Remove this module with the ``case_duration`` table drop.
"""

from typing import Final

from tracecat import config
from tracecat.redis.client import get_redis_client

ROLLOUT_BACKFILL_MARKER_KEY: Final = "case-duration-sync:rollout-backfill:v1"
"""The sync queue's rollout backfill marker. Its key was never configurable."""


async def delete_legacy_sync_keys() -> None:
    """Delete the removed case duration sync queue's Redis keys.

    Runs at every API startup. During a rolling deploy, older pods may
    recreate the stream, so later restarts delete it again. ``UNLINK`` frees
    a large stream without blocking Redis.

    Deleting the rollout backfill marker is deliberate: if the app is rolled
    back to a version that still stores durations, its consumer finds no
    marker and rebuilds every workspace's stored rows.
    """
    client = await get_redis_client()
    for key in (
        config.TRACECAT__CASE_DURATION_SYNC_STREAM_KEY,
        ROLLOUT_BACKFILL_MARKER_KEY,
    ):
        await client.unlink(key)
