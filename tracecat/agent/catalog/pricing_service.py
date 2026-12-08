"""Stored per-token rates of agent catalog rows (``agent_catalog_pricing``)."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import Insert, insert

from tracecat.agent.catalog.enums import PricingSource
from tracecat.agent.catalog.pricing import resolve_list_rates
from tracecat.agent.catalog.schemas import AgentCatalogAdminRead, AgentCatalogRead
from tracecat.agent.catalog.types import (
    MODEL_REFERENCE_METADATA_KEYS,
    AgentCatalogCustomerLongContextRates,
    AgentCatalogCustomerRates,
    AgentCatalogLongContextRates,
    AgentCatalogTokenRates,
    CatalogCallPricing,
    PricingRowValues,
)
from tracecat.authz.controls import check_scopes
from tracecat.db.models import AgentCatalog, AgentCatalogPricing
from tracecat.exceptions import TracecatValidationError
from tracecat.service import BaseService

# Reserved to org roles, so workspace roles granted org-wide never hold it.
CUSTOMER_RATES_SCOPE = "org:update"


class MissingListLongContextTierError(TracecatValidationError):
    """Customer long-context rates on a model whose list rates have no long-context tier."""


# Columns an upsert overwrites when a row already exists.
_RATE_COLUMNS = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
    "long_context_threshold_tokens",
    "long_context_input_cost_per_token",
    "long_context_output_cost_per_token",
    "long_context_cache_read_input_token_cost",
    "long_context_cache_creation_input_token_cost",
)


def _decimal(rate: float | None) -> Decimal | None:
    return None if rate is None else Decimal(str(rate))


def _row_values(
    *,
    catalog_id: UUID,
    organization_id: UUID | None,
    source: PricingSource,
    rates: AgentCatalogTokenRates | AgentCatalogCustomerRates,
) -> PricingRowValues:
    tier = rates.long_context
    return {
        "organization_id": organization_id,
        "catalog_id": catalog_id,
        "source": source,
        "input_cost_per_token": Decimal(str(rates.input_cost_per_token)),
        "output_cost_per_token": Decimal(str(rates.output_cost_per_token)),
        "cache_read_input_token_cost": _decimal(rates.cache_read_input_token_cost),
        "cache_creation_input_token_cost": _decimal(
            rates.cache_creation_input_token_cost
        ),
        # Customer rows store no threshold; pricing uses the list tier's.
        "long_context_threshold_tokens": tier.threshold_tokens
        if isinstance(tier, AgentCatalogLongContextRates)
        else None,
        "long_context_input_cost_per_token": _decimal(tier.input_cost_per_token)
        if tier
        else None,
        "long_context_output_cost_per_token": _decimal(tier.output_cost_per_token)
        if tier
        else None,
        "long_context_cache_read_input_token_cost": _decimal(
            tier.cache_read_input_token_cost
        )
        if tier
        else None,
        "long_context_cache_creation_input_token_cost": _decimal(
            tier.cache_creation_input_token_cost
        )
        if tier
        else None,
    }


def _tier_rates(row: AgentCatalogPricing) -> dict[str, Decimal | None]:
    return {
        "input_cost_per_token": row.long_context_input_cost_per_token,
        "output_cost_per_token": row.long_context_output_cost_per_token,
        "cache_read_input_token_cost": row.long_context_cache_read_input_token_cost,
        "cache_creation_input_token_cost": row.long_context_cache_creation_input_token_cost,
    }


def _token_rates(row: AgentCatalogPricing) -> AgentCatalogTokenRates:
    rates = AgentCatalogTokenRates.model_validate(row, from_attributes=True)
    if row.long_context_threshold_tokens is None:
        return rates
    long_context = AgentCatalogLongContextRates.model_validate(
        {"threshold_tokens": row.long_context_threshold_tokens, **_tier_rates(row)}
    )
    return rates.model_copy(update={"long_context": long_context})


def _customer_rates(row: AgentCatalogPricing) -> AgentCatalogCustomerRates:
    rates = AgentCatalogCustomerRates.model_validate(row, from_attributes=True)
    tier_rates = _tier_rates(row)
    if all(rate is None for rate in tier_rates.values()):
        return rates
    long_context = AgentCatalogCustomerLongContextRates.model_validate(tier_rates)
    return rates.model_copy(update={"long_context": long_context})


def _upsert(rows: Sequence[PricingRowValues]) -> Insert:
    stmt = insert(AgentCatalogPricing).values(list(rows))
    return stmt.on_conflict_do_update(
        index_elements=["catalog_id", "organization_id", "source"],
        set_={
            **{column: stmt.excluded[column] for column in _RATE_COLUMNS},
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

    async def get_list_rates(
        self, rows: Sequence[AgentCatalog]
    ) -> dict[UUID, AgentCatalogTokenRates | None]:
        """Return each row's list rates keyed by id, as pricing reads them.

        The stored list rates win; a row without them resolves them live, as
        its next priced call would.
        """
        if not rows:
            return {}
        stored = await self.session.scalars(
            select(AgentCatalogPricing)
            .join(AgentCatalog, AgentCatalog.id == AgentCatalogPricing.catalog_id)
            .where(
                AgentCatalogPricing.catalog_id.in_([row.id for row in rows]),
                AgentCatalogPricing.source == PricingSource.LIST,
                AgentCatalogPricing.organization_id.is_not_distinct_from(
                    AgentCatalog.organization_id
                ),
            )
        )
        stored_by_id = {pricing.catalog_id: _token_rates(pricing) for pricing in stored}
        return {
            row.id: stored_by_id[row.id]
            if row.id in stored_by_id
            else resolve_list_rates(
                organization_id=row.organization_id,
                model_provider=row.model_provider,
                model_name=row.model_name,
                metadata=row.model_metadata or {},
            )
            for row in rows
        }

    async def get_customer_rates(
        self, *, org_id: UUID, catalog_ids: Sequence[UUID]
    ) -> dict[UUID, AgentCatalogCustomerRates]:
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
        return {row.catalog_id: _customer_rates(row) for row in rows}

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
        list_rates_by_id = await self.get_list_rates(rows)
        reads: list[AgentCatalogAdminRead] = []
        for row in rows:
            list_rates = list_rates_by_id[row.id]
            list_tier = list_rates.long_context if list_rates else None
            reads.append(
                AgentCatalogAdminRead(
                    **AgentCatalogRead.model_validate(row).model_dump(),
                    customer_rates=rates.get(row.id),
                    has_list_rates=list_rates is not None,
                    list_long_context_threshold_tokens=list_tier.threshold_tokens
                    if list_tier
                    else None,
                )
            )
        return reads

    async def set_customer_rates(
        self,
        *,
        org_id: UUID,
        row: AgentCatalog,
        customer_rates: AgentCatalogCustomerRates | None,
    ) -> None:
        """Upsert an organization's customer rates on ``row``, or delete them when ``None``.

        Raises:
            MissingListLongContextTierError: The rates set long-context rates
                but ``row``'s list rates have no long-context tier.
        """
        if customer_rates is None:
            await self._delete_rates(
                source=PricingSource.CUSTOMER,
                organization_id=org_id,
                catalog_ids=[row.id],
            )
            return
        if customer_rates.long_context is not None:
            list_rates = (await self.get_list_rates([row]))[row.id]
            if list_rates is None or list_rates.long_context is None:
                raise MissingListLongContextTierError(
                    f"Model {row.model_name!r} has no list long-context tier, so "
                    "it takes no long-context rates."
                )
        await self.session.execute(
            _upsert(
                [
                    _row_values(
                        catalog_id=row.id,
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
                        AgentCatalog.model_name,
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
        pricing_by_source = {
            pricing.source: pricing for *_, pricing in rows if pricing is not None
        }
        list_pricing = pricing_by_source.get(PricingSource.LIST)
        customer_pricing = pricing_by_source.get(PricingSource.CUSTOMER)
        catalog_org_id, model_provider, model_name, metadata, _ = rows[0]
        return CatalogCallPricing(
            catalog_id=catalog_id,
            catalog_organization_id=catalog_org_id,
            model_provider=model_provider,
            model_name=model_name,
            model_metadata=metadata or {},
            list_rates=_token_rates(list_pricing) if list_pricing else None,
            customer_rates=_customer_rates(customer_pricing)
            if customer_pricing
            else None,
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

    async def get_call_rates(
        self, *, org_id: UUID, catalog_id: UUID
    ) -> CatalogCallPricing | None:
        """Return a visible catalog row's rates for one priced call.

        A row without stored list rates resolves them as ``get_list_rates`` does;
        an org row then writes them back.
        """
        pricing = await self.get_call_pricing(org_id=org_id, catalog_id=catalog_id)
        if pricing is None or pricing.list_rates is not None:
            return pricing
        list_rates = resolve_list_rates(
            organization_id=pricing.catalog_organization_id,
            model_provider=pricing.model_provider,
            model_name=pricing.model_name,
            metadata=pricing.model_metadata,
        )
        if list_rates is None:
            return pricing
        await self.write_back_list_rates(pricing, list_rates)
        return replace(pricing, list_rates=list_rates)
