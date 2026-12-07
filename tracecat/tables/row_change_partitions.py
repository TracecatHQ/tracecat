"""Keep ``table_row_change`` partitioned ahead of time and within retention.

The background worker runs the maintenance once when it starts and then once
a day, in a plain asyncio task. Each run calls
``maintain_table_row_change_partitions`` (a database function the migration
installs), which creates the monthly partitions for this month and the next
three, and drops months that ended more than
``TRACECAT__TABLE_ROW_CHANGE_RETENTION_DAYS`` ago. A failed run is logged and
tried again the next day; meanwhile the DEFAULT partition catches new rows.
The function takes an advisory lock and skips partitions that exist, so
several workers can run it at the same time.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.logger import logger

MONTHS_AHEAD = 3
"""Months after the current one that always have a partition."""
_INTERVAL = timedelta(days=1)


async def maintain_partitions(session: AsyncSession, *, retention_days: int) -> None:
    """Create the coming months' partitions and drop the expired ones.

    Args:
        session: Any session; the function runs as its owner.
        retention_days: Drop months that ended more than this many days ago.
    """
    await session.execute(
        sa.text("SELECT public.maintain_table_row_change_partitions(:months, :days)"),
        {"months": MONTHS_AHEAD, "days": retention_days},
    )


async def run_partition_maintenance() -> None:
    """Run the partition maintenance once, in its own transaction."""
    async with get_async_session_bypass_rls_context_manager() as session:
        await maintain_partitions(
            session, retention_days=config.TRACECAT__TABLE_ROW_CHANGE_RETENTION_DAYS
        )
        await session.commit()


async def _maintain_daily() -> None:
    """Run the maintenance now and then once a day, until cancelled."""
    while True:
        try:
            await run_partition_maintenance()
        except Exception as exc:
            logger.warning(
                "Table row history partition maintenance failed; retrying tomorrow",
                error_type=type(exc).__name__,
                error=str(exc),
            )
        await asyncio.sleep(_INTERVAL.total_seconds())


@asynccontextmanager
async def row_change_partitions_lifespan() -> AsyncIterator[None]:
    """Maintain the partitions in the background while the worker runs."""
    task = asyncio.create_task(_maintain_daily())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
