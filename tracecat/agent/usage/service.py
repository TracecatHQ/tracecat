"""Record LLM calls in the agent usage ledger and their sessions' totals.

A trigger queues each new ledger row in ``agent_usage_pending``; the background
worker rolls queued rows into ``agent_usage_counter`` (~1-2 s lag).
"""

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import asyncpg
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import Insert as PostgresInsert
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential,
)

from tracecat.agent.catalog.server_facts import resolve_catalog_row_facts
from tracecat.agent.metrics import record_usage_record_failure
from tracecat.agent.usage.lineage import resolve_session_usage_root
from tracecat.agent.usage.pricing import cost_at_catalog_rates
from tracecat.agent.usage.types import (
    LLMCallTarget,
    LLMUsage,
    LLMUsageAttribution,
)
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.errors import find_db_error
from tracecat.db.models import (
    AgentCatalog,
    AgentSession,
    AgentSessionUsage,
    AgentUsageEvent,
)
from tracecat.executor.platform_errors import is_transient_db_error
from tracecat.identifiers import InternalServiceID
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService

# Bounds the whole write, all attempts and backoff included.
_RECORD_TIMEOUT_SECONDS = 10
_RECORD_MAX_ATTEMPTS = 4
# A lock wait fails fast as a retryable error; 4 waits plus backoff fit the deadline.
_LOCK_TIMEOUT = text("SET LOCAL lock_timeout = '2s'")
_RECORD_RETRY_BASE_SECONDS = 0.25
_TOTAL_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
)

__all__ = [
    "AgentUsageService",
    "record_llm_usage",
]

_TRANSIENT_PG_ERRORS: tuple[type[BaseException], ...] = (
    asyncpg.LockNotAvailableError,
    asyncpg.DeadlockDetectedError,
    asyncpg.ReadOnlySQLTransactionError,
    asyncpg.InsufficientResourcesError,
)


def _is_transient_usage_write_error(exc: BaseException) -> bool:
    """Return whether a usage write failure is transient and safe to retry."""
    # Usage writes are idempotent, so lock timeouts are retried here unlike the shared helper.
    return is_transient_db_error(exc) or any(
        find_db_error(exc, err_type) is not None for err_type in _TRANSIENT_PG_ERRORS
    )


def _add_to_session_usage(ledger_insert: PostgresInsert) -> PostgresInsert:
    """Wrap one ledger insert so the same statement adds it to its session's totals.

    ``ON CONFLICT (call_id, created_at) DO NOTHING`` makes retries idempotent:
    a duplicate call returns no row from ``call``, so it adds nothing to
    ``agent_session_usage`` and fires no queue trigger. A missing or
    concurrently deleted session still records the ledger row.
    """
    call = (
        ledger_insert.on_conflict_do_nothing(
            index_elements=[AgentUsageEvent.call_id, AgentUsageEvent.created_at]
        )
        .returning(
            AgentUsageEvent.session_id,
            AgentUsageEvent.workspace_id,
            AgentUsageEvent.input_tokens,
            AgentUsageEvent.output_tokens,
            AgentUsageEvent.cache_read_tokens,
            AgentUsageEvent.cache_write_tokens,
            AgentUsageEvent.cost_usd,
        )
        .cte("call")
    )
    totals = postgres_insert(AgentSessionUsage).from_select(
        ["session_id", "workspace_id", *_TOTAL_COLUMNS],
        select(
            call.c.session_id,
            call.c.workspace_id,
            call.c.input_tokens,
            call.c.output_tokens,
            call.c.cache_read_tokens,
            call.c.cache_write_tokens,
            call.c.cost_usd,
        )
        .join(
            AgentSession,
            and_(
                AgentSession.id == call.c.session_id,
                AgentSession.workspace_id == call.c.workspace_id,
            ),
        )
        # Blocks a concurrent session delete; one that commits first drops the row.
        .with_for_update(read=True, key_share=True, of=AgentSession),
    )
    columns = AgentSessionUsage.__table__.c
    sums = {name: columns[name] + totals.excluded[name] for name in _TOTAL_COLUMNS}
    # Unpriced calls leave cost unchanged, and the first priced call sets it.
    sums["cost_usd"] = func.coalesce(
        sums["cost_usd"], columns.cost_usd, totals.excluded.cost_usd
    )
    return totals.on_conflict_do_update(
        index_elements=[AgentSessionUsage.session_id], set_=sums
    )


class AgentUsageService(BaseWorkspaceService):
    """Append LLM calls to the agent usage ledger."""

    service_name = "agent_usage"

    async def add_llm_call(
        self,
        attribution: LLMUsageAttribution,
        *,
        service_id: InternalServiceID,
        target: LLMCallTarget,
        usage: LLMUsage,
        call_id: uuid.UUID,
        created_at: datetime,
    ) -> None:
        """Insert a completed call's ledger row and add it to its session's totals.

        Cost is priced at the catalog row's list rates; without them, or
        without a catalog row, ``cost_usd`` is null. Subagent calls keep child
        attribution in ``session_id`` and ``agent_preset_id`` and record the
        root session and root preset that the counter rollup charges.
        """
        cost = await self._catalog_cost(target.catalog_id, usage)
        preset = target.subagent_preset
        preset_id, preset_version_id = (
            (preset.preset_id, preset.preset_version_id)
            if preset
            else (attribution.agent_preset_id, attribution.agent_preset_version_id)
        )
        if (root_session_id := attribution.root_session_id) is not None:
            is_child = root_session_id != attribution.session_id
            # A child never falls back to its own preset: it charges the root's.
            root_preset_id = (
                attribution.root_preset_id
                if is_child
                else attribution.root_preset_id or attribution.agent_preset_id
            )
        else:
            # Claims without root lineage, such as completions: walk session lineage.
            root_session_id, root_preset_id = await resolve_session_usage_root(
                self.session,
                workspace_id=self.workspace_id,
                session_id=attribution.session_id,
            )
        ledger_insert = postgres_insert(AgentUsageEvent).values(
            created_at=created_at,
            call_id=call_id,
            organization_id=self.organization_id,
            workspace_id=self.workspace_id,
            session_id=attribution.session_id,
            root_session_id=root_session_id,
            root_preset_id=root_preset_id,
            credential_id=target.credential_id,
            run_id=attribution.run_id,
            user_id=attribution.user_id,
            agent_preset_id=preset_id,
            agent_preset_version_id=preset_version_id,
            entity_type=attribution.entity_type,
            entity_id=attribution.entity_id,
            model_provider=target.model_provider,
            model_name=target.model_name,
            catalog_id=target.catalog_id,
            service_id=service_id,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            cost_usd=cost,
        )
        await self.session.execute(_add_to_session_usage(ledger_insert))

    async def _catalog_cost(
        self, catalog_id: uuid.UUID | None, usage: LLMUsage
    ) -> Decimal | None:
        """Price ``usage`` at a visible catalog row's resolved list rates."""
        if catalog_id is None:
            return None
        row = (
            await self.session.execute(
                select(
                    AgentCatalog.organization_id,
                    AgentCatalog.model_provider,
                    AgentCatalog.model_metadata,
                    AgentCatalog.matched_model_id,
                    AgentCatalog.match_source,
                ).where(
                    AgentCatalog.id == catalog_id,
                    or_(
                        AgentCatalog.organization_id == self.organization_id,
                        AgentCatalog.organization_id.is_(None),
                    ),
                )
            )
        ).one_or_none()
        if row is None:
            return None
        (
            organization_id,
            model_provider,
            metadata,
            matched_model_id,
            match_source,
        ) = row
        facts = resolve_catalog_row_facts(
            metadata,
            organization_id=organization_id,
            model_provider=model_provider,
            matched_model_id=matched_model_id,
            match_source=match_source,
        )
        return (
            None
            if not facts.price_rates
            else cost_at_catalog_rates(usage, facts.price_rates)
        )


async def record_llm_usage(
    attribution: LLMUsageAttribution,
    *,
    service_id: InternalServiceID,
    target: LLMCallTarget,
    usage: LLMUsage,
    call_id: uuid.UUID,
    created_at: datetime,
) -> None:
    """Record one LLM call idempotently, retrying transient DB failures with backoff."""
    if usage.is_empty:
        # A call that reported no usage is not counted.
        return
    resolved_created_at = created_at.astimezone(UTC)
    role = Role(
        type="service",
        user_id=None,
        service_id=service_id,
        workspace_id=attribution.workspace_id,
        organization_id=attribution.organization_id,
        scopes=SERVICE_PRINCIPAL_SCOPES[service_id],
    )

    def _log_retry(retry_state: RetryCallState) -> None:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        delay = retry_state.next_action.sleep if retry_state.next_action else 0.0
        logger.warning(
            "Transient failure recording LLM usage; retrying",
            session_id=str(attribution.session_id),
            call_id=str(call_id),
            service_id=service_id,
            attempt=retry_state.attempt_number,
            retry_delay_seconds=delay,
            error_type=type(exc).__name__ if exc is not None else "unknown",
        )

    attempts = 0
    try:
        async with asyncio.timeout(_RECORD_TIMEOUT_SECONDS):
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(_RECORD_MAX_ATTEMPTS)
                | stop_after_delay(_RECORD_TIMEOUT_SECONDS),
                wait=wait_exponential(
                    multiplier=_RECORD_RETRY_BASE_SECONDS, exp_base=2
                ),
                retry=retry_if_exception(_is_transient_usage_write_error),
                before_sleep=_log_retry,
                reraise=True,
            ):
                with attempt:
                    attempts = attempt.retry_state.attempt_number
                    async with AgentUsageService.with_session(role=role) as service:
                        await service.session.execute(_LOCK_TIMEOUT)
                        await service.add_llm_call(
                            attribution,
                            service_id=service_id,
                            target=target,
                            usage=usage,
                            call_id=call_id,
                            created_at=resolved_created_at,
                        )
                        await service.session.commit()
    except Exception as exc:
        record_usage_record_failure(service_id=service_id)
        logger.error(
            "Failed to record LLM usage",
            session_id=str(attribution.session_id),
            call_id=str(call_id),
            catalog_id=str(target.catalog_id) if target.catalog_id else None,
            workspace_id=str(attribution.workspace_id),
            service_id=service_id,
            attempts=attempts,
            error_type=type(exc).__name__,
        )
