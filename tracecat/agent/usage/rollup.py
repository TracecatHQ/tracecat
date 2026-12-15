"""Roll up ``agent_usage_outbox`` rows into ``agent_usage_counter``.

Each completed LLM call appends one row to ``agent_usage_outbox`` in the same
transaction as ``agent_usage_event``. The background worker drains the outbox
every ~1.5 seconds (looping without sleeping while a backlog remains). Multiple
workers run concurrently: each batch claims disjoint rows with
``FOR UPDATE SKIP LOCKED``, deletes them, aggregates per scope in canonical
key order, and upsert-adds into ``agent_usage_counter`` in one statement and
one transaction. If a transaction fails, the delete rolls back and the rows
stay in the outbox for the next tick.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.metrics import record_usage_outbox_rollup
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.logger import logger

DEFAULT_BATCH_SIZE = 2_000
ROLLUP_INTERVAL_SECONDS = 1.5
LAG_WARN_SECONDS = 15.0
_STATEMENT_TIMEOUT = sa.text("SET LOCAL statement_timeout = '30s'")

_ROLLUP_BATCH_SQL = sa.text(
    """
    WITH claimed AS (
        DELETE FROM public.agent_usage_outbox
        WHERE id IN (
            SELECT id
            FROM public.agent_usage_outbox
            ORDER BY id
            LIMIT :batch_size
            FOR UPDATE SKIP LOCKED
        )
        RETURNING
            organization_id,
            workspace_id,
            root_session_id,
            root_preset_id,
            credential_id,
            period_start,
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            cost_usd
    ),
    expanded AS (
        SELECT
            c.organization_id,
            s.scope_type,
            s.scope_id,
            s.scope_workspace_id AS workspace_id,
            c.period_start,
            c.input_tokens,
            c.output_tokens,
            c.cache_read_tokens,
            c.cache_write_tokens,
            COALESCE(c.cost_usd, 0) AS cost_usd,
            CASE WHEN c.cost_usd IS NULL THEN 1 ELSE 0 END AS unpriced
        FROM claimed c
        CROSS JOIN LATERAL (
            VALUES
                ('organization'::varchar(32), c.organization_id, NULL::uuid),
                ('workspace'::varchar(32), c.workspace_id, c.workspace_id),
                ('session'::varchar(32), c.root_session_id, c.workspace_id),
                ('agent_preset'::varchar(32), c.root_preset_id, c.workspace_id),
                ('credential'::varchar(32), c.credential_id, NULL::uuid)
        ) AS s(scope_type, scope_id, scope_workspace_id)
        WHERE s.scope_id IS NOT NULL
    ),
    upserted AS (
        INSERT INTO public.agent_usage_counter (
            organization_id,
            scope_type,
            scope_id,
            period_start,
            workspace_id,
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            cost_usd,
            call_count,
            unpriced_call_count
        )
        SELECT
            organization_id,
            scope_type,
            scope_id,
            period_start,
            workspace_id,
            SUM(input_tokens)::bigint AS input_tokens,
            SUM(output_tokens)::bigint AS output_tokens,
            SUM(cache_read_tokens)::bigint AS cache_read_tokens,
            SUM(cache_write_tokens)::bigint AS cache_write_tokens,
            SUM(cost_usd) AS cost_usd,
            COUNT(*)::bigint AS call_count,
            SUM(unpriced)::bigint AS unpriced_call_count
        FROM expanded
        GROUP BY organization_id, scope_type, scope_id, period_start, workspace_id
        ORDER BY organization_id, scope_type, scope_id::text, period_start
        ON CONFLICT (organization_id, scope_type, scope_id, period_start)
        DO UPDATE SET
            input_tokens = public.agent_usage_counter.input_tokens + EXCLUDED.input_tokens,
            output_tokens = public.agent_usage_counter.output_tokens + EXCLUDED.output_tokens,
            cache_read_tokens = public.agent_usage_counter.cache_read_tokens + EXCLUDED.cache_read_tokens,
            cache_write_tokens = public.agent_usage_counter.cache_write_tokens + EXCLUDED.cache_write_tokens,
            cost_usd = public.agent_usage_counter.cost_usd + EXCLUDED.cost_usd,
            call_count = public.agent_usage_counter.call_count + EXCLUDED.call_count,
            unpriced_call_count = public.agent_usage_counter.unpriced_call_count + EXCLUDED.unpriced_call_count
    )
    SELECT COUNT(*)::bigint FROM claimed
    """
)

_OLDEST_OUTBOX_AGE_SQL = sa.text(
    """
    SELECT EXTRACT(EPOCH FROM (now() - created_at))
    FROM public.agent_usage_outbox
    ORDER BY id
    LIMIT 1
    """
)


@dataclass(frozen=True, slots=True)
class RollupTickStats:
    """Summary of one background rollup tick."""

    rows: int
    lag_seconds: float


async def rollup_usage_outbox_batch(
    session: AsyncSession,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> int:
    """Claim, delete, and fold up to ``batch_size`` outbox rows into counters.

    Runs in one SQL statement inside the caller's transaction; caller commits.
    """
    count = await session.scalar(_ROLLUP_BATCH_SQL, {"batch_size": batch_size})
    return int(count or 0)


async def oldest_outbox_age_seconds(session: AsyncSession) -> float:
    """Return age in seconds of the oldest unrolled outbox row, or 0.0 if empty."""
    age = await session.scalar(_OLDEST_OUTBOX_AGE_SQL)
    return max(float(age), 0.0) if age is not None else 0.0


async def drain_usage_outbox(
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> RollupTickStats:
    """Drain backlogged outbox batches until a partial/empty batch, then measure lag after commit."""
    total_rows = 0
    while True:
        async with get_async_session_bypass_rls_context_manager() as session:
            await session.execute(_STATEMENT_TIMEOUT)
            rows = await rollup_usage_outbox_batch(session, batch_size=batch_size)
            await session.commit()
        total_rows += rows
        if rows < batch_size:
            break
    async with get_async_session_bypass_rls_context_manager() as session:
        lag_seconds = await oldest_outbox_age_seconds(session)
    record_usage_outbox_rollup(rows=total_rows, lag_seconds=lag_seconds)
    if lag_seconds >= LAG_WARN_SECONDS:
        logger.warning(
            "Agent usage outbox rollup lagging",
            rows_rolled_up=total_rows,
            oldest_row_age_seconds=round(lag_seconds, 2),
        )
    elif total_rows > 0:
        logger.debug(
            "Rolled up agent usage outbox tick",
            rows_rolled_up=total_rows,
            oldest_row_age_seconds=round(lag_seconds, 2),
        )
    return RollupTickStats(rows=total_rows, lag_seconds=lag_seconds)


async def _rollup_loop() -> None:
    """Drain the usage outbox every ``ROLLUP_INTERVAL_SECONDS`` until cancelled."""
    while True:
        try:
            await drain_usage_outbox()
        except Exception as exc:
            logger.warning(
                "Agent usage outbox rollup failed; retrying next tick",
                error_type=type(exc).__name__,
                error=str(exc),
            )
        await asyncio.sleep(ROLLUP_INTERVAL_SECONDS)


@asynccontextmanager
async def agent_usage_outbox_rollup_lifespan() -> AsyncIterator[None]:
    """Run the usage outbox rollup loop in the background while the worker runs."""
    task = asyncio.create_task(_rollup_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
