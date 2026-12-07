"""Stored per-token rates of agent catalog rows (``agent_catalog_pricing``)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, auto
from typing import Any, TypedDict
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import Insert, insert

from tracecat.agent.catalog.enums import PricingSource
from tracecat.agent.catalog.schemas import AgentCatalogAdminRead, AgentCatalogTokenRates
from tracecat.agent.catalog.types import MODEL_REFERENCE_METADATA_KEYS
from tracecat.authz.controls import check_scopes
from tracecat.db.models import AgentCatalog, AgentCatalogPricing
from tracecat.service import BaseService

# Reserved to org roles, so workspace roles granted org-wide never hold it.
CUSTOMER_RATES_SCOPE = "org:update"


class Unchanged(Enum):
    """Sentinel for an update that leaves a row's customer rates as they are."""

    TOKEN = auto()


UNCHANGED = Unchanged.TOKEN


class _PricingRowValues(TypedDict):
    """Row shape passed to ``insert(AgentCatalogPricing).values(...)``."""

    organization_id: UUID | None
    catalog_id: UUID
    source: PricingSource
    input_cost_per_token: Decimal
    output_cost_per_token: Decimal
    cache_read_input_token_cost: Decimal | None
    cache_creation_input_token_cost: Decimal | None


@dataclass(frozen=True, slots=True)
class CatalogCallPricing:
    """A catalog row's model reference and stored rates for one priced call."""

    catalog_id: UUID
    catalog_organization_id: UUID | None
    model_provider: str
    model_metadata: dict[str, Any]
    list_rates: AgentCatalogTokenRates | None
    customer_rates: AgentCatalogTokenRates | None


def _row_values(
    *,
    catalog_id: UUID,
    organization_id: UUID | None,
    source: PricingSource,
    rates: AgentCatalogTokenRates,
) -> _PricingRowValues:
    cache_read = rates.cache_read_input_token_cost
    cache_write = rates.cache_creation_input_token_cost
    return {
        "organization_id": organization_id,
        "catalog_id": catalog_id,
        "source": source,
        "input_cost_per_token": Decimal(str(rates.input_cost_per_token)),
        "output_cost_per_token": Decimal(str(rates.output_cost_per_token)),
        "cache_read_input_token_cost": None
        if cache_read is None
        else Decimal(str(cache_read)),
        "cache_creation_input_token_cost": None
        if cache_write is None
        else Decimal(str(cache_write)),
    }


def _token_rates(row: AgentCatalogPricing) -> AgentCatalogTokenRates:
    return AgentCatalogTokenRates.model_validate(row, from_attributes=True)


def _upsert(rows: Sequence[_PricingRowValues]) -> Insert:
    stmt = insert(AgentCatalogPricing).values(list(rows))
    return stmt.on_conflict_do_update(
        index_elements=["catalog_id", "organization_id", "source"],
        set_={
            "input_cost_per_token": stmt.excluded.input_cost_per_token,
            "output_cost_per_token": stmt.excluded.output_cost_per_token,
            "cache_read_input_token_cost": stmt.excluded.cache_read_input_token_cost,
            "cache_creation_input_token_cost": stmt.excluded.cache_creation_input_token_cost,
            "updated_at": sa.func.now(),
        },
    )


class AgentCatalogPricingService(BaseService):
    """Reads and writes catalog rates inside the caller's transaction.

    Only ``read_with_customer_rates`` checks scopes; callers of the rest own
    scope checks and commits.
    """

    service_name = "agent_catalog_pricing"

    async def _delete_rates(
        self,
        *,
        source: PricingSource,
        organization_id: UUID | None,
        catalog_ids: Sequence[UUID],
    ) -> None:
        await self.session.execute(
            delete(AgentCatalogPricing).where(
                AgentCatalogPricing.source == source,
                AgentCatalogPricing.organization_id.is_not_distinct_from(
                    organization_id
                ),
                AgentCatalogPricing.catalog_id.in_(catalog_ids),
            )
        )

    async def get_customer_rates(
        self, *, org_id: UUID, catalog_ids: Sequence[UUID]
    ) -> dict[UUID, AgentCatalogTokenRates]:
        """Return an organization's customer rates keyed by ``catalog_id``."""
        if not catalog_ids:
            return {}
        rows = await self.session.scalars(
            select(AgentCatalogPricing).where(
                AgentCatalogPricing.organization_id == org_id,
                AgentCatalogPricing.catalog_id.in_(catalog_ids),
                AgentCatalogPricing.source == PricingSource.CUSTOMER,
            )
        )
        return {row.catalog_id: _token_rates(row) for row in rows}

    async def read_with_customer_rates(
        self, rows: Sequence[AgentCatalog], *, org_id: UUID
    ) -> list[AgentCatalogAdminRead]:
        """Serialize catalog rows with the organization's customer rates.

        Raises:
            ScopeDeniedError: The caller lacks ``org:update``.
        """
        check_scopes(None, CUSTOMER_RATES_SCOPE)
        rates = await self.get_customer_rates(
            org_id=org_id, catalog_ids=[row.id for row in rows]
        )
        return [
            AgentCatalogAdminRead.model_validate(row).model_copy(
                update={"customer_rates": rates.get(row.id)}
            )
            for row in rows
        ]

    async def set_customer_rates(
        self,
        *,
        org_id: UUID,
        catalog_id: UUID,
        customer_rates: AgentCatalogTokenRates | None,
    ) -> None:
        """Upsert an organization's customer rates, or delete them when ``None``."""
        if customer_rates is None:
            await self._delete_rates(
                source=PricingSource.CUSTOMER,
                organization_id=org_id,
                catalog_ids=[catalog_id],
            )
            return
        await self.session.execute(
            _upsert(
                [
                    _row_values(
                        catalog_id=catalog_id,
                        organization_id=org_id,
                        source=PricingSource.CUSTOMER,
                        rates=customer_rates,
                    )
                ]
            )
        )

    async def sync_platform_list_rates(
        self, list_rates_by_catalog_id: Mapping[UUID, AgentCatalogTokenRates | None]
    ) -> None:
        """Make platform list-rate rows match ``list_rates_by_catalog_id``."""
        priced = [
            _row_values(
                catalog_id=catalog_id,
                organization_id=None,
                source=PricingSource.LIST,
                rates=rates,
            )
            for catalog_id, rates in list_rates_by_catalog_id.items()
            if rates is not None
        ]
        if priced:
            await self.session.execute(_upsert(priced))
        if unpriced := [
            catalog_id
            for catalog_id, rates in list_rates_by_catalog_id.items()
            if rates is None
        ]:
            await self._delete_rates(
                source=PricingSource.LIST, organization_id=None, catalog_ids=unpriced
            )

    async def delete_list_rates(self, *, org_id: UUID, catalog_id: UUID) -> None:
        """Drop an org row's list rates so its next priced call re-resolves them."""
        await self._delete_rates(
            source=PricingSource.LIST, organization_id=org_id, catalog_ids=[catalog_id]
        )

    async def get_call_pricing(
        self, *, org_id: UUID, catalog_id: UUID
    ) -> CatalogCallPricing | None:
        """Return a visible catalog row's model reference and stored rates."""
        joined_rates = sa.and_(
            AgentCatalogPricing.catalog_id == AgentCatalog.id,
            sa.or_(
                sa.and_(
                    AgentCatalogPricing.source == PricingSource.CUSTOMER,
                    AgentCatalogPricing.organization_id == org_id,
                ),
                sa.and_(
                    AgentCatalogPricing.source == PricingSource.LIST,
                    AgentCatalogPricing.organization_id.is_not_distinct_from(
                        AgentCatalog.organization_id
                    ),
                ),
            ),
        )
        rows = (
            (
                await self.session.execute(
                    select(
                        AgentCatalog.organization_id,
                        AgentCatalog.model_provider,
                        AgentCatalog.model_metadata,
                        AgentCatalogPricing,
                    )
                    .outerjoin(AgentCatalogPricing, joined_rates)
                    .where(
                        AgentCatalog.id == catalog_id,
                        sa.or_(
                            AgentCatalog.organization_id == org_id,
                            AgentCatalog.organization_id.is_(None),
                        ),
                    )
                )
            )
            .tuples()
            .all()
        )
        if not rows:
            return None
        rates = {
            pricing.source: _token_rates(pricing)
            for *_, pricing in rows
            if pricing is not None
        }
        catalog_org_id, model_provider, metadata, _ = rows[0]
        return CatalogCallPricing(
            catalog_id=catalog_id,
            catalog_organization_id=catalog_org_id,
            model_provider=model_provider,
            model_metadata=metadata or {},
            list_rates=rates.get(PricingSource.LIST),
            customer_rates=rates.get(PricingSource.CUSTOMER),
        )

    async def write_back_list_rates(
        self, pricing: CatalogCallPricing, list_rates: AgentCatalogTokenRates
    ) -> None:
        """Store an org row's resolved list rates unless it was retargeted since the read.

        Locks ``agent_catalog`` before writing ``agent_catalog_pricing``, the same
        order a retarget uses, so the two cannot deadlock or interleave.
        """
        # Platform rows get list rates from the startup sync; RLS blocks org writes.
        org_id = pricing.catalog_organization_id
        if org_id is None:
            return
        reference_unchanged = [
            AgentCatalog.model_metadata[key].astext.is_not_distinct_from(
                value
                if isinstance(value := pricing.model_metadata.get(key), str)
                else None
            )
            for key in MODEL_REFERENCE_METADATA_KEYS.get(pricing.model_provider, ())
        ]
        still_matches = await self.session.scalar(
            select(AgentCatalog.id)
            .where(
                AgentCatalog.id == pricing.catalog_id,
                AgentCatalog.organization_id == org_id,
                *reference_unchanged,
            )
            .with_for_update(read=True)
        )
        if still_matches is None:
            return
        await self.session.execute(
            _upsert(
                [
                    _row_values(
                        catalog_id=pricing.catalog_id,
                        organization_id=org_id,
                        source=PricingSource.LIST,
                        rates=list_rates,
                    )
                ]
            )
        )
