from enum import StrEnum


class WorkflowEventType(StrEnum):
    """Kinds of workflow activity stored in ``workflow_event``."""

    WORKFLOW_CREATED = "workflow_created"
    WORKFLOW_UPDATED = "workflow_updated"
    WORKFLOW_PUBLISHED = "workflow_published"
    RUN_VIEWED = "run_viewed"


class WorkflowActivityType(StrEnum):
    """Kinds of activity that are read from Temporal, not stored."""

    RUN_STARTED = "run_started"
