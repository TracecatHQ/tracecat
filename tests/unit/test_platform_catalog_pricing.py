"""models.dev prices mapped to a default request's per-token rates."""

import tomllib

import pytest

from scripts.platform_catalog_models_dev import Cost
from scripts.platform_catalog_pricing import UnsupportedPriceError, matching_price
from tests.support.models_dev_tree import (
    AS_OF,
    NO_REASONING,
    NO_REASONING_PRICE,
    replaced,
)

_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"]
_EVERY_DAY = [*_WEEKDAYS, "sat", "sun"]
_INPUT_TIER_200K = """
[[cost.text.input.overrides]]
when = { context = { gt = 200_000 } }
price = 5
"""
_UTC_EVENING_INPUT = """
[[cost.text.input.overrides]]
when = { utc_hours = { gte = "18:00" } }
price = 1
"""


def _matching_price(cost: str, base: str = NO_REASONING) -> dict[str, object] | None:
    """The rendered matching price of ``base``'s prices with ``cost`` added."""
    table = tomllib.loads(base + cost)
    price = matching_price(Cost.model_validate(table["cost"]), AS_OF)
    return None if price is None else price.document()


def _input_override(when: str) -> str:
    return f"\n[[cost.text.input.overrides]]\nwhen = {when}\nprice = 1\n"


@pytest.mark.parametrize("bound", ["{ gt = 200_000 }", "{ gte = 200_000 }"])
def test_inclusive_context_bound_is_the_long_context_tier(bound: str) -> None:
    price = _matching_price(
        f"""
[[cost.text.input.overrides]]
when = {{ context = {bound} }}
price = 6
"""
    )

    assert price == {
        **NO_REASONING_PRICE,
        "input_cost_per_token_above_200k_tokens": 6e-06,
    }


def test_service_tier_prices_are_opt_in() -> None:
    price = _matching_price(
        """
[[cost.text.input.overrides]]
when = { service_tier = { equals = "priority" } }
price = 6

[[cost.text.output.overrides]]
when = { service_tier = { equals = "flex" }, context = { gt = 200_000 } }
price = 7.5

[[cost.multipliers]]
when = { service_tier = { equals = "fast" } }
factor = 2
"""
    )

    assert price == NO_REASONING_PRICE


@pytest.mark.parametrize(
    ("date_condition", "expected_input_cost"),
    [
        pytest.param('{ gte = "2026-12-09" }', 6e-06, id="starts-on-as-of"),
        pytest.param('{ lt = "2026-12-09" }', 3e-06, id="ended-on-as-of"),
        pytest.param('{ gte = "2026-12" }', 6e-06, id="month-bound"),
        pytest.param('{ lt = "2026-12-09T12:00:00Z" }', 6e-06, id="datetime-bound"),
    ],
)
def test_date_overrides_replace_the_default_price_on_as_of(
    date_condition: str, expected_input_cost: float
) -> None:
    price = _matching_price(
        f"""
[[cost.text.input.overrides]]
when = {{ date = {date_condition} }}
price = 6
"""
    )

    assert price == {**NO_REASONING_PRICE, "input_cost_per_token": expected_input_cost}


def test_weekday_hours_multiplier_is_a_schedule_without_holidays() -> None:
    price = _matching_price(
        """
[[cost.multipliers]]
when = { utc_days = { in = ["mon", "tue", "wed", "thu", "fri"] }, not = { holiday = { equals = "CN" } }, any = [{ all = [{ utc_hours = { gte = "01:00" } }, { utc_hours = { lt = "04:00" } }] }, { all = [{ utc_hours = { gte = "06:00" } }, { utc_hours = { lt = "10:00" } }] }] }
factor = 2
"""
    )

    assert price == {
        **NO_REASONING_PRICE,
        "schedule": [
            {
                "utc_days": _WEEKDAYS,
                "utc_hours": [["01:00", "04:00"], ["06:00", "10:00"]],
                "factor": 2.0,
            }
        ],
    }


def test_hourly_overrides_are_a_schedule_of_rates() -> None:
    price = _matching_price(
        """
[[cost.text.input.overrides]]
when = { any = [{ utc_hours = { gte = "15:00" } }, { utc_hours = { lt = "01:00" } }] }
price = 1.5

[[cost.text.input.overrides]]
when = { utc_days = { in = ["sat", "sun"] }, all = [{ utc_hours = { gte = "01:00" } }, { utc_hours = { lt = "15:00" } }] }
price = 1

[[cost.text.output.overrides]]
when = { any = [{ utc_hours = { gte = "15:00" } }, { utc_hours = { lt = "01:00" } }] }
price = 7.5
"""
    )

    assert price == {
        **NO_REASONING_PRICE,
        "schedule": [
            {
                "utc_days": _EVERY_DAY,
                "utc_hours": [["00:00", "01:00"], ["15:00", "24:00"]],
                "rates": {
                    "input_cost_per_token": 1.5e-06,
                    "output_cost_per_token": 7.5e-06,
                },
            },
            {
                "utc_days": ["sat", "sun"],
                "utc_hours": [["01:00", "15:00"]],
                "rates": {"input_cost_per_token": 1e-06},
            },
        ],
    }


def test_exclusive_hour_bound_starts_the_next_minute() -> None:
    price = _matching_price(replaced(_UTC_EVENING_INPUT, "gte", "gt"))

    assert price == {
        **NO_REASONING_PRICE,
        "schedule": [
            {
                "utc_days": _EVERY_DAY,
                "utc_hours": [["18:01", "24:00"]],
                "rates": {"input_cost_per_token": 1e-06},
            }
        ],
    }


@pytest.mark.parametrize("bound", ["lt", "lte"])
def test_end_of_day_bound_covers_the_whole_day(bound: str) -> None:
    price = _matching_price(
        f"""
[[cost.text.input.overrides]]
when = {{ utc_days = {{ in = ["sat"] }}, utc_hours = {{ {bound} = "24:00" }} }}
price = 1
"""
    )

    assert price == {
        **NO_REASONING_PRICE,
        "schedule": [
            {
                "utc_days": ["sat"],
                "utc_hours": [["00:00", "24:00"]],
                "rates": {"input_cost_per_token": 1e-06},
            }
        ],
    }


def test_holiday_only_override_never_applies() -> None:
    price = _matching_price(
        """
[[cost.text.input.overrides]]
when = { holiday = { equals = "CN" } }
price = 1
"""
    )

    assert price == NO_REASONING_PRICE


def test_thinking_output_price_is_a_separate_rate() -> None:
    price = _matching_price(
        """
[[cost.text.output.overrides]]
when = { thinking = { equals = true } }
price = 30
"""
    )

    assert price == {
        **NO_REASONING_PRICE,
        "thinking_rates": {"output_cost_per_token": 3e-05},
    }


def test_zero_request_feature_rates_are_unpriced() -> None:
    price = _matching_price(
        """
[[cost.text.output.overrides]]
when = { thinking = { equals = true } }
price = 0

[[cost.text.input.overrides]]
when = { input_images = { gt = 0 } }
price = 0
cache = { read = 0.5 }
"""
    )

    assert price == {
        **NO_REASONING_PRICE,
        "input_image_rates": {"cache_read_input_token_cost": 5e-07},
    }


def test_zero_schedule_rates_are_unpriced() -> None:
    price = _matching_price(replaced(_UTC_EVENING_INPUT, "price = 1", "price = 0"))

    assert price == NO_REASONING_PRICE


def test_later_tier_override_keeps_earlier_tier_rates() -> None:
    price = _matching_price(
        _INPUT_TIER_200K
        + """
[[cost.text.input.overrides]]
when = { context = { gt = 200_000 } }
cache = { read = 0.5 }
"""
    )

    assert price == {
        **NO_REASONING_PRICE,
        "input_cost_per_token_above_200k_tokens": 5e-06,
        "cache_read_input_token_cost_above_200k_tokens": 5e-07,
    }


def test_later_request_feature_override_keeps_earlier_feature_rates() -> None:
    price = _matching_price(
        """
[[cost.text.input.overrides]]
when = { thinking = { equals = true } }
price = 5

[[cost.text.input.overrides]]
when = { thinking = { equals = true } }
cache = { read = 0.5 }
"""
    )

    assert price == {
        **NO_REASONING_PRICE,
        "thinking_rates": {
            "input_cost_per_token": 5e-06,
            "cache_read_input_token_cost": 5e-07,
        },
    }


def test_override_in_effect_before_a_tier_sets_the_default_rate() -> None:
    price = _matching_price(
        """
[[cost.text.input.overrides]]
when = { date = { gte = "2026-12-01" } }
price = 4
"""
        + _INPUT_TIER_200K
    )

    assert price == {
        **NO_REASONING_PRICE,
        "input_cost_per_token": 4e-06,
        "input_cost_per_token_above_200k_tokens": 5e-06,
    }


def test_tier_then_override_not_yet_in_effect_keeps_the_tier() -> None:
    price = _matching_price(
        _INPUT_TIER_200K
        + """
[[cost.text.input.overrides]]
when = { date = { gte = "2027-01-01" } }
price = 4
"""
    )

    assert price == {
        **NO_REASONING_PRICE,
        "input_cost_per_token_above_200k_tokens": 5e-06,
    }


_QWEN_PLUS_LIKE = replaced(
    replaced(NO_REASONING, "price = 3\n", "price = 0.4\n"),
    "price = 15",
    "price = 1.2\nreasoning = 4",
)


def test_reasoning_price_is_a_separate_rate() -> None:
    price = _matching_price(
        """
[[cost.text.output.overrides]]
when = { context = { gt = 256_000 } }
price = 3.6
reasoning = 12
""",
        base=_QWEN_PLUS_LIKE,
    )

    assert price == {
        "input_cost_per_token": 4e-07,
        "output_cost_per_token": 1.2e-06,
        "output_cost_per_reasoning_token": 4e-06,
        "output_cost_per_token_above_256k_tokens": 3.6e-06,
        "output_cost_per_reasoning_token_above_256k_tokens": 1.2e-05,
    }


def test_override_output_price_without_reasoning_bills_reasoning_as_output() -> None:
    price = _matching_price(
        """
[[cost.text.output.overrides]]
when = { thinking = { equals = true } }
price = 30
""",
        base=_QWEN_PLUS_LIKE,
    )

    assert price == {
        "input_cost_per_token": 4e-07,
        "output_cost_per_token": 1.2e-06,
        "output_cost_per_reasoning_token": 4e-06,
        "thinking_rates": {
            "output_cost_per_token": 3e-05,
            "output_cost_per_reasoning_token": 3e-05,
        },
    }


def test_override_in_effect_without_reasoning_bills_reasoning_as_output() -> None:
    price = _matching_price(
        """
[[cost.text.output.overrides]]
when = { date = { gte = "2026-12-01" } }
price = 2
""",
        base=_QWEN_PLUS_LIKE,
    )

    assert price == {"input_cost_per_token": 4e-07, "output_cost_per_token": 2e-06}


def test_later_output_override_without_reasoning_resets_the_tier_reasoning() -> None:
    price = _matching_price(
        """
[[cost.text.output.overrides]]
when = { context = { gt = 256_000 } }
price = 20
reasoning = 25

[[cost.text.output.overrides]]
when = { context = { gt = 256_000 } }
price = 30
""",
        base=_QWEN_PLUS_LIKE,
    )

    assert price == {
        "input_cost_per_token": 4e-07,
        "output_cost_per_token": 1.2e-06,
        "output_cost_per_reasoning_token": 4e-06,
        "output_cost_per_token_above_256k_tokens": 3e-05,
        "output_cost_per_reasoning_token_above_256k_tokens": 3e-05,
    }


def test_cache_write_price_is_the_first_ttl_listed() -> None:
    price = _matching_price(
        """
[cost.text.input.cache]
write = { "1h" = 6, "5m" = 3.75 }
[[cost.multipliers]]
when = { date = { gte = "2026-12-01" } }
factor = { text = { input = { cache = { write = { "1h" = 2, "5m" = 3 } } } } }
"""
    )

    assert price == {**NO_REASONING_PRICE, "cache_creation_input_token_cost": 1.2e-05}


def test_reasoning_price_equal_to_output_adds_no_rate() -> None:
    price = _matching_price(
        """
[[cost.text.output.overrides]]
when = { context = { gt = 200_000 } }
price = 30
reasoning = 30
""",
        base=replaced(NO_REASONING, "price = 15", "price = 15\nreasoning = 15"),
    )

    assert price == {
        **NO_REASONING_PRICE,
        "output_cost_per_token_above_200k_tokens": 3e-05,
    }


@pytest.mark.parametrize(
    ("cost", "match"),
    [
        pytest.param(
            _INPUT_TIER_200K
            + """
[[cost.text.input.overrides]]
when = { date = { gte = "2026-12-01" } }
price = 4
""",
            "every request follows one for context above 200000",
            id="tier-then-override-in-effect",
        ),
        pytest.param(
            _INPUT_TIER_200K + replaced(_INPUT_TIER_200K, "200_000", "128_000"),
            "context above 128000 follows one for context above 200000",
            id="higher-tier-then-lower-tier",
        ),
        pytest.param(
            _INPUT_TIER_200K
            + """
[[cost.text.input.overrides]]
when = { thinking = { equals = true } }
price = 4
""",
            "thinking follows one for context above 200000",
            id="tier-then-request-feature",
        ),
        pytest.param(
            _input_override("{ all = [1] }"),
            "Unsupported price condition",
            id="all-part",
        ),
        pytest.param(
            _input_override('{ any = ["18:00"] }'),
            "Unsupported price condition",
            id="any-part",
        ),
        pytest.param(
            _input_override('{ not = "x" }'),
            "Unsupported price condition",
            id="not-part",
        ),
        pytest.param(
            _input_override('{ utc_hours = "18:00" }'),
            "Unsupported price condition",
            id="hours-condition",
        ),
        pytest.param(
            _input_override('{ any = { utc_hours = { gte = "18:00" } } }'),
            "Unsupported price condition",
            id="any-table",
        ),
        pytest.param(
            replaced(_INPUT_TIER_200K, "gt = 200_000", "gt = 200_000, lte = 400_000"),
            "Unsupported price condition",
            id="bounded-context",
        ),
        pytest.param(
            replaced(_INPUT_TIER_200K, "gt = 200_000", "lte = 32_000"),
            "Unsupported context price condition",
            id="context-upper-bound",
        ),
        pytest.param(
            replaced(
                _UTC_EVENING_INPUT,
                'utc_hours = { gte = "18:00" }',
                'mode = { equals = "pro" }',
            ),
            "Unsupported price condition",
            id="unknown-override-condition",
        ),
        pytest.param(
            replaced(_UTC_EVENING_INPUT, "utc_hours", "utc_minutes"),
            "Unsupported price condition",
            id="unknown-time-condition",
        ),
        pytest.param(
            replaced(
                _UTC_EVENING_INPUT,
                "utc_hours = {",
                "not = { batch = { equals = true } }, utc_hours = {",
            ),
            "Unsupported price condition",
            id="request-option-inside-a-schedule",
        ),
        pytest.param(
            _UTC_EVENING_INPUT + replaced(_UTC_EVENING_INPUT, "18:00", "20:00"),
            "Overlapping time-of-day price overrides",
            id="overlapping-overrides",
        ),
        pytest.param(
            """
[[cost.multipliers]]
when = { websocket = { equals = true } }
factor = 0.9
""",
            "Unsupported price condition",
            id="unknown-multiplier-condition",
        ),
        pytest.param(
            _input_override("{ date = { gte = 20261201 } }"),
            "Unsupported date price condition",
            id="numeric-date-bound",
        ),
        pytest.param(
            "\n[[cost.text.input.overrides]]\nwhen = { thinking = { equals = true } }\ncache = { write = {} }\n",
            "Cache write prices without a TTL",
            id="empty-cache-write",
        ),
        pytest.param(
            '\n[cost.text.input.cache]\nwrite = { "default" = 3.75, "5m" = 3 }\n',
            "Unsupported cache TTL default",
            id="cache-write-key-not-a-ttl",
        ),
        pytest.param(
            '\n[[cost.multipliers]]\nwhen = { date = { gte = "2026-12-01" } }\n'
            'factor = { text = { input = { price = { "5m" = 2 } } } }\n',
            "Unsupported price multiplier factor",
            id="ttl-keyed-factor-off-the-cache-write-path",
        ),
        pytest.param(
            '\n[[cost.multipliers]]\nwhen = { utc_hours = { lt = "08:00" } }\nfactor = 0\n',
            "Time-of-day price multiplier with factor 0",
            id="free-window",
        ),
        # Lands in NO_REASONING's last table, [cost.text.output].
        pytest.param(
            'unit = "character"\n',
            "Unsupported text price units",
            id="price-per-character",
        ),
    ],
)
def test_unmappable_price_is_unsupported(cost: str, match: str) -> None:
    with pytest.raises(UnsupportedPriceError, match=match):
        _matching_price(cost)
