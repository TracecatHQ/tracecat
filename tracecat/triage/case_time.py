"""When the event behind a case happened."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

# OCSF ``time`` first, then the names other alert sources commonly use.
_EVENT_TIME_KEYS: Final = (
    "time",
    "time_dt",
    "event_time",
    "timestamp",
    "@timestamp",
    "start_time",
)
_MIN_EPOCH_SECONDS: Final = 946684800  # 2000-01-01, below this is not a timestamp
_EPOCH_MILLIS_FLOOR: Final = 100_000_000_000


def _parse_time(value: object) -> datetime | None:
    match value:
        case bool():
            return None
        case int() | float():
            seconds = value / 1000 if value >= _EPOCH_MILLIS_FLOOR else float(value)
            if seconds < _MIN_EPOCH_SECONDS:
                return None
            try:
                return datetime.fromtimestamp(seconds, UTC)
            except (OverflowError, OSError, ValueError):
                return None
        case str() if value.strip():
            text = value.strip()
            if text.isdigit():
                return _parse_time(int(text))
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        case _:
            return None


def case_event_time(
    payload: Mapping[str, Any] | None, created_at: datetime
) -> datetime:
    """Return the event time in a case payload, else the case's creation time.

    Only top-level payload keys are read. An event time later than the case's
    creation is ignored: the case cannot predate its own event.
    """
    for key in _EVENT_TIME_KEYS:
        if payload and (parsed := _parse_time(payload.get(key))) is not None:
            return min(parsed, created_at)
    return created_at
