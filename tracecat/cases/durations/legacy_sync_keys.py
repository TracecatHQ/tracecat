"""Delete the Redis keys of the removed case duration sync queue.

Remove this module with the ``case_duration`` table drop.
"""

from typing import Final

from tracecat.redis.client import get_redis_client

LEGACY_SYNC_KEYS: Final = (
    "case-duration-sync",
    "case-duration-sync:rollout-backfill:v1",
)
"""The sync queue's stream, and its rollout backfill marker."""


async def delete_legacy_sync_keys() -> None:
    """Delete the removed case duration sync queue's Redis keys.

    Runs at every API startup. During a rolling deploy, older pods may
    recreate the stream, so later restarts delete it again.

    Deleting the rollout backfill marker is deliberate: if the app is rolled
    back to a version that still stores durations, its consumer finds no
    marker and rebuilds every workspace's stored rows.
    """
    client = await get_redis_client()
    for key in LEGACY_SYNC_KEYS:
        await client.delete(key)
