from enum import StrEnum


class TaskActionKind(StrEnum):
    """What a task action runs."""

    WORKFLOW = "workflow"
    ACTION = "action"


class TaskActionSortBy(StrEnum):
    NAME = "name"
    CREATED_AT = "created_at"
    UPDATED_AT = "updated_at"


class TaskActionErrorCode(StrEnum):
    NOT_A_TASK_ACTION = "not_a_task_action"
    ALREADY_EXISTS = "task_action_already_exists"
    IN_USE = "task_action_in_use"
