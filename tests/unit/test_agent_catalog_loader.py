"""Tests for platform catalog loading resilience."""

import orjson
import pytest

from scripts.generate_platform_catalog import (
    MIN_AGENT_CONTEXT_WINDOW_TOKENS,
    ReasoningLevel,
)
from tracecat.agent.catalog import bundled, loader
from tracecat.agent.catalog.service import PlatformCatalogEntry
from tracecat.agent.catalog.types import ModelKey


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


def test_bundled_platform_rows_fit_an_agent_with_ordered_levels() -> None:
    for entry in loader.get_platform_catalog_models():
        metadata = entry.metadata
        assert metadata["max_input_tokens"] >= MIN_AGENT_CONTEXT_WINDOW_TOKENS, (
            entry.model_name
        )
        assert metadata["max_output_tokens"] > 0, entry.model_name
        # Absent only on always-on reasoning models, which take no level.
        if (levels := metadata.get("reasoning_levels")) is None:
            continue
        assert levels, entry.model_name
        assert levels == sorted(levels, key=list(ReasoningLevel).index), (
            entry.model_name
        )
        assert metadata["supports_reasoning"] == (levels != ["off"]), entry.model_name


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


def test_platform_catalog_includes_openai_cyber_models() -> None:
    entries = {
        entry.model_name: entry
        for entry in loader.get_platform_catalog_models()
        if entry.model_provider == "openai"
    }

    assert {"gpt-6-cyber", "gpt-5.6-cyber"}.issubset(entries)
    gpt_6_cyber = entries["gpt-6-cyber"].metadata
    gpt_5_6_cyber = entries["gpt-5.6-cyber"].metadata
    assert gpt_6_cyber["input_cost_per_token"] == 2e-05
    assert gpt_6_cyber["output_cost_per_token"] == 0.0001
    assert gpt_6_cyber["cache_read_input_token_cost"] == 2e-06
    assert gpt_6_cyber["max_input_tokens"] == 922000
    assert gpt_5_6_cyber["input_cost_per_token"] == 1.25e-05
    assert gpt_5_6_cyber["output_cost_per_token"] == 7.5e-05
    assert gpt_5_6_cyber["cache_read_input_token_cost"] == 1.25e-06
    assert gpt_5_6_cyber["max_input_tokens"] == 272000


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


def test_platform_catalog_includes_gpt_6_1_terra() -> None:
    entries = {
        entry.model_name: entry
        for entry in loader.get_platform_catalog_models()
        if entry.model_provider == "openai"
    }

    assert "gpt-6.1-terra" in entries
    terra = entries["gpt-6.1-terra"].metadata
    assert terra["input_cost_per_token"] == 1e-06
    assert terra["output_cost_per_token"] == 5e-06
    assert terra["cache_read_input_token_cost"] == 5e-08
    assert terra["max_input_tokens"] == 922000
    assert terra["max_output_tokens"] == 128000
    assert terra["supports_function_calling"] is True


def test_platform_catalog_includes_current_anthropic_gemini_mistral_models() -> None:
    entries = {
        (entry.model_provider, entry.model_name): entry.metadata
        for entry in loader.get_platform_catalog_models()
    }

    expected = {
        ("anthropic", "claude-fable-5-2"): (8e-06, 4e-05, 1000000),
        ("gemini", "gemini-4-carbon"): (4e-06, 2e-05, 1048576),
        ("gemini", "gemini-4-neon"): (3e-06, 1.5e-05, 1048576),
        ("gemini", "gemini-4-hydrogen"): (1.5e-06, 7.5e-06, 1048576),
        ("gemini", "gemini-3.8-flash"): (7.5e-07, 3.75e-06, 1048576),
        ("gemini", "gemini-3.6-flash"): (7.5e-07, 3.75e-06, 1048576),
        ("gemini", "gemini-3.5-flash-lite"): (3e-07, 2.5e-06, 1048576),
        ("mistral", "mistral-large-4"): (7e-07, 2.1e-06, 1048576),
        ("mistral", "mistral-large-4-0"): (7e-07, 2.1e-06, 1048576),
        ("mistral", "mistral-small-2603"): (1.5e-07, 6e-07, 262144),
    }
    for key, (input_cost, output_cost, max_input) in expected.items():
        assert key in entries, key
        metadata = entries[key]
        assert metadata["input_cost_per_token"] == input_cost, key
        assert metadata["output_cost_per_token"] == output_cost, key
        assert metadata["max_input_tokens"] == max_input, key
        assert metadata["supports_function_calling"] is True, key
        assert "lifecycle" not in metadata, key
    for name in ("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"):
        assert entries[("gemini", name)]["max_output_tokens"] == 65536


def test_platform_catalog_marks_redirected_models_deprecated() -> None:
    entries = {
        (entry.model_provider, entry.model_name): entry.metadata
        for entry in loader.get_platform_catalog_models()
    }

    expected = {
        ("mistral", "mistral-large-2512"): ("2027-04-30", "mistral-large-4-0"),
        ("mistral", "codestral-2508"): ("2026-12-31", None),
    }
    for key, (retires_on, replacement) in expected.items():
        lifecycle = entries[key]["lifecycle"]
        assert lifecycle["retires_on"] == retires_on, key
        assert lifecycle.get("replacement") == replacement, key
    retired = bundled.get_retired_platform_models()
    for name, replacement in (
        ("gemini-2.5-pro", "gemini-3.8-flash"),
        ("gemini-2.5-flash", "gemini-3.5-flash-lite"),
    ):
        key = ModelKey("gemini", name)
        assert key not in entries, key
        assert retired[key].retires_on.isoformat() == "2026-12-01", key
        assert retired[key].replacement == replacement, key


def test_platform_catalog_mistral_latest_aliases_track_current_models() -> None:
    entries = {
        entry.model_name: entry.metadata
        for entry in loader.get_platform_catalog_models()
        if entry.model_provider == "mistral"
    }

    # models.dev names the alias row itself; every other fact tracks the snapshot.
    assert entries["mistral-small-latest"]["display_name"] == "Mistral Small (latest)"
    small = entries["mistral-small-latest"] | {"display_name": None}
    assert small == entries["mistral-small-2603"] | {"display_name": None}
    medium = entries["mistral-medium-latest"]
    assert medium["input_cost_per_token"] == 1.5e-06
    assert medium["max_input_tokens"] == 262144
    assert medium["lifecycle"]["replacement"] == "mistral-large-4-0"
    assert (
        entries["codestral-latest"]["lifecycle"]
        == entries["codestral-2508"]["lifecycle"]
    )
    retired = bundled.get_retired_platform_models()
    for alias, snapshot in (
        ("devstral-latest", "devstral-2512"),
        ("magistral-medium-latest", "magistral-medium-1-2-2509"),
        ("magistral-small-latest", "magistral-small-1-2-2509"),
    ):
        alias_lifecycle = retired[ModelKey("mistral", alias)]
        snapshot_lifecycle = retired[ModelKey("mistral", snapshot)]
        assert alias_lifecycle.retires_on == snapshot_lifecycle.retires_on, alias
        assert alias_lifecycle.replacement == snapshot_lifecycle.replacement, alias


def test_platform_catalog_includes_claude_5_6_models() -> None:
    entries = {
        entry.model_name: entry.metadata
        for entry in loader.get_platform_catalog_models()
        if entry.model_provider == "anthropic"
    }

    expected = {
        "claude-opus-5-6": ("Claude Opus 5.6", 4e-06, 2e-05, 2e-07, 5e-06),
        "claude-sonnet-5-6": ("Claude Sonnet 5.6", 2e-06, 1e-05, 1e-07, 2.5e-06),
    }
    for model_name, (
        display_name,
        input_cost,
        output_cost,
        cache_read,
        cache_write,
    ) in expected.items():
        assert model_name in entries, model_name
        metadata = entries[model_name]
        assert metadata["display_name"] == display_name
        assert metadata["release_date"] == "2026-12-21"
        assert metadata["input_cost_per_token"] == input_cost
        assert metadata["output_cost_per_token"] == output_cost
        assert metadata["cache_read_input_token_cost"] == cache_read
        assert metadata["cache_creation_input_token_cost"] == cache_write
        assert metadata["max_input_tokens"] == 1000000
        assert metadata["max_output_tokens"] == 128000
        assert metadata["reasoning_levels"] == ["low", "medium", "high", "xhigh", "max"]
        assert metadata["supports_function_calling"] is True
        assert metadata["supports_pdf_input"] is True
        assert metadata["supports_vision"] is True
        assert "lifecycle" not in metadata
