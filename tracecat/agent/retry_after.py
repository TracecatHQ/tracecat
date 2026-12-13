"""Shared parsing and clamping for numeric provider Retry-After headers."""

from __future__ import annotations

import math
from collections.abc import Mapping

MAX_RETRY_AFTER_SECONDS = 300


def _positive_finite_float(value: str | None) -> float | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        parsed = float(stripped)
    except ValueError:
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def parse_retry_after_ms(value: str | None) -> float | None:
    """Strictly positive ``retry-after-ms`` converted to seconds; else None."""
    millis = _positive_finite_float(value)
    return millis / 1000.0 if millis is not None else None


def parse_retry_after(value: str | None) -> float | None:
    """Strictly positive numeric ``Retry-After`` seconds; never dates or text."""
    return _positive_finite_float(value)


def parse_retry_after_headers(headers: Mapping[str, str]) -> float | None:
    """Parse ``retry-after-ms`` then ``retry-after`` case-insensitively."""
    retry_after_ms: str | None = None
    retry_after: str | None = None
    for key, value in headers.items():
        lowered = key.lower()
        if lowered == "retry-after-ms" and retry_after_ms is None:
            retry_after_ms = value
        elif lowered == "retry-after" and retry_after is None:
            retry_after = value
    if (seconds := parse_retry_after_ms(retry_after_ms)) is not None:
        return seconds
    return parse_retry_after(retry_after)


def clamp_retry_after_seconds(seconds: float | None) -> int | None:
    """Clamp a positive delay to whole seconds in ``[1, MAX_RETRY_AFTER_SECONDS]``."""
    if seconds is None:
        return None
    return min(math.ceil(seconds), MAX_RETRY_AFTER_SECONDS)
