"""API schemas for agentic case triage.

This file is the contract shared by the agent run, the REST routes and the
frontend. Probabilities are integer basis points (0-10000).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import AfterValidator, Field, StringConstraints
from pydantic_core import PydanticCustomError

from tracecat.cases.enums import CaseSeverity, CaseStatus, CaseVerdict
from tracecat.core.schemas import Schema
from tracecat.pagination import Page
from tracecat.triage.constants import (
    BPS_SCALE,
    DEFAULT_MIN_CONFIDENCE_BPS,
    DEFAULT_NEEDS_REVIEW_VERDICTS,
    HYPOTHESIS_CARD_SLUG_PATTERN,
    MAX_HYPOTHESIS_CARD_ENTITIES,
    MAX_HYPOTHESIS_CARD_ENTITY_CHARS,
    MAX_HYPOTHESIS_CARD_FALSE_POSITIVE_CHARS,
    MAX_HYPOTHESIS_CARD_FALSE_POSITIVES,
    MAX_HYPOTHESIS_CARD_GUIDANCE_CHARS,
    MIN_CONFIDENCE_CUTOFF_BPS,
    MITRE_TECHNIQUE_PATTERN,
)
from tracecat.triage.enums import (
    CaseWriteField,
    CaseWriteSkipReason,
    EntityRole,
    EntitySource,
    EntityType,
    HypothesisCardLevel,
    HypothesisCardSource,
    HypothesisKind,
    HypothesisSource,
    HypothesisStatus,
    MitreTactic,
    ToolCallKind,
    ToolCallPart,
    ToolCallStance,
    ToolCallStatus,
    ToolInputSource,
    ToolResultKind,
    TriageClass,
    TriageStatus,
    TriageTrigger,
)
from tracecat.triage.prompt_template import (
    DEFAULT_PROMPT_TEMPLATE,
    MAX_PROMPT_TEMPLATE_CHARS,
    PROMPT_EXPRESSION_DESCRIPTIONS,
    UNTRUSTED_PROMPT_EXPRESSIONS,
)

type Bps = Annotated[int, Field(ge=0, le=10_000)]
type MitreTechnique = Annotated[str, StringConstraints(pattern=MITRE_TECHNIQUE_PATTERN)]
type HypothesisCardSlug = Annotated[
    str, StringConstraints(pattern=HYPOTHESIS_CARD_SLUG_PATTERN)
]
type FalsePositiveItem = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=MAX_HYPOTHESIS_CARD_FALSE_POSITIVE_CHARS,
    ),
]


# === Settings ===


def percent(bps: int) -> str:
    """Basis points as the percentage a user sees: 9900 is ``99%``."""
    return f"{bps / 100:g}%"


def _confidence_in(low: int) -> AfterValidator:
    """Refuse a confidence outside ``low``..100%, worded as users see it."""

    def check(value: int) -> int:
        if low <= value <= BPS_SCALE:
            return value
        raise PydanticCustomError(
            "confidence_out_of_range",
            "Confidence must be between {low} and {high}, got {value}",
            {
                "low": percent(low),
                "high": percent(BPS_SCALE),
                "value": percent(value),
            },
        )

    return AfterValidator(check)


type CutoffBps = Annotated[
    int,
    _confidence_in(MIN_CONFIDENCE_CUTOFF_BPS),
    Field(
        json_schema_extra={"minimum": MIN_CONFIDENCE_CUTOFF_BPS, "maximum": BPS_SCALE}
    ),
]
"""A confidence cut-off: 5000 (a coin flip) to 10000."""
type RuleConfidenceBps = Annotated[
    int,
    _confidence_in(0),
    Field(json_schema_extra={"minimum": 0, "maximum": BPS_SCALE}),
]


class AutoCloseRule(Schema):
    """Close the case when the triage verdict matches at this confidence or higher."""

    verdict: CaseVerdict
    min_confidence_bps: RuleConfidenceBps


class PromptExpressionRead(Schema):
    # No field descriptions on the settings models: the MCP tools list has a
    # size budget, and the tool descriptions explain these.
    # As written in a template: `${{ case.title }}`.
    expression: str
    # A `PromptExpression` value; a plain string keeps the names out of the
    # MCP tool schemas.
    name: str
    description: str
    # Whether the value is rendered inside an untrusted-data block.
    untrusted: bool


def prompt_expressions() -> list[PromptExpressionRead]:
    return [
        PromptExpressionRead(
            expression=f"${{{{ {name.value} }}}}",
            name=name.value,
            description=description,
            untrusted=name in UNTRUSTED_PROMPT_EXPRESSIONS,
        )
        for name, description in PROMPT_EXPRESSION_DESCRIPTIONS.items()
    ]


class CaseTriageSettingsRead(Schema):
    agent_preset_id: uuid.UUID | None = Field(default=None)
    require_payload: bool = Field(default=False)
    retriage_on_payload_change: bool = Field(default=True)
    search_past_cases: bool = Field(
        default=True,
        description="Whether the agent may search past triaged cases for leads.",
    )
    search_hypothesis_cards: bool = Field(
        default=True,
        description="Whether the agent may search hypothesis cards for guidance.",
    )
    auto_close_rules: list[AutoCloseRule] = Field(default_factory=list)
    # Null while `default_prompt_template` is in use.
    prompt_template: str | None = Field(default=None)
    # Cut-offs that turn the agent's pick into the saved case verdict.
    malicious_min_confidence_bps: CutoffBps = Field(default=DEFAULT_MIN_CONFIDENCE_BPS)
    benign_min_confidence_bps: CutoffBps = Field(default=DEFAULT_MIN_CONFIDENCE_BPS)
    # Saved verdicts an analyst must look at; no rule auto-closes them.
    needs_review_verdicts: list[CaseVerdict] = Field(
        default_factory=lambda: list(DEFAULT_NEEDS_REVIEW_VERDICTS)
    )
    # A factory keeps the template's text out of the JSON schema.
    default_prompt_template: str = Field(
        default_factory=lambda: DEFAULT_PROMPT_TEMPLATE
    )
    # Every expression a template may use.
    prompt_expressions: list[PromptExpressionRead] = Field(
        default_factory=prompt_expressions
    )


class CaseTriageSettingsUpdate(Schema):
    agent_preset_id: uuid.UUID | None = Field(default=None)
    require_payload: bool | None = Field(default=None)
    retriage_on_payload_change: bool | None = Field(default=None)
    search_past_cases: bool | None = Field(default=None)
    search_hypothesis_cards: bool | None = Field(default=None)
    auto_close_rules: list[AutoCloseRule] | None = Field(default=None)
    prompt_template: str | None = Field(
        default=None,
        max_length=MAX_PROMPT_TEMPLATE_CHARS,
    )
    malicious_min_confidence_bps: CutoffBps | None = Field(default=None)
    benign_min_confidence_bps: CutoffBps | None = Field(default=None)
    needs_review_verdicts: list[CaseVerdict] | None = Field(default=None)


# === Tool calls ===


class ToolInputRead(Schema):
    # No class docstrings on the models nested in a triage read: each is
    # repeated in the MCP tool's schema, which has a size budget.
    # The one argument of a tool call shown as its query or input.

    path: str
    """Where the value sits in the call's stored arguments, such as ``$.sql``."""
    label: str
    """Short name of the input, such as ``SQL``, ``KQL``, ``SPL`` or ``IOC``."""
    value: str
    """The stored value at ``path``: text as it was sent, anything else as JSON."""
    truncated: bool
    source: ToolInputSource
    """``model`` when the agent named the argument, ``fallback`` when a rule did."""


class ToolCallRead(Schema):
    # One tool call of a triage run, without its raw arguments and result.

    id: uuid.UUID
    agent_session_id: uuid.UUID
    """The run the call belongs to."""
    seq: int
    """Order of the call within its run, from 1."""
    ref: str
    """The short id the agent cites the call by, ``c`` plus ``seq``."""
    tool_name: str
    """Canonical name: ``tools.x.y``, ``core.x``, ``internal.x.y`` or
    ``mcp__server__tool``."""
    tool_kind: ToolCallKind
    display_name: str
    """The registry title of the action, else the name made readable."""
    integration: str | None
    """The registry display group, the MCP server, or ``Tracecat``."""
    status: ToolCallStatus
    error: str | None
    started_at: datetime
    completed_at: datetime | None
    duration_ms: int | None
    subagent_type: str | None = Field(default=None)
    """Set when a subagent made the call; null for the run's own calls."""
    parent_ref: str | None = Field(default=None)
    """Id of the ``Agent`` call that started that subagent, once known."""
    input: ToolInputRead | None
    """The argument picked by rule as the call's input; null when it has none."""
    arguments_truncated: bool
    result_kind: ToolResultKind
    result_preview: str | None
    """One rule-made line about the result: a row count, the start of the
    text, or the error. Null while the call is running."""
    result_size: int | None
    """Rows of a table result, else characters of the result as returned."""
    result_columns: list[str] = Field(default_factory=list)
    """Column names of a ``table`` result; empty for every other kind."""
    result_truncated: bool
    cited: bool
    """Whether a hypothesis of the case cites the call."""
    citable: bool
    """False for housekeeping calls, which are stored but never evidence."""


class ToolCallDetailRead(ToolCallRead):
    """A tool call with its stored arguments and result, for an audit view."""

    arguments: dict[str, Any]
    """The arguments as sent, cut to the stored size."""
    result: Any | None
    """The result, cut to the stored size: a list of objects for ``table``,
    an object for ``object``, a string for ``text``, null for ``empty``."""


class ToolCallHighlightRead(Schema):
    # A row or field of a tool result the agent marked as what mattered.

    path: str
    """Where the value sits in the stored result, such as ``$[0]`` or
    ``$[2].src_ip``."""
    value: Any | None
    """The stored value at ``path``."""


class HypothesisToolCallRead(Schema):
    # A tool call cited for or against a hypothesis, ready to show as a card.

    tool_call: ToolCallRead
    stance: ToolCallStance
    question: str
    """What the call was run to find out, in the agent's words. Written with
    the final answer, after the call ran: a rationale in hindsight, not a
    plan made beforehand. Empty when the agent gave none."""
    input: ToolInputRead | None
    """The argument the agent named as the query or input, with its stored
    value; the rule-picked one when the agent named none."""
    result_summary: str
    """The agent's one or two lines on what the result showed; the rule-made
    preview when it gave none."""
    highlights: list[ToolCallHighlightRead] = Field(default_factory=list)


# === Hypotheses ===


class HypothesisCreate(Schema):
    """Body for an analyst-written hypothesis. Creating one re-runs triage."""

    title: str = Field(min_length=1, max_length=255)
    statement: str = Field(default="", max_length=5000)
    kind: HypothesisKind
    mitre_tactic: MitreTactic | None = Field(default=None)
    mitre_technique: MitreTechnique | None = Field(default=None)


class HypothesisRead(Schema):
    id: uuid.UUID
    case_id: uuid.UUID
    agent_session_id: uuid.UUID | None
    """The run that wrote or last answered it; null for an analyst hypothesis
    no run has answered."""
    position: int
    title: str
    statement: str
    """The analyst's own wording; empty for an agent hypothesis."""
    explanation: str
    """The agent's one-line reason for ``status``."""
    kind: HypothesisKind
    status: HypothesisStatus
    source: HypothesisSource
    mitre_tactic: MitreTactic | None
    mitre_technique: str | None
    card_id: uuid.UUID | None = Field(default=None)
    """Optional hypothesis card this hypothesis follows."""
    card_title: str | None = Field(default=None)
    """Title of the linked hypothesis card, when it still exists."""
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    tool_calls: list[HypothesisToolCallRead] = Field(default_factory=list)
    """The tool calls that support or refute it, in the agent's order."""


class HypothesisCreateRead(HypothesisRead):
    """A newly created hypothesis."""

    triage_queued: bool
    """Whether creating it queued a triage run; false when the workspace has
    no triage agent preset."""


class RecommendedActionRead(Schema):
    # A next step the agent suggests. Text only; nothing runs it.

    title: str
    rationale: str


class TriageEntityRead(Schema):
    # A host, user, indicator or similar that the case involves.

    type: EntityType
    value: str
    """The value as stored at the source, not as the agent typed it."""
    role: EntityRole | None
    source: EntitySource
    """``payload`` for the case payload, ``tool_call`` for a stored call."""
    tool_call_id: uuid.UUID | None
    """The call the value was read from; null for a payload entity."""
    part: ToolCallPart | None
    """Whether the value is in the call's ``arguments`` or its ``result``."""
    path: str
    """Where the value sits at the source, such as ``$.device.hostname``."""


class TriageUsageRead(Schema):
    # Model tokens the latest triage run used.

    # Described here rather than in the schema: the MCP tool that returns
    # a triage has a size budget for its schema.
    input_tokens: int
    """Input tokens at the input rate, excluding cache reads and writes."""
    cached_input_tokens: int
    """Input tokens read from the cache."""
    cache_write_tokens: int
    """Input tokens written to the cache."""
    output_tokens: int
    final_answer_output_tokens: int | None = Field(default=None)
    """Output tokens of the run's last model call, the one that gave the
    final answer. Null when the per-call record is gone."""
    llm_calls: int | None = Field(default=None)
    """Model calls of the run still on record."""
    cost_usd: Decimal | None = Field(default=None)


class CaseWriteRead(Schema):
    field: CaseWriteField
    value: str
    """What triage's latest answer gave for the field."""
    # True when the case kept a value a person last set instead of `value`.
    skipped_person_edit: bool
    # Why the field was not written; null when it was, or already held `value`.
    skipped_reason: CaseWriteSkipReason | None = Field(default=None)


class VerdictMappingRead(Schema):
    malicious_min_confidence_bps: int
    benign_min_confidence_bps: int
    needs_review_verdicts: list[CaseVerdict]


class CaseTriageRead(Schema):
    case_id: uuid.UUID
    status: TriageStatus
    trigger: TriageTrigger
    run_count: int
    agent_preset_id: uuid.UUID | None
    agent_session_id: uuid.UUID | None
    """Agent session of the latest run."""
    answer_session_id: uuid.UUID | None
    """Agent session of the run the verdict and hypotheses came from. Differs
    from ``agent_session_id`` while a later run is in flight or has failed."""
    # The case verdict triage saved: ``true_positive``, ``suspicious``,
    # ``benign`` or ``unknown``, from the agent's pick and the workspace's
    # cut-offs when the run ended. Null until a run ends with a valid answer.
    triage_verdict: CaseVerdict | None
    # The agent's own pick: ``malicious`` or ``benign``.
    triage_class: TriageClass | None = Field(default=None)
    # The saved verdict was in the workspace's needs-review set when the
    # run ended: an analyst must look, and no rule auto-closes the case.
    needs_review: bool = Field(default=False)
    # The first person who changed the verdict, or closed or resolved the
    # case, directly after triage's first verdict. Null while none has.
    human_decided_by: uuid.UUID | None = Field(default=None)
    human_decided_at: datetime | None = Field(default=None)
    # The cut-offs and needs-review set the saved verdict was mapped with.
    verdict_mapping: VerdictMappingRead | None = Field(default=None)
    # The case was closed or resolved during the run by something other
    # than a person directly or an auto-close rule.
    closed_outside_auto_close: bool = Field(default=False)
    p_malicious_bps: Bps | None
    confidence_bps: Bps | None
    """Probability the triage verdict is right."""
    summary: str | None
    auto_closed: bool
    case_writes: list[CaseWriteRead] = Field(default_factory=list)
    """The case fields triage's latest answer gave a value for, and whether
    each was written or left as a person set it."""
    reopened: bool = Field(default=False)
    """Triage had closed the case as benign, a later run found it malicious,
    and the case was opened again."""
    verdict_supported: bool = Field(default=False)
    """Whether a cited call that read an outside system backs the verdict: it
    supports a supported hypothesis of the verdict's kind, or refutes a
    refuted hypothesis of the other kind. An answer without one never
    auto-closes a case."""
    injection_signals: list[str] = Field(default_factory=list)
    """Prompt-injection patterns found in the case context or a tool result
    of the run the answer comes from. Any signal stops auto-close."""
    answer_stale: bool = Field(default=False)
    """The latest run failed, so the verdict and hypotheses shown are those
    of an earlier run."""
    uncited_citable_calls: int = Field(default=0)
    """Completed calls of the answer's run that could have been cited as
    evidence and were not."""
    correction_turns: int = Field(default=0)
    """Times the latest run was sent back to correct its final answer: 0 or 1."""
    answer_rejected: bool = Field(default=False)
    """The latest run failed because its final answer was missing or invalid."""
    error: str | None
    started_at: datetime | None
    completed_at: datetime | None
    time_to_verdict_seconds: int | None = Field(default=None)
    """Seconds from the start of the first run to the first verdict."""
    recommended_actions: list[RecommendedActionRead] = Field(default_factory=list)
    """Up to three next steps from the answer the verdict comes from."""
    entities: list[TriageEntityRead] = Field(default_factory=list)
    usage: TriageUsageRead | None = Field(default=None)
    """Tokens of the latest run; null when none were metered."""
    hypotheses: list[HypothesisRead] = Field(default_factory=list)
    tool_calls: list[ToolCallRead] = Field(default_factory=list)
    """Every tool call of the latest run, in order, cited or not."""


# === Hypothesis cards ===


class HypothesisCardCreate(Schema):
    """Body for creating a custom hypothesis card."""

    slug: HypothesisCardSlug
    title: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=5000)
    guidance: str = Field(default="", max_length=MAX_HYPOTHESIS_CARD_GUIDANCE_CHARS)
    """Detection summary or investigation guidance for the triage agent."""
    kind: HypothesisKind = Field(default=HypothesisKind.MALICIOUS)
    mitre_tactic: MitreTactic | None = Field(default=None)
    mitre_technique: MitreTechnique | None = Field(default=None)
    log_source: str | None = Field(default=None, max_length=255)
    false_positives: list[FalsePositiveItem] = Field(
        default_factory=list, max_length=MAX_HYPOTHESIS_CARD_FALSE_POSITIVES
    )
    """Known benign alternatives to consider."""
    entities: list[
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True,
                min_length=1,
                max_length=MAX_HYPOTHESIS_CARD_ENTITY_CHARS,
            ),
        ]
    ] = Field(default_factory=list, max_length=MAX_HYPOTHESIS_CARD_ENTITIES)
    """Entity values (IP/CIDR, hostname, domain, process) that identify this pattern."""
    level: HypothesisCardLevel = Field(default=HypothesisCardLevel.MEDIUM)
    reference: str | None = Field(default=None, max_length=2048)


class HypothesisCardUpdate(Schema):
    """Fields to change on a custom hypothesis card. Built-in cards are read-only."""

    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    guidance: str | None = Field(
        default=None, max_length=MAX_HYPOTHESIS_CARD_GUIDANCE_CHARS
    )
    kind: HypothesisKind | None = Field(default=None)
    mitre_tactic: MitreTactic | None = Field(default=None)
    mitre_technique: MitreTechnique | None = Field(default=None)
    log_source: str | None = Field(default=None, max_length=255)
    false_positives: list[FalsePositiveItem] | None = Field(
        default=None, max_length=MAX_HYPOTHESIS_CARD_FALSE_POSITIVES
    )
    entities: (
        list[
            Annotated[
                str,
                StringConstraints(
                    strip_whitespace=True,
                    min_length=1,
                    max_length=MAX_HYPOTHESIS_CARD_ENTITY_CHARS,
                ),
            ]
        ]
        | None
    ) = Field(default=None, max_length=MAX_HYPOTHESIS_CARD_ENTITIES)
    level: HypothesisCardLevel | None = Field(default=None)
    reference: str | None = Field(default=None, max_length=2048)


class HypothesisCardRead(Schema):
    """One hypothesis card of the workspace."""

    id: uuid.UUID
    slug: str
    title: str
    description: str
    guidance: str = Field(default="")
    kind: HypothesisKind
    mitre_tactic: MitreTactic | None
    mitre_technique: str | None
    log_source: str | None
    false_positives: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    level: HypothesisCardLevel
    source: HypothesisCardSource
    reference: str | None
    created_at: datetime
    updated_at: datetime


class HypothesisCardPage(Page[HypothesisCardRead]):
    """A page of hypothesis cards with the number matching the filters."""

    total: int = Field(default=0)


# === MITRE ATT&CK ===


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
    """Cases triage gave a verdict."""
    verdict_by_agent: int
    """Triaged cases with the agent's malicious-or-benign pick on record."""
    needs_review: int
    """Triaged cases whose saved verdict needed review. Not a subset step:
    these never reach ``auto_closed``."""
    auto_closed: int
    """Decided cases an auto-close rule closed."""
    verdict_upheld: int
    """Auto-closed cases whose verdict no analyst has overridden."""


class TriageEvalTotals(Schema):
    """Agent verdict against the analyst's final verdict over one period."""

    # Ratios are basis points and null when their denominator is zero. A
    # triage verdict nobody overrode counts as analyst-confirmed only once
    # the case is closed. Kept out of the docstring for the MCP size budget.

    triaged: int
    reviewed: int
    overridden: int
    # Accuracy, precision, recall, escalation and Brier score the agent's
    # own pick (`triage_class`), never the saved verdict, so a cut-off does
    # not move them.
    # Triaged cases with the agent's pick on record: malicious or benign.
    agent_verdict: int
    agent_verdict_upheld: int
    agent_verdict_overridden: int
    """Cases an analyst changed to a verdict of the other class than the
    agent's pick: ``true_positive`` and ``suspicious`` are malicious,
    ``benign`` and ``false_positive`` are benign, the rest have no class."""
    agent_verdict_changed: int = Field(default=0)
    """Cases with a pick whose verdict an analyst changed at all, including
    to one of the same class (``suspicious`` confirmed as ``true_positive``)."""
    # Triaged cases without a pick on record; zero in practice.
    no_agent_verdict: int
    accuracy_bps: Bps | None
    precision_bps: Bps | None
    recall_bps: Bps | None
    # Reviewed cases the agent picked as malicious, whatever verdict was saved.
    escalated: int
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
    brier_score_bps: Bps | None
    """Mean squared error of ``p_malicious`` against the final verdict, in
    basis points (0 is perfect, 2500 is a coin flip), over reviewed cases
    whose final verdict is true positive or benign."""
    # Agent time to verdict: median seconds from the start of the first
    # agent run to the first verdict.
    median_time_to_verdict_seconds: int | None
    # Counts by saved verdict. Unlike the figures above, these follow the
    # cut-offs and needs-review set in force when each case was triaged.
    # Triaged cases saved as ``true_positive``.
    confirmed: int = Field(default=0)
    # Triaged cases whose saved verdict needed review.
    needs_review: int = Field(default=0)
    # ``needs_review`` over ``triaged``.
    needs_review_rate_bps: Bps | None = Field(default=None)
    # Reviewed needs-review cases whose final verdict is true positive.
    needs_review_malicious: int = Field(default=0)
    # Reviewed needs-review cases whose final verdict is benign.
    needs_review_benign: int = Field(default=0)
    # Triaged cases saved as ``benign`` that are closed or resolved.
    closed_benign: int = Field(default=0)
    # Analyst time to verdict: median seconds from the agent's first
    # verdict to the first decision a person made directly, over cases
    # where a person acted.
    median_time_to_human_verdict_seconds: int | None = Field(default=None)
    median_time_to_human_verdict_needs_review_seconds: int | None = Field(default=None)
    median_time_to_human_verdict_other_seconds: int | None = Field(default=None)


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
    triage_verdict: CaseVerdict | None
    triage_class: TriageClass | None = Field(default=None)
    """The agent's own pick, which the accuracy figures score."""
    needs_review: bool = Field(default=False)
    p_malicious_bps: Bps | None
    confidence_bps: Bps | None
    final_verdict: CaseVerdict | None
    overridden: bool
    overridden_by: uuid.UUID | None
    overridden_at: datetime | None
    auto_closed: bool
    hypothesis_count: int
    tool_call_count: int
    completed_at: datetime | None
    time_to_verdict_seconds: int | None
    """Agent time to verdict."""
    time_to_human_verdict_seconds: int | None = Field(default=None)
    """Analyst time to verdict: seconds from the agent's first verdict to
    the first time a person directly changed the verdict, or closed or
    resolved the case. Null when no person has."""
    human_decided_by: uuid.UUID | None = Field(default=None)
    """The person behind ``time_to_human_verdict_seconds``."""
    human_decided_at: datetime | None = Field(default=None)


class TriageEvalPage(Page[TriageEvalRowRead]):
    """A page of triaged or failed cases with the number matching the filters."""

    total: int = Field(default=0)
