"""Internal types for case triage."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from tracecat.cases.enums import CaseSeverity, CaseVerdict
from tracecat.triage.enums import TriageClass, TriageEvalOutcome, TriageStatus


@dataclass(frozen=True, slots=True)
class TriageEvalFilters:
    """Filters for the evals list. An empty field matches every case."""

    search: str | None = None
    """Matches the case title, or the case number of a short ID."""
    triage_verdict: tuple[CaseVerdict, ...] = ()
    final_verdict: tuple[CaseVerdict, ...] = ()
    outcome: tuple[TriageEvalOutcome, ...] = ()
    severity: tuple[CaseSeverity, ...] = ()
    status: tuple[TriageStatus, ...] = ()
    auto_closed: bool | None = None
    needs_review: bool | None = None
    """Whether the saved triage verdict is ``suspicious`` or ``unknown``."""


@dataclass(frozen=True, slots=True)
class PastToolCall:
    """A tool call a past case's hypothesis cited, without its raw result."""

    tool_name: str
    stance: str
    input_label: str | None
    input_value: str | None
    result_summary: str


@dataclass(frozen=True, slots=True)
class PastHypothesis:
    title: str
    kind: str
    status: str
    explanation: str
    mitre_tactic: str | None
    mitre_technique: str | None
    tool_calls: tuple[PastToolCall, ...]


@dataclass(frozen=True, slots=True)
class PastEntity:
    type: str
    value: str
    role: str | None


@dataclass(frozen=True, slots=True)
class PastCase:
    """A triaged case in the same workspace, offered to the agent as a lead."""

    case_id: uuid.UUID
    short_id: str
    title: str
    triage_verdict: CaseVerdict
    """The case verdict triage saved."""
    triage_class: TriageClass | None
    """The agent's own pick; None on a case triaged before picks were kept."""
    p_malicious_bps: int | None
    summary: str | None
    triaged_at: datetime | None
    analyst_reviewed: bool
    """Whether a person set the case's verdict after triage gave its own."""
    analyst_verdict: CaseVerdict | None
    """The analyst's verdict when reviewed; it replaces the triage verdict."""
    analyst_overrode_verdict: bool
    matched_terms: tuple[str, ...]
    hypotheses: tuple[PastHypothesis, ...]
    entities: tuple[PastEntity, ...] = ()
