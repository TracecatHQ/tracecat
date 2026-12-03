from enum import StrEnum


class WorkflowEventType(StrEnum):
    """Kinds of workflow activity stored in ``workflow_event``."""

    WORKFLOW_CREATED = "workflow_created"
    WORKFLOW_UPDATED = "workflow_updated"
    WORKFLOW_PUBLISHED = "workflow_published"
    RUN_VIEWED = "run_viewed"


class WorkflowUpdateSection(StrEnum):
    """Workflow sections recorded in ``workflow_updated`` activity events."""

    METADATA = "metadata"
    DEFINITION = "definition"
    SCHEDULES = "schedules"
    CASE_TRIGGER = "case_trigger"
