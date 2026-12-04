"""Persistence helpers for ``agent_catalog_pricing``."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import and_, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.catalog.pricing import (
    CatalogPricing,
    PricingSource,
    optional_rate_decimal,
    rate_decimal,
    split_pricing_rows,
    token_rates_from_pricing_row,
)
from tracecat.agent.catalog.schemas import AgentCatalogTokenRates
from tracecat.agent.catalog.types import MODEL_REFERENCE_METADATA_KEYS
from tracecat.db.models import AgentCatalog, AgentCatalogPricing

_PRICING_CONFLICT_COLUMNS = ("catalog_id", "organization_id", "source")


class PricingRowValues(TypedDict):
    """Typed row shape passed to ``insert(AgentCatalogPricing).values(...)``."""

    organization_id: UUID | None
    catalog_id: UUID
    source: str
    input_cost_per_token: Decimal
    output_cost_per_token: Decimal
    cache_read_input_token_cost: Decimal | None
    cache_creation_input_token_cost: Decimal | None


@dataclass(frozen=True, slots=True)
class CatalogPricingContext:
    """Catalog metadata and stored pricing rows for one LLM call."""

    catalog_organization_id: UUID | None
    model_provider: str
    model_metadata: dict[str, Any]
    pricing: CatalogPricing


def build_pricing_row_values(
    *,
    catalog_id: UUID,
    organization_id: UUID | None,
    source: PricingSource,
    rates: AgentCatalogTokenRates,
) -> PricingRowValues:
    """Build typed DB insert values for one ``agent_catalog_pricing`` row."""
    return {
        "organization_id": organization_id,
        "catalog_id": catalog_id,
        "source": source.value,
        "input_cost_per_token": rate_decimal(rates.input_cost_per_token),
        "output_cost_per_token": rate_decimal(rates.output_cost_per_token),
        "cache_read_input_token_cost": optional_rate_decimal(
            rates.cache_read_input_token_cost
        ),
        "cache_creation_input_token_cost": optional_rate_decimal(
            rates.cache_creation_input_token_cost
        ),
    }


async def upsert_pricing_rows(
    session: AsyncSession,
    rows: Sequence[PricingRowValues],
) -> None:
    """Bulk upsert ``agent_catalog_pricing`` rows in the open transaction."""
    if not rows:
        return
    stmt = insert(AgentCatalogPricing).values(list(rows))
    stmt = stmt.on_conflict_do_update(
        index_elements=list(_PRICING_CONFLICT_COLUMNS),
        set_={
            "input_cost_per_token": stmt.excluded.input_cost_per_token,
            "output_cost_per_token": stmt.excluded.output_cost_per_token,
            "cache_read_input_token_cost": stmt.excluded.cache_read_input_token_cost,
            "cache_creation_input_token_cost": stmt.excluded.cache_creation_input_token_cost,
            "updated_at": sa.func.now(),
        },
    )
    await session.execute(stmt)


async def get_customer_rates_map(
    session: AsyncSession,
    *,
    org_id: UUID,
    catalog_ids: Sequence[UUID],
) -> dict[UUID, AgentCatalogTokenRates]:
    """Return an organization's customer rates keyed by ``catalog_id``."""
    if not catalog_ids:
        return {}
    rows = (
        await session.scalars(
            select(AgentCatalogPricing).where(
                AgentCatalogPricing.organization_id == org_id,
                AgentCatalogPricing.catalog_id.in_(catalog_ids),
                AgentCatalogPricing.source == PricingSource.CUSTOMER.value,
            )
        )
    ).all()
    return {row.catalog_id: token_rates_from_pricing_row(row) for row in rows}


async def set_customer_rates(
    session: AsyncSession,
    *,
    org_id: UUID,
    catalog_id: UUID,
    customer_rates: AgentCatalogTokenRates | None,
) -> AgentCatalogTokenRates | None:
    """Upsert or delete an organization's customer rates row and return stored rates."""
    if customer_rates is None:
        await session.execute(
            delete(AgentCatalogPricing).where(
                AgentCatalogPricing.organization_id == org_id,
                AgentCatalogPricing.catalog_id == catalog_id,
                AgentCatalogPricing.source == PricingSource.CUSTOMER.value,
            )
        )
        return None
    row_values = build_pricing_row_values(
        catalog_id=catalog_id,
        organization_id=org_id,
        source=PricingSource.CUSTOMER,
        rates=customer_rates,
    )
    stmt = insert(AgentCatalogPricing).values(row_values)
    stmt = stmt.on_conflict_do_update(
        index_elements=list(_PRICING_CONFLICT_COLUMNS),
        set_={
            "input_cost_per_token": stmt.excluded.input_cost_per_token,
            "output_cost_per_token": stmt.excluded.output_cost_per_token,
            "cache_read_input_token_cost": stmt.excluded.cache_read_input_token_cost,
            "cache_creation_input_token_cost": stmt.excluded.cache_creation_input_token_cost,
            "updated_at": sa.func.now(),
        },
    ).returning(AgentCatalogPricing)
    stored = (await session.execute(stmt)).scalar_one()
    return token_rates_from_pricing_row(stored)


async def delete_list_rates(
    session: AsyncSession,
    *,
    catalog_ids: Sequence[UUID],
    organization_id: UUID | None,
) -> None:
    """Delete ``source='list'`` pricing rows for ``catalog_ids`` in the open transaction."""
    if not catalog_ids:
        return
    org_filter = (
        AgentCatalogPricing.organization_id.is_(None)
        if organization_id is None
        else AgentCatalogPricing.organization_id == organization_id
    )
    await session.execute(
        delete(AgentCatalogPricing).where(
            AgentCatalogPricing.catalog_id.in_(catalog_ids),
            org_filter,
            AgentCatalogPricing.source == PricingSource.LIST.value,
        )
    )


async def fetch_catalog_pricing_context(
    session: AsyncSession,
    *,
    org_id: UUID,
    catalog_id: UUID,
) -> CatalogPricingContext | None:
    """Fetch a visible catalog entry and its effective list/customer pricing rows."""
    pricing_join_cond = and_(
        AgentCatalogPricing.catalog_id == AgentCatalog.id,
        sa.or_(
            and_(
                AgentCatalogPricing.source == PricingSource.CUSTOMER.value,
                AgentCatalogPricing.organization_id == org_id,
            ),
            and_(
                AgentCatalogPricing.source == PricingSource.LIST.value,
                AgentCatalogPricing.organization_id.is_not_distinct_from(
                    AgentCatalog.organization_id
                ),
            ),
        ),
    )
    result = await session.execute(
        select(
            AgentCatalog.organization_id,
            AgentCatalog.model_provider,
            AgentCatalog.model_metadata,
            AgentCatalogPricing,
        )
        .outerjoin(AgentCatalogPricing, pricing_join_cond)
        .where(
            AgentCatalog.id == catalog_id,
            sa.or_(
                AgentCatalog.organization_id == org_id,
                AgentCatalog.organization_id.is_(None),
            ),
        )
    )
    rows = result.tuples().all()
    if not rows:
        return None
    catalog_org_id, model_provider, metadata, _ = rows[0]
    pricing_rows = [pricing for *_, pricing in rows if pricing is not None]
    return CatalogPricingContext(
        catalog_organization_id=catalog_org_id,
        model_provider=model_provider,
        model_metadata=metadata or {},
        pricing=split_pricing_rows(pricing_rows),
    )


async def write_back_cloud_list_rates(
    session: AsyncSession,
    *,
    catalog_id: UUID,
    org_id: UUID,
    model_provider: str,
    metadata: Mapping[str, Any],
    list_rates: AgentCatalogTokenRates,
) -> None:
    """Persist resolved list rates for an org-owned cloud row if not retargeted.

    Acquires a ``FOR SHARE`` lock on ``agent_catalog`` before upserting
    ``agent_catalog_pricing`` so concurrent retargets (which update
    ``agent_catalog`` before deleting list rates) cannot interleave stale rates.
    """
    reference_unchanged = [
        AgentCatalog.model_metadata[key].astext.is_not_distinct_from(
            value if isinstance(value := metadata.get(key), str) else None
        )
        for key in MODEL_REFERENCE_METADATA_KEYS.get(model_provider, ())
    ]
    still_matches = await session.scalar(
        select(AgentCatalog.id)
        .where(
            AgentCatalog.id == catalog_id,
            AgentCatalog.organization_id == org_id,
            *reference_unchanged,
        )
        .with_for_update(read=True)
    )
    if still_matches is None:
        return
    await upsert_pricing_rows(
        session,
        [
            build_pricing_row_values(
                catalog_id=catalog_id,
                organization_id=org_id,
                source=PricingSource.LIST,
                rates=list_rates,
            )
        ],
    )
