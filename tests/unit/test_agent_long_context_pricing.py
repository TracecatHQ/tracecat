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
_TIER_200K = {
    "input_cost_per_token_above_200k_tokens": 2e-6,
    "output_cost_per_token_above_200k_tokens": 4e-6,
}
_CACHE_ONLY_TIER = {
    "input_cost_per_token": 3e-6,
    "output_cost_per_token": 15e-6,
    "input_cost_per_token_above_200k_tokens": 6e-6,
}
_REASONING = LLMUsage(input_tokens=200_001, output_tokens=100, reasoning_tokens=60)


@pytest.mark.parametrize(
    ("metadata", "usage", "expected"),
    [
        # At the threshold: base rates; a missing cache-read rate follows input.
        pytest.param({**_BASE, **_TIER_KEYS}, LLMUsage(input_tokens=127_000, output_tokens=10, cache_read_tokens=1_000),
                     128_000 * Decimal("1e-6") + 10 * Decimal("2e-6"), id="at-threshold"),
        # Above: tier input and cache-read rates, base output (no tier output key).
        pytest.param({**_BASE, **_TIER_KEYS}, LLMUsage(input_tokens=127_001, output_tokens=10, cache_read_tokens=1_000),
                     127_001 * Decimal("3e-6") + 1_000 * Decimal("3e-7") + 10 * Decimal("2e-6"), id="above-threshold"),
        pytest.param({**_BASE, "output_cost_per_token_above_200k_tokens": 4e-6}, LLMUsage(input_tokens=200_001, output_tokens=10),
                     200_001 * Decimal("1e-6") + 10 * Decimal("2e-6"), id="threshold-without-input-rate-ignored"),
        pytest.param({**_BASE, "input_cost_per_token_above_200k_tokens": -1e-6, "output_cost_per_token_above_200k_tokens": float("nan")},
                     LLMUsage(input_tokens=200_001, output_tokens=10), 200_001 * Decimal("1e-6") + 10 * Decimal("2e-6"), id="invalid-tier-rates-ignored"),
        # Cache tokens without cache rates follow the input rate in effect.
        pytest.param(_CACHE_ONLY_TIER, LLMUsage(input_tokens=100_000, cache_read_tokens=10, cache_write_tokens=20), 100_030 * Decimal("3e-6"), id="cache-below"),
        pytest.param(_CACHE_ONLY_TIER, LLMUsage(input_tokens=200_000, cache_read_tokens=10, cache_write_tokens=20), 200_030 * Decimal("6e-6"), id="cache-above"),
        pytest.param({**_BASE, **_TIER_200K, "output_cost_per_reasoning_token": 5e-6, "output_cost_per_reasoning_token_above_200k_tokens": 10e-6}, _REASONING,
                     200_001 * Decimal("2e-6") + 40 * Decimal("4e-6") + 60 * Decimal("10e-6"), id="tier-reasoning-rate"),
        pytest.param({**_BASE, **_TIER_200K, "output_cost_per_reasoning_token": 5e-6}, _REASONING,
                     200_001 * Decimal("2e-6") + 40 * Decimal("4e-6") + 60 * Decimal("5e-6"), id="base-reasoning-rate-above-threshold"),
        pytest.param({**_BASE, **_TIER_200K}, _REASONING, 200_001 * Decimal("2e-6") + 100 * Decimal("4e-6"), id="no-reasoning-rate"),
    ],
)  # fmt: skip
def test_cost_at_catalog_rates(
    metadata: dict[str, Any], usage: LLMUsage, expected: Decimal
) -> None:
    assert cost_at_catalog_rates(usage, metadata) == expected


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
