"""Per-token rates of agent catalog rows.

Rates are stored in ``agent_catalog_pricing``. First-party list rates ship in
``platform_catalog.json`` and are synced there; cloud rows resolve theirs from
LiteLLM's bundled cost map on their first priced call.
"""

import importlib.util
import re
from collections.abc import Mapping
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any
from uuid import UUID

import orjson
from pydantic import BaseModel, ValidationError

from tracecat.agent.bedrock import resolve_foundation_model_id
from tracecat.agent.catalog.types import (
    MODEL_REFERENCE_METADATA_KEYS,
    AgentCatalogCustomerLongContextRates,
    AgentCatalogCustomerRates,
    AgentCatalogTokenRates,
)
from tracecat.agent.usage.types import LLMUsage
from tracecat.logger import logger

# Shipped with the pinned LiteLLM; read as a file so the API never imports LiteLLM.
_LITELLM_COST_MAP_FILENAME = "model_prices_and_context_window_backup.json"
# LiteLLM's long-context keys, e.g. ``input_cost_per_token_above_200k_tokens``.
_LONG_CONTEXT_RATE_KEY = re.compile(
    r"(?P<rate>input_cost_per_token|output_cost_per_token"
    r"|cache_read_input_token_cost|cache_creation_input_token_cost)"
    r"_above_(?P<threshold>\d+)(?P<thousands>k?)_tokens"
)
# Per-token rate fields shared by base and long-context tier rates.
_TOKEN_RATE_FIELDS = set(AgentCatalogCustomerLongContextRates.model_fields)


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


def _long_context_tiers(values: Mapping[str, Any]) -> dict[int, dict[str, Any]]:
    """Group LiteLLM-style long-context rates in ``values`` by threshold.

    Like LiteLLM, a threshold without an input rate is not a tier.
    """
    tiers: dict[int, dict[str, Any]] = {}
    for key, rate in values.items():
        if rate is None or not (match := _LONG_CONTEXT_RATE_KEY.fullmatch(key)):
            continue
        threshold = int(match["threshold"]) * (1000 if match["thousands"] else 1)
        tiers.setdefault(threshold, {"threshold_tokens": threshold})[match["rate"]] = (
            rate
        )
    return {
        threshold: tier
        for threshold, tier in tiers.items()
        if "input_cost_per_token" in tier
    }


def parse_token_rates(
    values: Mapping[str, Any] | None, *, model_name: str
) -> AgentCatalogTokenRates | None:
    """Return the per-token rates in LiteLLM-style ``values`` when they are valid.

    Rates with more than one long-context threshold are rejected, never guessed.
    """
    if not values:
        return None
    tiers = _long_context_tiers(values)
    if len(tiers) > 1:
        logger.warning(
            "Rejected rates with more than one long-context threshold",
            model_name=model_name,
            thresholds=sorted(tiers),
        )
        return None
    try:
        return AgentCatalogTokenRates.model_validate(
            {
                **{key: values.get(key) for key in AgentCatalogTokenRates.model_fields},
                "long_context": next(iter(tiers.values()), None),
            }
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
            if rates := parse_token_rates(entry, model_name=key):
                return rates
    return None


def resolve_list_rates(
    *,
    organization_id: UUID | None,
    model_provider: str,
    model_name: str,
    metadata: Mapping[str, Any],
) -> AgentCatalogTokenRates | None:
    """Return a catalog row's list rates.

    Platform rows carry theirs in metadata; org rows look theirs up in LiteLLM.
    """
    if organization_id is None:
        return parse_token_rates(metadata, model_name=model_name)
    return lookup_list_rates(model_provider, metadata)


def price_usage(
    usage: LLMUsage,
    *,
    customer_rates: AgentCatalogCustomerRates | None,
    list_rates: AgentCatalogTokenRates | None,
) -> Decimal | None:
    """Price ``usage`` rate by rate: the customer rate, else the list rate.

    A call whose total input exceeds the list tier threshold is priced entirely
    at tier rates: the customer tier rate, else the list tier rate, else the base
    rate of the same token type. A missing cache rate finally uses the input rate
    in effect. None without any rates.
    """
    if customer_rates is None and list_rates is None:
        return None
    sources: list[BaseModel | None] = [customer_rates, list_rates]
    list_tier = list_rates.long_context if list_rates else None
    if list_tier and usage.total_input_tokens > list_tier.threshold_tokens:
        # Customer tier rates apply only while the list price defines the tier.
        customer_tier = customer_rates.long_context if customer_rates else None
        sources = [customer_tier, list_tier, *sources]
    rates: dict[str, float] = {}
    for source in sources:
        if source is None:
            continue
        for field, rate in source.model_dump(
            include=_TOKEN_RATE_FIELDS, exclude_none=True
        ).items():
            rates.setdefault(field, rate)
    # Input and output rates are required, so some source sets both.
    input_rate = rates["input_cost_per_token"]
    cache_read = rates.get("cache_read_input_token_cost", input_rate)
    cache_write = rates.get("cache_creation_input_token_cost", input_rate)
    return (
        usage.input_tokens * Decimal(str(input_rate))
        + usage.output_tokens * Decimal(str(rates["output_cost_per_token"]))
        + usage.cache_read_tokens * Decimal(str(cache_read))
        + usage.cache_write_tokens * Decimal(str(cache_write))
    )
