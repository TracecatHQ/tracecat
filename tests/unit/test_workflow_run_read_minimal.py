import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.workflow.executions import router as executions_router
from tracecat.workflow.executions.schemas import WorkflowRunReadMinimal


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}

    def _from_dataclass(_execution: Any, **fields: Any) -> dict[str, Any]:
        kwargs.update(fields)
        return kwargs

    monkeypatch.setattr(WorkflowRunReadMinimal, "from_dataclass", _from_dataclass)
    return kwargs


def _execution(wf_id: WorkflowUUID) -> Any:
    return SimpleNamespace(id=generate_exec_id(wf_id), typed_search_attributes={})


def test_workflow_run_keeps_its_workflow(captured: dict[str, Any]) -> None:
    wf_id = WorkflowUUID.new(uuid.uuid4())

    executions_router._to_workflow_run_read_minimal(
        _execution(wf_id), {wf_id.short(): ("Isolate endpoint", "isolate")}, {}
    )

    assert captured == {
        "workflow_id": wf_id.short(),
        "workflow_title": "Isolate endpoint",
        "workflow_alias": "isolate",
    }


def test_action_run_is_named_after_its_action_without_a_workflow(
    captured: dict[str, Any],
) -> None:
    """The run names the action that ran, whatever its task points at now."""
    wf_id = WorkflowUUID.new(uuid.uuid4())

    executions_router._to_workflow_run_read_minimal(
        _execution(wf_id), {}, {wf_id.short(): ("Reshape", "core.transform.reshape")}
    )

    assert captured == {
        "workflow_id": None,
        "workflow_title": "Reshape",
        "workflow_alias": "core.transform.reshape",
    }
