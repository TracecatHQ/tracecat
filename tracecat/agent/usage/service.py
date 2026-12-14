"""Record LLM calls in the agent usage ledger and their sessions' totals."""

import asyncio
import re
import uuid
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from sqlalchemy import Insert, and_, func, insert, or_, select, text
from sqlalchemy.dialects.postgresql import insert as postgres_insert

from tracecat.agent.catalog.server_facts import resolve_catalog_row_facts
from tracecat.agent.catalog.types import TOKEN_RATE_METADATA_KEYS
from tracecat.agent.metrics import record_usage_record_failure
from tracecat.agent.usage.parsers import finite_number
from tracecat.agent.usage.types import LLMCallTarget, LLMUsage, LLMUsageAttribution
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import (
    AgentCatalog,
    AgentSession,
    AgentSessionUsage,
    AgentUsageEvent,
)
from tracecat.identifiers import InternalServiceID
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService

# Bounds the whole write, including pool waits and session open, on the hot path.
_RECORD_TIMEOUT_SECONDS = 10
# Bounds hot-path waits on the totals row lock and the session key-share lock.
_STATEMENT_TIMEOUT = text(f"SET LOCAL statement_timeout = '{_RECORD_TIMEOUT_SECONDS}s'")
_TOTAL_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
)
# Catalog long-context rate keys, e.g. ``input_cost_per_token_above_200k_tokens``.
_LONG_CONTEXT_RATE_KEY = re.compile(
    rf"(?P<rate>{'|'.join(TOKEN_RATE_METADATA_KEYS)})"
    r"_above_(?P<threshold>\d+)(?P<thousands>k?)_tokens"
)


def _rate_value(raw: object) -> Decimal | None:
    number = finite_number(raw)
    return Decimal(str(number)) if number is not None and number >= 0 else None


def _rate(metadata: Mapping[str, Any], key: str) -> Decimal | None:
    return _rate_value(metadata.get(key))


def _long_context_tiers(
    metadata: Mapping[str, Any],
) -> dict[int, dict[str, Decimal]]:
    """Collect valid long-context rate tiers keyed by threshold token count."""
    tiers: dict[int, dict[str, Decimal]] = {}
    for key, raw in metadata.items():
        if (
            not isinstance(key, str)
            or (match := _LONG_CONTEXT_RATE_KEY.fullmatch(key)) is None
        ):
            continue
        rate = _rate_value(raw)
        if rate is None:
            continue
        threshold = int(match["threshold"]) * (1000 if match["thousands"] else 1)
        if threshold <= 0:
            continue
        tiers.setdefault(threshold, {})[match["rate"]] = rate
    return {
        threshold: tier
        for threshold, tier in tiers.items()
        if "input_cost_per_token" in tier
    }


def cost_at_catalog_rates(
    usage: LLMUsage, model_metadata: Mapping[str, Any]
) -> Decimal | None:
    """Price ``usage`` at a catalog row's per-token list rates.

    A call whose total input exceeds the row's long-context threshold is priced
    entirely at tier rates, falling back per token type to the base rate. A
    missing cache rate falls back to the input rate in effect. Rows with more
    than one threshold, or without both base input and output rates, return None.
    """
    tiers = _long_context_tiers(model_metadata)
    if len(tiers) > 1:
        logger.warning(
            "Rejected catalog rates with more than one long-context threshold",
            thresholds=sorted(tiers),
        )
        return None
    input_rate = _rate(model_metadata, "input_cost_per_token")
    output_rate = _rate(model_metadata, "output_cost_per_token")
    if input_rate is None or output_rate is None:
        return None
    cache_read_rate = _rate(model_metadata, "cache_read_input_token_cost")
    cache_write_rate = _rate(model_metadata, "cache_creation_input_token_cost")
    if tiers:
        threshold_tokens, tier_rates = next(iter(tiers.items()))
        if usage.total_input_tokens > threshold_tokens:
            input_rate = tier_rates.get("input_cost_per_token", input_rate)
            output_rate = tier_rates.get("output_cost_per_token", output_rate)
            cache_read_rate = tier_rates.get(
                "cache_read_input_token_cost", cache_read_rate
            )
            cache_write_rate = tier_rates.get(
                "cache_creation_input_token_cost", cache_write_rate
            )
    return (
        usage.input_tokens * input_rate
        + usage.output_tokens * output_rate
        + usage.cache_read_tokens
        * (input_rate if cache_read_rate is None else cache_read_rate)
        + usage.cache_write_tokens
        * (input_rate if cache_write_rate is None else cache_write_rate)
    )


def _add_to_session_usage(ledger_insert: Insert) -> Insert:
    """Wrap a ledger insert so the same statement adds it to its session's totals.

    A session that does not exist, is in another workspace, or is deleted
    concurrently gets no totals.
    """
    call = ledger_insert.returning(
        AgentUsageEvent.session_id,
        AgentUsageEvent.workspace_id,
        AgentUsageEvent.input_tokens,
        AgentUsageEvent.output_tokens,
        AgentUsageEvent.cache_read_tokens,
        AgentUsageEvent.cache_write_tokens,
        AgentUsageEvent.cost_usd,
    ).cte("call")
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
    ) -> None:
        """Insert a completed call's ledger row and add it to its session's totals.

        Cost is priced at the catalog row's list rates; without them, or
        without a catalog row, ``cost_usd`` is null.
        """
        cost = await self._catalog_cost(target.catalog_id, usage)
        preset = target.subagent_preset
        preset_id, preset_version_id = (
            (preset.preset_id, preset.preset_version_id)
            if preset
            else (attribution.agent_preset_id, attribution.agent_preset_version_id)
        )
        ledger_insert = insert(AgentUsageEvent).values(
            organization_id=self.organization_id,
            workspace_id=self.workspace_id,
            session_id=attribution.session_id,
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
                    AgentCatalog.model_metadata,
                    AgentCatalog.matched_base_model,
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
        metadata, matched_base_model = row
        facts = resolve_catalog_row_facts(
            metadata, matched_base_model=matched_base_model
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
) -> None:
    """Record one LLM call in the usage ledger; failures are logged, never raised."""
    if usage.is_empty:
        # A call that reported no usage is not counted.
        return
    role = Role(
        type="service",
        user_id=None,
        service_id=service_id,
        workspace_id=attribution.workspace_id,
        organization_id=attribution.organization_id,
        scopes=SERVICE_PRINCIPAL_SCOPES[service_id],
    )
    try:
        async with (
            asyncio.timeout(_RECORD_TIMEOUT_SECONDS),
            AgentUsageService.with_session(role=role) as service,
        ):
            await service.session.execute(_STATEMENT_TIMEOUT)
            await service.add_llm_call(
                attribution, service_id=service_id, target=target, usage=usage
            )
            await service.session.commit()
    except Exception as exc:
        record_usage_record_failure(service_id=service_id)
        logger.warning(
            "Failed to record LLM usage",
            session_id=str(attribution.session_id),
            catalog_id=str(target.catalog_id) if target.catalog_id else None,
            workspace_id=str(attribution.workspace_id),
            service_id=service_id,
            error_type=type(exc).__name__,
        )
