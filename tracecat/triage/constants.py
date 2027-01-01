"""Constants for agentic case triage.

Probabilities are stored and compared as integer basis points (0-10000).
"""

from typing import Final

from tracecat.cases.enums import CaseVerdict

BPS_SCALE: Final = 10_000

VERDICT_MALICIOUS: Final = CaseVerdict.TRUE_POSITIVE
VERDICT_BENIGN: Final = CaseVerdict.BENIGN
ESCALATED_VERDICTS: Final[frozenset[CaseVerdict]] = frozenset({VERDICT_MALICIOUS})
"""Triage verdicts that hand the case to an analyst instead of closing it."""

MITRE_TECHNIQUE_PATTERN: Final = r"^T\d{4}$"
"""Parent technique only; sub-techniques are truncated before storage."""

MAX_TOOL_NAME_CHARS: Final = 255
MAX_TOOL_ARGUMENTS_BYTES: Final = 16_000
"""Serialized size the stored arguments of one tool call stay under."""
MAX_TOOL_RESULT_BYTES: Final = 48_000
"""Serialized size the stored result of one tool call stays under."""
MAX_TOOL_RESULT_ROWS: Final = 50
"""Items of a list kept, at any depth of a stored result."""
MAX_TOOL_VALUE_CHARS: Final = 4_000
"""Longer strings inside stored arguments and results are cut."""
MAX_TOOL_ERROR_CHARS: Final = 2_000
MAX_TOOL_CALLS_PER_RUN: Final = 500
"""Calls of one run that are stored; later calls still run, unrecorded."""

MAX_ANSWER_HYPOTHESES: Final = 6
"""Most hypotheses one final answer can give."""
MAX_HYPOTHESIS_TOOL_CALLS: Final = 5
"""Most tool calls one hypothesis can cite."""
MAX_TOOL_CALL_HIGHLIGHTS: Final = 8
MAX_SUMMARY_CHARS: Final = 1_000
MAX_EXPLANATION_CHARS: Final = 500
MAX_RESULT_SUMMARY_CHARS: Final = 400
MAX_INPUT_LABEL_CHARS: Final = 24
MAX_PATH_CHARS: Final = 512
MAX_DISPLAY_VALUE_CHARS: Final = 4_000
"""Longest query, input or highlighted value returned for display."""

TRIAGE_EVAL_ERROR_MAX_CHARS: Final = 300
"""Longest run error shown on an evals row."""

MAX_PAST_CASES: Final = 10
"""Most past cases one search returns."""
MAX_PAST_CASE_TERMS: Final = 8
MAX_PAST_CASE_TERM_CHARS: Final = 200
MAX_PAST_CASE_INPUT_CHARS: Final = 500
"""Longest query or input shown for a past case's cited tool call."""

TOOL_CALL_ID_PREFIX: Final = "c"
"""A call is named ``c1``, ``c2``, ... in its run, by its sequence number."""
HOUSEKEEPING_TOOLS: Final = frozenset(
    {
        "internal.triage.describe_telemetry",
        "internal.triage.list_tool_calls",
        "internal.triage.search_past_cases",
        "internal.triage.update_case",
    }
)
"""Triage tools whose calls are stored but cannot be cited as evidence."""
CASE_ACTION_PREFIX: Final = "core.cases."
CASE_WRITE_VERBS: Final = (
    "add_",
    "assign_",
    "create_",
    "delete_",
    "link_",
    "remove_",
    "unlink_",
    "update_",
    "upload_",
)
"""A case action whose name starts with one of these changes the case."""

MAX_QUESTION_CHARS: Final = 150
"""Longest stated purpose of a cited tool call."""
MAX_RECOMMENDED_ACTIONS: Final = 3
MAX_ACTION_TITLE_CHARS: Final = 120
MAX_ACTION_RATIONALE_CHARS: Final = 240
MAX_ANSWER_ENTITIES: Final = 12
MAX_ENTITY_VALUE_CHARS: Final = 255
PAYLOAD_SOURCE: Final = "payload"
"""Names the case payload as where an entity's value is."""
