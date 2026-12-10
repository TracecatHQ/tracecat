"""Generate the bundled platform catalog from a pinned models.dev snapshot.

Run with `just gen-platform-catalog`. The pinned commit and Tracecat's
corrections live in ``tracecat/agent/platform_catalog_overrides.toml``.
Tracecat reads the committed JSON at runtime and never fetches models.dev.
"""

from __future__ import annotations

import argparse
import copy
import io
import re
import subprocess
import tarfile
import tempfile
import tomllib
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, cast

import httpx
import orjson
from pydantic import BaseModel, ConfigDict, Field

# Light runtime modules only: the generator never imports the DB engine.
from tracecat.agent.catalog.bundled import parse_retired_models
from tracecat.agent.catalog.lifecycle import LIFECYCLE_METADATA_KEY
from tracecat.agent.catalog.types import (
    ModelKey,
    ModelLifecycle,
    PlatformCatalogDocument,
    RawRetiredModel,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = REPO_ROOT / "tracecat" / "agent" / "platform_catalog.json"
OVERRIDES_PATH = REPO_ROOT / "tracecat" / "agent" / "platform_catalog_overrides.toml"
MODELS_DEV_ARCHIVE_URL = (
    "https://github.com/anomalyco/models.dev/archive/{commit}.tar.gz"
)

# models.dev provider directory to Tracecat provider; each provider is also its own lab.
FIRST_PARTY_PROVIDERS = {
    "anthropic": "anthropic",
    "openai": "openai",
    "google": "gemini",
    "mistral": "mistral",
}
# Smallest context window an agent runs in: its prompt, tools and compaction headroom.
MIN_AGENT_CONTEXT_WINDOW_TOKENS = 64_000
_TTL_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}
# Each token rate, in LiteLLM's spelling, and where it sits in a models.dev cost.
_RATE_COST_PATHS = {
    "input_cost_per_token": ("text", "input", "price"),
    "output_cost_per_token": ("text", "output", "price"),
    "cache_read_input_token_cost": ("text", "input", "cache", "read"),
    "cache_creation_input_token_cost": ("text", "input", "cache", "write"),
}
# Region, batch and service-tier prices apply only to requests that opt into
# them; the catalog lists the default request's price, so it ignores them.
_REQUEST_OPTION_CONDITIONS = frozenset({"region", "batch", "service_tier"})

# Raw TOML tables: models.dev merges files before its schema applies, and so does this.
type TomlTable = dict[str, Any]


class ReasoningLevel(StrEnum):
    """Reasoning effort a model accepts; member order (none to most) ranks levels."""

    OFF = "off"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class _ModelsDevFields(BaseModel):
    """The models.dev fields the catalog reads; the rest are ignored."""

    model_config = ConfigDict(extra="ignore", frozen=True)


class ToolSupport(_ModelsDevFields):
    supported: bool
    choice: tuple[str, ...] = ()


class ReasoningDefault(_ModelsDevFields):
    type: Literal["toggle", "effort", "budget"]
    value: bool | str | float


class ReasoningSupport(_ModelsDevFields):
    supported: bool
    toggle: bool = False
    effort: tuple[str, ...] = ()
    # Only its presence matters: a budget maps to low, medium and high.
    budget: dict[str, object] | None = None
    default: ReasoningDefault | None = None


class Capabilities(_ModelsDevFields):
    tools: ToolSupport
    reasoning: ReasoningSupport
    structured_output: bool = False


class Modalities(_ModelsDevFields):
    input: tuple[str, ...]
    output: tuple[str, ...]


class Limit(_ModelsDevFields):
    context: int | None = None
    input: int | None = None
    output: int | None = None


class CachePrices(_ModelsDevFields):
    read: float | None = None
    write: float | dict[str, float] | None = None


class InputPriceOverride(_ModelsDevFields):
    when: dict[str, object]
    price: float | None = None
    cache: CachePrices | None = None


class InputCost(_ModelsDevFields):
    price: float
    cache: CachePrices | None = None
    overrides: tuple[InputPriceOverride, ...] = ()


class OutputPriceOverride(_ModelsDevFields):
    when: dict[str, object]
    price: float | None = None


class OutputCost(_ModelsDevFields):
    price: float
    overrides: tuple[OutputPriceOverride, ...] = ()


class TextCost(_ModelsDevFields):
    input: InputCost | None = None
    output: OutputCost | None = None


class CostMultiplier(_ModelsDevFields):
    when: dict[str, object]
    # A number scales every price; a table scales the prices it names.
    factor: float | dict[str, Any]


class Cost(_ModelsDevFields):
    text: TextCost | None = None
    multipliers: tuple[CostMultiplier, ...] = ()

    def text_prices(self) -> tuple[InputCost, OutputCost] | None:
        """The text input and output costs, when both are stated."""
        text = self.text
        if text is None or text.input is None or text.output is None:
            return None
        return text.input, text.output


class ModelsDevModel(_ModelsDevFields):
    """A provider model after the models.dev ``base_model`` merge."""

    type: str = "chat"
    family: str | None = None
    status: Literal["alpha", "beta", "deprecated"] | None = None
    modalities: Modalities
    capabilities: Capabilities
    limit: Limit = Limit()
    cost: Cost | None = None
    # Read only for tool choice modes, which an API can add.
    api: dict[str, object] = Field(default_factory=dict)

    def supports_tool_choice(self) -> bool:
        """Whether the model or any of its APIs states tool choice modes."""
        if self.capabilities.tools.choice:
            return True
        for entry in self.api.values():
            match entry:
                case {"capabilities": {"tools": {"choice": [_, *_]}}}:
                    return True
        return False


class _OverrideEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, protected_namespaces=())

    model_provider: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    reason: str = Field(min_length=1)

    @property
    def key(self) -> ModelKey:
        return ModelKey(self.model_provider, self.model_name)


class PatchEntry(_OverrideEntry):
    """A models.dev-shaped table merged into one provider model before mapping."""

    patch: dict[str, Any]


class ExcludeEntry(_OverrideEntry):
    """A model the catalog never lists, though it passes the agent model rule."""


class ExcludeFamilyEntry(BaseModel):
    """A models.dev family the catalog never lists."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    family: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class AliasEntry(_OverrideEntry):
    """A catalog row that repeats another row's facts under a second model ID."""

    source: str = Field(min_length=1)


class LifecycleEntry(_OverrideEntry):
    deprecated_on: date | None = None
    retires_on: date
    replacement: str | None = None

    def lifecycle(self) -> ModelLifecycle:
        return ModelLifecycle(
            deprecated_on=self.deprecated_on,
            retires_on=self.retires_on,
            replacement=self.replacement,
        )


class ModelsDevPin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    # Price changes models.dev schedules by date apply from this day on.
    as_of: date


class CatalogOverrides(BaseModel):
    """Tracecat's corrections, applied on top of the models.dev snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    models_dev: ModelsDevPin
    exclude_family: tuple[ExcludeFamilyEntry, ...] = ()
    exclude: tuple[ExcludeEntry, ...] = ()
    patch: tuple[PatchEntry, ...] = ()
    alias: tuple[AliasEntry, ...] = ()
    lifecycle: tuple[LifecycleEntry, ...] = ()
    retired: tuple[LifecycleEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderModel:
    """One models.dev provider model under its Tracecat identity."""

    key: ModelKey
    # The provider's own lab made the model.
    first_party: bool
    model: ModelsDevModel


class CatalogRow(BaseModel):
    """A ``models`` row in the shape the runtime loader reads."""

    model_config = ConfigDict(frozen=True, protected_namespaces=())

    model_provider: str
    model_name: str
    metadata: dict[str, object] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PlatformCatalog:
    """The generated catalog: listed rows and retired lifecycles."""

    models: list[CatalogRow]
    retired: list[RawRetiredModel]

    def keys(self) -> set[ModelKey]:
        """Every model the catalog lists or retires."""
        return {
            ModelKey(entry.model_provider, entry.model_name)
            for entry in [*self.models, *self.retired]
        }

    def document(self) -> PlatformCatalogDocument:
        return {
            "models": [entry.model_dump(mode="json") for entry in self.models],
            "retired": [
                entry.model_dump(mode="json", exclude_none=True)
                for entry in self.retired
            ],
        }


def _read_toml(path: Path) -> TomlTable:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _merge(base: TomlTable, override: Mapping[str, Any]) -> TomlTable:
    """Merge as models.dev does: tables merge key by key; arrays and values replace."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            merged[key] = _merge(current, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _omit(table: TomlTable, dotted_paths: Iterable[str]) -> None:
    """Drop ``base_model_omit`` paths, pruning tables they leave empty."""
    for dotted_path in dotted_paths:
        *parents, leaf = dotted_path.split(".")
        trail: list[tuple[TomlTable, str]] = []
        current = table
        for part in parents:
            child = current.get(part)
            if not isinstance(child, dict):
                break
            trail.append((current, part))
            current = child
        else:
            current.pop(leaf, None)
            for parent, part in reversed(trail):
                if parent[part]:
                    break
                del parent[part]


def _resolve_provider_file(
    models_dev_dir: Path, path: Path
) -> tuple[str | None, TomlTable]:
    """Return a provider model file's lab, if it names one, and its merged table."""
    raw = _read_toml(path)
    base_model = raw.pop("base_model", None)
    omit = raw.pop("base_model_omit", [])
    if base_model is None:
        return None, raw
    lab_file = models_dev_dir / "models" / f"{base_model}.toml"
    merged = _merge(_read_toml(lab_file), raw)
    _omit(merged, omit)
    return base_model.split("/", 1)[0], merged


def load_provider_models(
    models_dev_dir: Path, patches: Iterable[PatchEntry]
) -> list[ProviderModel]:
    """Load every first-party provider model, with Tracecat patches merged in."""
    patches_by_key = {entry.key: entry for entry in patches}
    models: list[ProviderModel] = []
    for directory, model_provider in FIRST_PARTY_PROVIDERS.items():
        provider_dir = models_dev_dir / "providers" / directory / "models"
        for path in sorted(provider_dir.rglob("*.toml")):
            model_name = path.relative_to(provider_dir).with_suffix("").as_posix()
            key = ModelKey(model_provider, model_name)
            lab, table = _resolve_provider_file(models_dev_dir, path)
            if (entry := patches_by_key.get(key)) is not None:
                table = _merge(table, entry.patch)
            models.append(
                ProviderModel(
                    key=key,
                    first_party=lab in (None, directory),
                    model=ModelsDevModel.model_validate(table),
                )
            )
    return models


def is_agent_model(
    provider_model: ProviderModel, excluded_families: Collection[str]
) -> bool:
    """Whether a model is a first-party model an agent can run on.

    The provider's own lab made it; it is a chat model outside the excluded
    families that reads text, answers only in text, calls tools, states an
    output cap and has at least the agent context window. This leaves out live
    and realtime, TTS, transcription, embedding and image models (by type) and
    audio-output chat models (by output).
    """
    model = provider_model.model
    return (
        provider_model.first_party
        and model.type == "chat"
        and model.family not in excluded_families
        and "text" in model.modalities.input
        and model.modalities.output == ("text",)
        and model.capabilities.tools.supported
        and model.limit.output is not None
        and (model.limit.input or model.limit.context or 0)
        >= MIN_AGENT_CONTEXT_WINDOW_TOKENS
    )


def _effort_level(effort: str) -> ReasoningLevel:
    return ReasoningLevel.OFF if effort == "none" else ReasoningLevel(effort)


def reasoning_levels(reasoning: ReasoningSupport) -> list[ReasoningLevel] | None:
    """Map models.dev reasoning controls to levels, or None when always on.

    Effort lists map as-is with ``none`` as off; without one, a budget gives low
    to high and a toggle alone gives high. A toggle adds off. A model without
    reasoning accepts only off.
    """
    if not reasoning.supported:
        return [ReasoningLevel.OFF]
    if reasoning.effort:
        levels = {
            _effort_level(effort) for effort in reasoning.effort if effort != "default"
        }
    elif reasoning.budget is not None:
        levels = {ReasoningLevel.LOW, ReasoningLevel.MEDIUM, ReasoningLevel.HIGH}
    elif reasoning.toggle:
        levels = {ReasoningLevel.HIGH}
    else:
        return None
    if reasoning.toggle:
        levels.add(ReasoningLevel.OFF)
    return [level for level in ReasoningLevel if level in levels]


def default_reasoning_level(reasoning: ReasoningSupport) -> ReasoningLevel | None:
    if not reasoning.supported:
        return None
    match reasoning.default:
        case ReasoningDefault(type="effort", value=str(effort)) if effort != "default":
            return _effort_level(effort)
        case _:
            return None


def long_context_rate_key(rate: str, threshold: int) -> str:
    """LiteLLM's key for ``rate`` above ``threshold`` input tokens, e.g. ``..._above_200k_tokens``."""
    size = f"{threshold // 1000}k" if threshold % 1000 == 0 else str(threshold)
    return f"{rate}_above_{size}_tokens"


def _per_token(price_per_million_tokens: float, factor: Decimal) -> float:
    return float(Decimal(str(price_per_million_tokens)) * factor / 1_000_000)


def _ttl_seconds(ttl: str) -> float:
    match = re.fullmatch(r"(\d+)(ms|s|m|h|d)", ttl)
    if match is None:
        raise ValueError(f"Unsupported cache TTL {ttl}")
    return int(match[1]) * _TTL_UNIT_SECONDS[match[2]]


def _cache_write_price(cache: CachePrices | None) -> float | None:
    """The cache write price, at the shortest TTL (5m on Anthropic) when prices differ by TTL."""
    match cache.write if cache else None:
        case dict() as prices_by_ttl:
            return prices_by_ttl[min(prices_by_ttl, key=_ttl_seconds)]
        case price:
            return price


def _context_threshold(when: Mapping[str, object]) -> int | None:
    """The input size a price override applies above; None for opt-in request options."""
    if when.keys() <= _REQUEST_OPTION_CONDITIONS:
        return None
    if when.keys() != {"context"}:
        raise ValueError(f"Unsupported price override condition {dict(when)}")
    match when["context"]:
        case {"gt": int(threshold)} as condition if len(condition) == 1:
            return threshold
        case condition:
            raise ValueError(f"Unsupported context price condition {condition}")


def _factor_at(factor: float | Mapping[str, Any], path: Iterable[str]) -> Decimal:
    """The factor a multiplier gives the price at ``path``; 1 where it names none."""
    node: object = factor
    for key in path:
        if not isinstance(node, Mapping):
            break
        node = cast(Mapping[str, object], node).get(key, 1)
    match node:
        case int() | float():
            return Decimal(str(node))
        case _:
            raise ValueError(f"Unsupported price multiplier factor {factor}")


def _applies_by_default(when: Mapping[str, object], as_of: date) -> bool:
    """Whether a multiplier applies to a default request on ``as_of``."""
    match when:
        case {"date": {"gte": str(start)} as window} if (
            len(when) == 1 and len(window) == 1
        ):
            return date.fromisoformat(start) <= as_of
        # A non-global region is opt-in; other negations can cover default requests.
        case {"not": {"region": {"equals": "global"}} as negated} if (
            len(when) == 1 and len(negated) == 1
        ):
            return False
        case _ if when.keys() & _REQUEST_OPTION_CONDITIONS:
            return False
        case _:
            raise ValueError(f"Unsupported price multiplier condition {dict(when)}")


def _rate_factors(cost: Cost, as_of: date) -> dict[str, Decimal]:
    """The factor each token rate takes from the multipliers in effect on ``as_of``."""
    factors = dict.fromkeys(_RATE_COST_PATHS, Decimal(1))
    for multiplier in cost.multipliers:
        scaled = {
            field: _factor_at(multiplier.factor, path)
            for field, path in _RATE_COST_PATHS.items()
        }
        # Multipliers of other modalities, such as audio, leave token rates alone.
        if set(scaled.values()) != {1} and _applies_by_default(multiplier.when, as_of):
            factors = {field: factors[field] * scaled[field] for field in factors}
    return factors


def _input_prices(
    price: float | None, cache: CachePrices | None
) -> dict[str, float | None]:
    return {
        "input_cost_per_token": price,
        "cache_read_input_token_cost": cache.read if cache else None,
        "cache_creation_input_token_cost": _cache_write_price(cache),
    }


def _long_context_tiers(
    input_cost: InputCost, output_cost: OutputCost
) -> dict[int, dict[str, float | None]]:
    """Prices above each context threshold, keyed by threshold."""
    tiers: dict[int, dict[str, float | None]] = {}
    for override in input_cost.overrides:
        if (threshold := _context_threshold(override.when)) is not None:
            tiers.setdefault(threshold, {}).update(
                _input_prices(override.price, override.cache)
            )
    for override in output_cost.overrides:
        if (threshold := _context_threshold(override.when)) is not None:
            tiers.setdefault(threshold, {})["output_cost_per_token"] = override.price
    return tiers


def token_rates(cost: Cost, as_of: date) -> dict[str, float]:
    """Per-token rates on ``as_of`` in LiteLLM's spelling, long-context tiers included."""
    if (text_prices := cost.text_prices()) is None:
        return {}
    input_cost, output_cost = text_prices
    prices = _input_prices(input_cost.price, input_cost.cache) | {
        "output_cost_per_token": output_cost.price
    }
    factors = _rate_factors(cost, as_of)
    rates = {
        name: _per_token(price, factors[name])
        for name, price in prices.items()
        if price is not None
    }
    for threshold, tier in _long_context_tiers(input_cost, output_cost).items():
        rates |= {
            long_context_rate_key(name, threshold): _per_token(price, factors[name])
            for name, price in tier.items()
            if price is not None
        }
    return rates


def max_input_tokens(limit: Limit) -> int | None:
    """The input cap, lowered so a stated input cap leaves room for a full answer.

    Only a separate ``limit.input`` is lowered: models.dev gives some models an
    output cap equal to the whole context, which shares the window instead.
    """
    if limit.input is None or limit.context is None or limit.output is None:
        return limit.input or limit.context
    return min(limit.input, limit.context - limit.output)


def catalog_metadata(
    model_provider: str, model: ModelsDevModel, as_of: date
) -> dict[str, object]:
    """Return a row's metadata in the keys the runtime reads."""
    reasoning = model.capabilities.reasoning
    metadata: dict[str, object] = {
        "max_input_tokens": max_input_tokens(model.limit),
        "max_output_tokens": model.limit.output,
        "max_tokens": model.limit.output,
        "provider": model_provider,
        "supports_function_calling": model.capabilities.tools.supported,
        "supports_pdf_input": "application/pdf" in model.modalities.input,
        "supports_reasoning": reasoning.supported,
        "supports_response_schema": model.capabilities.structured_output,
        "supports_tool_choice": model.supports_tool_choice(),
        "supports_vision": any(
            modality == "image" or modality.startswith("image/")
            for modality in model.modalities.input
        ),
    }
    if (levels := reasoning_levels(reasoning)) is not None:
        metadata["reasoning_levels"] = [level.value for level in levels]
    if (default_level := default_reasoning_level(reasoning)) is not None:
        metadata["default_reasoning_level"] = default_level.value
    if model.cost is not None:
        metadata |= token_rates(model.cost, as_of)
    return metadata


def _with_lifecycle(
    metadata: Mapping[str, object], lifecycle: ModelLifecycle | None
) -> dict[str, object]:
    """Copy ``metadata``, replacing its lifecycle when ``lifecycle`` is given."""
    if lifecycle is None:
        return dict(metadata)
    return {
        **metadata,
        LIFECYCLE_METADATA_KEY: lifecycle.model_dump(mode="json", exclude_none=True),
    }


def _row_problems(key: ModelKey, model: ModelsDevModel) -> list[str]:
    """The checks a listed models.dev row fails; aliases copy these rows."""
    limit = model.limit
    reasoning = model.capabilities.reasoning
    levels = reasoning_levels(reasoning) or []
    default = default_reasoning_level(reasoning)
    text_prices = model.cost.text_prices() if model.cost else None
    tiers = _long_context_tiers(*text_prices) if text_prices else {}
    checks = {
        "Rows without input and output prices": text_prices is None,
        # LiteLLM drops a tier without an input rate and prices only one tier.
        "Long-context tiers without an input price": any(
            tier.get("input_cost_per_token") is None for tier in tiers.values()
        ),
        "More than one long-context tier": len(tiers) > 1,
        "Rows below the agent context window": (max_input_tokens(limit) or 0)
        < MIN_AGENT_CONTEXT_WINDOW_TOKENS,
        "Output caps above the context window": (limit.output or 0)
        > (limit.context or limit.input or 0),
        # models.dev omits Claude defaults; the overrides state the level Claude Code runs.
        "Reasoning Claude rows need a default level": key.model_provider == "anthropic"
        and bool(set(levels) - {ReasoningLevel.OFF})
        and default is None,
        "Default levels the row does not accept": default is not None
        and default not in levels,
        "Reasoning rows without a level above off": reasoning.supported
        and levels == [ReasoningLevel.OFF],
    }
    return [problem for problem, failed in checks.items() if failed]


def _override_problems(
    overrides: CatalogOverrides,
    models_dev_keys: set[ModelKey],
    models_dev_rows: Mapping[ModelKey, Mapping[str, object]],
    rows: Mapping[ModelKey, Mapping[str, object]],
) -> dict[str, set[ModelKey]]:
    """Override entries that name models the catalog does not list as they expect."""
    retired = {entry.key for entry in overrides.retired}
    aliases = {
        alias.key: ModelKey(alias.model_provider, alias.source)
        for alias in overrides.alias
    }
    current = {
        key for key, metadata in rows.items() if LIFECYCLE_METADATA_KEY not in metadata
    }
    return {
        "Exclusions name models models.dev does not have": {
            entry.key for entry in overrides.exclude
        }
        - models_dev_keys,
        "Patches name models the catalog does not list from models.dev": {
            entry.key for entry in overrides.patch
        }
        - models_dev_rows.keys(),
        "Aliases name sources the catalog does not list": set(aliases.values())
        - models_dev_rows.keys(),
        "Aliases reuse a models.dev model ID": aliases.keys() & models_dev_rows.keys(),
        "Lifecycles name models the catalog does not list": {
            entry.key for entry in overrides.lifecycle
        }
        - rows.keys(),
        "Retired models are still listed": rows.keys() & retired,
        "Replacements must be listed models without a lifecycle": {
            entry.key
            for entry in (*overrides.lifecycle, *overrides.retired)
            if (replacement := entry.lifecycle().replacement_key(entry.model_provider))
            is not None
            and replacement not in current
        },
    }


def build_platform_catalog(
    models_dev_dir: Path, overrides: CatalogOverrides
) -> PlatformCatalog:
    """Build the catalog from a models.dev checkout and Tracecat's overrides.

    A retired or excluded model never appears in ``models``, even while
    models.dev lists it. A model models.dev marks deprecated stays listed only
    when the overrides give it a lifecycle. An alias copies its source's row,
    lifecycle included, and its own lifecycle replaces the source's.
    """
    as_of = overrides.models_dev.as_of
    retired = {entry.key for entry in overrides.retired}
    lifecycles = {entry.key: entry.lifecycle() for entry in overrides.lifecycle}
    excluded = {entry.key for entry in overrides.exclude}
    excluded_families = {entry.family for entry in overrides.exclude_family}
    provider_models = load_provider_models(models_dev_dir, overrides.patch)
    models_dev_rows: dict[ModelKey, dict[str, object]] = {}
    problems: defaultdict[str, set[ModelKey]] = defaultdict(set)
    for provider_model in provider_models:
        key = provider_model.key
        if (
            key in retired
            or key in excluded
            or not is_agent_model(provider_model, excluded_families)
            or (provider_model.model.status == "deprecated" and key not in lifecycles)
        ):
            continue
        for problem in _row_problems(key, provider_model.model):
            problems[problem].add(key)
        models_dev_rows[key] = _with_lifecycle(
            catalog_metadata(key.model_provider, provider_model.model, as_of),
            lifecycles.get(key),
        )
    rows = models_dev_rows | {
        alias.key: _with_lifecycle(source, lifecycles.get(alias.key))
        for alias in overrides.alias
        if (source := models_dev_rows.get(ModelKey(alias.model_provider, alias.source)))
        is not None
    }
    problems |= _override_problems(
        overrides,
        {provider_model.key for provider_model in provider_models},
        models_dev_rows,
        rows,
    )
    if failures := [
        f"{problem}: {sorted(keys)}" for problem, keys in problems.items() if keys
    ]:
        raise ValueError("; ".join(failures))
    return PlatformCatalog(
        models=[
            CatalogRow(
                model_provider=key.model_provider,
                model_name=key.model_name,
                metadata=dict(sorted(metadata.items())),
            )
            for key, metadata in sorted(rows.items())
        ],
        retired=[
            RawRetiredModel(
                model_provider=entry.model_provider,
                model_name=entry.model_name,
                lifecycle=entry.lifecycle(),
            )
            for entry in sorted(overrides.retired, key=lambda entry: entry.key)
        ],
    )


def render_catalog(catalog: PlatformCatalog) -> bytes:
    return orjson.dumps(catalog.document(), option=orjson.OPT_INDENT_2) + b"\n"


def load_overrides(path: Path = OVERRIDES_PATH) -> CatalogOverrides:
    return CatalogOverrides.model_validate(_read_toml(path))


def unlisted_models(previous: bytes, catalog: PlatformCatalog) -> list[ModelKey]:
    """Models the previous catalog listed or retired that the new one drops."""
    document = orjson.loads(previous)
    previous_rows = [CatalogRow.model_validate(entry) for entry in document["models"]]
    previous_keys = {
        ModelKey(row.model_provider, row.model_name) for row in previous_rows
    } | parse_retired_models(document).keys()
    return sorted(previous_keys - catalog.keys())


def download_models_dev(commit: str, destination: Path) -> Path:
    """Extract the provider and lab files of one models.dev commit."""
    response = httpx.get(
        MODELS_DEV_ARCHIVE_URL.format(commit=commit), follow_redirects=True, timeout=120
    ).raise_for_status()
    wanted = (
        "models",
        *(f"providers/{directory}" for directory in FIRST_PARTY_PROVIDERS),
    )
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
        members = [
            member
            for member in archive.getmembers()
            if member.name.partition("/")[2].startswith(wanted)
        ]
        archive.extractall(destination, members=members, filter="data")
    [root] = destination.iterdir()
    return root


def verify_checkout_commit(models_dev_dir: Path, commit: str) -> None:
    """Fail unless a git checkout of models.dev is at the pinned commit."""
    if not (models_dev_dir / ".git").exists():
        raise SystemExit(
            f"{models_dev_dir} is not a git checkout; clone models.dev at {commit}"
        )

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(models_dev_dir), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    if (head := git("rev-parse", "HEAD")) != commit:
        raise SystemExit(
            f"{models_dev_dir} is at {head}; check out the pinned commit {commit}"
        )
    if git("status", "--porcelain"):
        raise SystemExit(
            f"{models_dev_dir} has local changes; the catalog reads {commit}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--models-dev",
        type=Path,
        help="Read a local models.dev checkout at the pinned commit instead of downloading it",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit 1 if regenerating would change the committed catalog",
    )
    args = parser.parse_args()
    overrides = load_overrides()
    previous = CATALOG_PATH.read_bytes() if CATALOG_PATH.exists() else None
    if args.models_dev is not None:
        verify_checkout_commit(args.models_dev, overrides.models_dev.commit)
    with tempfile.TemporaryDirectory() as download_dir:
        models_dev_dir = args.models_dev or download_models_dev(
            overrides.models_dev.commit, Path(download_dir)
        )
        catalog = build_platform_catalog(models_dev_dir, overrides)
    rendered = render_catalog(catalog)
    if args.check:
        if rendered != previous:
            raise SystemExit(
                f"{CATALOG_PATH} is stale; run `just gen-platform-catalog`"
            )
        print("Platform catalog is up to date")
        return
    if previous is not None and (dropped := unlisted_models(previous, catalog)):
        raise SystemExit(
            f"Retire or alias these models in {OVERRIDES_PATH.name} first: {dropped}"
        )
    CATALOG_PATH.write_bytes(rendered)
    print(
        f"Wrote {len(catalog.models)} models and {len(catalog.retired)} retired"
        f" from models.dev {overrides.models_dev.commit}"
    )


if __name__ == "__main__":
    main()
