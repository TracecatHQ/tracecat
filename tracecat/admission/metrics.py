"""OpenTelemetry instruments for per-organization concurrency admission.

Labels stay low-cardinality: the resource, the outcome and a fixed reason,
never organization, run or lease identifiers. Not for workflow code: durable
waits are timed in the run and logged there.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from opentelemetry import metrics
from opentelemetry.metrics import Counter, Histogram, Meter

from tracecat.admission.types import ConcurrencyResource

# Live waits are a few seconds; the top buckets catch longer settings.
_WAIT_BUCKETS_SECONDS: Final = (0.1, 0.25, 0.5, 1, 2, 3, 5, 10, 15, 30, 60, 120)


class AdmissionOutcome(StrEnum):
    """How one gate call ended."""

    ADMITTED = "admitted"
    BUSY = "busy"
    DEFERRED = "deferred"
    FAIL_OPEN = "fail_open"


class WaitOutcome(StrEnum):
    """How an in-process capacity wait ended."""

    ADMITTED = "admitted"
    GAVE_UP = "gave_up"


@dataclass(frozen=True, slots=True)
class _Instruments:
    outcomes: Counter
    wait_seconds: Histogram

    @classmethod
    def create(cls, meter: Meter) -> _Instruments:
        return cls(
            outcomes=meter.create_counter(
                "admission.outcomes",
                description=(
                    "Admission gate calls by resource and outcome: admitted, "
                    "busy (at the limit), deferred or fail_open, with a reason "
                    "for the last two."
                ),
            ),
            wait_seconds=meter.create_histogram(
                "admission.wait_seconds",
                unit="s",
                description=(
                    "How long an in-process capacity wait (agent tool calls) "
                    "lasted before it was admitted or gave up."
                ),
                explicit_bucket_boundaries_advisory=_WAIT_BUCKETS_SECONDS,
            ),
        )


_instruments = _Instruments.create(metrics.get_meter("tracecat.admission"))


def record_outcome(
    resource: ConcurrencyResource,
    outcome: AdmissionOutcome,
    *,
    reason: str | None = None,
) -> None:
    """Count one gate call's outcome.

    Args:
        resource: Resource the call was for.
        outcome: How the call ended.
        reason: A fixed reason, for ``DEFERRED`` and ``FAIL_OPEN`` only.
    """
    attributes = {"resource": resource.value, "outcome": outcome.value}
    if reason is not None:
        attributes["reason"] = reason
    _instruments.outcomes.add(1, attributes)


def record_wait(
    resource: ConcurrencyResource, outcome: WaitOutcome, seconds: float
) -> None:
    """Record how long an in-process capacity wait lasted."""
    _instruments.wait_seconds.record(
        max(seconds, 0.0), {"resource": resource.value, "outcome": outcome.value}
    )
