"""Per-token rates of agent catalog rows.

Rates are stored in ``agent_catalog_pricing``. First-party list rates ship in
``platform_catalog.json`` and are synced there; cloud rows resolve theirs from
LiteLLM's bundled cost map on their first priced call.
"""

import importlib.util
from collections.abc import Mapping
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

import orjson
from pydantic import ValidationError

from tracecat.agent.bedrock import resolve_foundation_model_id
from tracecat.agent.catalog.schemas import AgentCatalogTokenRates
from tracecat.agent.catalog.types import (
    MODEL_REFERENCE_METADATA_KEYS,
    CatalogCallPricing,
    CatalogModelProfile,
)
from tracecat.agent.usage.types import LLMUsage, ModelPrice, TokenRates
from tracecat.logger import logger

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


def effective_token_rates(
    *,
    customer_rates: AgentCatalogTokenRates | None,
    list_rates: AgentCatalogTokenRates | None,
) -> TokenRates | None:
    """Return customer rates when set, else list rates, else None.

    A missing cache rate falls back to the list cache rate, then the input rate.
    """
    rates = customer_rates or list_rates
    if rates is None:
        return None
    fallback = list_rates or rates
    return TokenRates(
        input_cost_per_token=rates.input_cost_per_token,
        output_cost_per_token=rates.output_cost_per_token,
        cache_read_input_token_cost=_first_set(
            rates.cache_read_input_token_cost,
            fallback.cache_read_input_token_cost,
            rates.input_cost_per_token,
        ),
        cache_creation_input_token_cost=_first_set(
            rates.cache_creation_input_token_cost,
            fallback.cache_creation_input_token_cost,
            rates.input_cost_per_token,
        ),
    )


def price_usage(
    usage: LLMUsage,
    *,
    customer_rates: AgentCatalogTokenRates | None,
    list_rates: AgentCatalogTokenRates | None,
) -> Decimal | None:
    """Price ``usage`` at the rates ``effective_token_rates`` picks, else None."""
    rates = effective_token_rates(customer_rates=customer_rates, list_rates=list_rates)
    return rates.cost_of(usage) if rates is not None else None


def catalog_model_profile(pricing: CatalogCallPricing) -> CatalogModelProfile:
    """Return a catalog row's context window and the price its calls are charged."""
    match pricing.model_metadata:
        case {"max_input_tokens": int() as window} if (
            not isinstance(window, bool) and window > 0
        ):
            pass
        case _:
            window = None
    list_rates = pricing.list_rates or lookup_list_rates(
        pricing.model_provider, pricing.model_metadata
    )
    return CatalogModelProfile(
        context_window_tokens=window,
        price=ModelPrice(
            pricing.model_provider,
            effective_token_rates(
                customer_rates=pricing.customer_rates, list_rates=list_rates
            ),
        ),
    )
