from enum import StrEnum


class WorkflowEventType(StrEnum):
    """Kinds of workflow activity stored in ``workflow_event``."""

    WORKFLOW_CREATED = "workflow_created"
    WORKFLOW_UPDATED = "workflow_updated"
    WORKFLOW_PUBLISHED = "workflow_published"
    WORKFLOW_DELETED = "workflow_deleted"
    RUN_VIEWED = "run_viewed"
