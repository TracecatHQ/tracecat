"""Resolve per-token model prices from agent catalog metadata."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.usage.parsers import finite_number
from tracecat.agent.usage.types import ModelPrice, TokenRates
from tracecat.db.models import AgentCatalog


def _rate(metadata: Mapping[str, Any], key: str) -> float | None:
    number = finite_number(metadata.get(key))
    return float(number) if number is not None and number >= 0 else None


def token_rates_from_metadata(
    model_metadata: Mapping[str, Any] | None,
) -> TokenRates | None:
    """Extract per-token rates from catalog metadata, or None when unpriced.

    Both input and output rates are required. Missing cache read/write rates
    fall back to the input rate.
    """
    if not model_metadata:
        return None
    input_rate = _rate(model_metadata, "input_cost_per_token")
    output_rate = _rate(model_metadata, "output_cost_per_token")
    if input_rate is None or output_rate is None:
        return None
    cache_read = _rate(model_metadata, "cache_read_input_token_cost")
    cache_write = _rate(model_metadata, "cache_creation_input_token_cost")
    return TokenRates(
        input_cost_per_token=input_rate,
        output_cost_per_token=output_rate,
        cache_read_input_token_cost=(input_rate if cache_read is None else cache_read),
        cache_creation_input_token_cost=(
            input_rate if cache_write is None else cache_write
        ),
    )


def model_price_from_metadata(
    model_provider: str,
    model_metadata: Mapping[str, Any] | None,
) -> ModelPrice:
    """Build a ``ModelPrice`` for a catalog row."""
    return ModelPrice(
        model_provider=model_provider,
        rates=token_rates_from_metadata(model_metadata),
    )


async def load_catalog_model_prices(
    session: AsyncSession,
    *,
    org_id: UUID,
    catalog_ids: Collection[UUID],
) -> dict[UUID, ModelPrice]:
    """Load catalog prices visible to ``org_id`` keyed by catalog ID."""
    ids = set(catalog_ids)
    if not ids:
        return {}
    rows = (
        (
            await session.execute(
                select(
                    AgentCatalog.id,
                    AgentCatalog.model_provider,
                    AgentCatalog.model_metadata,
                ).where(
                    AgentCatalog.id.in_(ids),
                    or_(
                        AgentCatalog.organization_id == org_id,
                        AgentCatalog.organization_id.is_(None),
                    ),
                )
            )
        )
        .tuples()
        .all()
    )
    return {
        catalog_id: model_price_from_metadata(model_provider, metadata)
        for catalog_id, model_provider, metadata in rows
    }
