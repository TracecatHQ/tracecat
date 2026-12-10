"""Golden test: a synthetic models.dev tree builds the expected platform catalog."""

from pathlib import Path
from typing import Any

import orjson
import pytest

from scripts.generate_platform_catalog import (
    CatalogOverrides,
    Limit,
    PlatformCatalog,
    build_platform_catalog,
    load_overrides,
    max_input_tokens,
    unlisted_models,
    verify_checkout_commit,
)
from tracecat.agent.catalog.types import ModelKey

# A lab file and a provider file that inherits it through base_model.
_LAB_OMEGA = """
schema = 2
name = "Omega 1"

[modalities]
input = ["text", "image/png", "application/pdf"]
output = ["text"]

[capabilities]
tools = { supported = true }
reasoning = { supported = true }

[limit]
context = 400_000
input = 272_000
output = 128_000
"""

# Effort model with a long-context tier; region and batch prices are ignored.
_PROVIDER_OMEGA = """
schema = 2
base_model = "openai/omega-1"
base_model_omit = ["limit.input"]

[capabilities]
tools = { supported = true, choice = ["auto", "none"] }
reasoning = { supported = true, default = { type = "effort", value = "none" }, effort = ["none", "low", "high"] }
structured_output = true

[limit]
output = 64_000

[cost.text.input]
price = 2.5
cache = { read = 0.25, write = { "5m" = 3.125, "1h" = 5 } }

[[cost.text.input.overrides]]
when = { context = { gt = 200_000 } }
price = 5
cache = { read = 0.5 }

[[cost.text.input.overrides]]
when = { region = { equals = "eu" } }
price = 9

[cost.text.output]
price = 15

[[cost.text.output.overrides]]
when = { context = { gt = 200_000 } }
price = 22.5

[[cost.multipliers]]
when = { batch = { equals = true } }
factor = { text = 0.5 }
"""

_TOGGLE_ONLY = """
schema = 2
[modalities]
input = ["text"]
output = ["text"]

[capabilities]
tools = { supported = true }
reasoning = { supported = true, toggle = true, default = { type = "toggle", value = false } }

[limit]
context = 131_072
output = 8_192

[cost.text.input]
price = 0.1

[cost.text.output]
price = 0.4
"""

_BUDGET_ONLY = """
schema = 2
[modalities]
input = ["text", "image/jpeg"]
output = ["text"]

[capabilities]
tools = { supported = true, choice = ["auto"] }
reasoning = { supported = true, budget = { min = 128, max = 32_768 } }

[limit]
context = 1_048_576
output = 16_384

[cost.text.input]
price = 1.25

[cost.text.output]
price = 10
"""

_NO_REASONING = """
schema = 2
[modalities]
input = ["text"]
output = ["text"]

[capabilities]
tools = { supported = true }
reasoning = { supported = false }

[limit]
context = 200_000
output = 64_000

[cost.text.input]
price = 3

[cost.text.output]
price = 15
"""

_EMBEDDING = """
schema = 2
type = "embedding"
[modalities]
input = ["text"]
output = ["embedding"]

[capabilities]
tools = { supported = false }
reasoning = { supported = false }

[limit]
context = 8_192
output = 0
"""

_SMALL_WINDOW = _NO_REASONING.replace("200_000", "32_000")

_GUEST_LAB = _NO_REASONING
_GUEST_PROVIDER = 'schema = 2\nbase_model = "otherlab/guest-1"\n'

_OVERRIDES: dict[str, Any] = {
    "models_dev": {"commit": "0" * 40, "as_of": "2026-12-09"},
    "patch": [
        {
            "model_provider": "mistral",
            "model_name": "budget-1",
            "reason": "Docs give a larger output cap",
            "patch": {"limit": {"output": 32_768}},
        }
    ],
    "alias": [
        {
            "model_provider": "anthropic",
            "model_name": "plain-1-20260101",
            "source": "plain-1",
            "reason": "Dated snapshot",
        }
    ],
    "lifecycle": [
        {
            "model_provider": "anthropic",
            "model_name": "plain-1-20260101",
            "deprecated_on": "2026-01-02",
            "retires_on": "2026-02-01",
            "replacement": "plain-1",
            "reason": "Snapshot deprecation",
        }
    ],
    "retired": [
        {
            "model_provider": "gemini",
            "model_name": "retired-1",
            "retires_on": "2026-01-01",
            "replacement": "toggle-1",
            "reason": "Provider retired it",
        }
    ],
}

_PLAIN_METADATA = {
    "input_cost_per_token": 3e-06,
    "max_input_tokens": 200_000,
    "max_output_tokens": 64_000,
    "max_tokens": 64_000,
    "output_cost_per_token": 1.5e-05,
    "provider": "anthropic",
    "reasoning_levels": ["off"],
    "supports_function_calling": True,
    "supports_pdf_input": False,
    "supports_reasoning": False,
    "supports_response_schema": False,
    "supports_tool_choice": False,
    "supports_vision": False,
}


def _write_models_dev(root: Path) -> None:
    files = {
        "models/openai/omega-1.toml": _LAB_OMEGA,
        "models/otherlab/guest-1.toml": _GUEST_LAB,
        "providers/openai/models/omega-1.toml": _PROVIDER_OMEGA,
        "providers/openai/models/embed-1.toml": _EMBEDDING,
        "providers/google/models/toggle-1.toml": _TOGGLE_ONLY,
        "providers/google/models/retired-1.toml": _TOGGLE_ONLY,
        "providers/mistral/models/budget-1.toml": _BUDGET_ONLY,
        "providers/mistral/models/guest-1.toml": _GUEST_PROVIDER,
        "providers/anthropic/models/plain-1.toml": _NO_REASONING,
        "providers/anthropic/models/small-1.toml": _SMALL_WINDOW,
    }
    for relative_path, content in files.items():
        path = root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def test_synthetic_models_dev_tree_builds_expected_catalog(tmp_path: Path) -> None:
    _write_models_dev(tmp_path)

    catalog = build_platform_catalog(
        tmp_path, CatalogOverrides.model_validate(_OVERRIDES)
    )

    assert catalog.document() == {
        "models": [
            {
                "model_provider": "anthropic",
                "model_name": "plain-1",
                "metadata": _PLAIN_METADATA,
            },
            {
                "model_provider": "anthropic",
                "model_name": "plain-1-20260101",
                "metadata": {
                    **_PLAIN_METADATA,
                    "lifecycle": {
                        "deprecated_on": "2026-01-02",
                        "retires_on": "2026-02-01",
                        "replacement": "plain-1",
                    },
                },
            },
            {
                "model_provider": "gemini",
                "model_name": "toggle-1",
                "metadata": {
                    "input_cost_per_token": 1e-07,
                    "max_input_tokens": 131_072,
                    "max_output_tokens": 8_192,
                    "max_tokens": 8_192,
                    "output_cost_per_token": 4e-07,
                    "provider": "gemini",
                    "reasoning_levels": ["off", "high"],
                    "supports_function_calling": True,
                    "supports_pdf_input": False,
                    "supports_reasoning": True,
                    "supports_response_schema": False,
                    "supports_tool_choice": False,
                    "supports_vision": False,
                },
            },
            {
                "model_provider": "mistral",
                "model_name": "budget-1",
                "metadata": {
                    "input_cost_per_token": 1.25e-06,
                    "max_input_tokens": 1_048_576,
                    "max_output_tokens": 32_768,
                    "max_tokens": 32_768,
                    "output_cost_per_token": 1e-05,
                    "provider": "mistral",
                    "reasoning_levels": ["low", "medium", "high"],
                    "supports_function_calling": True,
                    "supports_pdf_input": False,
                    "supports_reasoning": True,
                    "supports_response_schema": False,
                    "supports_tool_choice": True,
                    "supports_vision": True,
                },
            },
            {
                "model_provider": "openai",
                "model_name": "omega-1",
                "metadata": {
                    "cache_creation_input_token_cost": 3.125e-06,
                    "cache_read_input_token_cost": 2.5e-07,
                    "cache_read_input_token_cost_above_200k_tokens": 5e-07,
                    "default_reasoning_level": "off",
                    "input_cost_per_token": 2.5e-06,
                    "input_cost_per_token_above_200k_tokens": 5e-06,
                    "max_input_tokens": 400_000,
                    "max_output_tokens": 64_000,
                    "max_tokens": 64_000,
                    "output_cost_per_token": 1.5e-05,
                    "output_cost_per_token_above_200k_tokens": 2.25e-05,
                    "provider": "openai",
                    "reasoning_levels": ["off", "low", "high"],
                    "supports_function_calling": True,
                    "supports_pdf_input": True,
                    "supports_reasoning": True,
                    "supports_response_schema": True,
                    "supports_tool_choice": True,
                    "supports_vision": True,
                },
            },
        ],
        "retired": [
            {
                "model_provider": "gemini",
                "model_name": "retired-1",
                "lifecycle": {"retires_on": "2026-01-01", "replacement": "toggle-1"},
            }
        ],
    }


_DEPRECATED = _NO_REASONING.replace(
    "schema = 2\n", 'schema = 2\nstatus = "deprecated"\n', 1
)
_OLD_LIFECYCLE = {
    "model_provider": "anthropic",
    "model_name": "old-1",
    "deprecated_on": "2026-01-02",
    "retires_on": "2026-03-01",
    "replacement": "plain-1",
    "reason": "Provider deprecation",
}


def _overrides(**sections: list[dict[str, Any]]) -> CatalogOverrides:
    return CatalogOverrides.model_validate({**_OVERRIDES, **sections})


def _listed(catalog: PlatformCatalog) -> dict[str, dict[str, Any]]:
    return {entry.model_name: entry.metadata for entry in catalog.models}


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        pytest.param(
            Limit(context=400_000, input=272_000, output=272_000),
            128_000,
            id="input-plus-output-overflows",
        ),
        pytest.param(
            Limit(context=1_050_000, input=922_000, output=128_000),
            922_000,
            id="input-plus-output-fits",
        ),
        pytest.param(
            Limit(context=262_144, output=262_144), 262_144, id="shared-window"
        ),
    ],
)
def test_max_input_tokens_leaves_room_for_output(limit: Limit, expected: int) -> None:
    assert max_input_tokens(limit) == expected


def test_deprecated_model_without_a_lifecycle_is_not_listed(tmp_path: Path) -> None:
    _write_models_dev(tmp_path)
    (tmp_path / "providers/anthropic/models/old-1.toml").write_text(_DEPRECATED)

    catalog = build_platform_catalog(tmp_path, _overrides())

    assert "old-1" not in _listed(catalog)


def test_dropping_a_listed_model_is_reported(tmp_path: Path) -> None:
    _write_models_dev(tmp_path)
    (tmp_path / "providers/anthropic/models/old-1.toml").write_text(_DEPRECATED)
    previous = orjson.dumps(
        {"models": [{"model_provider": "anthropic", "model_name": "old-1"}]}
    )

    catalog = build_platform_catalog(tmp_path, _overrides())

    assert unlisted_models(previous, catalog) == [ModelKey("anthropic", "old-1")]


def test_listed_deprecated_model_keeps_its_lifecycle_and_alias(
    tmp_path: Path,
) -> None:
    _write_models_dev(tmp_path)
    (tmp_path / "providers/anthropic/models/old-1.toml").write_text(_DEPRECATED)
    overrides = _overrides(
        alias=[
            *_OVERRIDES["alias"],
            {
                "model_provider": "anthropic",
                "model_name": "old-1-20260101",
                "source": "old-1",
                "reason": "Dated snapshot",
            },
        ],
        lifecycle=[*_OVERRIDES["lifecycle"], _OLD_LIFECYCLE],
    )

    listed = _listed(build_platform_catalog(tmp_path, overrides))

    expected = {
        "deprecated_on": "2026-01-02",
        "retires_on": "2026-03-01",
        "replacement": "plain-1",
    }
    assert listed["old-1"]["lifecycle"] == expected
    assert listed["old-1-20260101"]["lifecycle"] == expected


def test_excluded_models_and_families_are_not_listed(tmp_path: Path) -> None:
    _write_models_dev(tmp_path)
    (tmp_path / "providers/openai/models/research-1.toml").write_text(
        _NO_REASONING.replace("schema = 2\n", 'schema = 2\nfamily = "research"\n', 1)
    )
    overrides = _overrides(
        exclude=[
            {
                "model_provider": "gemini",
                "model_name": "toggle-1",
                "reason": "Not an agent model",
            }
        ],
        exclude_family=[{"family": "research", "reason": "Not an agent model"}],
        retired=[],
    )

    listed = _listed(build_platform_catalog(tmp_path, overrides))

    assert "toggle-1" not in listed
    assert "research-1" not in listed


@pytest.mark.parametrize(
    ("sections", "match"),
    [
        pytest.param(
            {"retired": [{**_OVERRIDES["retired"][0], "replacement": "retired-1"}]},
            "Replacements must be listed models without a lifecycle",
            id="retired-replacement",
        ),
        pytest.param(
            {
                "retired": [
                    {**_OVERRIDES["retired"][0], "replacement": "plain-1-20260101"}
                ]
            },
            "Replacements must be listed models without a lifecycle",
            id="deprecated-replacement",
        ),
        pytest.param(
            {"lifecycle": [{**_OVERRIDES["lifecycle"][0], "replacement": "missing-1"}]},
            "Replacements must be listed models without a lifecycle",
            id="lifecycle-replacement",
        ),
        pytest.param(
            {
                "exclude": [
                    {
                        "model_provider": "openai",
                        "model_name": "missing-1",
                        "reason": "Stale",
                    }
                ]
            },
            "Exclusions name models models.dev does not have",
            id="unknown-exclusion",
        ),
        pytest.param(
            {
                "patch": [
                    {
                        "model_provider": "openai",
                        "model_name": "embed-1",
                        "reason": "Stale",
                        "patch": {"limit": {"output": 1}},
                    }
                ]
            },
            "Patches name models the catalog does not list from models.dev",
            id="unlisted-patch",
        ),
        pytest.param(
            {
                "patch": [
                    {
                        "model_provider": "anthropic",
                        "model_name": "plain-1-20260101",
                        "reason": "Aliases copy their source's row",
                        "patch": {"limit": {"output": 1}},
                    }
                ]
            },
            "Patches name models the catalog does not list from models.dev",
            id="alias-patch",
        ),
        pytest.param(
            {
                "alias": [
                    {
                        "model_provider": "openai",
                        "model_name": "embed-1-latest",
                        "source": "embed-1",
                        "reason": "Stale",
                    }
                ],
                "lifecycle": [],
            },
            "Aliases name sources the catalog does not list",
            id="unlisted-alias-source",
        ),
        pytest.param(
            {
                "alias": [
                    {
                        "model_provider": "gemini",
                        "model_name": "retired-1",
                        "source": "toggle-1",
                        "reason": "Collides with a retired ID",
                    }
                ],
                "lifecycle": [],
            },
            "Retired models are still listed",
            id="alias-of-retired-id",
        ),
    ],
)
def test_overrides_must_name_listed_models(
    tmp_path: Path, sections: dict[str, list[dict[str, Any]]], match: str
) -> None:
    _write_models_dev(tmp_path)

    with pytest.raises(ValueError, match=match):
        build_platform_catalog(tmp_path, _overrides(**sections))


@pytest.mark.parametrize(
    ("start", "expected_input_cost"),
    [
        pytest.param("2026-12-09", 2e-07, id="in-effect-on-as-of"),
        pytest.param("2026-12-10", 1e-07, id="after-as-of"),
    ],
)
def test_date_multipliers_apply_from_as_of(
    tmp_path: Path, start: str, expected_input_cost: float
) -> None:
    _write_models_dev(tmp_path)
    (tmp_path / "providers/google/models/toggle-1.toml").write_text(
        _TOGGLE_ONLY
        + f"""
[[cost.multipliers]]
when = {{ date = {{ gte = "{start}" }} }}
factor = {{ text = 2, audio = 3 }}
"""
    )

    metadata = _listed(build_platform_catalog(tmp_path, _overrides()))["toggle-1"]

    assert metadata["input_cost_per_token"] == expected_input_cost


@pytest.mark.parametrize(
    ("when", "factor", "raises"),
    [
        pytest.param(
            '{ utc_hours = { gte = "22:00" } }', "0.5", True, id="scales-token-rates"
        ),
        pytest.param(
            '{ utc_hours = { gte = "22:00" } }',
            "{ audio = 0.5 }",
            False,
            id="scales-audio-only",
        ),
        pytest.param(
            '{ date = { gte = "2026-01-01", lt = "2026-02-01" } }',
            "0.5",
            True,
            id="date-window",
        ),
    ],
)
def test_unsupported_multiplier_conditions_fail_only_on_token_rates(
    tmp_path: Path, when: str, factor: str, raises: bool
) -> None:
    _write_models_dev(tmp_path)
    (tmp_path / "providers/google/models/toggle-1.toml").write_text(
        _TOGGLE_ONLY
        + f"""
[[cost.multipliers]]
when = {when}
factor = {factor}
"""
    )

    if raises:
        with pytest.raises(ValueError, match="Unsupported price multiplier condition"):
            build_platform_catalog(tmp_path, _overrides())
    else:
        assert "toggle-1" in _listed(build_platform_catalog(tmp_path, _overrides()))


_INPUT_TIER_200K = (
    "[[cost.text.input.overrides]]\n"
    "when = { context = { gt = 200_000 } }\n"
    "price = 5\n"
    "cache = { read = 0.5 }\n\n"
)
_OUTPUT_TIER_128K = """
[[cost.text.output.overrides]]
when = { context = { gt = 128_000 } }
price = 30
"""


@pytest.mark.parametrize(
    ("when", "raises"),
    [
        pytest.param('{ region = { equals = "global" } }', False, id="regional"),
        # Non-batch requests include the default request.
        pytest.param("{ batch = { equals = true } }", True, id="non-batch"),
        pytest.param('{ region = { equals = "eu" } }', True, id="non-eu-region"),
    ],
)
def test_only_a_non_global_region_negation_is_opt_in(
    tmp_path: Path, when: str, raises: bool
) -> None:
    _write_models_dev(tmp_path)
    (tmp_path / "providers/google/models/toggle-1.toml").write_text(
        _TOGGLE_ONLY
        + f"""
[[cost.multipliers]]
when = {{ not = {when} }}
factor = {{ text = 1.1 }}
"""
    )

    if raises:
        with pytest.raises(ValueError, match="Unsupported price multiplier condition"):
            build_platform_catalog(tmp_path, _overrides())
    else:
        metadata = _listed(build_platform_catalog(tmp_path, _overrides()))["toggle-1"]
        assert metadata["input_cost_per_token"] == 1e-07


_UNPRICED = _NO_REASONING.split("[cost.text.input]")[0]
_LIMIT_200K = "context = 200_000\noutput = 64_000"


@pytest.mark.parametrize(
    ("relative_path", "content", "match"),
    [
        pytest.param(
            "providers/openai/models/omega-1.toml",
            _PROVIDER_OMEGA
            + _OUTPUT_TIER_128K
            + _INPUT_TIER_200K.replace("200_000", "128_000"),
            "More than one long-context tier",
            id="two-tiers",
        ),
        pytest.param(
            "providers/anthropic/models/plain-1.toml",
            _NO_REASONING.replace(_LIMIT_200K, "context = 200_000\noutput = 300_000"),
            "Output caps above the context window",
            id="output-above-context",
        ),
        pytest.param(
            "providers/anthropic/models/plain-1.toml",
            _NO_REASONING.replace(
                _LIMIT_200K, "context = 400_000\ninput = 272_000\noutput = 340_000"
            ),
            "Rows below the agent context window",
            id="input-squeezed-below-window",
        ),
        pytest.param(
            "providers/anthropic/models/plain-1.toml",
            _UNPRICED,
            "Rows without input and output prices",
            id="unpriced",
        ),
        pytest.param(
            "providers/openai/models/omega-1.toml",
            _PROVIDER_OMEGA.replace(_INPUT_TIER_200K, ""),
            "Long-context tiers without an input price",
            id="tier-output-only",
        ),
        pytest.param(
            "providers/openai/models/omega-1.toml",
            _PROVIDER_OMEGA + _OUTPUT_TIER_128K,
            "Long-context tiers without an input price",
            id="tier-mixed",
        ),
        pytest.param(
            "providers/openai/models/omega-1.toml",
            _PROVIDER_OMEGA.replace(
                "context = { gt = 200_000 }",
                "context = { gt = 200_000, lte = 400_000 }",
            ),
            "Unsupported context price condition",
            id="bounded-context-tier",
        ),
        pytest.param(
            "providers/openai/models/omega-1.toml",
            _PROVIDER_OMEGA.replace(
                'when = { region = { equals = "eu" } }',
                'when = { date = { gte = "2026-01-01" } }',
            ),
            "Unsupported price override condition",
            id="dated-price-override",
        ),
        pytest.param(
            "providers/anthropic/models/plain-1.toml",
            _NO_REASONING.replace(
                "reasoning = { supported = false }",
                'reasoning = { supported = true, effort = ["none"] }',
            ),
            "Reasoning rows without a level above off",
            id="reasoning-only-off",
        ),
        pytest.param(
            "providers/anthropic/models/reason-1.toml",
            _TOGGLE_ONLY.replace(
                'default = { type = "toggle", value = false }',
                'effort = ["low", "high"]',
            ),
            "Reasoning Claude rows need a default level",
            id="claude-without-default",
        ),
        pytest.param(
            "providers/google/models/toggle-1.toml",
            _TOGGLE_ONLY.replace(
                'default = { type = "toggle", value = false }',
                'default = { type = "effort", value = "low" }',
            ),
            "Default levels the row does not accept",
            id="default-outside-levels",
        ),
    ],
)
def test_build_rejects_rows_that_fail_a_check(
    tmp_path: Path, relative_path: str, content: str, match: str
) -> None:
    assert _LIMIT_200K in _NO_REASONING and _INPUT_TIER_200K in _PROVIDER_OMEGA
    _write_models_dev(tmp_path)
    (tmp_path / relative_path).write_text(content)

    with pytest.raises(ValueError, match=match):
        build_platform_catalog(tmp_path, _overrides())


def test_models_dev_folder_must_be_a_git_checkout(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="is not a git checkout"):
        verify_checkout_commit(tmp_path, "0" * 40)


def test_committed_overrides_parse() -> None:
    assert load_overrides().models_dev.commit
