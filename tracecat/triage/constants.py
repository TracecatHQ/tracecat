"""Scoring constants for agentic case triage.

Everything the Bayesian engine needs to turn stored facts and evidence
into a verdict lives here, so the model can be replaced and every score
recomputed from the raw records.

Probabilities are stored and compared as integer basis points (0-10000).
Floats are used only inside the log-odds arithmetic.
"""

from typing import Final

from tracecat.cases.enums import CaseSeverity, CaseVerdict
from tracecat.triage.enums import EvidenceLevel

ENGINE_VERSION: Final = "bayes-v1"

BPS_SCALE: Final = 10_000
MIN_BPS: Final = 1
"""Posteriors are clamped to [MIN_BPS, MAX_BPS] so odds stay finite."""
MAX_BPS: Final = 9_999

MAX_HYPOTHESIS_DEPTH: Final = 3
MIN_ROOT_HYPOTHESES: Final = 3
MAX_ROOT_HYPOTHESES: Final = 5

DEFAULT_SEVERITY_PRIORS_BPS: Final[dict[CaseSeverity, int]] = {
    CaseSeverity.UNKNOWN: 500,
    CaseSeverity.INFORMATIONAL: 100,
    CaseSeverity.LOW: 200,
    CaseSeverity.MEDIUM: 500,
    CaseSeverity.HIGH: 1_000,
    CaseSeverity.CRITICAL: 2_000,
    CaseSeverity.FATAL: 2_000,
    CaseSeverity.OTHER: 500,
}
"""Prior probability that a case of this severity is malicious."""

LEVEL_LIKELIHOOD_RATIOS: Final[dict[EvidenceLevel, float]] = {
    EvidenceLevel.INFORMATIONAL: 1.2,
    EvidenceLevel.LOW: 1.5,
    EvidenceLevel.MEDIUM: 2.5,
    EvidenceLevel.HIGH: 6.0,
    EvidenceLevel.CRITICAL: 12.0,
    EvidenceLevel.DECISIVE: 100.0,
}
"""Likelihood ratio of one counted fact at each level.

A fact that supports a benign hypothesis uses the reciprocal.
"""

MALICIOUS_THRESHOLD_BPS: Final = 9_000
BENIGN_THRESHOLD_BPS: Final = 100
SUSPICIOUS_THRESHOLD_BPS: Final = 5_000

VERDICT_MALICIOUS: Final = CaseVerdict.TRUE_POSITIVE
VERDICT_BENIGN: Final = CaseVerdict.BENIGN
VERDICT_SUSPICIOUS: Final = CaseVerdict.SUSPICIOUS
VERDICT_UNDECIDED: Final = CaseVerdict.UNKNOWN
ESCALATED_VERDICTS: Final[frozenset[CaseVerdict]] = frozenset(
    {VERDICT_MALICIOUS, VERDICT_SUSPICIOUS}
)
"""Verdicts that hand the case to an analyst instead of closing or parking it."""

MITRE_TECHNIQUE_PATTERN: Final = r"^T\d{4}$"
"""Parent technique only; sub-techniques are truncated before storage."""

MAX_QUERY_ROWS: Final = 50
"""Rows of one telemetry query result that are stored and shown to the agent."""
MAX_QUERY_ROWS_BYTES: Final = 64_000
"""Serialized size the stored rows of one query stay under."""
MAX_QUERY_CELL_CHARS: Final = 2_000
"""Longer cell values are cut before they are stored."""
MAX_QUERY_COLUMNS: Final = 100
MAX_QUERY_TITLE_CHARS: Final = 200
MAX_QUERY_SQL_CHARS: Final = 20_000
MAX_QUERY_ERROR_CHARS: Final = 2_000
MAX_INTENT_EXPECTATION_CHARS: Final = 1_000
"""Longest ``supports_if`` or ``refutes_if`` of an intent."""
MAX_FACT_STATEMENT_CHARS: Final = 500
MAX_EVIDENCE_REASONING_CHARS: Final = 2_000
MAX_FACT_EVIDENCE: Final = 10
"""Most hypotheses one tool call can weigh a fact against."""

TRIAGE_EVAL_ERROR_MAX_CHARS: Final = 300
"""Longest run error shown on an evals row."""
