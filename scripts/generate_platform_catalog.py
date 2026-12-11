"""Generate the bundled platform catalog from a pinned models.dev snapshot.

Run with `just gen-platform-catalog` (`python -m scripts.generate_platform_catalog`
from the repository root). The pinned commit and Tracecat's corrections live in
``tracecat/agent/platform_catalog_overrides.toml``. Tracecat reads the committed
JSON at runtime and never fetches models.dev.
"""

from __future__ import annotations

import argparse
import copy
import functools
import io
import operator
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Set
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from functools import cached_property
from itertools import combinations
from pathlib import Path
from typing import Any, Literal, Self, cast
from xml.etree.ElementTree import ParseError

import defusedxml.ElementTree as defused_element_tree
import httpx
import orjson
from defusedxml import DefusedXmlException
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

# models.dev snapshot: its schema, the model facts the catalog keeps, and loading.

# Raw TOML tables: models.dev merges files before its schema applies, and so does this.
type TomlTable = dict[str, Any]
# A provider model by its models.dev provider directory and model ID.
type ProviderModelId = tuple[str, str]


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
    choice: tuple[str, ...] = Field(default=())


class ReasoningDefault(_ModelsDevFields):
    type: Literal["toggle", "effort", "budget"]
    value: bool | str | float


class ReasoningSupport(_ModelsDevFields):
    supported: bool
    toggle: bool = Field(default=False)
    effort: tuple[str, ...] = Field(default=())
    # Only its presence matters: a budget maps to low, medium and high.
    budget: dict[str, object] | None = Field(default=None)
    default: ReasoningDefault | None = Field(default=None)


class Capabilities(_ModelsDevFields):
    tools: ToolSupport
    reasoning: ReasoningSupport
    structured_output: bool = Field(default=False)


class Modalities(_ModelsDevFields):
    input: tuple[str, ...]
    output: tuple[str, ...]


class Limit(_ModelsDevFields):
    context: int | None = Field(default=None)
    input: int | None = Field(default=None)
    output: int | None = Field(default=None)


class CachePrices(_ModelsDevFields):
    read: float | None = Field(default=None)
    write: float | dict[str, float] | None = Field(default=None)


class InputPriceOverride(_ModelsDevFields):
    when: dict[str, object]
    price: float | None = Field(default=None)
    cache: CachePrices | None = Field(default=None)


class InputCost(_ModelsDevFields):
    # Prices are per million of this unit.
    unit: str = Field(default="token")
    price: float
    cache: CachePrices | None = Field(default=None)
    overrides: tuple[InputPriceOverride, ...] = Field(default=())


class OutputPriceOverride(_ModelsDevFields):
    when: dict[str, object]
    price: float | None = Field(default=None)
    reasoning: float | None = Field(default=None)


class OutputCost(_ModelsDevFields):
    unit: str = Field(default="token")
    price: float
    # Reasoning tokens bill at the output price when unset.
    reasoning: float | None = Field(default=None)
    overrides: tuple[OutputPriceOverride, ...] = Field(default=())


class TextCost(_ModelsDevFields):
    input: InputCost | None = Field(default=None)
    output: OutputCost | None = Field(default=None)


class CostMultiplier(_ModelsDevFields):
    when: dict[str, object]
    # A number scales every price; a table scales the prices it names.
    factor: float | dict[str, Any]


class Cost(_ModelsDevFields):
    text: TextCost | None = Field(default=None)
    multipliers: tuple[CostMultiplier, ...] = Field(default=())

    def text_prices(self) -> tuple[InputCost, OutputCost] | None:
        """The text input and output costs, when both are stated."""
        text = self.text
        if text is None or text.input is None or text.output is None:
            return None
        return text.input, text.output


class ModelsDevModel(_ModelsDevFields):
    """A provider model after the models.dev ``base_model`` merge."""

    name: str | None = Field(default=None)
    # YYYY-MM-DD, or YYYY-MM when models.dev knows only the month.
    release_date: str | None = Field(
        default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?$"
    )
    type: str = Field(default="chat")
    family: str | None = Field(default=None)
    status: Literal["alpha", "beta", "deprecated"] | None = Field(default=None)
    modalities: Modalities
    capabilities: Capabilities
    limit: Limit = Field(default=Limit())
    cost: Cost | None = Field(default=None)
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


class ModelsDevProvider(_ModelsDevFields):
    """A models.dev ``provider.toml``."""

    name: str
    # Base URL of the provider's default API; unset when its SDK supplies one.
    api: str | None = Field(default=None)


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
    # "default" names the provider's default, not a level.
    if efforts := [effort for effort in reasoning.effort if effort != "default"]:
        levels = {_effort_level(effort) for effort in efforts}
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


class ModelFacts(BaseModel):
    """What the catalog keeps about a model; every field is present, null when unstated."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str | None
    # models.dev's model type, such as chat, embedding or image.
    type: str
    context_window: int | None
    input_limit: int | None
    output_limit: int | None
    input_modalities: tuple[str, ...]
    output_modalities: tuple[str, ...]
    supports_tools: bool
    supports_tool_choice: bool
    supports_structured_output: bool
    supports_reasoning: bool
    reasoning_levels: tuple[ReasoningLevel, ...] | None
    default_reasoning_level: ReasoningLevel | None

    @classmethod
    def from_model(cls, model: ModelsDevModel) -> Self:
        reasoning = model.capabilities.reasoning
        levels = reasoning_levels(reasoning)
        return cls(
            name=model.name,
            type=model.type,
            context_window=model.limit.context,
            input_limit=model.limit.input,
            output_limit=model.limit.output,
            input_modalities=model.modalities.input,
            output_modalities=model.modalities.output,
            supports_tools=model.capabilities.tools.supported,
            supports_tool_choice=model.supports_tool_choice(),
            supports_structured_output=model.capabilities.structured_output,
            supports_reasoning=reasoning.supported,
            reasoning_levels=None if levels is None else tuple(levels),
            default_reasoning_level=default_reasoning_level(reasoning),
        )


@dataclass(frozen=True, slots=True)
class ProviderModelRow:
    """One provider model file, merged onto its base model as models.dev merges it."""

    model_name: str
    base_model: str | None
    model: ModelsDevModel


@dataclass(frozen=True, slots=True)
class ModelsDevProviderDirectory:
    """One models.dev provider directory: its ``provider.toml``, models and logo."""

    provider: ModelsDevProvider
    models: tuple[ProviderModelRow, ...]
    logo: bytes | None


@dataclass(frozen=True, slots=True)
class ModelsDevSnapshot:
    """Every lab base model and provider directory of one models.dev commit."""

    base_models: dict[str, ModelsDevModel]
    providers: dict[str, ModelsDevProviderDirectory]


def _read_toml(path: Path) -> TomlTable:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def merge_tables(base: TomlTable, override: Mapping[str, Any]) -> TomlTable:
    """Merge as models.dev does: tables merge key by key; arrays and values replace."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            merged[key] = merge_tables(current, value)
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


def _provider_model(
    provider: str,
    path: Path,
    models_dir: Path,
    lab_tables: Mapping[str, TomlTable],
    patches: Mapping[ProviderModelId, Mapping[str, Any]],
) -> ProviderModelRow:
    model_name = path.relative_to(models_dir).with_suffix("").as_posix()
    table = _read_toml(path)
    base_model = table.pop("base_model", None)
    omit = table.pop("base_model_omit", [])
    if base_model is not None:
        if (lab_table := lab_tables.get(base_model)) is None:
            raise ValueError(f"{path} names unknown base model {base_model!r}")
        table = merge_tables(lab_table, table)
        _omit(table, omit)
    if (patch := patches.get((provider, model_name))) is not None:
        table = merge_tables(table, patch)
    return ProviderModelRow(
        model_name=model_name,
        base_model=base_model,
        model=ModelsDevModel.model_validate(table),
    )


def load_models_dev(
    models_dev_dir: Path, patches: Mapping[ProviderModelId, Mapping[str, Any]]
) -> ModelsDevSnapshot:
    """Read every lab and provider file once, with ``patches`` merged into their rows."""
    labs_dir = models_dev_dir / "models"
    lab_tables = {
        path.relative_to(labs_dir).with_suffix("").as_posix(): _read_toml(path)
        for path in sorted(labs_dir.rglob("*.toml"))
    }
    providers: dict[str, ModelsDevProviderDirectory] = {}
    for provider_dir in sorted((models_dev_dir / "providers").iterdir()):
        if not provider_dir.is_dir():
            continue
        models_dir = provider_dir / "models"
        models = tuple(
            _provider_model(provider_dir.name, path, models_dir, lab_tables, patches)
            for path in sorted(models_dir.rglob("*.toml"))
        )
        logo_path = provider_dir / "logo.svg"
        providers[provider_dir.name] = ModelsDevProviderDirectory(
            provider=ModelsDevProvider.model_validate(
                _read_toml(provider_dir / "provider.toml")
            ),
            models=models,
            logo=logo_path.read_bytes() if logo_path.exists() else None,
        )
    return ModelsDevSnapshot(
        base_models={
            base_model: ModelsDevModel.model_validate(table)
            for base_model, table in lab_tables.items()
        },
        providers=providers,
    )


# Pricing: models.dev prices mapped to a default request's per-token rates. Opt-in
# request options never apply; dates settle on as_of; holidays price as ordinary days.

_OUTPUT_RATE = "output_cost_per_token"
_REASONING_RATE = "output_cost_per_reasoning_token"
# Each token rate, in LiteLLM's spelling, and where it sits in a models.dev cost.
_RATE_COST_PATHS = {
    "input_cost_per_token": ("text", "input", "price"),
    _OUTPUT_RATE: ("text", "output", "price"),
    _REASONING_RATE: ("text", "output", "reasoning"),
    "cache_read_input_token_cost": ("text", "input", "cache", "read"),
    "cache_creation_input_token_cost": ("text", "input", "cache", "write"),
}
# Region, batch and service-tier prices apply only to requests that opt into them.
_REQUEST_OPTION_CONDITIONS = frozenset({"region", "batch", "service_tier"})
# Bounds of date and UTC hour conditions.
_BOUND_COMPARISONS: dict[str, Callable[[Any, Any], bool]] = {
    "gte": operator.ge,
    "gt": operator.gt,
    "lte": operator.le,
    "lt": operator.lt,
}
_UTC_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_MINUTES_PER_DAY = 24 * 60
# Conditions a UTC weekday and hour schedule is built from.
_TIME_CONDITIONS = frozenset({"utc_days", "utc_hours", "holiday", "all", "any", "not"})


class UnsupportedPriceError(ValueError):
    """A models.dev price the generator cannot map to a default request's rates."""


class DefaultRequest(StrEnum):
    """A condition that settles the same way for every default request on ``as_of``."""

    NEVER = "never"
    ALWAYS = "always"


class RequestFeature(StrEnum):
    """A request property that switches a row to its own rates; values are price keys."""

    THINKING = "thinking_rates"
    INPUT_IMAGES = "input_image_rates"


@dataclass(frozen=True, slots=True)
class ScheduleWindow:
    """UTC weekdays that share UTC hour ranges, each ``[start, end)`` as ``HH:MM``."""

    utc_days: tuple[str, ...]
    utc_hours: tuple[tuple[str, str], ...]


type TimeWindows = tuple[ScheduleWindow, ...]
# What a price rule applies to; an int is the input size a long-context price starts above.
type OverrideCondition = DefaultRequest | int | RequestFeature | TimeWindows
# Whether a UTC weekday and minute past UTC midnight meet a time condition.
type _TimePredicate = Callable[[str, int], bool]


@dataclass(frozen=True, slots=True)
class TextPrices:
    """A row's stated text prices per million tokens, before the factors in ``factors``."""

    default: dict[str, float]
    long_context_tiers: dict[int, dict[str, float]]
    request_feature_prices: dict[RequestFeature, dict[str, float]]
    # Override prices within UTC windows; windows of different overrides never overlap.
    scheduled_prices: dict[TimeWindows, dict[str, float]]
    scheduled_factors: list[tuple[TimeWindows, Decimal]]
    # Factors of the multipliers in effect for every default request on as_of.
    factors: dict[str, Decimal]

    def has_conditional_rates(self) -> bool:
        """Whether any rate depends on a request feature or the UTC time."""
        return bool(
            self.request_feature_prices
            or self.scheduled_prices
            or self.scheduled_factors
        )

    def default_rates(self) -> dict[str, float]:
        """Default per-token rates; the reasoning rate only where it differs from output."""
        rates = _scaled_rates(self.default, self.factors)
        if rates.get(_REASONING_RATE) == rates[_OUTPUT_RATE]:
            del rates[_REASONING_RATE]
        return rates

    def override_rates(self, override: Mapping[str, float]) -> dict[str, float]:
        """An override's per-token rates, with the reasoning rate a pricer cannot infer.

        As in models.dev's own tiers, an override that prices output without a
        reasoning price bills reasoning at its output price. A pricer falls back
        to the default reasoning rate, else to the override's output rate.
        """
        rates = _scaled_rates(override, self.factors)
        if _OUTPUT_RATE not in rates and _REASONING_RATE not in rates:
            return rates
        default = self.default_rates()
        output = rates.get(_OUTPUT_RATE, default[_OUTPUT_RATE])
        reasoning = rates.pop(_REASONING_RATE, output)
        if reasoning != default.get(_REASONING_RATE, output):
            rates[_REASONING_RATE] = reasoning
        return rates

    def flat_rates(self) -> dict[str, float]:
        """Default per-token rates in LiteLLM's spelling, long-context tiers included."""
        rates = self.default_rates()
        for threshold, tier in self.long_context_tiers.items():
            rates |= {
                long_context_rate_key(name, threshold): rate
                for name, rate in self.override_rates(tier).items()
            }
        return rates


def long_context_rate_key(rate: str, threshold: int) -> str:
    """LiteLLM's key for ``rate`` above ``threshold`` input tokens, e.g. ``..._above_200k_tokens``."""
    size = f"{threshold // 1000}k" if threshold % 1000 == 0 else str(threshold)
    return f"{rate}_above_{size}_tokens"


def _single_operator(condition: object) -> tuple[str, object]:
    """A models.dev condition's one operator and its operand."""
    match condition:
        case Mapping() if len(condition) == 1:
            # isinstance(Mapping) leaves keys unknown; TOML keys are strings.
            [(name, operand)] = cast(Mapping[str, object], condition).items()
            return name, operand
        case _:
            raise UnsupportedPriceError(f"Unsupported price condition {condition!r}")


def _context_threshold(condition: object) -> int:
    """The input size a long-context price applies above."""
    match _single_operator(condition):
        # Costs are estimates: ``gte N`` shares ``gt N``'s tier key, off by one token.
        case (("gt" | "gte"), int(threshold)):
            return threshold
        case _:
            raise UnsupportedPriceError(
                f"Unsupported context price condition {condition}"
            )


def _date_in_effect(condition: object, as_of: date) -> bool:
    """Whether ``as_of`` meets every bound; ISO strings compare as models.dev compares them."""
    match condition:
        case dict() if (
            condition
            and condition.keys() <= _BOUND_COMPARISONS.keys()
            and all(isinstance(day, str) for day in condition.values())
        ):
            return all(
                _BOUND_COMPARISONS[bound](as_of.isoformat(), day)
                for bound, day in condition.items()
            )
        case _:
            raise UnsupportedPriceError(f"Unsupported date price condition {condition}")


def _negates_global_region(negated: object) -> bool:
    """Whether a ``not`` holds only for a non-global region, which is opt-in."""
    match negated:
        case {"region": region} if len(negated) == 1:
            return _single_operator(region) == ("equals", "global")
        case _:
            return False


def _clock_minutes(clock: object) -> int:
    match clock:
        case "24:00":
            return _MINUTES_PER_DAY
        case str() if match := re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", clock):
            return int(match[1]) * 60 + int(match[2])
        case _:
            raise UnsupportedPriceError(f"Unsupported UTC time {clock!r}")


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _time_predicate(when: object) -> _TimePredicate:
    """Compile a UTC weekday and hour condition; every clause must hold."""
    if not isinstance(when, Mapping):
        raise UnsupportedPriceError(f"Unsupported price condition {when!r}")
    clauses = [
        _time_clause(str(key), condition)
        # isinstance(Mapping) leaves keys unknown; TOML keys are strings.
        for key, condition in cast(Mapping[str, object], when).items()
    ]
    return lambda day, minute: all(clause(day, minute) for clause in clauses)


def _time_clause(key: str, condition: object) -> _TimePredicate:
    match key, condition:
        case "all" | "any", list(parts):
            predicates = [_time_predicate(part) for part in parts]
            combine = all if key == "all" else any
            return lambda day, minute: combine(
                predicate(day, minute) for predicate in predicates
            )
        case "not", _:
            negated = _time_predicate(condition)
            return lambda day, minute: not negated(day, minute)
        case "utc_days", _:
            match _single_operator(condition):
                case "in", list(days) if all(day in _UTC_DAYS for day in days):
                    return lambda day, minute: day in days
                case "equals", str(only_day) if only_day in _UTC_DAYS:
                    return lambda day, minute: day == only_day
        case "utc_hours", _:
            bound, clock = _single_operator(condition)
            if (compare := _BOUND_COMPARISONS.get(bound)) is not None:
                limit = _clock_minutes(clock)
                return lambda day, minute: compare(minute, limit)
        # Holidays are out of scope: every holiday prices as an ordinary day.
        case "holiday", _:
            return lambda day, minute: False
    raise UnsupportedPriceError(
        f"Unsupported price condition {{{key!r}: {condition!r}}}"
    )


def time_windows(when: Mapping[str, object]) -> TimeWindows:
    """The UTC windows a time condition matches, minute by minute, grouping days with equal hours."""
    try:
        when_json = orjson.dumps(when)
    except orjson.JSONEncodeError as error:
        raise UnsupportedPriceError(f"Unsupported time condition {when!r}") from error
    return _time_windows(when_json)


# Unsorted JSON keeps models.dev's clause order, so errors name the same clause.
@functools.cache
def _time_windows(when_json: bytes) -> TimeWindows:
    matches = _time_predicate(orjson.loads(when_json))
    days_by_hours: dict[tuple[tuple[str, str], ...], list[str]] = defaultdict(list)
    for day in _UTC_DAYS:
        ranges: list[tuple[str, str]] = []
        start: int | None = None
        for minute in range(_MINUTES_PER_DAY + 1):
            inside = minute < _MINUTES_PER_DAY and matches(day, minute)
            if inside and start is None:
                start = minute
            elif not inside and start is not None:
                ranges.append((_clock(start), _clock(minute)))
                start = None
        if ranges:
            days_by_hours[tuple(ranges)].append(day)
    return tuple(
        ScheduleWindow(utc_days=tuple(days), utc_hours=hours)
        for hours, days in days_by_hours.items()
    )


def price_condition(when: Mapping[str, object], as_of: date) -> OverrideCondition:
    """What a price rule's ``when`` means for a default request on ``as_of``."""
    if when.keys() & _REQUEST_OPTION_CONDITIONS or _negates_global_region(
        when.get("not")
    ):
        return DefaultRequest.NEVER
    if "date" in when and not _date_in_effect(when["date"], as_of):
        return DefaultRequest.NEVER
    rest = {key: condition for key, condition in when.items() if key != "date"}
    match sorted(rest):
        case []:
            return DefaultRequest.ALWAYS
        case ["context"]:
            return _context_threshold(rest["context"])
        case ["thinking"] if _single_operator(rest["thinking"]) == ("equals", True):
            return RequestFeature.THINKING
        case ["input_images"] if _single_operator(rest["input_images"]) in (
            ("gt", 0),
            ("gte", 1),
        ):
            return RequestFeature.INPUT_IMAGES
        # A holiday-only window never matches, since holidays price as ordinary days.
        case keys if set(keys) <= _TIME_CONDITIONS:
            return time_windows(rest) or DefaultRequest.NEVER
        case _:
            raise UnsupportedPriceError(f"Unsupported price condition {dict(when)}")


def _condition_label(condition: OverrideCondition) -> str:
    match condition:
        case DefaultRequest():
            return "every request"
        case int(threshold):
            return f"context above {threshold}"
        case RequestFeature():
            return condition.name.lower()
        case _:
            return "a UTC schedule"


def _wins_after(earlier: OverrideCondition, later: OverrideCondition) -> bool:
    """Whether flat rates let ``later`` win wherever both match, as models.dev's order does."""
    match earlier, later:
        case _ if earlier == later:
            return True
        case DefaultRequest.ALWAYS, _:
            return True
        case int(earlier_threshold), int(later_threshold):
            return later_threshold > earlier_threshold
        # Overlapping windows fail on their own check.
        case tuple(), tuple():
            return True
        case _:
            return False


def _per_token(price_per_million_tokens: float, factor: Decimal) -> float:
    return float(Decimal(str(price_per_million_tokens)) * factor / 1_000_000)


def _first_ttl_value[T](values_by_ttl: Mapping[str, T]) -> T:
    """As in models.dev v1, the value at the first TTL listed (the provider's default)."""
    for ttl in values_by_ttl:
        if re.fullmatch(r"\d+(ms|s|m|h|d)", ttl) is None:
            raise UnsupportedPriceError(f"Unsupported cache TTL {ttl}")
    return next(iter(values_by_ttl.values()))


def _cache_write_price(cache: CachePrices | None) -> float | None:
    """The cache write price, at the first TTL listed when prices differ by TTL."""
    match cache.write if cache else None:
        case dict() as prices_by_ttl if prices_by_ttl:
            return _first_ttl_value(prices_by_ttl)
        case dict():
            raise UnsupportedPriceError("Cache write prices without a TTL")
        case price:
            return price


def _stated(prices: Mapping[str, float | None]) -> dict[str, float]:
    return {name: price for name, price in prices.items() if price is not None}


def _input_prices(price: float | None, cache: CachePrices | None) -> dict[str, float]:
    return _stated(
        {
            "input_cost_per_token": price,
            "cache_read_input_token_cost": cache.read if cache else None,
            "cache_creation_input_token_cost": _cache_write_price(cache),
        }
    )


def _output_prices(price: float | None, reasoning: float | None) -> dict[str, float]:
    return _stated({_OUTPUT_RATE: price, _REASONING_RATE: reasoning})


def _factor_at(factor: float | Mapping[str, Any], path: tuple[str, ...]) -> Decimal:
    """The factor a multiplier gives the price at ``path``; 1 where it names none."""
    node: object = factor
    for key in path:
        if not isinstance(node, Mapping):
            break
        # isinstance(Mapping) leaves keys unknown; TOML keys are strings.
        node = cast(Mapping[str, object], node).get(key, 1)
    cache_write = path == _RATE_COST_PATHS["cache_creation_input_token_cost"]
    if cache_write and isinstance(node, Mapping) and node:
        # Only cache write factors may be keyed by TTL.
        node = _first_ttl_value(cast(Mapping[str, object], node))
    match node:
        case int() | float():
            return Decimal(str(node))
        case _:
            raise UnsupportedPriceError(f"Unsupported price multiplier factor {factor}")


def _rate_factors(
    cost: Cost, as_of: date
) -> tuple[dict[str, Decimal], list[tuple[TimeWindows, Decimal]]]:
    """Each token rate's factor on ``as_of``, and the factors UTC windows add on top."""
    factors = dict.fromkeys(_RATE_COST_PATHS, Decimal(1))
    scheduled: list[tuple[TimeWindows, Decimal]] = []
    for multiplier in cost.multipliers:
        scaled = {
            field: _factor_at(multiplier.factor, path)
            for field, path in _RATE_COST_PATHS.items()
        }
        # Multipliers of other modalities, such as audio, leave token rates alone.
        if set(scaled.values()) == {1}:
            continue
        match price_condition(multiplier.when, as_of):
            case DefaultRequest.NEVER:
                continue
            case DefaultRequest.ALWAYS:
                factors = {field: factors[field] * scaled[field] for field in factors}
            case tuple() as windows if len(set(scaled.values())) == 1:
                scheduled.append((windows, scaled["input_cost_per_token"]))
            case tuple():
                raise UnsupportedPriceError(
                    f"Unsupported time-of-day price multiplier factor {multiplier.factor}"
                )
            case _:
                raise UnsupportedPriceError(
                    f"Unsupported price multiplier condition {dict(multiplier.when)}"
                )
    return factors, scheduled


def _merge_override(rates: dict[str, float], prices: Mapping[str, float]) -> None:
    """Merge a later override's prices; as in override_rates, output alone resets reasoning."""
    if _OUTPUT_RATE in prices and _REASONING_RATE not in prices:
        rates.pop(_REASONING_RATE, None)
    rates |= prices


def resolve_text_prices(cost: Cost | None, as_of: date) -> TextPrices | None:
    """A row's text prices on ``as_of`` by condition; None without input and output prices.

    Overrides merge rate by rate in models.dev order. An order the flat rates
    cannot keep, such as a tier followed by an override in effect, is unsupported.
    """
    if cost is None or (text_prices := cost.text_prices()) is None:
        return None
    input_cost, output_cost = text_prices
    if (units := {input_cost.unit, output_cost.unit}) != {"token"}:
        raise UnsupportedPriceError(f"Unsupported text price units {sorted(units)}")
    default = _input_prices(input_cost.price, input_cost.cache) | _output_prices(
        output_cost.price, output_cost.reasoning
    )
    overrides = [
        (override.when, _input_prices(override.price, override.cache))
        for override in input_cost.overrides
    ] + [
        (override.when, _output_prices(override.price, override.reasoning))
        for override in output_cost.overrides
    ]
    tiers: dict[int, dict[str, float]] = {}
    feature_prices: dict[RequestFeature, dict[str, float]] = {}
    scheduled_prices: dict[TimeWindows, dict[str, float]] = {}
    applied: list[tuple[OverrideCondition, set[str]]] = []
    for when, prices in overrides:
        condition = price_condition(when, as_of)
        if condition == DefaultRequest.NEVER:
            continue
        for earlier, rates in applied:
            if rates & prices.keys() and not _wins_after(earlier, condition):
                raise UnsupportedPriceError(
                    f"A price override for {_condition_label(condition)} follows"
                    f" one for {_condition_label(earlier)} on the same rate"
                )
        applied.append((condition, set(prices)))
        match condition:
            case DefaultRequest.ALWAYS:
                _merge_override(default, prices)
            case int(threshold):
                _merge_override(tiers.setdefault(threshold, {}), prices)
            case RequestFeature() as feature:
                _merge_override(feature_prices.setdefault(feature, {}), prices)
            case tuple() as windows:
                _merge_override(scheduled_prices.setdefault(windows, {}), prices)
    for first, second in combinations(scheduled_prices, 2):
        if _windows_overlap(first, second):
            raise UnsupportedPriceError("Overlapping time-of-day price overrides")
    if scheduled_prices and (tiers or feature_prices):
        raise UnsupportedPriceError(
            "Time-of-day price overrides beside context or request-feature prices"
        )
    factors, scheduled_factors = _rate_factors(cost, as_of)
    return TextPrices(
        default=default,
        long_context_tiers=tiers,
        request_feature_prices=feature_prices,
        scheduled_prices=scheduled_prices,
        scheduled_factors=scheduled_factors,
        factors=factors,
    )


def _windows_overlap(first: TimeWindows, second: TimeWindows) -> bool:
    return any(
        set(a.utc_days) & set(b.utc_days) and a_start < b_end and b_start < a_end
        for a in first
        for b in second
        for a_start, a_end in a.utc_hours
        for b_start, b_end in b.utc_hours
    )


def _scaled_rates(
    prices: Mapping[str, float], factors: Mapping[str, Decimal]
) -> dict[str, float]:
    return {name: _per_token(price, factors[name]) for name, price in prices.items()}


def _priced(rates: Mapping[str, float]) -> dict[str, float]:
    """Rates without $0 ones: in matching data, a $0 rate means unpriced."""
    return {name: rate for name, rate in rates.items() if rate}


@dataclass(frozen=True, slots=True)
class ScheduledRates:
    """Override rates a pricer takes in place of the default rates within ``window``."""

    window: ScheduleWindow
    rates: dict[str, float]

    def document(self) -> dict[str, object]:
        return _window_document(self.window) | {"rates": self.rates}


@dataclass(frozen=True, slots=True)
class ScheduledFactor:
    """A factor a pricer multiplies every rate by within ``window``."""

    window: ScheduleWindow
    factor: float

    def document(self) -> dict[str, object]:
        return _window_document(self.window) | {"factor": self.factor}


def _window_document(window: ScheduleWindow) -> dict[str, object]:
    return {
        "utc_days": list(window.utc_days),
        "utc_hours": [list(hours) for hours in window.utc_hours],
    }


@dataclass(frozen=True, slots=True)
class MatchingPrice:
    """A default request's token rates, plus the rates a request feature or UTC window sets.

    A pricer takes a window's override rates in place of the default rates,
    then multiplies by the factor of every window the call falls in.
    """

    rates: dict[str, float]
    request_feature_rates: dict[RequestFeature, dict[str, float]]
    schedule: tuple[ScheduledRates | ScheduledFactor, ...]

    def document(self) -> dict[str, object]:
        """The JSON shape: rates at the top, then each feature's rates and the schedule."""
        document: dict[str, object] = dict(self.rates)
        for feature, rates in self.request_feature_rates.items():
            document[feature.value] = rates
        if self.schedule:
            document["schedule"] = [entry.document() for entry in self.schedule]
        return document


def _schedule(prices: TextPrices) -> tuple[ScheduledRates | ScheduledFactor, ...]:
    """Each UTC window's override rates, then each window's factor."""
    scheduled_rates = [
        ScheduledRates(window=window, rates=rates)
        for windows, override in prices.scheduled_prices.items()
        if (rates := _priced(prices.override_rates(override)))
        for window in windows
    ]
    scheduled_factors = [
        ScheduledFactor(window=window, factor=float(factor))
        for windows, factor in prices.scheduled_factors
        for window in windows
    ]
    return (*scheduled_rates, *scheduled_factors)


def matching_price(cost: Cost | None, as_of: date) -> MatchingPrice | None:
    """A row's matching price on ``as_of``; None when it states no nonzero rate.

    A $0 rate means unpriced, so it is left out. A free UTC window cannot be
    told apart from an unpriced one, so a factor or override rate of 0 is unsupported.
    """
    if (prices := resolve_text_prices(cost, as_of)) is None:
        return None
    if any(factor == 0 for _, factor in prices.scheduled_factors):
        raise UnsupportedPriceError("Time-of-day price multiplier with factor 0")
    if any(0 in override.values() for override in prices.scheduled_prices.values()):
        raise UnsupportedPriceError("Time-of-day price override with a $0 rate")
    price = MatchingPrice(
        rates=_priced(prices.flat_rates()),
        request_feature_rates={
            feature: rates
            for feature, feature_prices in prices.request_feature_prices.items()
            if (rates := _priced(prices.override_rates(feature_prices)))
        },
        schedule=_schedule(prices),
    )
    if not (price.rates or price.request_feature_rates or price.schedule):
        return None
    return price


# Matching data: every models.dev provider row and base model, with provider logos.
# API and MCP code read them to match a model a user names; the runtime never lists them.

MATCHING_DIR = (
    Path(__file__).resolve().parents[1]
    / "tracecat"
    / "agent"
    / "platform_catalog_matching"
)
BASE_MODELS_PATH = MATCHING_DIR / "base_models.json"
MATCHING_PROVIDERS_DIR = MATCHING_DIR / "providers"
PROVIDER_LOGOS_DIR = MATCHING_DIR / "logos"

_SVG_NAMESPACE = "{http://www.w3.org/2000/svg}"
# Case-sensitive SVG 1.1 and SVG 2 element names, less script, style, image,
# foreignObject and the animation elements, which run script or rewrite attributes.
_ALLOWED_SVG_ELEMENTS = frozenset(
    {
        "a",
        "altGlyph",
        "altGlyphDef",
        "altGlyphItem",
        "circle",
        "clipPath",
        "color-profile",
        "cursor",
        "defs",
        "desc",
        "ellipse",
        "feBlend",
        "feColorMatrix",
        "feComponentTransfer",
        "feComposite",
        "feConvolveMatrix",
        "feDiffuseLighting",
        "feDisplacementMap",
        "feDistantLight",
        "feDropShadow",
        "feFlood",
        "feFuncA",
        "feFuncB",
        "feFuncG",
        "feFuncR",
        "feGaussianBlur",
        "feImage",
        "feMerge",
        "feMergeNode",
        "feMorphology",
        "feOffset",
        "fePointLight",
        "feSpecularLighting",
        "feSpotLight",
        "feTile",
        "feTurbulence",
        "filter",
        "font",
        "font-face",
        "font-face-format",
        "font-face-name",
        "font-face-src",
        "font-face-uri",
        "g",
        "glyph",
        "glyphRef",
        "hkern",
        "line",
        "linearGradient",
        "marker",
        "mask",
        "metadata",
        "missing-glyph",
        "mpath",
        "path",
        "pattern",
        "polygon",
        "polyline",
        "radialGradient",
        "rect",
        "stop",
        "svg",
        "switch",
        "symbol",
        "text",
        "textPath",
        "title",
        "tref",
        "tspan",
        "use",
        "view",
        "vkern",
    }
)
# Lowercase attribute names that load a resource.
_RESOURCE_ATTRIBUTES = frozenset({"src", "data"})
# The leading XML declaration; ElementTree drops every processing instruction.
_XML_DECLARATION = re.compile(rb"\A(?:\xef\xbb\xbf)?<\?xml(?:\s[^?]*)?\?>")
_DECLARED_ENCODING = re.compile(rb"\sencoding\s*=\s*[\"']([^\"']*)[\"']")
# A CSS ``url(`` or ``src(`` and the first character it points at.
_CSS_URL = re.compile(r"(?:url|src)\(\s*['\"]?\s*(.?)", re.IGNORECASE)
# CSS functions that load or paint an image, which no logo needs.
_CSS_IMAGE_FUNCTION = re.compile(
    r"(?:image-set|image|cross-fade|element)\s*\(", re.IGNORECASE
)


class CatalogCheckError(ValueError):
    """Listed rows or override entries that fail the catalog's checks."""


def raise_catalog_problems(problems: Mapping[str, Collection[Any]]) -> None:
    """Raise one error naming every problem that has entries."""
    if failures := [
        f"{problem}: {sorted(entries)}"
        for problem, entries in problems.items()
        if entries
    ]:
        raise CatalogCheckError("; ".join(failures))


class UnsafeProviderLogoError(ValueError):
    """A provider logo the generator refuses to bundle."""

    def __init__(self, provider: str, reason: str) -> None:
        super().__init__(
            f"Provider {provider!r} logo.svg is unsafe to bundle: {reason}"
        )


@dataclass(frozen=True, slots=True)
class MatchingRow:
    """One provider model with its full facts and its default request's rates."""

    id: str
    base_model: str | None
    price: MatchingPrice | None
    # Why the generator could not read the row's price; ``price`` is then None.
    price_unsupported: str | None
    facts: ModelFacts


@dataclass(frozen=True, slots=True)
class MatchingProvider:
    """One models.dev provider's rows and its bundled logo."""

    provider: ModelsDevProvider
    rows: list[MatchingRow]
    logo: bytes | None


@dataclass(frozen=True, slots=True)
class MatchingData:
    """Every models.dev base model and provider row, for matching only."""

    base_models: dict[str, ModelFacts]
    providers: dict[str, MatchingProvider]

    def unsupported_price_rows(self) -> dict[str, str]:
        """Each ``provider/model`` whose price the generator could not read, with why."""
        return {
            f"{provider}/{row.id}": row.price_unsupported
            for provider, document in self.providers.items()
            for row in document.rows
            if row.price_unsupported is not None
        }


def _unsafe_attribute_reason(tag: str, attribute: str, value: str) -> str | None:
    name = attribute.rpartition("}")[2].lower()
    if name.startswith("on"):
        return f"{attribute} attribute on <{tag}>"
    if name in _RESOURCE_ATTRIBUTES:
        return f"{attribute} attribute on <{tag}> loads a resource"
    # xml:base can resolve a fragment href against an outside document.
    if name == "base":
        return f"{attribute} attribute on <{tag}> changes where references resolve"
    if name == "href" and not value.startswith("#"):
        return f"{attribute} on <{tag}> points outside the document"
    # A CSS escape can spell url( so the check below would miss it.
    if "\\" in value:
        return f"{attribute} on <{tag}> has a backslash escape"
    if any(match[1] != "#" for match in _CSS_URL.finditer(value)):
        return f"{attribute} on <{tag}> has a url() or src() outside the document"
    if _CSS_IMAGE_FUNCTION.search(value):
        return f"{attribute} on <{tag}> has a CSS image function"
    return None


def unsafe_svg_reason(svg: bytes) -> str | None:
    """Why an SVG could run script or load anything outside itself; None when safe."""
    # Other encodings hide processing instructions from the byte check below;
    # ASCII-only UTF-16/32 decodes as UTF-8 but always contains a zero byte.
    try:
        svg.decode("utf-8")
    except UnicodeDecodeError:
        return "not UTF-8"
    if b"\x00" in svg:
        return "not UTF-8"
    declaration = _XML_DECLARATION.match(svg)
    if (
        declaration is not None
        and (encoding := _DECLARED_ENCODING.search(declaration[0])) is not None
        and encoding[1].lower() != b"utf-8"
    ):
        return f"declares the {encoding[1].decode()} encoding"
    if b"<?" in svg[declaration.end() if declaration else 0 :]:
        return "processing instruction other than the XML declaration"
    try:
        root = defused_element_tree.fromstring(svg, forbid_dtd=True)
    except (DefusedXmlException, ParseError) as error:
        return f"not plain XML without a DTD ({error!r})"
    for element in root.iter():
        namespace, _, tag = element.tag.rpartition("}")
        if f"{namespace}}}" != _SVG_NAMESPACE:
            return f"<{element.tag}> element outside the SVG namespace"
        if tag not in _ALLOWED_SVG_ELEMENTS:
            return f"<{tag}> element is not an allowed SVG element"
        for attribute, value in element.attrib.items():
            if reason := _unsafe_attribute_reason(tag, attribute, value):
                return reason
    return None


def _bundled_logo(provider: str, logo: bytes | None) -> bytes | None:
    if logo is not None and (reason := unsafe_svg_reason(logo)) is not None:
        raise UnsafeProviderLogoError(provider, reason)
    return logo


def build_matching_data(
    snapshot: ModelsDevSnapshot,
    excluded_logos: Collection[str],
    known_unsupported_prices: Collection[str],
    as_of: date,
) -> MatchingData:
    """Every base model and provider row of models.dev, with each provider's logo.

    Matching applies no agent model rule. A row whose price the generator
    cannot read keeps a null price and the reason, so generation never stops.
    Logo exclusions and known unsupported prices (``provider/model``) must
    still name what they expect.
    """
    providers: dict[str, MatchingProvider] = {}
    for provider, directory in snapshot.providers.items():
        rows: list[MatchingRow] = []
        for provider_model in directory.models:
            try:
                price = matching_price(provider_model.model.cost, as_of)
                unsupported = None
            except UnsupportedPriceError as error:
                price, unsupported = None, str(error)
            rows.append(
                MatchingRow(
                    id=provider_model.model_name,
                    base_model=provider_model.base_model,
                    price=price,
                    price_unsupported=unsupported,
                    facts=ModelFacts.from_model(provider_model.model),
                )
            )
        providers[provider] = MatchingProvider(
            provider=directory.provider,
            rows=rows,
            logo=None
            if provider in excluded_logos
            else _bundled_logo(provider, directory.logo),
        )
    matching = MatchingData(
        base_models={
            base_model: ModelFacts.from_model(model)
            for base_model, model in snapshot.base_models.items()
        },
        providers=providers,
    )
    logos = {
        provider: snapshot.providers[provider].logo
        for provider in excluded_logos
        if provider in snapshot.providers
    }
    row_keys = {
        f"{provider}/{row.id}"
        for provider, document in providers.items()
        for row in document.rows
    }
    raise_catalog_problems(
        {
            "Logo exclusions name unknown providers": set(excluded_logos)
            - snapshot.providers.keys(),
            "Logo exclusions name providers without a logo": {
                provider for provider, logo in logos.items() if logo is None
            },
            "Logo exclusions name safe logos": {
                provider
                for provider, logo in logos.items()
                if logo is not None and unsafe_svg_reason(logo) is None
            },
            "Unsupported prices name unknown rows": set(known_unsupported_prices)
            - row_keys,
            "Unsupported prices name rows whose price now maps": (
                set(known_unsupported_prices) & row_keys
            )
            - matching.unsupported_price_rows().keys(),
        }
    )
    return matching


def _render_one_entry_per_line(
    opening: bytes, entries: Iterable[bytes], closing: bytes
) -> bytes:
    """Compact JSON with one entry per line, so a models.dev update diffs row by row."""
    return opening + b"\n" + b",\n".join(entries) + b"\n" + closing + b"\n"


def _row_document(
    row: MatchingRow, base_models: Mapping[str, Mapping[str, object]]
) -> dict[str, object]:
    """A row's id, base model and price, then only the facts that differ from its base model."""
    facts = row.facts.model_dump(mode="json")
    if row.base_model is not None:
        base_facts = base_models[row.base_model]
        facts = {
            field: value for field, value in facts.items() if base_facts[field] != value
        }
    document: dict[str, object] = {
        "id": row.id,
        "base_model": row.base_model,
        "price": None if row.price is None else row.price.document(),
    }
    if row.price_unsupported is not None:
        document["price_unsupported"] = row.price_unsupported
    return document | facts


def render_matching_data(matching: MatchingData) -> dict[Path, bytes]:
    """Each matching file's path and content, logos included."""
    base_models = {
        base_model: facts.model_dump(mode="json")
        for base_model, facts in matching.base_models.items()
    }
    files = {
        BASE_MODELS_PATH: _render_one_entry_per_line(
            b"{",
            (
                orjson.dumps(base_model)
                + b": "
                + orjson.dumps({"lab": base_model.split("/", 1)[0], **facts})
                for base_model, facts in base_models.items()
            ),
            b"}",
        )
    }
    for provider, document in matching.providers.items():
        metadata = {
            "name": document.provider.name,
            "api": document.provider.api,
            "has_logo": document.logo is not None,
        }
        files[MATCHING_PROVIDERS_DIR / f"{provider}.json"] = _render_one_entry_per_line(
            b'{"provider": ' + orjson.dumps(metadata) + b', "models": [',
            (orjson.dumps(_row_document(row, base_models)) for row in document.rows),
            b"]}",
        )
        if document.logo is not None:
            files[PROVIDER_LOGOS_DIR / f"{provider}.svg"] = document.logo
    return files


# Catalog build: overrides, the listed catalog and the CLI.

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = REPO_ROOT / "tracecat" / "agent" / "platform_catalog.json"
OVERRIDES_PATH = REPO_ROOT / "tracecat" / "agent" / "platform_catalog_overrides.toml"
MODELS_DEV_ARCHIVE_URL = (
    "https://github.com/anomalyco/models.dev/archive/{commit}.tar.gz"
)

# models.dev provider directory to Tracecat provider; each provider is also its own lab.
# Only their own labs' models are listed; every other provider model is matching-only.
FIRST_PARTY_PROVIDERS = {
    "anthropic": "anthropic",
    "openai": "openai",
    "google": "gemini",
    "mistral": "mistral",
}
# Smallest context window an agent runs in: its prompt, tools and compaction headroom.
MIN_AGENT_CONTEXT_WINDOW_TOKENS = 64_000


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, protected_namespaces=())

    reason: str = Field(min_length=1)


class _OverrideEntry(_Entry):
    model_provider: str = Field(min_length=1)
    model_name: str = Field(min_length=1)

    @property
    def key(self) -> ModelKey:
        return ModelKey(self.model_provider, self.model_name)


class PatchEntry(_OverrideEntry):
    """A models.dev-shaped table merged into one provider model before mapping."""

    patch: dict[str, Any]


class ExcludeEntry(_OverrideEntry):
    """A model the catalog never lists, though it passes the agent model rule."""


class ExcludeFamilyEntry(_Entry):
    """A models.dev family the catalog never lists."""

    family: str = Field(min_length=1)


class ExcludeLogoEntry(_Entry):
    """A provider logo that fails validation and is not bundled."""

    provider: str = Field(min_length=1)


class UnsupportedPriceEntry(_Entry):
    """A matching row whose models.dev price is knowingly left unmapped."""

    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)


class AliasEntry(_OverrideEntry):
    """A catalog row that repeats another row's facts under a second model ID."""

    source: str = Field(min_length=1)


class LifecycleEntry(_OverrideEntry, ModelLifecycle):
    # ModelLifecycle ignores unknown keys; override entries reject them.
    model_config = _Entry.model_config

    def lifecycle(self) -> ModelLifecycle:
        return ModelLifecycle.model_validate(
            self.model_dump(include=set(ModelLifecycle.model_fields))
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
    exclude_family: tuple[ExcludeFamilyEntry, ...] = Field(default=())
    exclude: tuple[ExcludeEntry, ...] = Field(default=())
    exclude_logo: tuple[ExcludeLogoEntry, ...] = Field(default=())
    unsupported_price: tuple[UnsupportedPriceEntry, ...] = Field(default=())
    patch: tuple[PatchEntry, ...] = Field(default=())
    alias: tuple[AliasEntry, ...] = Field(default=())
    lifecycle: tuple[LifecycleEntry, ...] = Field(default=())
    retired: tuple[LifecycleEntry, ...] = Field(default=())

    @cached_property
    def retired_keys(self) -> frozenset[ModelKey]:
        return frozenset(entry.key for entry in self.retired)

    @cached_property
    def excluded_families(self) -> frozenset[str]:
        return frozenset(entry.family for entry in self.exclude_family)

    @cached_property
    def alias_sources(self) -> dict[ModelKey, ModelKey]:
        """Each alias's key and the key of the row it copies."""
        return {
            alias.key: ModelKey(alias.model_provider, alias.source)
            for alias in self.alias
        }

    @cached_property
    def excluded_logos(self) -> frozenset[str]:
        return frozenset(entry.provider for entry in self.exclude_logo)

    @cached_property
    def known_unsupported_prices(self) -> frozenset[str]:
        """Each ``provider/model`` whose price is knowingly left unmapped."""
        return frozenset(
            f"{entry.provider}/{entry.model}" for entry in self.unsupported_price
        )


@dataclass(frozen=True, slots=True)
class ProviderModel:
    """One first-class provider model under its Tracecat identity."""

    key: ModelKey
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


def load_snapshot(
    models_dev_dir: Path, overrides: CatalogOverrides
) -> ModelsDevSnapshot:
    """Load a models.dev checkout once, with the overrides' patches merged in.

    Both the listed catalog and matching data read the patched rows.
    """
    directories = {
        provider: directory for directory, provider in FIRST_PARTY_PROVIDERS.items()
    }
    return load_models_dev(
        models_dev_dir,
        {
            (directories[entry.model_provider], entry.model_name): entry.patch
            for entry in overrides.patch
            if entry.model_provider in directories
        },
    )


def first_class_models(snapshot: ModelsDevSnapshot) -> list[ProviderModel]:
    """Every model a first-class provider's own lab made, under its Tracecat identity."""
    return [
        ProviderModel(key=ModelKey(model_provider, row.model_name), model=row.model)
        for directory, model_provider in FIRST_PARTY_PROVIDERS.items()
        for row in snapshot.providers[directory].models
        if row.base_model is None or row.base_model.split("/", 1)[0] == directory
    ]


def is_agent_model(model: ModelsDevModel) -> bool:
    """Whether a model has the shape an agent runs on.

    It is a chat model that reads text, answers only in text, calls tools and
    states an output cap. This leaves out live and realtime, TTS, transcription,
    embedding and image models (by type) and audio-output chat models (by output).
    """
    return (
        model.type == "chat"
        and "text" in model.modalities.input
        and model.modalities.output == ("text",)
        and model.capabilities.tools.supported
        and model.limit.output is not None
    )


def max_input_tokens(facts: ModelFacts) -> int | None:
    """The input cap, lowered so a stated input cap leaves room for a full answer.

    Only a separate input cap is lowered: models.dev gives some models an
    output cap equal to the whole context, which shares the window instead.
    """
    context, input_limit, output = (
        facts.context_window,
        facts.input_limit,
        facts.output_limit,
    )
    if input_limit is None or context is None or output is None or output >= context:
        return input_limit or context
    return min(input_limit, context - output)


def catalog_metadata(
    model_provider: str,
    facts: ModelFacts,
    prices: TextPrices | None,
    release_date: str | None,
) -> dict[str, object]:
    """A row's display name, release date, and LiteLLM-keyed facts and rates."""
    metadata: dict[str, object] = {
        "max_input_tokens": max_input_tokens(facts),
        "max_output_tokens": facts.output_limit,
        "max_tokens": facts.output_limit,
        "provider": model_provider,
        "supports_function_calling": facts.supports_tools,
        "supports_pdf_input": "application/pdf" in facts.input_modalities,
        "supports_reasoning": facts.supports_reasoning,
        "supports_response_schema": facts.supports_structured_output,
        "supports_tool_choice": facts.supports_tool_choice,
        "supports_vision": any(
            modality == "image" or modality.startswith("image/")
            for modality in facts.input_modalities
        ),
    }
    if facts.name is not None:
        metadata["display_name"] = facts.name
    if release_date is not None:
        metadata["release_date"] = release_date
    if facts.reasoning_levels is not None:
        metadata["reasoning_levels"] = [level.value for level in facts.reasoning_levels]
    if facts.default_reasoning_level is not None:
        metadata["default_reasoning_level"] = facts.default_reasoning_level.value
    if prices is not None:
        metadata |= prices.flat_rates()
    return metadata


def _with_lifecycle(
    metadata: dict[str, object], lifecycle: ModelLifecycle | None
) -> dict[str, object]:
    """``metadata`` with its lifecycle replaced when ``lifecycle`` is given."""
    if lifecycle is None:
        return metadata
    return {
        **metadata,
        LIFECYCLE_METADATA_KEY: lifecycle.model_dump(mode="json", exclude_none=True),
    }


def _row_problems(
    key: ModelKey, facts: ModelFacts, prices: TextPrices | None
) -> list[str]:
    """The checks a listed models.dev row fails; aliases copy these rows."""
    levels = facts.reasoning_levels or ()
    default = facts.default_reasoning_level
    tiers = prices.long_context_tiers if prices else {}
    checks = {
        "Rows without input and output prices": prices is None,
        # The runtime prices listed rows with LiteLLM keys, which hold no other condition.
        "Listed rows take no time-of-day or request-feature prices": prices is not None
        and prices.has_conditional_rates(),
        # LiteLLM drops a tier without an input rate and prices only one tier.
        "Long-context tiers without an input price": any(
            "input_cost_per_token" not in tier for tier in tiers.values()
        ),
        "More than one long-context tier": len(tiers) > 1,
        # The agent model rule ignores the window, so a small row fails here; exclude it.
        "Rows below the agent context window": (max_input_tokens(facts) or 0)
        < MIN_AGENT_CONTEXT_WINDOW_TOKENS,
        "Output caps above the context window": (facts.output_limit or 0)
        > (facts.context_window or facts.input_limit or 0),
        # models.dev omits Claude defaults; the overrides state the level Claude Code runs.
        "Reasoning Claude rows need a default level": key.model_provider == "anthropic"
        and bool(set(levels) - {ReasoningLevel.OFF})
        and default is None,
        "Default levels the row does not accept": default is not None
        and default not in levels,
        "Reasoning rows without a level above off": facts.supports_reasoning
        and tuple(levels) == (ReasoningLevel.OFF,),
    }
    return [problem for problem, failed in checks.items() if failed]


def _override_problems(
    overrides: CatalogOverrides,
    agent_models: list[ProviderModel],
    models_dev_rows: Mapping[ModelKey, Mapping[str, object]],
    rows: Mapping[ModelKey, Mapping[str, object]],
) -> dict[str, Set[ModelKey] | Set[str]]:
    """Override entries that name models the catalog does not have as they expect."""
    aliases = overrides.alias_sources
    # An alias copies its source's lifecycle unless it has its own.
    with_lifecycle = {entry.key for entry in overrides.lifecycle}
    with_lifecycle |= {
        alias for alias, source in aliases.items() if source in with_lifecycle
    }
    current = rows.keys() - with_lifecycle
    return {
        "Family exclusions name no model the catalog could list": overrides.excluded_families
        - {model.model.family for model in agent_models},
        "Exclusions name no model the catalog could list": {
            entry.key for entry in overrides.exclude
        }
        - {
            model.key
            for model in agent_models
            if model.model.family not in overrides.excluded_families
        },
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
        "Retired models are still listed": rows.keys() & overrides.retired_keys,
        "Replacements must be listed models without a lifecycle": {
            entry.key
            for entry in (*overrides.lifecycle, *overrides.retired)
            if (replacement := entry.replacement_key(entry.model_provider)) is not None
            and replacement not in current
        },
    }


def build_platform_catalog(
    snapshot: ModelsDevSnapshot, overrides: CatalogOverrides
) -> PlatformCatalog:
    """Build the listed catalog from a patched models.dev snapshot and Tracecat's overrides.

    A retired or excluded model never appears in ``models``, even while
    models.dev lists it. A model models.dev marks deprecated stays listed only
    when the overrides give it a lifecycle. An alias copies its source's row,
    lifecycle included, and its own lifecycle replaces the source's.
    """
    as_of = overrides.models_dev.as_of
    lifecycles = {entry.key: entry.lifecycle() for entry in overrides.lifecycle}
    excluded = {entry.key for entry in overrides.exclude}
    agent_models = [
        provider_model
        for provider_model in first_class_models(snapshot)
        if is_agent_model(provider_model.model)
    ]
    models_dev_rows: dict[ModelKey, dict[str, object]] = {}
    problems: defaultdict[str, set[ModelKey]] = defaultdict(set)
    for provider_model in agent_models:
        key, model = provider_model.key, provider_model.model
        if (
            key in overrides.retired_keys
            or key in excluded
            or model.family in overrides.excluded_families
            or (model.status == "deprecated" and key not in lifecycles)
        ):
            continue
        try:
            prices = resolve_text_prices(model.cost, as_of)
        except UnsupportedPriceError as error:
            problems[f"Unsupported prices ({error})"].add(key)
            continue
        facts = ModelFacts.from_model(model)
        for problem in _row_problems(key, facts, prices):
            problems[problem].add(key)
        models_dev_rows[key] = _with_lifecycle(
            catalog_metadata(key.model_provider, facts, prices, model.release_date),
            lifecycles.get(key),
        )
    rows = models_dev_rows | {
        alias: _with_lifecycle(row, lifecycles.get(alias))
        for alias, source in overrides.alias_sources.items()
        if (row := models_dev_rows.get(source)) is not None
    }
    raise_catalog_problems(
        {
            **problems,
            **_override_problems(overrides, agent_models, models_dev_rows, rows),
        }
    )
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


def render_catalog(catalog: PlatformCatalog) -> dict[Path, bytes]:
    return {
        CATALOG_PATH: orjson.dumps(catalog.document(), option=orjson.OPT_INDENT_2)
        + b"\n"
    }


def load_overrides(path: Path = OVERRIDES_PATH) -> CatalogOverrides:
    return CatalogOverrides.model_validate(
        tomllib.loads(path.read_text(encoding="utf-8"))
    )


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
    wanted = ("models/", "providers/")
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
        snapshot = load_snapshot(
            args.models_dev
            or download_models_dev(overrides.models_dev.commit, Path(download_dir)),
            overrides,
        )
    catalog = build_platform_catalog(snapshot, overrides)
    matching = build_matching_data(
        snapshot,
        overrides.excluded_logos,
        overrides.known_unsupported_prices,
        overrides.models_dev.as_of,
    )
    if unsupported := {
        row: reason
        for row, reason in matching.unsupported_price_rows().items()
        if row not in overrides.known_unsupported_prices
    }:
        print(
            f"Warning: {len(unsupported)} matching rows have prices the generator"
            f" cannot read, stored as null: {unsupported}",
            file=sys.stderr,
        )
    rendered = render_catalog(catalog) | render_matching_data(matching)
    stale_files = {
        path for pattern in ("*.json", "*.svg") for path in MATCHING_DIR.rglob(pattern)
    } - rendered.keys()
    if args.check:
        for path in sorted(stale_files | rendered.keys()):
            if (
                path in stale_files
                or not path.exists()
                or path.read_bytes() != rendered[path]
            ):
                raise SystemExit(f"{path} is stale; run `just gen-platform-catalog`")
        print("Platform catalog is up to date")
        return
    if previous is not None and (dropped := unlisted_models(previous, catalog)):
        raise SystemExit(
            f"Retire or alias these models in {OVERRIDES_PATH.name} first: {dropped}"
        )
    for path in stale_files:
        path.unlink()
    for path, content in rendered.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    matching_bytes = sum(
        len(content) for path, content in rendered.items() if path != CATALOG_PATH
    )
    print(
        f"Wrote {len(catalog.models)} models and {len(catalog.retired)} retired from"
        f" models.dev {overrides.models_dev.commit}, plus matching data for"
        f" {len(matching.base_models)} base models and"
        f" {sum(len(provider.rows) for provider in matching.providers.values())}"
        f" rows of {len(matching.providers)} providers ({matching_bytes:,} bytes)"
    )


if __name__ == "__main__":
    main()
