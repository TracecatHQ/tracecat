"""models.dev prices mapped to a default request's per-token rates.

Costs are estimates of a default request: opt-in request options never apply,
date conditions are settled on ``as_of`` and holidays price as ordinary days.
"""

from __future__ import annotations

import functools
import operator
import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from itertools import combinations
from typing import Any, cast

import orjson

from scripts.platform_catalog_models_dev import CachePrices, Cost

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
    told apart from an unpriced one, so a factor of 0 is unsupported.
    """
    if (prices := resolve_text_prices(cost, as_of)) is None:
        return None
    if any(factor == 0 for _, factor in prices.scheduled_factors):
        raise UnsupportedPriceError("Time-of-day price multiplier with factor 0")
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
