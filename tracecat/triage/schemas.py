"""API schemas for agentic case triage.

This file is the contract shared by the engine, the agent tools, the REST
routes and the frontend. Probabilities are integer basis points (0-10000).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import Field, StringConstraints

from tracecat.cases.enums import CaseSeverity, CaseStatus, CaseVerdict
from tracecat.core.schemas import Schema
from tracecat.pagination import Page
from tracecat.triage.constants import (
    MAX_EVIDENCE_REASONING_CHARS,
    MAX_FACT_STATEMENT_CHARS,
    MAX_INTENT_EXPECTATION_CHARS,
    MAX_QUERY_TITLE_CHARS,
    MITRE_TECHNIQUE_PATTERN,
)
from tracecat.triage.enums import (
    CitationType,
    CoverageGap,
    EvidenceDirection,
    EvidenceLevel,
    EvidenceStance,
    HypothesisCardSource,
    HypothesisKind,
    HypothesisSource,
    HypothesisStatus,
    IntentOutcome,
    IntentStatus,
    MitreTactic,
    TriageStatus,
    TriageTrigger,
)

type Bps = Annotated[int, Field(ge=0, le=10_000)]
type MitreTechnique = Annotated[str, StringConstraints(pattern=MITRE_TECHNIQUE_PATTERN)]


# === Settings ===


class AutoCloseRule(Schema):
    """Close the case when the engine verdict matches at this confidence or higher."""

    verdict: CaseVerdict
    min_confidence_bps: Bps


class CaseTriageSettingsRead(Schema):
    agent_preset_id: uuid.UUID | None = Field(default=None)
    require_payload: bool = Field(default=False)
    retriage_on_payload_change: bool = Field(default=True)
    severity_priors_bps: dict[CaseSeverity, Bps]
    """Effective priors: defaults merged with the workspace's overrides."""
    auto_close_rules: list[AutoCloseRule] = Field(default_factory=list)


class CaseTriageSettingsUpdate(Schema):
    agent_preset_id: uuid.UUID | None = Field(default=None)
    require_payload: bool | None = Field(default=None)
    retriage_on_payload_change: bool | None = Field(default=None)
    severity_priors_bps: dict[CaseSeverity, Bps] | None = Field(default=None)
    auto_close_rules: list[AutoCloseRule] | None = Field(default=None)


# === Intents, facts, evidence and hypotheses ===


class Citation(Schema):
    type: CitationType
    ref: str = Field(min_length=1, max_length=2000)


class IntentCreate(Schema):
    """What a check is for, stated before it runs."""

    question: str = Field(min_length=1, max_length=MAX_QUERY_TITLE_CHARS)
    hypothesis_id: uuid.UUID | None = Field(default=None)
    supports_if: str = Field(default="", max_length=MAX_INTENT_EXPECTATION_CHARS)
    refutes_if: str = Field(default="", max_length=MAX_INTENT_EXPECTATION_CHARS)


class IntentRead(Schema):
    id: uuid.UUID
    hypothesis_id: uuid.UUID | None
    """The hypothesis the check tests; null for an exploratory check."""
    question: str
    supports_if: str
    """The result that would support the hypothesis, stated before the check ran."""
    refutes_if: str
    """The result that would refute the hypothesis, stated before the check ran."""
    status: IntentStatus
    row_count: int | None = Field(default=None)
    """How many records the check's query returned; null until it completes."""
    outcome: IntentOutcome | None = Field(default=None)
    """``not_found`` when the completed query returned no records. That shows
    the hypothesis was checked, but it is not a fact: it cannot be cited and
    never moves the case score."""
    created_at: datetime


class UntestedHypothesisRead(Schema):
    """A malicious hypothesis that still blocks a benign verdict."""

    hypothesis_id: uuid.UUID
    title: str
    reason: CoverageGap


class FactCreate(Schema):
    statement: str = Field(min_length=1, max_length=MAX_FACT_STATEMENT_CHARS)
    """One neutral line saying what the cited record shows."""
    citation: Citation


class EvidenceCreate(Schema):
    hypothesis_id: uuid.UUID
    stance: EvidenceStance
    level: EvidenceLevel = Field(default=EvidenceLevel.INFORMATIONAL)
    """How strongly the fact bears on the hypothesis; unused for a neutral stance."""
    reasoning: str = Field(default="", max_length=MAX_EVIDENCE_REASONING_CHARS)


class FactRead(Schema):
    """One cited record of the case. It carries no direction, level or tactic."""

    id: uuid.UUID
    intent_id: uuid.UUID | None
    """The check whose result the fact came from; null for case data."""
    statement: str
    citation: Citation
    cited: bool
    """False once the cited evidence is gone; such a fact is not scored."""
    counted: bool = Field(default=False)
    """Whether one of the fact's evidence moved the case score."""
    query_id: uuid.UUID | None = Field(default=None)
    """The stored query a ``query_result`` citation points into."""
    query_row_index: int | None = Field(default=None)
    """Index of the cited row in that query's ``rows``."""
    created_at: datetime


class EvidenceRead(Schema):
    """How one fact bears on one hypothesis."""

    id: uuid.UUID
    fact_id: uuid.UUID
    hypothesis_id: uuid.UUID
    stance: EvidenceStance
    level: EvidenceLevel
    reasoning: str
    counted: bool = Field(default=False)
    """Whether this is the evidence row through which its fact moved the case
    score. A fact counts once, so its other evidence rows are not counted;
    refuting and neutral evidence never is."""
    counted_direction: EvidenceDirection | None = Field(default=None)
    """Which way a counted evidence row moved the score."""
    fact: FactRead
    created_at: datetime
    updated_at: datetime


class TriageQueryRead(Schema):
    """One telemetry query the agent ran, with its capped result.

    ``rows`` is untrusted telemetry: render it as data only.
    """

    id: uuid.UUID
    hypothesis_id: uuid.UUID | None
    intent_id: uuid.UUID | None = Field(default=None)
    """The intent stated before the query ran."""
    title: str
    sql: str
    columns: list[str]
    rows: list[list[Any]]
    """Each row is a list of cells in ``columns`` order."""
    row_count: int
    """Rows the query returned, which can exceed ``len(rows)``."""
    truncated: bool
    error: str | None
    duration_ms: int
    created_at: datetime
    cited_row_indexes: list[int] = Field(default_factory=list)
    """Indexes into ``rows`` that a fact cites, ascending."""


class HypothesisCreate(Schema):
    """Body for an analyst-written hypothesis. Creating one re-runs triage."""

    title: str = Field(min_length=1, max_length=255)
    statement: str = Field(default="", max_length=5000)
    kind: HypothesisKind
    parent_id: uuid.UUID | None = Field(default=None)
    card_id: uuid.UUID | None = Field(default=None)
    mitre_tactic: MitreTactic | None = Field(default=None)
    mitre_technique: MitreTechnique | None = Field(default=None)


class HypothesisRead(Schema):
    id: uuid.UUID
    case_id: uuid.UUID
    parent_id: uuid.UUID | None
    card_id: uuid.UUID | None
    depth: int
    title: str
    statement: str
    kind: HypothesisKind
    status: HypothesisStatus
    source: HypothesisSource
    mitre_tactic: MitreTactic | None
    mitre_technique: str | None
    entities: list[str]
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    evidence: list[EvidenceRead] = Field(default_factory=list)
    """Facts weighed against this hypothesis, oldest first."""
    queries: list[TriageQueryRead] = Field(default_factory=list)
    """Queries the agent ran to test this hypothesis, oldest first."""


class HypothesisCreateRead(HypothesisRead):
    """A newly created hypothesis."""

    triage_queued: bool
    """Whether creating it queued a triage run; false when the workspace has
    no triage agent preset or no run was requested."""


class CaseTriageRead(Schema):
    case_id: uuid.UUID
    status: TriageStatus
    trigger: TriageTrigger
    run_count: int
    agent_preset_id: uuid.UUID | None
    agent_session_id: uuid.UUID | None
    prior_bps: Bps | None
    posterior_bps: Bps | None
    confidence_bps: Bps | None
    engine_verdict: CaseVerdict | None
    engine_version: str | None
    auto_closed: bool
    error: str | None
    started_at: datetime | None
    completed_at: datetime | None
    time_to_verdict_seconds: int | None = Field(
        default=None,
        description="Seconds from the start of the first run to the first score.",
    )
    hypotheses: list[HypothesisRead] = Field(default_factory=list)
    queries: list[TriageQueryRead] = Field(default_factory=list)
    """Queries the agent ran that are not attached to a hypothesis, oldest first."""
    facts: list[FactRead] = Field(default_factory=list)
    """Every fact recorded on the case, oldest first, weighed or not."""
    intents: list[IntentRead] = Field(default_factory=list)
    """Every check the agent stated before running it, oldest first."""
    untested_malicious: list[UntestedHypothesisRead] = Field(default_factory=list)
    """Malicious hypotheses not yet tested. While there is one the verdict is
    never benign."""


class PastHypothesisRead(Schema):
    """A hypothesis from another case, returned as a lead, never as evidence."""

    hypothesis: HypothesisRead
    case_id: uuid.UUID
    case_short_id: str
    case_summary: str
    case_status: CaseStatus
    case_verdict: CaseVerdict | None
    analyst_overrode_verdict: bool
    matched_entities: list[str]


# === Known hypothesis cards ===


class HypothesisCardCreate(Schema):
    slug: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    title: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=5000)
    kind: HypothesisKind = Field(default=HypothesisKind.MALICIOUS)
    mitre_tactic: MitreTactic | None = Field(default=None)
    mitre_technique: MitreTechnique | None = Field(default=None)
    log_source: str | None = Field(default=None, max_length=255)
    false_positives: list[str] = Field(default_factory=list)
    level: EvidenceLevel = Field(default=EvidenceLevel.MEDIUM)
    enabled: bool = Field(default=True)
    reference: str | None = Field(default=None)


class HypothesisCardUpdate(Schema):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    kind: HypothesisKind | None = Field(default=None)
    mitre_tactic: MitreTactic | None = Field(default=None)
    mitre_technique: MitreTechnique | None = Field(default=None)
    log_source: str | None = Field(default=None, max_length=255)
    false_positives: list[str] | None = Field(default=None)
    level: EvidenceLevel | None = Field(default=None)
    enabled: bool | None = Field(default=None)
    reference: str | None = Field(default=None)


class HypothesisCardRead(HypothesisCardCreate):
    id: uuid.UUID
    source: HypothesisCardSource
    created_at: datetime
    updated_at: datetime


class HypothesisCardPage(Page[HypothesisCardRead]):
    """A page of cards with the number of cards matching the filters."""

    total: int = Field(default=0)


class MitreTacticRead(Schema):
    key: MitreTactic
    id: str
    """ATT&CK tactic ID, such as ``TA0002``."""
    name: str


class MitreTechniqueRead(Schema):
    id: str
    """Parent technique ID, such as ``T1059``."""
    name: str
    tactics: list[MitreTactic]


class MitreCatalogRead(Schema):
    """The bundled MITRE ATT&CK Enterprise tactics and parent techniques."""

    version: str
    tactics: list[MitreTacticRead]
    techniques: list[MitreTechniqueRead]


# === Funnel and evals ===


class TriageFunnelRead(Schema):
    """Cases created in one time range at each triage stage.

    Every stage is a subset of the one before it.
    """

    cases: int
    """Every case created in the range."""
    triaged: int
    """Cases the engine has scored."""
    verdict_by_agent: int
    """Triaged cases the engine decided: benign or true positive."""
    auto_closed: int
    """Decided cases an auto-close rule closed."""
    verdict_upheld: int
    """Auto-closed cases whose verdict no analyst has overridden."""


class TriageEvalTotals(Schema):
    """Agent verdict against the analyst's final verdict over one period.

    Ratios are basis points and null when their denominator is zero. An
    engine verdict nobody overrode counts as analyst-confirmed only once the
    case is closed.
    """

    triaged: int
    reviewed: int
    overridden: int
    agent_verdict: int
    """Triaged cases the engine decided: benign or true positive."""
    agent_verdict_upheld: int
    agent_verdict_overridden: int
    no_agent_verdict: int
    """Triaged cases the engine left unknown or suspicious."""
    accuracy_bps: Bps | None
    precision_bps: Bps | None
    recall_bps: Bps | None
    escalated: int
    """Reviewed cases the engine called true positive or suspicious."""
    escalated_malicious: int
    """Escalated cases whose final verdict is true positive."""
    escalated_benign: int
    """Escalated cases whose final verdict is benign."""
    escalation_recall_bps: Bps | None
    """``escalated_malicious`` over reviewed cases finally true positive."""
    escalation_precision_bps: Bps | None
    """``escalated_malicious`` over ``escalated``."""
    escalated_benign_bps: Bps | None
    """``escalated_benign`` over reviewed cases finally benign."""
    override_rate_bps: Bps | None
    auto_close_rate_bps: Bps | None
    mean_confidence_bps: Bps | None
    agent_verdict_rate_bps: Bps | None
    """``agent_verdict`` over ``triaged``."""
    agent_verdict_override_rate_bps: Bps | None
    """``agent_verdict_overridden`` over ``agent_verdict``."""
    median_time_to_verdict_seconds: int | None
    """Median seconds from the start of the first agent run to the first score."""


class TriageEvalBucket(TriageEvalTotals):
    """The totals of the cases created on one UTC day."""

    day: date


class TriageEvalMetricsRead(TriageEvalTotals):
    """Totals for the requested range, the range before it, and each day."""

    previous: TriageEvalTotals | None
    """The range of equal length that ends where this one starts; null without a start."""
    series: list[TriageEvalBucket]
    """One bucket per UTC day with a triaged case, oldest first."""


class TriageEvalRowRead(Schema):
    case_id: uuid.UUID
    case_short_id: str
    case_summary: str
    severity: CaseSeverity
    case_status: CaseStatus
    triage_status: TriageStatus
    triage_error: str | None
    """Why the last run failed, shortened; null unless it failed."""
    engine_verdict: CaseVerdict | None
    confidence_bps: Bps | None
    final_verdict: CaseVerdict | None
    overridden: bool
    overridden_by: uuid.UUID | None
    overridden_at: datetime | None
    auto_closed: bool
    hypothesis_count: int
    fact_count: int
    completed_at: datetime | None
    time_to_verdict_seconds: int | None


class TriageEvalPage(Page[TriageEvalRowRead]):
    """A page of scored or failed cases with the number matching the filters."""

    total: int = Field(default=0)
