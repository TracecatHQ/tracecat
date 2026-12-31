"""Roll queued ledger rows from ``agent_usage_pending`` into ``agent_usage_counter``.

An ``AFTER INSERT`` trigger on ``agent_usage_event`` queues each new row's
``(seq, created_at)`` in the writer's transaction. The background worker
drains the queue every ~1.5 seconds, looping without sleeping while a backlog
remains. Several workers may run at once: each batch claims disjoint keys with
``FOR UPDATE SKIP LOCKED``, deletes them, joins their ledger rows, and adds
them to the counters in one statement and one transaction. If the transaction
fails, the delete rolls back and the keys stay queued for the next tick. The
same transaction deletes the calls' budget holds; each tick without a backlog
also sweeps lapsed holds.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.metrics import (
    mark_usage_rollup_started,
    record_usage_rollup_batch,
    record_usage_rollup_failure,
    record_usage_rollup_lag,
    usage_rollup_seconds_since_success,
)
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.logger import logger

DEFAULT_BATCH_SIZE = 2_000
ROLLUP_INTERVAL_SECONDS = 1.5
LAG_WARN_SECONDS = 15.0
# Caps one tick so lag is still reported while a backlog drains.
MAX_BATCHES_PER_TICK = 10
_STATEMENT_TIMEOUT = sa.text("SET LOCAL statement_timeout = '30s'")

# Column limits: bigint token counters and Numeric(20, 10) cost.
_BIGINT_MAX = 2**63 - 1
_COST_USD_MAX = "9999999999.9999999999"
# Rows from writers that predate root attribution resolve their root session
# and preset from session lineage, by the same rule as the migration backfill.
_ROLLUP_BATCH_SQL = sa.text(
    f"""
    WITH claimed AS (
        -- ctid keeps the claim a TID lookup instead of a scan of the whole queue.
        DELETE FROM public.agent_usage_pending p
        WHERE p.ctid = ANY(ARRAY(
            SELECT ctid
            FROM public.agent_usage_pending
            ORDER BY seq, created_at
            LIMIT :batch_size
            FOR UPDATE SKIP LOCKED
        ))
        RETURNING p.seq, p.created_at
    ),
    calls AS (
        SELECT e.*
        FROM claimed c
        JOIN public.agent_usage_event e
          ON e.seq = c.seq AND e.created_at = c.created_at
    ),
    resolved AS (
        SELECT
            e.organization_id,
            e.workspace_id,
            e.credential_id,
            date_trunc('month', e.created_at AT TIME ZONE 'UTC')::date AS period_start,
            COALESCE(e.root_session_id, r.root_session_id, e.session_id)
                AS root_session_id,
            CASE
                WHEN e.root_session_id IS NOT NULL THEN e.root_preset_id
                WHEN r.root_session_id IS NOT NULL THEN r.root_preset_id
                ELSE e.agent_preset_id
            END AS root_preset_id,
            e.input_tokens,
            e.output_tokens,
            e.cache_read_tokens,
            e.cache_write_tokens,
            e.cost_usd
        FROM calls e
        LEFT JOIN LATERAL (
            SELECT root.root_session_id, root.root_preset_id
            FROM public.agent_session_usage_root(e.workspace_id, e.session_id) AS root
            WHERE e.root_session_id IS NULL
            -- OFFSET 0 stops flattening, so the filter gates the function call per row.
            OFFSET 0
        ) AS r ON true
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
        FROM resolved c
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
            (ARRAY_AGG(workspace_id) FILTER (WHERE workspace_id IS NOT NULL))[1],
            LEAST(SUM(input_tokens), {_BIGINT_MAX})::bigint AS input_tokens,
            LEAST(SUM(output_tokens), {_BIGINT_MAX})::bigint AS output_tokens,
            LEAST(SUM(cache_read_tokens), {_BIGINT_MAX})::bigint AS cache_read_tokens,
            LEAST(SUM(cache_write_tokens), {_BIGINT_MAX})::bigint AS cache_write_tokens,
            LEAST(SUM(cost_usd), {_COST_USD_MAX}) AS cost_usd,
            COUNT(*)::bigint AS call_count,
            SUM(unpriced)::bigint AS unpriced_call_count
        FROM expanded
        GROUP BY organization_id, scope_type, scope_id, period_start
        ORDER BY organization_id, scope_type, scope_id::text, period_start
        ON CONFLICT (organization_id, scope_type, scope_id, period_start)
        -- Saturate so one tenant's oversized usage can't fail the shared batch.
        DO UPDATE SET
            input_tokens = LEAST(public.agent_usage_counter.input_tokens::numeric + EXCLUDED.input_tokens, {_BIGINT_MAX})::bigint,
            output_tokens = LEAST(public.agent_usage_counter.output_tokens::numeric + EXCLUDED.output_tokens, {_BIGINT_MAX})::bigint,
            cache_read_tokens = LEAST(public.agent_usage_counter.cache_read_tokens::numeric + EXCLUDED.cache_read_tokens, {_BIGINT_MAX})::bigint,
            cache_write_tokens = LEAST(public.agent_usage_counter.cache_write_tokens::numeric + EXCLUDED.cache_write_tokens, {_BIGINT_MAX})::bigint,
            cost_usd = LEAST(public.agent_usage_counter.cost_usd + EXCLUDED.cost_usd, {_COST_USD_MAX}),
            call_count = public.agent_usage_counter.call_count + EXCLUDED.call_count,
            unpriced_call_count = public.agent_usage_counter.unpriced_call_count + EXCLUDED.unpriced_call_count
    )
    SELECT
        (SELECT COUNT(*) FROM claimed)::bigint,
        ARRAY(SELECT call_id FROM calls WHERE call_id IS NOT NULL)
    """
)

# Same transaction as the counters: a call's budget hold goes as its spend lands.
_SETTLE_BUDGET_HOLDS_SQL = sa.text(
    "SELECT public.release_agent_budget_reservations(NULL, :call_ids)"
)
_SWEEP_BUDGET_HOLDS_SQL = sa.text(
    "SELECT public.sweep_agent_budget_reservations(:limit)"
).bindparams(limit=DEFAULT_BATCH_SIZE)

# The next row the rollup claims, read through the primary key.
_OLDEST_PENDING_AGE_SQL = sa.text(
    """
    SELECT EXTRACT(EPOCH FROM (now() - enqueued_at))
    FROM public.agent_usage_pending
    ORDER BY seq, created_at
    LIMIT 1
    """
)


async def rollup_usage_pending_batch(session: AsyncSession) -> int:
    """Claim, delete, and add up to ``DEFAULT_BATCH_SIZE`` queued rows to counters.

    Runs inside the caller's transaction, which also settles the calls' budget
    holds; caller commits. Returns the claimed row count; a full batch tells
    the drain loop to continue.
    """
    batch = {"batch_size": DEFAULT_BATCH_SIZE}
    count, call_ids = (await session.execute(_ROLLUP_BATCH_SQL, batch)).one()
    if call_ids:
        await session.execute(_SETTLE_BUDGET_HOLDS_SQL, {"call_ids": call_ids})
    return int(count or 0)


async def oldest_pending_age_seconds(session: AsyncSession) -> float:
    """Return how long the oldest queued row has waited, or 0.0 if none."""
    age = await session.scalar(_OLDEST_PENDING_AGE_SQL)
    return max(float(age), 0.0) if age is not None else 0.0


async def drain_usage_pending() -> bool:
    """Roll up queued batches until a partial one or the tick cap, then measure lag.

    Returns whether a backlog remains, so the loop runs again without sleeping.
    """
    total_rows = 0
    backlog = False
    async with get_async_session_bypass_rls_context_manager() as session:
        for _ in range(MAX_BATCHES_PER_TICK):
            await session.execute(_STATEMENT_TIMEOUT)
            rows = await rollup_usage_pending_batch(session)
            await session.commit()
            record_usage_rollup_batch(rows)
            total_rows += rows
            backlog = rows >= DEFAULT_BATCH_SIZE
            if not backlog:
                break
        if not backlog:
            # A queued ledger row may still settle a lapsed hold.
            await session.execute(_SWEEP_BUDGET_HOLDS_SQL)
            await session.commit()
        lag_seconds = await oldest_pending_age_seconds(session)
    record_usage_rollup_lag(lag_seconds)
    if lag_seconds >= LAG_WARN_SECONDS:
        logger.warning(
            "Agent usage rollup lagging",
            rows_rolled_up=total_rows,
            oldest_row_age_seconds=round(lag_seconds, 2),
        )
    elif total_rows > 0:
        logger.debug(
            "Rolled up agent usage tick",
            rows_rolled_up=total_rows,
            oldest_row_age_seconds=round(lag_seconds, 2),
        )
    return backlog


async def _rollup_loop() -> None:
    """Drain the usage queue every ``ROLLUP_INTERVAL_SECONDS`` until cancelled."""
    while True:
        try:
            if await drain_usage_pending():
                continue
        except Exception as exc:
            # The last-success age keeps growing, so a failing job never looks healthy.
            since = usage_rollup_seconds_since_success()
            record_usage_rollup_failure()
            logger.warning(
                "Agent usage rollup failed; retrying next tick",
                error_type=type(exc).__name__,
                error=str(exc),
                seconds_since_last_success=round(since, 2)
                if since is not None
                else None,
            )
        await asyncio.sleep(ROLLUP_INTERVAL_SECONDS)


@asynccontextmanager
async def agent_usage_rollup_lifespan() -> AsyncIterator[None]:
    """Run the usage rollup loop in the background while the worker runs."""
    mark_usage_rollup_started()
    task = asyncio.create_task(_rollup_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
