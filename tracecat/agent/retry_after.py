"""Shared parsing and clamping for provider Retry-After headers."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

MAX_RETRY_AFTER_SECONDS = 300


def _positive_finite_float(value: object) -> float | None:
    if not isinstance(value, str):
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


def _future_http_date_seconds(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        target = parsedate_to_datetime(stripped)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    seconds = (target - datetime.now(UTC)).total_seconds()
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def parse_retry_after_ms(value: object) -> float | None:
    """Strictly positive ``retry-after-ms`` converted to seconds; else None."""
    millis = _positive_finite_float(value)
    return millis / 1000.0 if millis is not None else None


def parse_retry_after(value: object) -> float | None:
    """Strictly positive ``Retry-After`` seconds from a number or future HTTP-date."""
    if (seconds := _positive_finite_float(value)) is not None:
        return seconds
    return _future_http_date_seconds(value)


def parse_retry_after_headers(headers: Mapping[str, str]) -> float | None:
    """Parse ``retry-after-ms`` or ``retry-after`` from response headers."""
    if (seconds := parse_retry_after_ms(headers.get("retry-after-ms"))) is not None:
        return seconds
    return parse_retry_after(headers.get("retry-after"))


def clamp_retry_after_seconds(seconds: float | None) -> int | None:
    """Clamp a positive delay to whole seconds in ``[1, MAX_RETRY_AFTER_SECONDS]``."""
    if seconds is None or not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(math.ceil(seconds), MAX_RETRY_AFTER_SECONDS)
