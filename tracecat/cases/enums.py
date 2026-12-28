from enum import StrEnum


class CasePriority(StrEnum):
    """Case priority values aligned with urgency levels.

    Values:
        UNKNOWN (0): No priority is assigned
        LOW (1): Application or personal procedure is unusable, where a workaround is available or a repair is possible
        MEDIUM (2): Non-critical function or procedure is unusable or hard to use causing operational disruptions with no direct impact on a service's availability. A workaround is available
        HIGH (3): Critical functionality or network access is interrupted, degraded or unusable, having a severe impact on services availability. No acceptable alternative is possible
        CRITICAL (4): Interruption making a critical functionality inaccessible or a complete network interruption causing a severe impact on services availability. There is no possible alternative
        OTHER (99): The priority is not normalized
    """

    UNKNOWN = "unknown"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"
    OTHER = "other"


class CaseSeverity(StrEnum):
    """Case severity values aligned with OCSF severity values.

    Values:
        UNKNOWN (0): The event/finding severity is unknown
        INFORMATIONAL (1): Informational message. No action required
        LOW (2): The user decides if action is needed
        MEDIUM (3): Action is required but the situation is not serious at this time
        HIGH (4): Action is required immediately
        CRITICAL (5): Action is required immediately and the scope is broad
        FATAL (6): An error occurred but it is too late to take remedial action
        OTHER (99): The event/finding severity is not mapped
    """

    UNKNOWN = "unknown"
    INFORMATIONAL = "informational"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"
    FATAL = "fatal"
    OTHER = "other"


class CaseVerdict(StrEnum):
    """Case verdict values aligned with OCSF Incident Finding verdict.

    Values:
        UNKNOWN (0): The type is unknown
        FALSE_POSITIVE (1): The incident is a false positive
        TRUE_POSITIVE (2): The incident is a true positive
        DISREGARD (3): The incident can be disregarded as it is unimportant, an error or accident
        SUSPICIOUS (4): The incident is suspicious
        BENIGN (5): The incident is benign
        TEST (6): The incident is a test
    """

    UNKNOWN = "unknown"
    FALSE_POSITIVE = "false_positive"
    TRUE_POSITIVE = "true_positive"
    DISREGARD = "disregard"
    SUSPICIOUS = "suspicious"
    BENIGN = "benign"
    TEST = "test"


class CaseClosureProperty(StrEnum):
    """Built-in case properties that can be required on closure."""

    VERDICT = "verdict"


class CaseStatus(StrEnum):
    """Case status values aligned with OCSF Incident Finding status."""

    UNKNOWN = "unknown"
    NEW = "new"
    IN_PROGRESS = "in_progress"
    ON_HOLD = "on_hold"
    RESOLVED = "resolved"
    CLOSED = "closed"
    OTHER = "other"


class CaseVersionField(StrEnum):
    """Case text fields that have immutable version history."""

    SUMMARY = "summary"
    DESCRIPTION = "description"


class CaseAgentSessionInteractionOperation(StrEnum):
    """Operations that associate an agent session with a case."""

    CREATE = "create"
    UPDATE = "update"


class CaseEventType(StrEnum):
    """Case activity type values."""

    CASE_CREATED = "case_created"
    CASE_UPDATED = "case_updated"
    CASE_CLOSED = "case_closed"
    CASE_REOPENED = "case_reopened"
    CASE_VIEWED = "case_viewed"
    PRIORITY_CHANGED = "priority_changed"
    SEVERITY_CHANGED = "severity_changed"
    VERDICT_CHANGED = "verdict_changed"
    STATUS_CHANGED = "status_changed"
    FIELDS_CHANGED = "fields_changed"
    ASSIGNEE_CHANGED = "assignee_changed"
    ATTACHMENT_CREATED = "attachment_created"
    ATTACHMENT_DELETED = "attachment_deleted"
    TAG_ADDED = "tag_added"
    TAG_REMOVED = "tag_removed"
    PAYLOAD_CHANGED = "payload_changed"
    TASK_CREATED = "task_created"
    TASK_DELETED = "task_deleted"
    TASK_STATUS_CHANGED = "task_status_changed"
    TASK_PRIORITY_CHANGED = "task_priority_changed"
    TASK_WORKFLOW_CHANGED = "task_workflow_changed"
    TASK_ASSIGNEE_CHANGED = "task_assignee_changed"
    DROPDOWN_VALUE_CHANGED = "dropdown_value_changed"
    TABLE_ROW_LINKED = "table_row_linked"
    TABLE_ROW_UNLINKED = "table_row_unlinked"
    COMMENT_CREATED = "comment_created"
    COMMENT_UPDATED = "comment_updated"
    COMMENT_DELETED = "comment_deleted"
    COMMENT_REPLY_CREATED = "comment_reply_created"
    COMMENT_REPLY_UPDATED = "comment_reply_updated"
    COMMENT_REPLY_DELETED = "comment_reply_deleted"
    USER_MENTIONED = "user_mentioned"
    PARENT_CHANGED = "parent_changed"
    SUB_CASES_ADDED = "sub_cases_added"
    SUB_CASES_REMOVED = "sub_cases_removed"
    CASE_DELETED = "case_deleted"
    DESCRIPTION_CHANGED = "description_changed"
    TASK_UPDATED = "task_updated"
    DURATION_CHANGED = "duration_changed"
    RESPONSE_ACTION_RUN = "response_action_run"
    RESPONSE_ACTION_PRE_CHECK = "response_action_pre_check"
    RESPONSE_ACTION_POST_CHECK = "response_action_post_check"
    RESPONSE_ACTION_REVERT = "response_action_revert"


class ResponseActivityOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"
    TERMINATED = "terminated"
    TIMED_OUT = "timed_out"
    START_UNCONFIRMED = "start_unconfirmed"


class CaseTaskStatus(StrEnum):
    """Case task status values."""

    TODO = "todo"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    BLOCKED = "blocked"


class CaseFieldKind(StrEnum):
    """Semantic kind for case custom fields.

    Controls how the field is rendered in the UI without changing the underlying
    SQL storage type.
    """

    LONG_TEXT = "LONG_TEXT"
    URL = "URL"


class CaseFieldReadType(StrEnum):
    """Read-only type for case field metadata."""

    TEXT = "TEXT"
    INTEGER = "INTEGER"
    NUMERIC = "NUMERIC"
    DATE = "DATE"
    BOOLEAN = "BOOLEAN"
    TIMESTAMPTZ = "TIMESTAMPTZ"
    JSONB = "JSONB"
    SELECT = "SELECT"
    MULTI_SELECT = "MULTI_SELECT"
    UUID = "UUID"


class MentionTargetType(StrEnum):
    """Polymorphic target kind for a parsed case-comment mention.

    ``AGENT`` names an agent preset, ``USER`` a member of the workspace. The
    finite set lives here (rather than as a bare ``str`` checked at runtime) so
    every mention-aware call site — the parser, persistence, and API read
    schema — shares one exhaustive, type-checked domain of valid target kinds.
    """

    AGENT = "agent"
    USER = "user"


class CaseCommentAgentInvocationStatus(StrEnum):
    """Lifecycle state for an agent invoked from a case-comment mention."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class CaseListLayout(StrEnum):
    """How the cases page lays out the case list."""

    MINIMAL = "minimal"
    """Rows grouped into collapsible status sections."""
    COLUMNS = "columns"
    """One flat table with a header for each column."""


class CaseCommentTab(StrEnum):
    """Case detail tab that also shows the case comments below its content.

    The Comments tab always shows them, so it is not listed.
    """

    DESCRIPTION = "description"
    TASKS = "tasks"
    ATTACHMENTS = "attachments"
    SUB_CASES = "sub-cases"
    ROWS = "rows"
    """The Tables tab."""
    PAYLOAD = "payload"
    ACTIVITY = "activity"


class CaseViewVisibility(StrEnum):
    """Who can see a saved case view."""

    PERSONAL = "personal"
    """Only the view's owner."""
    WORKSPACE = "workspace"
    """Everyone in the workspace."""


class CaseErrorCode(StrEnum):
    """Machine-readable error codes raised by case services."""

    CLOSURE_REQUIREMENTS_NOT_MET = "closure_requirements_not_met"
