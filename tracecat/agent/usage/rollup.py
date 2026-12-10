"""Add agent usage ledger rows to their sessions' running totals.

Writers only insert ``agent_usage`` rows. The background worker reads them in
``seq`` order past a cursor and adds each session's sums to its running
totals. A pass locks the one cursor row, so passes run one at a time across
replicas, and moves the cursor in the same transaction as the totals, so each
row counts exactly once.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from itertools import takewhile

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import AgentSession, AgentUsage, AgentUsageRollupCursor
from tracecat.logger import logger

BATCH_SIZE = 500
"""Most ledger rows one pass adds to session totals."""
IDLE_SECONDS = 10.0
"""Wait between passes once the backlog is drained."""
PASS_TIMEOUT_SECONDS = 60.0
"""Longest one pass may wait on the cursor lock and write its batch."""
COMMIT_LAG = timedelta(seconds=60)
"""Rows from here on wait: a lower seq can commit after a higher one, so a
ledger insert's transaction must last under half of this."""

_CURSOR_ID = 1


async def _lock_cursor(session: AsyncSession) -> AgentUsageRollupCursor:
    # The migration seeds the one cursor row.
    lock = (
        select(AgentUsageRollupCursor)
        .where(AgentUsageRollupCursor.id == _CURSOR_ID)
        .with_for_update()
    )
    return (await session.scalars(lock)).one()


async def roll_up_usage_batch(session: AsyncSession) -> int:
    """Add the next batch of ledger rows to session totals; the caller commits.

    Returns:
        The number of ledger rows added.
    """
    cursor = await _lock_cursor(session)
    # Fail fast on a busy session row; the pass retries with the cursor unmoved.
    await session.execute(text("SET LOCAL lock_timeout = '500ms'"))
    rows = (
        await session.execute(
            select(
                AgentUsage.seq,
                (AgentUsage.created_at < func.now() - COMMIT_LAG).label("settled"),
            )
            .where(AgentUsage.seq > cursor.last_seq)
            .order_by(AgentUsage.seq)
            .limit(BATCH_SIZE)
        )
    ).all()
    # Stop at the first unsettled row: the cursor must never pass a row that
    # has yet to be added.
    settled = list(takewhile(lambda row: row.settled, rows))
    if not settled:
        return 0
    cutoff_seq = settled[-1].seq
    totals = await session.execute(
        select(
            AgentUsage.session_id,
            func.sum(AgentUsage.input_tokens).label("input_tokens"),
            func.sum(AgentUsage.output_tokens).label("output_tokens"),
            func.sum(AgentUsage.cache_read_tokens).label("cache_read_tokens"),
            func.sum(AgentUsage.cache_write_tokens).label("cache_write_tokens"),
            func.coalesce(func.sum(AgentUsage.cost_usd), 0).label("cost_usd"),
            func.count()
            .filter(AgentUsage.cost_usd.is_(None))
            .label("unpriced_call_count"),
        )
        .where(AgentUsage.seq > cursor.last_seq, AgentUsage.seq <= cutoff_seq)
        .group_by(AgentUsage.session_id)
        # Sorted, so concurrent session writers always meet these locks in one order.
        .order_by(AgentUsage.session_id)
    )
    for sums in totals:
        # A deleted session matches no row; its usage stays in the ledger.
        await session.execute(
            update(AgentSession)
            .where(AgentSession.id == sums.session_id)
            .values(
                input_tokens=AgentSession.input_tokens + sums.input_tokens,
                output_tokens=AgentSession.output_tokens + sums.output_tokens,
                cache_read_tokens=AgentSession.cache_read_tokens
                + sums.cache_read_tokens,
                cache_write_tokens=AgentSession.cache_write_tokens
                + sums.cache_write_tokens,
                cost_usd=AgentSession.cost_usd + sums.cost_usd,
                unpriced_call_count=AgentSession.unpriced_call_count
                + sums.unpriced_call_count,
                # Usage is not session activity; keep the onupdate timestamp.
                updated_at=AgentSession.updated_at,
            )
            .execution_options(synchronize_session=False)
        )
    cursor.last_seq = cutoff_seq
    return len(settled)


async def roll_up_usage() -> None:
    """Add batches until the backlog is drained, each in its own transaction."""
    while True:
        async with (
            asyncio.timeout(PASS_TIMEOUT_SECONDS),
            get_async_session_bypass_rls_context_manager() as session,
        ):
            added = await roll_up_usage_batch(session)
            await session.commit()
        if added < BATCH_SIZE:
            return


async def _roll_up_continuously() -> None:
    while True:
        try:
            await roll_up_usage()
        except Exception as exc:
            logger.warning(
                "Agent usage rollup failed; retrying",
                error_type=type(exc).__name__,
                error=str(exc),
            )
        await asyncio.sleep(IDLE_SECONDS)


@asynccontextmanager
async def agent_usage_rollup_lifespan() -> AsyncIterator[None]:
    """Roll usage up into session totals in the background while the worker runs."""
    task = asyncio.create_task(_roll_up_continuously())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
