"""Domain types for the event queue database layer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict


class SegmentSliceMetadata(TypedDict):
    """Per-shard slice range stored in ``event_segment.slices``."""

    shard: int
    offset: int
    length: int
    event_count: int


@dataclass(frozen=True, slots=True)
class EventQueueDbReadiness:
    """Verified readiness state of the event queue database."""

    revision: str
