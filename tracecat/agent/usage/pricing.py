"""Catalog per-token rate validation, long-context tiers, and LLM call cost calculation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from tracecat.agent.catalog.types import TOKEN_RATE_METADATA_KEYS
from tracecat.agent.usage.parsers import finite_number
from tracecat.agent.usage.types import LLMUsage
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

    input_rate: Decimal
    output_rate: Decimal
    reasoning_rate: Decimal | None
    cache_read_rate: Decimal | None
    cache_write_rate: Decimal | None
    long_context_tier: tuple[int, dict[str, Decimal]] | None


def _validated_rates(
    rates: Mapping[str, Any] | None,
    *,
    log_multi_tier: bool = False,
    allow_input_only: bool = False,
) -> _ValidatedRates | None:
    """Validate base input/output rates and at most one long-context tier.

    Embedding models are billed on input tokens alone, so ``allow_input_only=True``
    accepts an input rate without an output rate (defaulting output rate to 0).
    """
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
    input_rate = _rate(rates, "input_cost_per_token")
    output_rate = _rate(rates, "output_cost_per_token")
    if input_rate is None:
        return None
    if output_rate is None:
        if not allow_input_only:
            return None
        output_rate = Decimal(0)
    return _ValidatedRates(
        input_rate=input_rate,
        output_rate=output_rate,
        reasoning_rate=_rate(rates, "output_cost_per_reasoning_token"),
        cache_read_rate=_rate(rates, "cache_read_input_token_cost"),
        cache_write_rate=_rate(rates, "cache_creation_input_token_cost"),
        long_context_tier=next(iter(tiers.items())) if tiers else None,
    )


def is_priceable_rates(
    rates: Mapping[str, Any] | None, *, model_type: str | None = None
) -> bool:
    """Whether ``cost_at_catalog_rates`` can price calls from ``rates``.

    Chat rows require both base input and output rates (and at most one
    long-context tier); embedding rows are priceable with an input rate alone.
    """
    return (
        _validated_rates(rates, allow_input_only=(model_type == "embedding"))
        is not None
    )


def has_long_context_tier(
    rates: Mapping[str, Any] | None, *, model_type: str | None = None
) -> bool:
    """Whether ``rates`` has a single usable long-context pricing tier."""
    validated = _validated_rates(rates, allow_input_only=(model_type == "embedding"))
    return validated is not None and validated.long_context_tier is not None


def cost_at_catalog_rates(
    usage: LLMUsage,
    rates: Mapping[str, Any],
    *,
    allow_input_only: bool = False,
) -> Decimal | None:
    """Price ``usage`` at a catalog row's per-token list rates.

    A call whose total input exceeds the row's long-context threshold is priced
    entirely at tier rates, falling back per token type to the base rate. A
    missing cache rate falls back to the input rate in effect. Chat rows without
    both base input and output rates, or any row with more than one threshold,
    return None; pass ``allow_input_only=True`` for embedding rows.
    """
    validated = _validated_rates(
        rates, log_multi_tier=True, allow_input_only=allow_input_only
    )
    if validated is None:
        return None
    input_rate = validated.input_rate
    output_rate = validated.output_rate
    reasoning_rate = validated.reasoning_rate
    cache_read_rate = validated.cache_read_rate
    cache_write_rate = validated.cache_write_rate
    if validated.long_context_tier is not None:
        threshold_tokens, tier_rates = validated.long_context_tier
        if usage.total_input_tokens > threshold_tokens:
            input_rate = tier_rates.get("input_cost_per_token", input_rate)
            output_rate = tier_rates.get("output_cost_per_token", output_rate)
            reasoning_rate = tier_rates.get(
                "output_cost_per_reasoning_token", reasoning_rate
            )
            cache_read_rate = tier_rates.get(
                "cache_read_input_token_cost", cache_read_rate
            )
            cache_write_rate = tier_rates.get(
                "cache_creation_input_token_cost", cache_write_rate
            )
    effective_reasoning_rate = output_rate if reasoning_rate is None else reasoning_rate
    reasoning_tokens = min(max(usage.reasoning_tokens, 0), max(usage.output_tokens, 0))
    ordinary_output_tokens = usage.output_tokens - reasoning_tokens
    return (
        usage.input_tokens * input_rate
        + ordinary_output_tokens * output_rate
        + reasoning_tokens * effective_reasoning_rate
        + usage.cache_read_tokens
        * (input_rate if cache_read_rate is None else cache_read_rate)
        + usage.cache_write_tokens
        * (input_rate if cache_write_rate is None else cache_write_rate)
    )
