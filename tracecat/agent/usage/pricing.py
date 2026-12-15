"""Catalog per-token rate validation, long-context tiers, and LLM call cost calculation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from tracecat.agent.catalog.types import TOKEN_RATE_METADATA_KEYS
from tracecat.agent.usage.parsers import finite_number
from tracecat.agent.usage.types import LLMUsage, ModelPrice, TokenRates
from tracecat.logger import logger

# Catalog long-context rate keys, e.g. ``input_cost_per_token_above_200k_tokens``.
_LONG_CONTEXT_RATE_KEY = re.compile(
    rf"(?P<rate>{'|'.join(TOKEN_RATE_METADATA_KEYS)})"
    r"_above_(?P<threshold>\d+)(?P<thousands>k?)_tokens"
)


def validate_rate_value(raw: object) -> Decimal | None:
    """Validate a single non-negative finite per-token USD rate."""
    number = finite_number(raw)
    return Decimal(str(number)) if number is not None and number >= 0 else None


def _rate(rates: Mapping[str, Any], key: str) -> Decimal | None:
    return validate_rate_value(rates.get(key))


def extract_catalog_rates(
    metadata: Mapping[str, Any] | None,
) -> dict[str, float] | None:
    """Extract valid non-negative finite token-rate keys from catalog metadata."""
    if not metadata:
        return None
    extracted: dict[str, float] = {}
    for key, raw in metadata.items():
        if not isinstance(key, str) or not key.startswith(TOKEN_RATE_METADATA_KEYS):
            continue
        if (rate := validate_rate_value(raw)) is not None:
            extracted[key] = float(rate)
    return extracted or None


def long_context_tiers(rates: Mapping[str, Any]) -> dict[int, dict[str, Decimal]]:
    """Collect valid long-context rate tiers keyed by threshold token count."""
    tiers: dict[int, dict[str, Decimal]] = {}
    for key, raw in rates.items():
        if (
            not isinstance(key, str)
            or (match := _LONG_CONTEXT_RATE_KEY.fullmatch(key)) is None
        ):
            continue
        rate = validate_rate_value(raw)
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


@dataclass(frozen=True, slots=True)
class _ValidatedRates:
    """Validated base per-token rates plus at most one long-context tier."""

    base_rates: dict[str, Decimal]
    long_context_tier: tuple[int, dict[str, Decimal]] | None


def _validated_rates(
    rates: Mapping[str, Any] | None,
    *,
    log_multi_tier: bool = False,
) -> _ValidatedRates | None:
    """Validate base input/output rates and at most one long-context tier."""
    if not rates:
        return None
    tiers = long_context_tiers(rates)
    if len(tiers) > 1:
        if log_multi_tier:
            logger.debug(
                "Skipped catalog rates with more than one long-context threshold",
                thresholds=sorted(tiers),
            )
        return None
    base_rates: dict[str, Decimal] = {}
    for key in TOKEN_RATE_METADATA_KEYS:
        if (rate := _rate(rates, key)) is not None:
            base_rates[key] = rate
    if (
        "input_cost_per_token" not in base_rates
        or "output_cost_per_token" not in base_rates
    ):
        return None
    return _ValidatedRates(
        base_rates=base_rates,
        long_context_tier=next(iter(tiers.items())) if tiers else None,
    )


def is_priceable_rates(rates: Mapping[str, Any] | None) -> bool:
    """Whether ``cost_at_catalog_rates`` can price calls from ``rates``."""
    return _validated_rates(rates) is not None


def has_long_context_tier(rates: Mapping[str, Any] | None) -> bool:
    """Whether ``rates`` has a single usable long-context pricing tier."""
    validated = _validated_rates(rates)
    return validated is not None and validated.long_context_tier is not None


def _token_rates_from_map(
    rate_map: Mapping[str, Decimal],
    *,
    long_context_threshold: int | None = None,
    long_context_rates: TokenRates | None = None,
) -> TokenRates:
    input_rate = float(rate_map["input_cost_per_token"])
    output_rate = float(rate_map["output_cost_per_token"])
    reasoning_rate = rate_map.get("output_cost_per_reasoning_token")
    cache_read = rate_map.get("cache_read_input_token_cost")
    cache_write = rate_map.get("cache_creation_input_token_cost")
    return TokenRates(
        input_cost_per_token=input_rate,
        output_cost_per_token=output_rate,
        cache_read_input_token_cost=(
            input_rate if cache_read is None else float(cache_read)
        ),
        cache_creation_input_token_cost=(
            input_rate if cache_write is None else float(cache_write)
        ),
        output_cost_per_reasoning_token=(
            float(reasoning_rate) if reasoning_rate is not None else None
        ),
        long_context_threshold=long_context_threshold,
        long_context_rates=long_context_rates,
    )


def token_rates_from_metadata(
    model_metadata: Mapping[str, Any] | None,
) -> TokenRates | None:
    """Extract per-token rates from catalog metadata, or None when unpriced.

    Both base input and output rates are required, and at most one long-context
    threshold is supported. Missing cache read/write rates fall back to the
    effective input rate.
    """
    validated = _validated_rates(model_metadata)
    if validated is None:
        return None
    threshold_tokens: int | None = None
    tier_token_rates: TokenRates | None = None
    if validated.long_context_tier is not None:
        threshold_tokens, tier_rates = validated.long_context_tier
        tier_token_rates = _token_rates_from_map({**validated.base_rates, **tier_rates})
    return _token_rates_from_map(
        validated.base_rates,
        long_context_threshold=threshold_tokens,
        long_context_rates=tier_token_rates,
    )


def model_price_from_metadata(
    model_provider: str,
    model_metadata: Mapping[str, Any] | None,
) -> ModelPrice:
    """Build a ``ModelPrice`` for resolved catalog rates."""
    return ModelPrice(
        model_provider=model_provider,
        rates=token_rates_from_metadata(model_metadata),
    )


def cost_at_catalog_rates(
    usage: LLMUsage,
    rates: Mapping[str, Any],
) -> Decimal | None:
    """Price ``usage`` at a catalog row's per-token list rates.

    A call whose total input exceeds the row's long-context threshold is priced
    at ``{**base, **tier}``. Above the long-context threshold, reasoning tokens
    use the tier's reasoning rate if present, else the base reasoning rate (or
    the effective output rate when neither is set). A missing cache rate falls
    back to the input rate in effect. Rows without both base input and output
    rates, or with more than one threshold, return ``None``.
    """
    validated = _validated_rates(rates, log_multi_tier=True)
    if validated is None:
        return None
    effective = validated.base_rates
    if validated.long_context_tier is not None:
        threshold_tokens, tier_rates = validated.long_context_tier
        if usage.total_input_tokens > threshold_tokens:
            effective = {**effective, **tier_rates}
    input_rate = effective["input_cost_per_token"]
    output_rate = effective["output_cost_per_token"]
    reasoning_rate = effective.get("output_cost_per_reasoning_token", output_rate)
    cache_read_rate = effective.get("cache_read_input_token_cost", input_rate)
    cache_write_rate = effective.get("cache_creation_input_token_cost", input_rate)
    ordinary_output_tokens = usage.output_tokens - usage.reasoning_tokens
    return (
        usage.input_tokens * input_rate
        + ordinary_output_tokens * output_rate
        + usage.reasoning_tokens * reasoning_rate
        + usage.cache_read_tokens * cache_read_rate
        + usage.cache_write_tokens * cache_write_rate
    )
