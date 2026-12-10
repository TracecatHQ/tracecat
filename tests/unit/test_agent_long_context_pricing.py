"""Long-context tier rates: parsing LiteLLM keys and metering above the threshold."""

import uuid
from decimal import Decimal
from typing import Any, Literal, cast
from unittest.mock import MagicMock

import pytest
from litellm.litellm_core_utils.llm_cost_calc.utils import generic_cost_per_token
from litellm.types.utils import ModelInfo, PromptTokensDetailsWrapper, Usage

from tracecat.agent.catalog import pricing
from tracecat.agent.catalog.bundled import read_platform_catalog_document
from tracecat.agent.catalog.pricing import (
    _litellm_cost_map,
    lookup_list_rates,
    parse_token_rates,
    price_usage,
    resolve_list_rates,
)
from tracecat.agent.catalog.types import (
    TOKEN_RATE_FIELDS,
    AgentCatalogCustomerRates,
    AgentCatalogTokenRates,
    PricingRowValues,
)
from tracecat.agent.usage.types import LLMUsage

_BASE = {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6}


def _platform_metadata(model_provider: str, model_name: str) -> dict[str, Any]:
    models = cast(list[dict[str, Any]], read_platform_catalog_document().get("models"))
    [entry] = [
        entry
        for entry in models
        if (entry["model_provider"], entry["model_name"])
        == (model_provider, model_name)
    ]
    return entry["metadata"]


# First-party rows read the platform catalog; cloud rows read LiteLLM's bundled map.
@pytest.mark.parametrize(
    ("model_provider", "model_name", "source"),
    [
        ("anthropic", "claude-4-sonnet-20250514", "platform"),
        ("openai", "gpt-5.4", "platform"),
        ("gemini", "gemini-2.5-pro", "platform"),
        ("bedrock", "anthropic.claude-sonnet-4-5-20250929-v1:0", "cloud"),
        ("vertex_ai", "gemini-2.5-pro", "cloud"),
    ],
)
@pytest.mark.parametrize("offset", [-1, 0, 1], ids=["below", "at", "above"])
def test_meter_matches_litellm_cost_calculator_around_threshold(
    model_provider: str,
    model_name: str,
    source: Literal["platform", "cloud"],
    offset: int,
) -> None:
    info = (
        _platform_metadata(model_provider, model_name)
        if source == "platform"
        else _litellm_cost_map()[model_name]
    )
    rates = parse_token_rates(info, model_name=model_name)
    assert rates is not None and rates.long_context is not None
    # Bill only token types the model prices; unpriced cache fallbacks differ by design.
    cache_read = 2_000 if rates.cache_read_input_token_cost is not None else 0
    cache_write = 1_000 if rates.cache_creation_input_token_cost is not None else 0
    total_input = rates.long_context.threshold_tokens + offset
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

    cost = price_usage(usage, customer_rates=None, list_rates=rates)
    assert cost is not None
    assert float(cost) == pytest.approx(prompt_cost + completion_cost, rel=1e-12)


def test_cloud_lookup_reads_the_long_context_tier() -> None:
    rates = lookup_list_rates(
        "bedrock", {"model_id": "anthropic.claude-sonnet-4-5-20250929-v1:0"}
    )

    assert rates is not None and rates.long_context is not None
    assert rates.long_context.threshold_tokens == 200_000
    assert rates.long_context.input_cost_per_token > rates.input_cost_per_token


_TIER_KEYS = {
    "input_cost_per_token_above_128k_tokens": 3e-6,
    "cache_read_input_token_cost_above_128k_tokens": 3e-7,
    # Out of scope: service tiers and 1-hour cache writes.
    "input_cost_per_token_above_128k_tokens_priority": 9e-6,
    "cache_creation_input_token_cost_above_1hr_above_128k_tokens": 9e-6,
}


def test_parse_reads_one_long_context_tier() -> None:
    rates = parse_token_rates({**_BASE, **_TIER_KEYS}, model_name="tiered")

    assert rates is not None and rates.long_context is not None
    assert rates.long_context.model_dump(exclude_none=True) == {
        "threshold_tokens": 128_000,
        "input_cost_per_token": 3e-6,
        "cache_read_input_token_cost": 3e-7,
    }


def test_parse_rejects_rates_with_two_thresholds_naming_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = {**_BASE, **_TIER_KEYS, "input_cost_per_token_above_200k_tokens": 4e-6}
    warning = MagicMock()
    monkeypatch.setattr(pricing.logger, "warning", warning)

    assert parse_token_rates(values, model_name="two-tier-model") is None
    assert warning.call_args.kwargs["model_name"] == "two-tier-model"


def test_parse_ignores_a_threshold_without_an_input_rate() -> None:
    rates = parse_token_rates(
        {**_BASE, "output_cost_per_token_above_200k_tokens": 4e-6},
        model_name="output-tier-only",
    )

    assert rates is not None and rates.long_context is None


_LIST_RATES = AgentCatalogTokenRates.model_validate(
    {
        "input_cost_per_token": 3e-6,
        "output_cost_per_token": 15e-6,
        "long_context": {
            "threshold_tokens": 200_000,
            "input_cost_per_token": 6e-6,
            "output_cost_per_token": 22.5e-6,
        },
    }
)
_LONG_CALL = LLMUsage(input_tokens=200_001, output_tokens=10)


def test_customer_base_rates_keep_the_list_tier() -> None:
    customer = AgentCatalogCustomerRates.model_validate(
        {"input_cost_per_token": 2e-6, "output_cost_per_token": 10e-6}
    )

    cost = price_usage(_LONG_CALL, customer_rates=customer, list_rates=_LIST_RATES)

    assert cost == 200_001 * Decimal("6E-6") + 10 * Decimal("2.25E-5")


_TIERED_CUSTOMER = AgentCatalogCustomerRates.model_validate(
    {
        "input_cost_per_token": 2e-6,
        "output_cost_per_token": 10e-6,
        "long_context": {"input_cost_per_token": 4e-6},
    }
)


def test_customer_tier_uses_the_list_threshold_and_blank_list_tier_rates() -> None:
    usage = LLMUsage(input_tokens=200_000, output_tokens=10)

    at_threshold = price_usage(
        usage, customer_rates=_TIERED_CUSTOMER, list_rates=_LIST_RATES
    )
    above = price_usage(
        _LONG_CALL, customer_rates=_TIERED_CUSTOMER, list_rates=_LIST_RATES
    )

    assert at_threshold == 200_000 * Decimal("2E-6") + 10 * Decimal("1E-5")
    # Customer tier input; the blank tier output uses the list tier output.
    assert above == 200_001 * Decimal("4E-6") + 10 * Decimal("2.25E-5")


def test_customer_tier_is_ignored_once_the_list_tier_is_gone() -> None:
    list_rates = _LIST_RATES.model_copy(update={"long_context": None})

    cost = price_usage(
        _LONG_CALL, customer_rates=_TIERED_CUSTOMER, list_rates=list_rates
    )

    assert cost == 200_001 * Decimal("2E-6") + 10 * Decimal("1E-5")


@pytest.mark.parametrize("above_threshold", [False, True])
def test_cache_tokens_without_cache_rates_follow_the_input_rate_in_effect(
    above_threshold: bool,
) -> None:
    input_tokens = 200_000 if above_threshold else 100_000
    usage = LLMUsage(
        input_tokens=input_tokens, cache_read_tokens=10, cache_write_tokens=20
    )

    cost = price_usage(usage, customer_rates=None, list_rates=_LIST_RATES)

    input_rate = Decimal("6E-6") if above_threshold else Decimal("3E-6")
    assert cost == (input_tokens + 10 + 20) * input_rate


def test_customer_rates_alone_price_a_model_without_list_rates() -> None:
    customer = AgentCatalogCustomerRates.model_validate(
        {**_BASE, "cache_read_input_token_cost": 1e-7}
    )
    usage = LLMUsage(input_tokens=60, output_tokens=10, cache_read_tokens=60)

    cost = price_usage(usage, customer_rates=customer, list_rates=None)

    assert cost == 60 * Decimal("1E-6") + 10 * Decimal("2E-6") + 60 * Decimal("1E-7")


@pytest.mark.parametrize(
    ("organization_id", "model_provider", "metadata", "has_list_rates"),
    [
        (None, "openai", _BASE, True),
        (None, "openai", {}, False),
        (uuid.uuid4(), "vertex_ai", {"vertex_model": "gemini-2.5-pro"}, True),
        (uuid.uuid4(), "azure_openai", {"deployment_name": "gpt-4o"}, False),
        (uuid.uuid4(), "litellm", {}, False),
    ],
    ids=["platform", "platform-unpriced", "cloud", "azure-deployment", "gateway"],
)
def test_resolve_list_rates_by_row_kind(
    organization_id: uuid.UUID | None,
    model_provider: str,
    metadata: dict[str, Any],
    has_list_rates: bool,
) -> None:
    rates = resolve_list_rates(
        organization_id=organization_id,
        model_provider=model_provider,
        model_name="model",
        metadata=metadata,
    )

    assert (rates is not None) == has_list_rates


def test_pricing_row_values_lists_every_rate_column() -> None:
    rate_columns = {
        *TOKEN_RATE_FIELDS,
        *(f"long_context_{field}" for field in TOKEN_RATE_FIELDS),
    }
    assert set(PricingRowValues.__annotations__) == {
        "organization_id",
        "catalog_id",
        "source",
        "long_context_threshold_tokens",
        *rate_columns,
    }
