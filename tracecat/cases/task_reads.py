from collections.abc import Sequence

from tracecat.auth.schemas import UserRead
from tracecat.cases.schemas import CaseTaskRead
from tracecat.db.models import CaseTask
from tracecat.identifiers import WorkflowUUID


def read_case_tasks(
    tasks: Sequence[CaseTask],
) -> list[CaseTaskRead]:
    """Build the API read model of tasks."""
    reads: list[CaseTaskRead] = []
    for task in tasks:
        reads.append(
            CaseTaskRead(
                id=task.id,
                created_at=task.created_at,
                updated_at=task.updated_at,
                case_id=task.case_id,
                title=task.title,
                description=task.description,
                priority=task.priority,
                status=task.status,
                assignee=UserRead.model_validate(task.assignee, from_attributes=True)
                if task.assignee
                else None,
                workflow_id=WorkflowUUID.new(task.workflow_id).short()
                if task.workflow_id
                else None,
                default_trigger_values=task.default_trigger_values,
                response_action_id=task.response_action_id,
                action_name=task.response_action.action_name
                if task.response_action
                else None,
            )
        )
    return reads
