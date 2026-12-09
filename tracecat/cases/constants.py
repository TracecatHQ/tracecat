from tracecat.cases.enums import CaseEventType

RESERVED_CASE_FIELDS = ["id", "created_at", "updated_at", "case_id"]

MAX_PAYLOAD_FIELDS = 100
MAX_DURATION_DEFINITION_IDS = 100
"""Most duration definitions one case search may ask to compute."""
MAX_PAYLOAD_PATHS = 100
MAX_PAYLOAD_PATH_KEYS = 32

FIXED_CHANGE_FIELDS = frozenset(
    {
        "status",
        "priority",
        "severity",
        "verdict",
        "assignee",
        "summary",
        "description",
        "payload",
        "parent",
    }
)
"""Case fields with one change line key each, named after the field (the keys
of ``tracecat.cases.change_lines.FIXED_FIELDS``)."""

CREATED_LINE_FIXED_FIELDS = frozenset(
    {"priority", "severity", "verdict", "assignee", "summary", "description"}
)
"""Fixed fields that creating a case writes a change line for, when the creator
set them (see ``tracecat.cases.change_lines.created_lines``). Custom fields
the creator passed get one too."""

TASK_CHANGE_ATTRIBUTES = frozenset(
    {
        "status",
        "priority",
        "assignee",
        "workflow",
        "title",
        "description",
        "response_action_id",
        "default_trigger_values",
    }
)
"""Task attributes with their own change line key, ``task:<id>:<attribute>``
(see ``tracecat.cases.change_lines``)."""

TASK_CREATED_LINE_ATTRIBUTES = frozenset(
    {
        "title",
        "description",
        "priority",
        "assignee",
        "response_action_id",
        "default_trigger_values",
    }
)
"""Task attributes that creating a task writes a change line for, when set
(not status or workflow; see ``tracecat.cases.change_lines``)."""

OCCURRENCE_EVENT_TYPES = frozenset(
    {
        CaseEventType.CASE_CREATED,
        CaseEventType.CASE_VIEWED,
        CaseEventType.CASE_DELETED,
        CaseEventType.COMMENT_CREATED,
        CaseEventType.COMMENT_UPDATED,
        CaseEventType.COMMENT_DELETED,
        CaseEventType.COMMENT_REPLY_CREATED,
        CaseEventType.COMMENT_REPLY_UPDATED,
        CaseEventType.COMMENT_REPLY_DELETED,
    }
)
"""Case event types that are occurrences, not changes to a field. Duration
anchors on them stay event anchors (see
``tracecat.cases.durations.conversion``)."""

CHANGE_ANCHOR_EVENT_TYPES = (
    frozenset(CaseEventType)
    - OCCURRENCE_EVENT_TYPES
    - {
        # A hand edit of a stored duration record changes no case field.
        CaseEventType.DURATION_CHANGED,
        # Response action activity writes no change lines.
        CaseEventType.RESPONSE_ACTION_RUN,
        CaseEventType.RESPONSE_ACTION_PRE_CHECK,
        CaseEventType.RESPONSE_ACTION_POST_CHECK,
        CaseEventType.RESPONSE_ACTION_REVERT,
    }
)
"""Case event types whose change lines a duration change anchor can match
after a case is created. Durations with a change anchor built as one are
stored again after these, and a hand-edited record of one shows until one
comes (see ``tracecat.cases.durations.stored_overlay``)."""
