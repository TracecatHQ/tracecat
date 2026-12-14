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


def parse_retry_after_headers(headers: Mapping[str, str]) -> float | None:
    """Parse ``retry-after-ms`` then ``retry-after`` case-insensitively."""
    lowered: dict[str, str] = {}
    for key, value in headers.items():
        lowered.setdefault(key.lower(), value)
    if (millis := _positive_finite_float(lowered.get("retry-after-ms"))) is not None:
        return millis / 1000.0
    return _positive_finite_float(lowered.get("retry-after"))


def clamp_retry_after_seconds(seconds: float | None) -> int | None:
    """Clamp a positive delay to whole seconds in ``[1, MAX_RETRY_AFTER_SECONDS]``."""
    if seconds is None:
        return None
    return min(math.ceil(seconds), MAX_RETRY_AFTER_SECONDS)
