"""Add agent usage ledger rows to their sessions' running totals.

Writers only insert ``agent_usage`` rows. The background worker reads them in
``seq`` order past a cursor and adds each session's sums to its running
totals. A pass locks the one cursor row, so passes run one at a time across
replicas, and moves the cursor in the same transaction as the totals, so each
row counts exactly once.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from itertools import takewhile

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import AgentSession, AgentUsage, AgentUsageRollupCursor
from tracecat.logger import logger

BATCH_SIZE = 500
"""Most ledger rows one pass adds to session totals."""
IDLE_SECONDS = 10.0
"""Wait between passes once the backlog is drained."""
COMMIT_LAG = timedelta(seconds=60)
"""Rows from here on wait: a lower seq can commit after a higher one, so a
ledger insert's transaction must last under half of this."""

_CURSOR_ID = 1


@dataclass(slots=True)
class _SessionTotals:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    unpriced_call_count: int = 0


async def _lock_cursor(session: AsyncSession) -> AgentUsageRollupCursor:
    lock = (
        select(AgentUsageRollupCursor)
        .where(AgentUsageRollupCursor.id == _CURSOR_ID)
        .with_for_update()
    )
    if (cursor := await session.scalar(lock)) is not None:
        return cursor
    # The migration seeds the row; this covers a database made another way.
    await session.execute(
        insert(AgentUsageRollupCursor)
        .values(id=_CURSOR_ID)
        .on_conflict_do_nothing(index_elements=["id"])
    )
    return (await session.scalars(lock)).one()


async def roll_up_usage_batch(session: AsyncSession, *, limit: int = BATCH_SIZE) -> int:
    """Add the next batch of ledger rows to session totals; the caller commits.

    Returns:
        The number of ledger rows added.
    """
    cursor = await _lock_cursor(session)
    rows = (
        await session.execute(
            select(
                AgentUsage.seq,
                AgentUsage.session_id,
                AgentUsage.input_tokens,
                AgentUsage.output_tokens,
                AgentUsage.cache_read_tokens,
                AgentUsage.cache_write_tokens,
                AgentUsage.cost_usd,
                (AgentUsage.created_at < func.now() - COMMIT_LAG).label("settled"),
            )
            .where(AgentUsage.seq > cursor.last_seq)
            .order_by(AgentUsage.seq)
            .limit(limit)
        )
    ).all()
    # Stop at the first unsettled row: the cursor must never pass a row that
    # has yet to be added.
    rows = list(takewhile(lambda row: row.settled, rows))
    if not rows:
        return 0
    totals: dict[uuid.UUID, _SessionTotals] = {}
    for row in rows:
        sums = totals.setdefault(row.session_id, _SessionTotals())
        sums.input_tokens += row.input_tokens
        sums.output_tokens += row.output_tokens
        sums.cache_read_tokens += row.cache_read_tokens
        sums.cache_write_tokens += row.cache_write_tokens
        if row.cost_usd is None:
            sums.unpriced_call_count += 1
        else:
            sums.cost_usd += row.cost_usd
    # Sorted, so concurrent session writers always meet these locks in one order.
    for session_id in sorted(totals):
        sums = totals[session_id]
        # A deleted session matches no row; its usage stays in the ledger.
        await session.execute(
            update(AgentSession)
            .where(AgentSession.id == session_id)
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
    cursor.last_seq = rows[-1].seq
    return len(rows)


async def roll_up_usage() -> int:
    """Add batches until the backlog is drained, each in its own transaction.

    Returns:
        The number of ledger rows added.
    """
    total = 0
    while True:
        async with get_async_session_bypass_rls_context_manager() as session:
            added = await roll_up_usage_batch(session)
            await session.commit()
        total += added
        if added < BATCH_SIZE:
            return total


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
