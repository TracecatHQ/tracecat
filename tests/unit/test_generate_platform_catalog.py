"""Golden test: a synthetic models.dev tree builds the expected platform catalog."""

from pathlib import Path
from typing import Any

import orjson
import pytest
from pydantic import ValidationError

from scripts.generate_platform_catalog import (
    CatalogCheckError,
    CatalogOverrides,
    ModelFacts,
    PlatformCatalog,
    ReasoningLevel,
    ReasoningSupport,
    build_matching_data,
    build_platform_catalog,
    load_overrides,
    load_snapshot,
    max_input_tokens,
    reasoning_levels,
    unlisted_models,
    verify_checkout_commit,
)
from tests.support.models_dev_tree import (
    AS_OF,
    NO_REASONING,
    NO_REASONING_PRICE,
    OVERRIDES,
    PROVIDER_OMEGA,
    TOGGLE_ONLY,
    UNPRICED,
    replaced,
)
from tracecat.agent.catalog import enums as catalog_enums
from tracecat.agent.catalog.types import ModelKey

_PLAIN_METADATA = {
    **NO_REASONING_PRICE,
    "max_input_tokens": 200_000,
    "max_output_tokens": 64_000,
    "max_tokens": 64_000,
    "provider": "anthropic",
    "reasoning_levels": ["off"],
    "supports_function_calling": True,
    "supports_pdf_input": False,
    "supports_reasoning": False,
    "supports_response_schema": False,
    "supports_tool_choice": False,
    "supports_vision": False,
}
_DEPRECATED = replaced(
    NO_REASONING, "schema = 2\n", 'schema = 2\nstatus = "deprecated"\n'
)
_OLD_LIFECYCLE = {
    "model_provider": "anthropic",
    "model_name": "old-1",
    "deprecated_on": "2026-01-02",
    "retires_on": "2026-03-01",
    "replacement": "plain-1",
    "reason": "Provider deprecation",
}
# PROVIDER_OMEGA's input tier, cache read price included.
_OMEGA_INPUT_TIER = (
    "[[cost.text.input.overrides]]\n"
    "when = { context = { gt = 200_000 } }\n"
    "price = 5\n"
    "cache = { read = 0.5 }\n\n"
)
# Tiers follow models.dev's order: a higher threshold comes later.
_OUTPUT_TIER_300K = """
[[cost.text.output.overrides]]
when = { context = { gt = 300_000 } }
price = 30
"""
_LIMIT_200K = "context = 200_000\noutput = 64_000"

pytest_plugins = ["tests.support.models_dev_tree"]


def _overrides(**sections: list[dict[str, Any]]) -> CatalogOverrides:
    return CatalogOverrides.model_validate({**OVERRIDES, **sections})


def _build(
    models_dev_dir: Path, overrides: CatalogOverrides | None = None
) -> PlatformCatalog:
    overrides = overrides or _overrides()
    return build_platform_catalog(load_snapshot(models_dev_dir, overrides), overrides)


def _listed(catalog: PlatformCatalog) -> dict[str, dict[str, Any]]:
    return {entry.model_name: entry.metadata for entry in catalog.models}


def _write(models_dev_dir: Path, relative_path: str, content: str) -> None:
    (models_dev_dir / relative_path).write_text(content)


def test_synthetic_models_dev_tree_builds_expected_catalog(models_dev: Path) -> None:
    assert _build(models_dev).document() == {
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
                    "display_name": "Omega 1",
                    "input_cost_per_token": 2.5e-06,
                    "input_cost_per_token_above_200k_tokens": 5e-06,
                    "max_input_tokens": 400_000,
                    "max_output_tokens": 64_000,
                    "max_tokens": 64_000,
                    "output_cost_per_token": 1.5e-05,
                    "output_cost_per_token_above_200k_tokens": 2.25e-05,
                    "provider": "openai",
                    "reasoning_levels": ["off", "low", "high"],
                    "release_date": "2025-08-07",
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


def test_patch_reaches_listed_and_matching_rows(models_dev: Path) -> None:
    overrides = _overrides()
    snapshot = load_snapshot(models_dev, overrides)

    catalog = build_platform_catalog(snapshot, overrides)
    matching = build_matching_data(snapshot, (), (), AS_OF)

    assert _listed(catalog)["budget-1"]["max_output_tokens"] == 32_768
    [budget] = [
        row for row in matching.providers["mistral"].rows if row.id == "budget-1"
    ]
    assert budget.facts.output_limit == 32_768


def test_display_name_and_release_date_follow_the_models_dev_merge(
    models_dev: Path,
) -> None:
    # Provider file beats lab, patch beats provider file, alias copies its source.
    _write(
        models_dev,
        "providers/openai/models/omega-1.toml",
        replaced(PROVIDER_OMEGA, "schema = 2\n", 'schema = 2\nname = "Omega One"\n'),
    )
    _write(
        models_dev,
        "providers/anthropic/models/plain-1.toml",
        replaced(
            NO_REASONING,
            "schema = 2\n",
            'schema = 2\nname = "Plain One"\nrelease_date = "2025-06-01"\n',
        ),
    )
    patch = {
        "model_provider": "anthropic",
        "model_name": "plain-1",
        "reason": "Name and date from the provider's docs",
        "patch": {"name": "Plain 1", "release_date": "2026-01-01"},
    }

    listed = _listed(_build(models_dev, _overrides(patch=[*OVERRIDES["patch"], patch])))

    labels = {
        name: (metadata.get("display_name"), metadata.get("release_date"))
        for name, metadata in listed.items()
    }
    assert labels == {
        "omega-1": ("Omega One", "2025-08-07"),
        "plain-1": ("Plain 1", "2026-01-01"),
        "plain-1-20260101": ("Plain 1", "2026-01-01"),
        "toggle-1": (None, None),
        "budget-1": (None, None),
    }


@pytest.mark.parametrize("release_date", ["2026-1-1", "2026", "2026-13", "Jan 2026"])
def test_patched_release_date_must_be_a_month_or_day(
    models_dev: Path, release_date: str
) -> None:
    patch = {
        "model_provider": "anthropic",
        "model_name": "plain-1",
        "reason": "Date from the provider's docs",
        "patch": {"release_date": release_date},
    }
    overrides = _overrides(patch=[*OVERRIDES["patch"], patch])

    with pytest.raises(ValidationError, match="release_date"):
        load_snapshot(models_dev, overrides)


@pytest.mark.parametrize(
    ("limits", "expected"),
    [
        pytest.param(
            {"context": 400_000, "input": 272_000, "output": 272_000},
            128_000,
            id="input-plus-output-overflows",
        ),
        pytest.param(
            {"context": 1_050_000, "input": 922_000, "output": 128_000},
            922_000,
            id="input-plus-output-fits",
        ),
        pytest.param(
            {"context": 262_144, "input": None, "output": 262_144},
            262_144,
            id="shared-window",
        ),
        pytest.param(
            {"context": 262_144, "input": 200_000, "output": 262_144},
            200_000,
            id="shared-window-with-input-cap",
        ),
    ],
)
def test_max_input_tokens_leaves_room_for_output(
    limits: dict[str, int | None], expected: int
) -> None:
    facts = ModelFacts(
        name=None,
        type="chat",
        context_window=limits["context"],
        input_limit=limits["input"],
        output_limit=limits["output"],
        input_modalities=("text",),
        output_modalities=("text",),
        supports_tools=True,
        supports_tool_choice=False,
        supports_structured_output=False,
        supports_reasoning=False,
        reasoning_levels=(ReasoningLevel.OFF,),
        default_reasoning_level=None,
    )

    assert max_input_tokens(facts) == expected


def test_default_effort_alone_falls_back_to_the_toggle() -> None:
    reasoning = ReasoningSupport(supported=True, toggle=True, effort=("default",))

    assert reasoning_levels(reasoning) == [ReasoningLevel.OFF, ReasoningLevel.HIGH]


def test_row_below_the_agent_context_window_fails_unless_excluded(
    models_dev: Path,
) -> None:
    with pytest.raises(
        CatalogCheckError, match=r"Rows below the agent context window: .*small-1"
    ):
        _build(models_dev, _overrides(exclude=[]))


def test_listed_row_takes_a_separate_reasoning_rate(models_dev: Path) -> None:
    _write(
        models_dev,
        "providers/anthropic/models/plain-1.toml",
        replaced(NO_REASONING, "price = 15", "price = 15\nreasoning = 20"),
    )

    metadata = _listed(_build(models_dev))["plain-1"]

    assert metadata["output_cost_per_token"] == 1.5e-05
    assert metadata["output_cost_per_reasoning_token"] == 2e-05


def test_listed_row_priced_per_character_fails(models_dev: Path) -> None:
    _write(
        models_dev,
        "providers/anthropic/models/plain-1.toml",
        replaced(NO_REASONING, "price = 3\n", 'unit = "character"\nprice = 3\n'),
    )

    with pytest.raises(
        CatalogCheckError, match=r"Unsupported prices \(Unsupported text price units"
    ):
        _build(models_dev)


def test_deprecated_model_without_a_lifecycle_is_not_listed(models_dev: Path) -> None:
    _write(models_dev, "providers/anthropic/models/old-1.toml", _DEPRECATED)

    assert "old-1" not in _listed(_build(models_dev))


def test_dropping_a_listed_model_is_reported(models_dev: Path) -> None:
    _write(models_dev, "providers/anthropic/models/old-1.toml", _DEPRECATED)
    previous = orjson.dumps(
        {"models": [{"model_provider": "anthropic", "model_name": "old-1"}]}
    )

    assert unlisted_models(previous, _build(models_dev)) == [
        ModelKey("anthropic", "old-1")
    ]


def test_listed_deprecated_model_keeps_its_lifecycle_and_alias(
    models_dev: Path,
) -> None:
    _write(models_dev, "providers/anthropic/models/old-1.toml", _DEPRECATED)
    overrides = _overrides(
        alias=[
            *OVERRIDES["alias"],
            {
                "model_provider": "anthropic",
                "model_name": "old-1-20260101",
                "source": "old-1",
                "reason": "Dated snapshot",
            },
        ],
        lifecycle=[*OVERRIDES["lifecycle"], _OLD_LIFECYCLE],
    )

    listed = _listed(_build(models_dev, overrides))

    expected = {
        "deprecated_on": "2026-01-02",
        "retires_on": "2026-03-01",
        "replacement": "plain-1",
    }
    assert listed["old-1"]["lifecycle"] == expected
    assert listed["old-1-20260101"]["lifecycle"] == expected


def test_excluded_models_and_families_are_not_listed(models_dev: Path) -> None:
    _write(
        models_dev,
        "providers/openai/models/research-1.toml",
        replaced(NO_REASONING, "schema = 2\n", 'schema = 2\nfamily = "research"\n'),
    )
    overrides = _overrides(
        exclude=[
            *OVERRIDES["exclude"],
            {
                "model_provider": "gemini",
                "model_name": "toggle-1",
                "reason": "Not an agent model",
            },
        ],
        exclude_family=[{"family": "research", "reason": "Not an agent model"}],
        retired=[],
    )

    listed = _listed(_build(models_dev, overrides))

    assert "toggle-1" not in listed
    assert "research-1" not in listed


@pytest.mark.parametrize(
    ("sections", "match"),
    [
        pytest.param(
            {"retired": [{**OVERRIDES["retired"][0], "replacement": "retired-1"}]},
            "Replacements must be listed models without a lifecycle",
            id="retired-replacement",
        ),
        pytest.param(
            {
                "retired": [
                    {**OVERRIDES["retired"][0], "replacement": "plain-1-20260101"}
                ]
            },
            "Replacements must be listed models without a lifecycle",
            id="deprecated-replacement",
        ),
        pytest.param(
            {"lifecycle": [{**OVERRIDES["lifecycle"][0], "replacement": "missing-1"}]},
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
            "Exclusions name no model the catalog could list",
            id="unknown-exclusion",
        ),
        pytest.param(
            {
                "exclude": [
                    *OVERRIDES["exclude"],
                    {
                        "model_provider": "openai",
                        "model_name": "embed-1",
                        "reason": "Not an agent model",
                    },
                ]
            },
            r"Exclusions name no model the catalog could list: \[ModelKey\(model_provider='openai', model_name='embed-1'\)\]",
            id="no-op-exclusion",
        ),
        pytest.param(
            {"exclude_family": [{"family": "gemini-reserch", "reason": "Typo"}]},
            "Family exclusions name no model the catalog could list",
            id="unknown-family-exclusion",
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
def test_overrides_must_name_what_they_expect(
    models_dev: Path, sections: dict[str, list[dict[str, Any]]], match: str
) -> None:
    with pytest.raises(CatalogCheckError, match=match):
        _build(models_dev, _overrides(**sections))


def test_override_problems_share_one_error(models_dev: Path) -> None:
    overrides = _overrides(
        exclude_family=[{"family": "gemini-reserch", "reason": "Typo"}],
        retired=[{**OVERRIDES["retired"][0], "replacement": "retired-1"}],
    )

    with pytest.raises(CatalogCheckError) as error:
        _build(models_dev, overrides)

    assert "Family exclusions name no model" in str(error.value)
    assert "Replacements must be listed models" in str(error.value)


@pytest.mark.parametrize(
    ("date_condition", "expected_input_cost"),
    [
        pytest.param('{ gte = "2026-12-09" }', 2e-07, id="starts-on-as-of"),
        pytest.param('{ gte = "2026-12-10" }', 1e-07, id="starts-after-as-of"),
        pytest.param('{ lt = "2026-12-10" }', 2e-07, id="ends-after-as-of"),
        pytest.param('{ lt = "2026-12-09" }', 1e-07, id="ended-on-as-of"),
        pytest.param(
            '{ gte = "2026-12-01", lt = "2027-01-01" }', 2e-07, id="window-holds-as-of"
        ),
        pytest.param(
            '{ gte = "2026-01-01", lt = "2026-02-01" }', 1e-07, id="window-before-as-of"
        ),
    ],
)
def test_date_multipliers_apply_on_as_of(
    models_dev: Path, date_condition: str, expected_input_cost: float
) -> None:
    _write(
        models_dev,
        "providers/google/models/toggle-1.toml",
        TOGGLE_ONLY
        + f"""
[[cost.multipliers]]
when = {{ date = {date_condition} }}
factor = {{ text = 2, audio = 3 }}
""",
    )

    metadata = _listed(_build(models_dev))["toggle-1"]

    assert metadata["input_cost_per_token"] == expected_input_cost


def _with_multiplier(when: str, factor: str) -> str:
    return TOGGLE_ONLY + f"\n[[cost.multipliers]]\nwhen = {when}\nfactor = {factor}\n"


def test_unread_multiplier_on_token_rates_fails_a_listed_row(models_dev: Path) -> None:
    _write(
        models_dev,
        "providers/google/models/toggle-1.toml",
        _with_multiplier('{ resolution = { equals = "1080p" } }', "0.5"),
    )

    with pytest.raises(
        CatalogCheckError,
        match=r"Unsupported prices \(Unsupported price condition .*gemini.*toggle-1",
    ):
        _build(models_dev)


def test_unread_multiplier_on_other_modalities_is_ignored(models_dev: Path) -> None:
    _write(
        models_dev,
        "providers/google/models/toggle-1.toml",
        _with_multiplier('{ resolution = { equals = "1080p" } }', "{ audio = 0.5 }"),
    )

    assert "toggle-1" in _listed(_build(models_dev))


def test_non_global_region_negation_is_opt_in(models_dev: Path) -> None:
    _write(
        models_dev,
        "providers/google/models/toggle-1.toml",
        _with_multiplier('{ not = { region = { equals = "global" } } }', "1.1"),
    )

    metadata = _listed(_build(models_dev))["toggle-1"]

    assert metadata["input_cost_per_token"] == 1e-07


@pytest.mark.parametrize(
    "negated",
    [
        # Non-batch requests include the default request.
        pytest.param("{ batch = { equals = true } }", id="non-batch"),
        pytest.param('{ region = { equals = "eu" } }', id="non-eu-region"),
    ],
)
def test_other_negations_fail_a_listed_row(models_dev: Path, negated: str) -> None:
    _write(
        models_dev,
        "providers/google/models/toggle-1.toml",
        _with_multiplier(f"{{ not = {negated} }}", "1.1"),
    )

    with pytest.raises(CatalogCheckError, match=r"Unsupported prices .*toggle-1"):
        _build(models_dev)


@pytest.mark.parametrize(
    ("relative_path", "content", "match"),
    [
        pytest.param(
            "providers/openai/models/omega-1.toml",
            PROVIDER_OMEGA
            + _OUTPUT_TIER_300K
            + replaced(_OMEGA_INPUT_TIER, "200_000", "300_000"),
            "More than one long-context tier",
            id="two-tiers",
        ),
        pytest.param(
            "providers/anthropic/models/plain-1.toml",
            replaced(NO_REASONING, _LIMIT_200K, "context = 200_000\noutput = 300_000"),
            "Output caps above the context window",
            id="output-above-context",
        ),
        pytest.param(
            "providers/anthropic/models/plain-1.toml",
            replaced(
                NO_REASONING,
                _LIMIT_200K,
                "context = 400_000\ninput = 272_000\noutput = 340_000",
            ),
            "Rows below the agent context window",
            id="input-squeezed-below-window",
        ),
        pytest.param(
            "providers/anthropic/models/plain-1.toml",
            UNPRICED,
            "Rows without input and output prices",
            id="unpriced",
        ),
        pytest.param(
            "providers/openai/models/omega-1.toml",
            replaced(PROVIDER_OMEGA, _OMEGA_INPUT_TIER, ""),
            "Long-context tiers without an input price",
            id="tier-output-only",
        ),
        pytest.param(
            "providers/openai/models/omega-1.toml",
            PROVIDER_OMEGA + _OUTPUT_TIER_300K,
            "Long-context tiers without an input price",
            id="tier-mixed",
        ),
        pytest.param(
            "providers/openai/models/omega-1.toml",
            replaced(
                PROVIDER_OMEGA,
                "context = { gt = 200_000 }",
                "context = { gt = 200_000, lte = 400_000 }",
            ),
            "Unsupported price condition",
            id="bounded-context-tier",
        ),
        pytest.param(
            "providers/openai/models/omega-1.toml",
            replaced(
                PROVIDER_OMEGA,
                'when = { region = { equals = "eu" } }',
                'when = { mode = { equals = "pro" } }',
            ),
            "Unsupported price condition",
            id="unknown-price-override",
        ),
        pytest.param(
            "providers/google/models/toggle-1.toml",
            TOGGLE_ONLY
            + '\n[[cost.text.input.overrides]]\nwhen = { utc_hours = { gte = "18:00" } }\nprice = 1\n',
            "Listed rows take no time-of-day or request-feature prices",
            id="time-of-day-price",
        ),
        pytest.param(
            "providers/anthropic/models/plain-1.toml",
            replaced(
                NO_REASONING,
                "reasoning = { supported = false }",
                'reasoning = { supported = true, effort = ["none"] }',
            ),
            "Reasoning rows without a level above off",
            id="reasoning-only-off",
        ),
        pytest.param(
            "providers/anthropic/models/reason-1.toml",
            replaced(
                TOGGLE_ONLY,
                'default = { type = "toggle", value = false }',
                'effort = ["low", "high"]',
            ),
            "Reasoning Claude rows need a default level",
            id="claude-without-default",
        ),
        pytest.param(
            "providers/google/models/toggle-1.toml",
            replaced(
                TOGGLE_ONLY,
                'default = { type = "toggle", value = false }',
                'default = { type = "effort", value = "low" }',
            ),
            "Default levels the row does not accept",
            id="default-outside-levels",
        ),
    ],
)
def test_build_rejects_rows_that_fail_a_check(
    models_dev: Path, relative_path: str, content: str, match: str
) -> None:
    _write(models_dev, relative_path, content)

    with pytest.raises(CatalogCheckError, match=match):
        _build(models_dev)


def test_models_dev_folder_must_be_a_git_checkout(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="is not a git checkout"):
        verify_checkout_commit(tmp_path, "0" * 40)


def test_committed_overrides_parse() -> None:
    assert load_overrides().models_dev.commit


def test_generator_reuses_runtime_reasoning_level_enum() -> None:
    assert ReasoningLevel is catalog_enums.ReasoningLevel
