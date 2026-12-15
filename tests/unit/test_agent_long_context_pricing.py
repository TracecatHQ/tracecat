"""Long-context tier rates: parsing catalog metadata keys and metering above the threshold."""

from decimal import Decimal
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from litellm.litellm_core_utils.llm_cost_calc.utils import generic_cost_per_token
from litellm.types.utils import ModelInfo, PromptTokensDetailsWrapper, Usage

from tests.unit.test_claude_code_reasoning import _platform_models
from tracecat.agent.usage import pricing as usage_pricing
from tracecat.agent.usage.pricing import (
    cost_at_catalog_rates,
    has_long_context_tier,
    is_priceable_rates,
)
from tracecat.agent.usage.types import LLMUsage

_BASE = {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6}


def _platform_metadata(model_provider: str, model_name: str) -> dict[str, Any]:
    [entry] = [
        entry
        for entry in _platform_models(model_provider)
        if entry["model_name"] == model_name
    ]
    return entry["metadata"]


@pytest.mark.parametrize(
    ("model_provider", "model_name", "threshold"),
    [
        ("anthropic", "claude-haiku-5-5", 100_000),
        ("gemini", "gemini-3.1-pro-preview", 200_000),
        ("openai", "gpt-5.4", 272_000),
    ],
)
@pytest.mark.parametrize("offset", [-1, 0, 1], ids=["below", "at", "above"])
def test_meter_matches_litellm_cost_calculator_around_threshold(
    model_provider: str,
    model_name: str,
    threshold: int,
    offset: int,
) -> None:
    info = _platform_metadata(model_provider, model_name)
    # Bill only token types the model prices; unpriced cache fallbacks differ by design.
    cache_read = 2_000 if info.get("cache_read_input_token_cost") is not None else 0
    cache_write = (
        1_000 if info.get("cache_creation_input_token_cost") is not None else 0
    )
    total_input = threshold + offset
    usage = LLMUsage(
        input_tokens=total_input - cache_read - cache_write,
        output_tokens=5_000,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )

    prompt_cost, completion_cost = generic_cost_per_token(
        model=model_name,
        usage=Usage(
            prompt_tokens=total_input,
            completion_tokens=usage.output_tokens,
            total_tokens=total_input + usage.output_tokens,
            prompt_tokens_details=PromptTokensDetailsWrapper(
                cached_tokens=cache_read, cache_creation_tokens=cache_write
            ),
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_write,
        ),
        custom_llm_provider=model_provider,
        model_info=cast(ModelInfo, info),
    )

    cost = cost_at_catalog_rates(usage, info)
    assert cost is not None
    assert float(cost) == pytest.approx(prompt_cost + completion_cost, rel=1e-12)


_TIER_KEYS = {
    "input_cost_per_token_above_128k_tokens": 3e-6,
    "cache_read_input_token_cost_above_128k_tokens": 3e-7,
    # Out of scope: service tiers and 1-hour cache writes.
    "input_cost_per_token_above_128k_tokens_priority": 9e-6,
    "cache_creation_input_token_cost_above_1hr_above_128k_tokens": 9e-6,
}


def test_cost_applies_tier_rates_and_falls_back_missing_tier_fields_to_base() -> None:
    metadata = {**_BASE, **_TIER_KEYS}
    at_threshold = LLMUsage(
        input_tokens=127_000, output_tokens=10, cache_read_tokens=1_000
    )
    above = LLMUsage(input_tokens=127_001, output_tokens=10, cache_read_tokens=1_000)

    # At threshold: base rates; missing base cache_read falls back to base input rate.
    assert cost_at_catalog_rates(at_threshold, metadata) == (
        128_000 * Decimal("1e-6") + 10 * Decimal("2e-6")
    )
    # Above threshold: tier input + tier cache_read, base output (no tier output key).
    assert cost_at_catalog_rates(above, metadata) == (
        127_001 * Decimal("3e-6") + 1_000 * Decimal("3e-7") + 10 * Decimal("2e-6")
    )


def test_cost_rejects_metadata_with_two_thresholds_and_logs_debug(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metadata = {
        **_BASE,
        **_TIER_KEYS,
        "input_cost_per_token_above_200k_tokens": 4e-6,
    }
    debug_log = MagicMock()
    monkeypatch.setattr(usage_pricing.logger, "debug", debug_log)

    assert is_priceable_rates(metadata) is False
    assert has_long_context_tier(metadata) is False
    assert (
        cost_at_catalog_rates(LLMUsage(input_tokens=10, output_tokens=5), metadata)
        is None
    )
    debug_log.assert_called_once()


def test_is_priceable_rates_matches_cost_requirements() -> None:
    assert is_priceable_rates(_BASE) is True
    assert has_long_context_tier(_BASE) is False
    assert is_priceable_rates({**_BASE, **_TIER_KEYS}) is True
    assert has_long_context_tier({**_BASE, **_TIER_KEYS}) is True
    assert is_priceable_rates({"input_cost_per_token": 1e-6}) is False
    assert is_priceable_rates({"output_cost_per_token": 2e-6}) is False
    assert is_priceable_rates(None) is False


def test_cost_ignores_threshold_without_an_input_rate() -> None:
    metadata = {**_BASE, "output_cost_per_token_above_200k_tokens": 4e-6}
    usage = LLMUsage(input_tokens=200_001, output_tokens=10)

    assert cost_at_catalog_rates(usage, metadata) == (
        200_001 * Decimal("1e-6") + 10 * Decimal("2e-6")
    )


@pytest.mark.parametrize("above_threshold", [False, True])
def test_cache_tokens_without_cache_rates_follow_the_input_rate_in_effect(
    above_threshold: bool,
) -> None:
    metadata = {
        "input_cost_per_token": 3e-6,
        "output_cost_per_token": 15e-6,
        "input_cost_per_token_above_200k_tokens": 6e-6,
        "output_cost_per_token_above_200k_tokens": 22.5e-6,
    }
    input_tokens = 200_000 if above_threshold else 100_000
    usage = LLMUsage(
        input_tokens=input_tokens, cache_read_tokens=10, cache_write_tokens=20
    )

    cost = cost_at_catalog_rates(usage, metadata)

    input_rate = Decimal("6e-6") if above_threshold else Decimal("3e-6")
    assert cost == (input_tokens + 10 + 20) * input_rate


def test_cost_ignores_negative_or_non_finite_tier_rates() -> None:
    metadata = {
        **_BASE,
        "input_cost_per_token_above_200k_tokens": -1e-6,
        "output_cost_per_token_above_200k_tokens": float("nan"),
    }
    usage = LLMUsage(input_tokens=200_001, output_tokens=10)

    assert cost_at_catalog_rates(usage, metadata) == (
        200_001 * Decimal("1e-6") + 10 * Decimal("2e-6")
    )


def test_long_context_tier_reasoning_rate_override_and_fallback() -> None:
    # Tier with explicit reasoning rate uses it; tier without falls back to base reasoning rate.
    with_tier_reasoning = {
        **_BASE,
        "output_cost_per_reasoning_token": 5e-6,
        "input_cost_per_token_above_200k_tokens": 2e-6,
        "output_cost_per_token_above_200k_tokens": 4e-6,
        "output_cost_per_reasoning_token_above_200k_tokens": 10e-6,
    }
    usage = LLMUsage(input_tokens=200_001, output_tokens=100, reasoning_tokens=60)
    assert cost_at_catalog_rates(usage, with_tier_reasoning) == (
        200_001 * Decimal("2e-6") + 40 * Decimal("4e-6") + 60 * Decimal("10e-6")
    )

    fallback_to_base_reasoning = {
        **_BASE,
        "output_cost_per_reasoning_token": 5e-6,
        "input_cost_per_token_above_200k_tokens": 2e-6,
        "output_cost_per_token_above_200k_tokens": 4e-6,
    }
    assert cost_at_catalog_rates(usage, fallback_to_base_reasoning) == (
        200_001 * Decimal("2e-6") + 40 * Decimal("4e-6") + 60 * Decimal("5e-6")
    )

    # Without any reasoning rate, reasoning tokens follow the tier output rate above threshold.
    no_reasoning_rate = {
        **_BASE,
        "input_cost_per_token_above_200k_tokens": 2e-6,
        "output_cost_per_token_above_200k_tokens": 4e-6,
    }
    assert cost_at_catalog_rates(usage, no_reasoning_rate) == (
        200_001 * Decimal("2e-6") + 100 * Decimal("4e-6")
    )
