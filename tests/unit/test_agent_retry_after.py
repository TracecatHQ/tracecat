"""Unit tests for shared numeric Retry-After header parsing and clamping."""

from __future__ import annotations

import pytest

from tracecat.agent.retry_after import (
    clamp_retry_after_seconds,
    parse_retry_after_headers,
)


@pytest.mark.parametrize(
    ("headers", "expected_seconds", "expected_clamped"),
    [
        pytest.param({"retry-after": "37"}, 37.0, 37, id="integer-seconds"),
        pytest.param({"retry-after": "1.2"}, 1.2, 2, id="fractional-seconds"),
        pytest.param({"retry-after": "0.001"}, 0.001, 1, id="sub-second-ceils-to-1"),
        pytest.param(
            {"retry-after-ms": "1500", "retry-after": "60"},
            1.5,
            2,
            id="ms-beats-seconds",
        ),
        pytest.param(
            {"Retry-After-Ms": "2500", "Retry-After": "60"},
            2.5,
            3,
            id="case-insensitive-headers",
        ),
        pytest.param(
            {"Retry-After": "12", "retry-after": "99"},
            12.0,
            12,
            id="duplicate-case-first-wins",
        ),
        pytest.param({"retry-after": "86400"}, 86400.0, 300, id="clamped-at-300"),
        pytest.param({"retry-after": "0"}, None, None, id="zero-seconds"),
        pytest.param({"retry-after": "0.0"}, None, None, id="zero-float"),
        pytest.param({"retry-after-ms": "0"}, None, None, id="zero-ms"),
        pytest.param(
            {"retry-after-ms": "0", "retry-after": "9"},
            9.0,
            9,
            id="zero-ms-falls-back-to-seconds",
        ),
        pytest.param({"retry-after": "-5"}, None, None, id="negative"),
        pytest.param({"retry-after": "nan"}, None, None, id="nan"),
        pytest.param({"retry-after": "inf"}, None, None, id="inf"),
        pytest.param(
            {"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"},
            None,
            None,
            id="http-date-rejected",
        ),
        pytest.param({"retry-after": "junk"}, None, None, id="junk"),
        pytest.param(
            {"retry-after": "   ", "retry-after-ms": "  "},
            None,
            None,
            id="blank",
        ),
        pytest.param({}, None, None, id="empty"),
    ],
)
def test_parse_and_clamp_retry_after_headers(
    headers: dict[str, str],
    expected_seconds: float | None,
    expected_clamped: int | None,
) -> None:
    parsed = parse_retry_after_headers(headers)
    assert parsed == expected_seconds
    assert clamp_retry_after_seconds(parsed) == expected_clamped
