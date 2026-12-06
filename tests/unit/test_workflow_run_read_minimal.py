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
        _execution(wf_id),
        {},
        {
            wf_id.short(): executions_router._ActionRunMetadata(
                title="Reshape",
                action_name="core.transform.reshape",
                revert_action_name=None,
                check_action_name=None,
            )
        },
    )

    assert captured == {
        "workflow_id": None,
        "workflow_title": "Reshape",
        "workflow_alias": "core.transform.reshape",
    }


def test_action_check_and_revert_runs_are_named_after_their_action() -> None:
    """A workflow response action's action check and revert name what ran."""
    wf_id = WorkflowUUID.new(uuid.uuid4())
    metadata = {
        wf_id.short(): executions_router._ActionRunMetadata(
            title="Delete database",
            action_name=None,
            revert_action_name="core.transform.drop_nulls",
            check_action_name="core.transform.reshape",
        )
    }
    exec_id = generate_exec_id(wf_id)
    check = SimpleNamespace(id=exec_id, check=True, reverts_wf_exec_id=None)
    revert = SimpleNamespace(id=exec_id, check=False, reverts_wf_exec_id="x")
    forward = SimpleNamespace(id=exec_id, check=False, reverts_wf_exec_id=None)

    title = executions_router._call_action_title
    assert title(check, metadata) == "core.transform.reshape"  # pyright: ignore[reportArgumentType]
    assert title(revert, metadata) == "core.transform.drop_nulls"  # pyright: ignore[reportArgumentType]
    assert title(forward, metadata) is None  # pyright: ignore[reportArgumentType]
