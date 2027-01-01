"""Constants for agentic case triage.

Probabilities are stored and compared as integer basis points (0-10000).
"""

from typing import Final

from tracecat.cases.enums import CasePriority, CaseSeverity, CaseVerdict

BPS_SCALE: Final = 10_000

VERDICT_MALICIOUS: Final = CaseVerdict.TRUE_POSITIVE
VERDICT_BENIGN: Final = CaseVerdict.BENIGN
ESCALATED_VERDICTS: Final[frozenset[CaseVerdict]] = frozenset({VERDICT_MALICIOUS})
"""Triage verdicts that hand the case to an analyst instead of closing it."""
TRIAGE_VERDICTS: Final[tuple[CaseVerdict, ...]] = (
    CaseVerdict.TRUE_POSITIVE,
    CaseVerdict.SUSPICIOUS,
    CaseVerdict.BENIGN,
    CaseVerdict.UNKNOWN,
)
"""Case verdicts triage can save, in the order they are stored and listed.
It never sets ``false_positive``, ``disregard`` or ``test``."""
DEFAULT_NEEDS_REVIEW_VERDICTS: Final[tuple[CaseVerdict, ...]] = (
    CaseVerdict.SUSPICIOUS,
    CaseVerdict.UNKNOWN,
)
"""Saved verdicts an analyst must look at, unless the workspace sets its
own. No auto-close rule closes a case with one."""
ALWAYS_NEEDS_REVIEW_VERDICT: Final = CaseVerdict.UNKNOWN
"""Always needs review: the run had no usable evidence, or picked benign
below the cut-off."""
FINAL_MALICIOUS_VERDICTS: Final[tuple[CaseVerdict, ...]] = (
    CaseVerdict.TRUE_POSITIVE,
    CaseVerdict.SUSPICIOUS,
)
FINAL_BENIGN_VERDICTS: Final[tuple[CaseVerdict, ...]] = (
    CaseVerdict.BENIGN,
    CaseVerdict.FALSE_POSITIVE,
)
"""The class an analyst's final verdict stands for, when judging whether it
overrode the agent's pick. ``unknown``, ``disregard`` and ``test`` have none."""
DEFAULT_MIN_CONFIDENCE_BPS: Final = 9_000
"""Default cut-off for saving a pick as ``true_positive`` or ``benign``."""
MIN_CONFIDENCE_CUTOFF_BPS: Final = 5_000
"""Lowest cut-off a workspace can set: the confidence of a coin flip."""

MITRE_TECHNIQUE_PATTERN: Final = r"^T\d{4}$"
"""Parent technique only; sub-techniques are truncated before storage."""
HYPOTHESIS_CARD_SLUG_PATTERN: Final = r"^[a-z0-9][a-z0-9_-]{0,127}$"
"""Unique slug for a hypothesis card."""
MAX_HYPOTHESIS_CARD_GUIDANCE_CHARS: Final = 5_000
MAX_HYPOTHESIS_CARD_FALSE_POSITIVES: Final = 20
MAX_HYPOTHESIS_CARD_FALSE_POSITIVE_CHARS: Final = 500
MAX_HYPOTHESIS_CARDS_SEARCH: Final = 10
"""Most hypothesis cards one agent search returns."""
MAX_HYPOTHESIS_CARD_TERMS: Final = 8
MAX_HYPOTHESIS_CARD_TERM_CHARS: Final = 200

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
        "internal.triage.get_case_context",
        "internal.triage.describe_telemetry",
        "internal.triage.search_past_cases",
        "internal.triage.search_hypothesis_cards",
        "internal.triage.record_builtin_call",
    }
)
"""Triage tools whose calls are stored but cannot be cited as evidence."""
WRITE_VERBS: Final = (
    "add_",
    "append_",
    "assign_",
    "close_",
    "create_",
    "delete_",
    "insert_",
    "link_",
    "patch_",
    "post_",
    "put_",
    "remove_",
    "send_",
    "set_",
    "unlink_",
    "update_",
    "upload_",
    "upsert_",
    "write_",
)
"""A tool whose operation name starts with one of these changes something."""
CITABLE_BUILTIN_TOOLS: Final = frozenset(
    {"Bash", "Grep", "Agent", "Task", "WebFetch", "WebSearch"}
)
"""Harness built-ins whose result can be evidence: transforms over fetched
data, reads of the outside world, and what a subagent reported back."""
SUBAGENT_BUILTIN_TOOLS: Final = frozenset({"Agent", "Task"})
"""Harness built-ins that start a subagent."""

MAX_QUESTION_CHARS: Final = 150
"""Longest stated purpose of a cited tool call."""
MAX_RECOMMENDED_ACTIONS: Final = 3
MAX_ACTION_TITLE_CHARS: Final = 120
MAX_ACTION_RATIONALE_CHARS: Final = 240
MAX_ANSWER_ENTITIES: Final = 12
MAX_ENTITY_VALUE_CHARS: Final = 255

MAX_MODEL_RESULT_ROWS: Final = 20
"""Most rows of a tool result shown to the agent; the rest are counted."""
MAX_MODEL_RESULT_CHARS: Final = 12_000
"""Longest tool result shown to the agent, about 3,000 tokens."""

TRIAGE_TOOL_PREFIX: Final = "internal.triage."
"""Namespace of triage's own agent tools."""

MAX_CASE_DESCRIPTION_CHARS: Final = 5_000
"""Longest case description a run's answer may write."""
ANSWER_SEVERITIES: Final = (
    CaseSeverity.INFORMATIONAL,
    CaseSeverity.LOW,
    CaseSeverity.MEDIUM,
    CaseSeverity.HIGH,
    CaseSeverity.CRITICAL,
)
"""Severities a run's answer may set on the case."""
ANSWER_PRIORITIES: Final = (
    CasePriority.LOW,
    CasePriority.MEDIUM,
    CasePriority.HIGH,
    CasePriority.CRITICAL,
)
CORRECTION_TOOL_REFUSAL: Final = (
    "No tool calls in this turn. Reply only with the corrected final answer."
)
"""Why every tool call is refused in the turn that corrects a rejected answer."""
UPDATE_CASE_ACTION: Final = "core.cases.update_case"
ADD_SUB_CASES_ACTION: Final = "core.cases.add_sub_cases"
REMOVE_SUB_CASES_ACTION: Final = "core.cases.remove_sub_cases"

MAX_HYPOTHESIS_CARD_ENTITIES: Final = 50
"""Maximum entity identifiers (IP/CIDR, hostname, domain, process) on a card."""
MAX_HYPOTHESIS_CARD_ENTITY_CHARS: Final = 256
MAX_HYPOTHESIS_CARD_QUERY_ENTITIES: Final = 16

SUBAGENT_READ_ACTIONS: Final[tuple[str, ...]] = (
    "core.duckdb.execute_sql",
    "core.cases.get_linked_case_rows",
)
"""Registry actions every subagent of a triage run gets on top of its own."""
CASE_WRITE_ACTIONS: Final[tuple[str, ...]] = (
    "core.cases.create_case",
    "core.cases.update_case",
    "core.cases.delete_case",
    "core.cases.create_comment",
    "core.cases.reply_to_comment",
    "core.cases.update_comment",
    "core.cases.delete_comment",
    "core.cases.add_sub_cases",
    "core.cases.remove_sub_cases",
    "core.cases.assign_user",
    "core.cases.assign_user_by_email",
    "core.cases.add_case_tag",
    "core.cases.remove_case_tag",
    "core.cases.delete_case_tag",
    "core.cases.upload_attachment",
    "core.cases.upload_attachment_from_url",
    "core.cases.delete_attachment",
    "core.cases.link_row",
    "core.cases.unlink_row",
    "core.cases.insert_row",
)
"""Every ``core.cases`` action that changes a case. A triage run's subagents
get none of them: only the run's own agent edits cases."""
