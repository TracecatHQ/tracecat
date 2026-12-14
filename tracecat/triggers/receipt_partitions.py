"""Keep ``trigger_receipt`` partitioned ahead of time and within retention.

``trigger_receipt`` dedupes event queue deliveries. It is partitioned by day
on ``emitted_at``, which every repeat of an emission carries unchanged, and
has no DEFAULT partition, so an insert for a day without one fails instead of
missing an earlier receipt.

The background worker runs the maintenance once when it starts and then once
a day, in a plain asyncio task. Each run calls
``maintain_trigger_receipt_partitions`` (a database function the migration
installs), which creates the partitions for today and the next
``DAYS_AHEAD`` days and drops days that ended more than ``RETENTION`` ago. A
failed run is logged and tried again the next day; the days already created
keep inserts working meanwhile. The function takes an advisory lock and skips
partitions that exist, so several workers can run it at the same time.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.logger import logger

DEDUPE_HORIZON = timedelta(days=7)
"""How old an emission may be and still be delivered.

The relay rejects older emissions instead of inserting their receipts, and
operator redrive skips them. It covers the relay's own retries (about two
hours) with room for a multi-day outage and a redrive after a weekend.
"""

RETENTION = DEDUPE_HORIZON + timedelta(days=1)
"""How long a day's partition is kept after it ends.

One day past the horizon, so a day is dropped only after every emission in it
has been past the horizon for a full day, whatever the skew between clocks.
The database function refuses anything shorter.
"""

DAYS_AHEAD = 7
"""Days after today that always have a partition."""

_INTERVAL = timedelta(days=1)


async def maintain_partitions(
    session: AsyncSession, *, retention: timedelta = RETENTION
) -> None:
    """Create the coming days' partitions and drop the expired ones.

    Args:
        session: Any session; the function runs as its owner.
        retention: Drop days that ended more than this long ago.
    """
    await session.execute(
        sa.text("SELECT public.maintain_trigger_receipt_partitions(:ahead, :days)"),
        {"ahead": DAYS_AHEAD, "days": retention.days},
    )


async def run_partition_maintenance() -> None:
    """Run the partition maintenance once, in its own transaction."""
    async with get_async_session_bypass_rls_context_manager() as session:
        await maintain_partitions(session)
        await session.commit()


async def _maintain_daily() -> None:
    """Run the maintenance now and then once a day, until cancelled."""
    while True:
        try:
            await run_partition_maintenance()
        except Exception as exc:
            logger.warning(
                "Trigger receipt partition maintenance failed; retrying tomorrow",
                error_type=type(exc).__name__,
                error=str(exc),
            )
        await asyncio.sleep(_INTERVAL.total_seconds())


@asynccontextmanager
async def trigger_receipt_partitions_lifespan() -> AsyncIterator[None]:
    """Maintain the partitions in the background while the worker runs."""
    task = asyncio.create_task(_maintain_daily())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
