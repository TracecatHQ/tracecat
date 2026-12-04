"""Per-token rates of agent catalog rows.

Both list rates (``source="list"``) and customer overrides (``source="customer"``)
live in ``agent_catalog_pricing``. First-party rows populate list rates during
platform catalog sync; cloud rows resolve list rates from LiteLLM's bundled cost
map on their first priced call and persist them to ``agent_catalog_pricing``.
"""

import importlib.util
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import orjson
from pydantic import ValidationError

from tracecat.agent.bedrock import resolve_foundation_model_id
from tracecat.agent.catalog.schemas import AgentCatalogTokenRates
from tracecat.agent.catalog.types import MODEL_REFERENCE_METADATA_KEYS
from tracecat.agent.usage.types import LLMUsage
from tracecat.logger import logger

if TYPE_CHECKING:
    from tracecat.db.models import AgentCatalogPricing


class PricingSource(StrEnum):
    """Origin of an ``agent_catalog_pricing`` row."""

    LIST = "list"
    CUSTOMER = "customer"


@dataclass(frozen=True, slots=True)
class CatalogPricing:
    """List and customer-override rates for a catalog entry."""

    list_rates: AgentCatalogTokenRates | None = None
    customer_rates: AgentCatalogTokenRates | None = None


def rate_decimal(value: float) -> Decimal:
    """Convert a float USD per-token rate to an exact ``Decimal``."""
    return Decimal(str(value))


def optional_rate_decimal(value: float | None) -> Decimal | None:
    """Convert an optional float USD per-token rate to an exact ``Decimal``."""
    return Decimal(str(value)) if value is not None else None


# Shipped with the pinned LiteLLM; read as a file so the API never imports LiteLLM.
_LITELLM_COST_MAP_FILENAME = "model_prices_and_context_window_backup.json"


def _string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _matches_provider(litellm_provider: object, model_provider: str) -> bool:
    # LiteLLM splits providers into variants such as bedrock_converse or
    # vertex_ai-anthropic_models; match only that provider's own entries.
    return isinstance(litellm_provider, str) and (
        litellm_provider == model_provider
        or litellm_provider.startswith((f"{model_provider}_", f"{model_provider}-"))
    )


@cache
def _litellm_cost_map() -> dict[str, Any]:
    """Return the bundled cost map's entries for providers rows look up."""
    spec = importlib.util.find_spec("litellm")
    if spec is None or spec.origin is None:
        return {}
    path = Path(spec.origin).parent / _LITELLM_COST_MAP_FILENAME
    cost_map = orjson.loads(path.read_bytes())
    if not isinstance(cost_map, dict):
        return {}
    return {
        key: entry
        for key, entry in cost_map.items()
        if isinstance(entry, dict)
        and any(
            _matches_provider(entry.get("litellm_provider"), provider)
            for provider in MODEL_REFERENCE_METADATA_KEYS
        )
    }


def parse_token_rates(
    values: Mapping[str, Any] | None,
) -> AgentCatalogTokenRates | None:
    """Return the per-token rates in ``values`` when its input and output rates are valid."""
    if not values:
        return None
    fields = AgentCatalogTokenRates.model_fields
    try:
        return AgentCatalogTokenRates.model_validate(
            {key: values.get(key) for key in fields}
        )
    except ValidationError:
        return None


def lookup_list_rates(
    model_provider: str, metadata: Mapping[str, Any]
) -> AgentCatalogTokenRates | None:
    """Return LiteLLM's list rates for the provider model behind a cloud row.

    A cross-region Bedrock profile carries its own LiteLLM price, so it is
    tried before the foundation model. An unreadable cost map prices nothing.
    """
    if (keys := MODEL_REFERENCE_METADATA_KEYS.get(model_provider)) is None:
        return None
    candidates = [_string(metadata.get(key)) for key in keys]
    if model_provider == "bedrock":
        candidates.append(resolve_foundation_model_id(metadata))
    try:
        cost_map = _litellm_cost_map()
    except (OSError, ValueError) as exc:
        logger.warning("Failed to read LiteLLM cost map", error_type=type(exc).__name__)
        return None
    for model_id in candidates:
        if model_id is None:
            continue
        for key in (model_id, f"{model_provider}/{model_id}"):
            entry = cost_map.get(key)
            if not isinstance(entry, dict) or not _matches_provider(
                entry.get("litellm_provider"), model_provider
            ):
                continue
            if rates := parse_token_rates(entry):
                return rates
    return None


def _first_set(*rates: float | None) -> float:
    return next(rate for rate in rates if rate is not None)


def price_usage(
    usage: LLMUsage,
    *,
    customer_rates: AgentCatalogTokenRates | None,
    list_rates: AgentCatalogTokenRates | None,
) -> Decimal | None:
    """Price ``usage`` at customer rates when set, else list rates, else None.

    A missing cache rate falls back to the list cache rate, then the input rate.
    """
    rates = customer_rates or list_rates
    if rates is None:
        return None
    fallback = list_rates or rates
    cache_read = _first_set(
        rates.cache_read_input_token_cost,
        fallback.cache_read_input_token_cost,
        rates.input_cost_per_token,
    )
    cache_write = _first_set(
        rates.cache_creation_input_token_cost,
        fallback.cache_creation_input_token_cost,
        rates.input_cost_per_token,
    )
    return (
        usage.input_tokens * Decimal(str(rates.input_cost_per_token))
        + usage.output_tokens * Decimal(str(rates.output_cost_per_token))
        + usage.cache_read_tokens * Decimal(str(cache_read))
        + usage.cache_write_tokens * Decimal(str(cache_write))
    )


def token_rates_from_pricing_row(row: "AgentCatalogPricing") -> AgentCatalogTokenRates:
    """Convert an ``AgentCatalogPricing`` ORM row to ``AgentCatalogTokenRates``."""
    return AgentCatalogTokenRates(
        input_cost_per_token=float(row.input_cost_per_token),
        output_cost_per_token=float(row.output_cost_per_token),
        cache_read_input_token_cost=(
            float(row.cache_read_input_token_cost)
            if row.cache_read_input_token_cost is not None
            else None
        ),
        cache_creation_input_token_cost=(
            float(row.cache_creation_input_token_cost)
            if row.cache_creation_input_token_cost is not None
            else None
        ),
    )


def split_pricing_rows(rows: Sequence["AgentCatalogPricing"]) -> CatalogPricing:
    """Split a catalog entry's pricing rows into list and customer rates."""
    list_rates: AgentCatalogTokenRates | None = None
    customer_rates: AgentCatalogTokenRates | None = None
    for row in rows:
        if row.source == PricingSource.CUSTOMER:
            customer_rates = token_rates_from_pricing_row(row)
        elif row.source == PricingSource.LIST:
            list_rates = token_rates_from_pricing_row(row)
    return CatalogPricing(list_rates=list_rates, customer_rates=customer_rates)
