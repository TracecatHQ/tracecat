"""Internal types for case triage."""

from __future__ import annotations

from dataclasses import dataclass

from tracecat.cases.enums import CaseSeverity, CaseVerdict
from tracecat.triage.enums import TriageEvalOutcome, TriageStatus


@dataclass(frozen=True, slots=True)
class TriageEvalFilters:
    """Filters for the evals list. An empty field matches every case."""

    search: str | None = None
    """Matches the case title, or the case number of a short ID."""
    engine_verdict: tuple[CaseVerdict, ...] = ()
    final_verdict: tuple[CaseVerdict, ...] = ()
    outcome: tuple[TriageEvalOutcome, ...] = ()
    severity: tuple[CaseSeverity, ...] = ()
    status: tuple[TriageStatus, ...] = ()
    auto_closed: bool | None = None
