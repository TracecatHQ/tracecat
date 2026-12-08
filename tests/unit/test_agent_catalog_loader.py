"""Tests for platform catalog loading resilience."""

import re

import orjson
import pytest
from pydantic import ConfigDict, Field

from tracecat.agent.catalog import bundled, loader
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.pricing import parse_token_rates
from tracecat.agent.catalog.service import PlatformCatalogEntry
from tracecat.agent.catalog.types import AgentCatalogTokenRates, ModelKey


class ModelProfile(AgentCatalogTokenRates):
    """Facts every first-party platform row's metadata must carry."""

    model_config = ConfigDict(extra="ignore")

    max_input_tokens: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    reasoning_levels: tuple[ReasoningLevel, ...] = Field(min_length=1)


class _CatalogResource:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def joinpath(self, name: str) -> "_CatalogResource":
        assert name == "platform_catalog.json"
        return self

    def read_bytes(self) -> bytes:
        return self._payload


def _stub_catalog_resource(monkeypatch: pytest.MonkeyPatch, payload: bytes) -> None:
    monkeypatch.setattr(
        bundled.resources,
        "files",
        lambda _package: _CatalogResource(payload),
    )


@pytest.mark.parametrize(
    "payload",
    [
        b"[]",
        b'{"models": {"model_provider": "openai", "model_name": "gpt-5"}}',
        b'{"models": ["not-a-model", {"model_provider": "openai"}]}',
        b'{"models": [{"model_provider": "", "model_name": "gpt-5"}]}',
        b'{"models": [{"model_provider": "openai", "model_name": "gpt-5", "metadata": "bad"}]}',
    ],
)
def test_get_platform_catalog_models_ignores_malformed_shapes(
    monkeypatch: pytest.MonkeyPatch,
    payload: bytes,
) -> None:
    _stub_catalog_resource(monkeypatch, payload)

    assert loader.get_platform_catalog_models() == []


def test_get_platform_catalog_models_filters_malformed_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_catalog_resource(
        monkeypatch,
        orjson.dumps(
            {
                "models": [
                    {
                        "model_provider": "openai",
                        "model_name": "gpt-5",
                        "metadata": {"family": "gpt"},
                    },
                    {"model_provider": "anthropic"},
                    "not-a-model",
                ]
            }
        ),
    )

    assert loader.get_platform_catalog_models() == [
        PlatformCatalogEntry(
            model_provider="openai",
            model_name="gpt-5",
            metadata={"family": "gpt"},
        )
    ]


def test_bundled_platform_catalog_loads() -> None:
    entries = loader.get_platform_catalog_models()

    assert {entry.model_provider for entry in entries} >= {"openai", "anthropic"}


def test_bundled_platform_rows_carry_a_profile_with_ordered_levels() -> None:
    for entry in loader.get_platform_catalog_models():
        levels = ModelProfile.model_validate(entry.metadata).reasoning_levels
        ordered = [level for level in ReasoningLevel if level in levels]
        assert list(levels) == ordered, entry.model_name
        reasons = levels != (ReasoningLevel.OFF,)
        assert entry.metadata.get("supports_reasoning", False) == reasons, (
            entry.model_name
        )


# Any key naming a threshold, service-tier and 1-hour cache variants included.
_THRESHOLD_KEY = re.compile(r"_above_(?P<threshold>\d+k?)_tokens")


def test_bundled_tier_keys_name_one_threshold_with_an_input_rate() -> None:
    tiered = 0
    for entry in loader.get_platform_catalog_models():
        thresholds = {
            match["threshold"]
            for key in entry.metadata
            if (match := _THRESHOLD_KEY.search(key))
        }
        assert len(thresholds) <= 1, (entry.model_name, sorted(thresholds))
        if not thresholds:
            continue
        [threshold] = thresholds
        input_key = f"input_cost_per_token_above_{threshold}_tokens"
        assert entry.metadata.get(input_key) is not None, entry.model_name
        rates = parse_token_rates(entry.metadata, model_name=entry.model_name)
        assert rates is not None and rates.long_context is not None, entry.model_name
        tiered += 1

    assert tiered


def test_parse_retired_models_keeps_valid_entries_only() -> None:
    retired = bundled.parse_retired_models(
        {
            "retired": [
                {
                    "model_provider": "openai",
                    "model_name": "gpt-5.1-codex-max",
                    "lifecycle": {
                        "retires_on": "2026-07-23",
                        "replacement": "gpt-5.6-sol",
                    },
                },
                {"model_provider": "openai", "model_name": "no-lifecycle"},
                "not-a-model",
            ]
        }
    )

    assert list(retired) == [ModelKey("openai", "gpt-5.1-codex-max")]
    assert retired[ModelKey("openai", "gpt-5.1-codex-max")].replacement == "gpt-5.6-sol"
    assert bundled.parse_retired_models({"retired": {"bad": "shape"}}) == {}


def test_platform_catalog_includes_gpt_6_2_astra_and_sol() -> None:
    entries = {
        entry.model_name: entry
        for entry in loader.get_platform_catalog_models()
        if entry.model_provider == "openai"
    }

    assert {"gpt-6.2-astra", "gpt-6.2-sol"}.issubset(entries)
    astra = entries["gpt-6.2-astra"].metadata
    sol = entries["gpt-6.2-sol"].metadata
    assert astra["input_cost_per_token"] == 8e-06
    assert astra["output_cost_per_token"] == 4e-05
    assert astra["cache_read_input_token_cost"] == 4e-07
    assert sol["input_cost_per_token"] == 2e-06
    assert sol["output_cost_per_token"] == 1e-05
    assert sol["cache_read_input_token_cost"] == 1e-07
    assert sol["max_input_tokens"] == 922000
    assert sol["max_output_tokens"] == 128000
