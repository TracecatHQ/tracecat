"""Types for the case event change line backfill."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from tracecat.cases.enums import CaseEventType


class CaseEventChangeBackfillSkipReason(StrEnum):
    """Why a scanned event got no change lines."""

    CASE_CREATED_WITHOUT_SNAPSHOT = "case_created_without_snapshot"
    """A ``case_created`` event from before snapshots were stored."""
    VALUES_NOT_STORED = "values_not_stored"
    """A payload or description event: its values were never stored on it."""
    NO_CHANGES = "no_changes"
    """Any other event whose stored data records no change, e.g. no diffs."""


@dataclass(frozen=True, slots=True)
class CaseEventChangeBackfillReport:
    """Totals for one backfill run, so far or at the end.

    Also the activity's heartbeat details, so a retried attempt resumes after
    ``last_surrogate_id`` and keeps adding to these totals. After a retry the
    totals can be approximate: a batch that committed after the last
    heartbeat drops out of them for the events it wrote lines for, which the
    scan doesn't read again, and counts twice for the events it skipped,
    which it does. The lines themselves stay correct, and resuming is
    idempotent.
    """

    last_surrogate_id: int = 0
    """The last event scanned; the next batch starts after it."""
    batches_processed: int = 0
    events_scanned: int = 0
    """Events without lines, of the types the backfill writes lines for."""
    events_backfilled: int = 0
    lines_written: int = 0
    parse_failure_types: Mapping[CaseEventType, int] = field(default_factory=dict)
    """Events whose stored data the event schema no longer accepts, by event
    type. The move leaves anchors on fields these types write lines for as
    event anchors, as their unparsed events have no change lines."""
    skipped: Mapping[CaseEventChangeBackfillSkipReason, int] = field(
        default_factory=dict
    )

    @property
    def parse_failures(self) -> int:
        """Events whose stored data the event schema no longer accepts.

        Derived, so not serialized. Reports from before it was derived also
        hold it as a field; decoding ignores it there.
        """
        return sum(self.parse_failure_types.values())
