"""Read the finished run that a revert or a check is started from."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.response_actions.service import ResponseActionsService
from tracecat.workflow.executions.correlation import CASE_TASK_CORRELATION_KIND
from tracecat.workflow.executions.enums import TemporalSearchAttr
from tracecat.workflow.executions.service import (
    WorkflowExecutionNotFoundError,
    WorkflowExecutionsService,
)


@dataclass(frozen=True, slots=True)
class FinishedRun:
    """A completed run of a response action, as its revert or check reads it."""

    wf_exec_id: str
    run_id: str
    inputs: Any
    """What the run was started with: ``TRIGGER`` of its revert or check."""
    result: Any
    """What the run returned: ``RUN.result`` of its revert or check."""
    correlation_id: str | None

    @property
    def on_case_task(self) -> bool:
        """Whether the run was started from a case task."""
        return self.correlation_id is not None and self.correlation_id.startswith(
            f"{CASE_TASK_CORRELATION_KIND}:"
        )

    @property
    def case_id(self) -> uuid.UUID | None:
        """The case a run started from a case task was for."""
        if not self.on_case_task:
            return None
        match self.inputs:
            case {"case_id": str(case_id)}:
                try:
                    return uuid.UUID(case_id)
                except ValueError:
                    return None
            case _:
                return None


async def read_finished_run(
    service: ResponseActionsService,
    executions: WorkflowExecutionsService,
    wf_exec_id: str,
    *,
    with_result: bool,
) -> FinishedRun:
    """Read a completed run of a response action that is not a revert or a check.

    Args:
        with_result: Whether to read what the run returned, or leave it ``None``.

    Raises:
        TracecatNotFoundError: If the run is not visible in this workspace.
        TracecatValidationError: If the run did not complete, is itself a
            revert or a check, or can no longer be read.
    """
    try:
        execution = await executions.require_execution(wf_exec_id)
    except WorkflowExecutionNotFoundError as e:
        raise TracecatNotFoundError("Run not found") from e
    state = (await service.revert_states({(wf_exec_id, execution.run_id)}))[
        wf_exec_id, execution.run_id
    ]
    if state.reverts is not None or state.is_check:
        raise TracecatValidationError(
            "A revert or a check cannot be reverted or checked"
        )
    try:
        inputs, result = await executions.get_run_inputs_and_result(
            wf_exec_id, with_result=with_result
        )
    except WorkflowExecutionNotFoundError as e:
        raise TracecatNotFoundError("Run not found") from e
    except ValueError as e:
        raise TracecatValidationError(str(e)) from e
    return FinishedRun(
        wf_exec_id=wf_exec_id,
        run_id=execution.run_id,
        inputs=inputs,
        result=result,
        correlation_id=execution.typed_search_attributes.get(
            TemporalSearchAttr.CORRELATION_ID.key
        ),
    )
