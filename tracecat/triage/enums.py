"""Enums for agentic case triage."""

from enum import StrEnum


class TriageStatus(StrEnum):
    """Lifecycle of the triage run for one case."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class TriageTrigger(StrEnum):
    """What started a triage run."""

    CASE_CREATED = "case_created"
    PAYLOAD_CHANGED = "payload_changed"
    ANALYST_HYPOTHESIS = "analyst_hypothesis"


class HypothesisKind(StrEnum):
    """Which side of the verdict a hypothesis argues for."""

    MALICIOUS = "malicious"
    BENIGN = "benign"


class HypothesisStatus(StrEnum):
    OPEN = "open"
    SUPPORTED = "supported"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


class HypothesisSource(StrEnum):
    """Who authored a hypothesis."""

    AGENT = "agent"
    ANALYST = "analyst"


class EvidenceStance(StrEnum):
    """How a fact bears on one hypothesis."""

    SUPPORTS = "supports"
    REFUTES = "refutes"
    NEUTRAL = "neutral"
    """Checked and found to say nothing either way."""


class EvidenceDirection(StrEnum):
    """Which way counted evidence moves the chance the case is malicious."""

    MALICIOUS = "malicious"
    BENIGN = "benign"


class IntentStatus(StrEnum):
    """Where a stated check stands."""

    PENDING = "pending"
    """Stated; its query has not finished."""
    COMPLETED = "completed"
    """Its query ran and the result is stored."""
    FAILED = "failed"
    """Its query failed."""


class IntentOutcome(StrEnum):
    """What a completed check returned."""

    FOUND = "found"
    """Its query returned at least one record."""
    NOT_FOUND = "not_found"
    """Its query returned no records. This is not a fact: it cannot be cited
    and never moves the case score."""


class CoverageGap(StrEnum):
    """Why a malicious hypothesis still blocks a benign verdict."""

    OPEN = "open"
    """Its status is still open."""
    NOT_CHECKED = "not_checked"
    """It has no completed check and no evidence."""


class CitationType(StrEnum):
    """Where the record behind a fact lives."""

    PAYLOAD_PATH = "payload_path"
    """JSONPath-like path into the case payload."""
    LINKED_ROW = "linked_row"
    """``case_table_row.id`` of a row linked to the case."""
    QUERY_RESULT = "query_result"
    """Stable ID of a log record returned by a telemetry query."""


class EvidenceLevel(StrEnum):
    """Strength of a card or of a fact's support for a hypothesis.

    The first five are the Sigma rule levels, which map one-to-one onto the
    OCSF severity values ``CaseSeverity`` already uses. Unknown, fatal and
    other are not valid evidence levels.

    ``DECISIVE`` is not a Sigma level or a severity. Only a person can give it
    to a hypothesis card, and evidence can only be decisive when its
    hypothesis is linked to an enabled decisive card.
    """

    INFORMATIONAL = "informational"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"
    DECISIVE = "decisive"


class HypothesisCardSource(StrEnum):
    BUILTIN = "builtin"
    """Shipped in the built-in content pack; managed, not user-editable."""
    CUSTOM = "custom"


class MitreTactic(StrEnum):
    """The 15 MITRE ATT&CK Enterprise tactics, by Sigma tag name."""

    RECONNAISSANCE = "reconnaissance"
    RESOURCE_DEVELOPMENT = "resource_development"
    INITIAL_ACCESS = "initial_access"
    EXECUTION = "execution"
    PERSISTENCE = "persistence"
    PRIVILEGE_ESCALATION = "privilege_escalation"
    STEALTH = "stealth"
    DEFENSE_IMPAIRMENT = "defense_impairment"
    CREDENTIAL_ACCESS = "credential_access"
    DISCOVERY = "discovery"
    LATERAL_MOVEMENT = "lateral_movement"
    COLLECTION = "collection"
    COMMAND_AND_CONTROL = "command_and_control"
    EXFILTRATION = "exfiltration"
    IMPACT = "impact"


class TriageEvalOutcome(StrEnum):
    """How the engine verdict of a scored case compares with the final verdict."""

    CORRECT = "correct"
    """Reviewed, and the final verdict equals the engine verdict."""
    INCORRECT = "incorrect"
    """Reviewed, and the final verdict differs from the engine verdict."""
    OVERRIDDEN = "overridden"
    """An analyst changed the verdict after the engine scored the case."""
    NOT_REVIEWED = "not_reviewed"
    """No analyst has overridden the verdict or closed the case."""
