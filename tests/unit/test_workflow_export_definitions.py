"""Workspace-only draft fallback and safe named push diagnostics."""

import uuid
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import Workflow
from tracecat.exceptions import TracecatDSLError, TracecatValidationError
from tracecat.workspace_sync.exceptions import WorkflowExportValidationError
from tracecat.workspace_sync.export_diagnostics import WorkflowExportDiagnosticsService
from tracecat.workspace_sync.schemas import (
    WorkflowExportDiagnostic,
)
from tracecat.workspace_sync.service import WorkspaceSyncService


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["empty", "invalid_saved", "invalid_build"])
async def test_resolve_errors_are_named_and_do_not_include_raw_inputs(
    svc_role: Role,
    failure: str,
) -> None:
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None
    workflow = cast(
        Workflow,
        SimpleNamespace(
            id=uuid.uuid4(),
            title="Example review",
            actions=[] if failure == "empty" else [object()],
        ),
    )
    with (
        patch(
            "tracecat.workspace_sync.service.WorkflowDefinitionsService"
        ) as definitions,
        patch(
            "tracecat.workspace_sync.service.WorkflowsManagementService"
        ) as management,
    ):
        definitions.return_value.get_definition_by_workflow_id = AsyncMock(
            return_value=SimpleNamespace(
                content={"title": "secret-value", "actions": "secret-value"}
            )
            if failure == "invalid_saved"
            else None
        )
        management.return_value.build_dsl_from_workflow = AsyncMock(
            side_effect=TracecatValidationError("secret-value")
        )
        with pytest.raises(WorkflowExportValidationError) as raised:
            await WorkspaceSyncService(
                session=session, role=svc_role
            )._get_workflow_dsl(workflow)
    diagnostic = raised.value.diagnostics[0]
    assert diagnostic.workflow_id == workflow.id
    assert diagnostic.workflow_title == "Example review"
    assert diagnostic.source_id is None
    assert diagnostic.source_path is None
    assert diagnostic.code == (
        "no_actions" if failure == "empty" else "invalid_definition"
    )
    assert "secret-value" not in str(raised.value)
    assert raised.value.__context__ is None
    session.commit.assert_not_awaited()
    session.add.assert_not_called()


def test_export_errors_have_deterministic_bounded_diagnostics() -> None:
    diagnostics = [
        WorkflowExportDiagnostic(
            workflow_id=uuid.UUID(int=index),
            workflow_title="Duplicate title",
            stage="definition",
            code="no_actions",
            message="Add an action before pushing.",
        )
        for index in reversed(range(55))
    ]
    error = WorkflowExportValidationError(diagnostics)
    assert len(error.diagnostics) == 50
    assert error.omitted_count == 5
    assert [item.workflow_id.int for item in error.diagnostics] == list(range(50))


@pytest.mark.anyio
async def test_export_diagnostics_name_the_failing_action(svc_role: Role) -> None:
    workflow = Workflow(id=uuid.uuid4(), title="Synthetic invalid expression")
    error = WorkflowExportDiagnosticsService(
        session=AsyncMock(spec=AsyncSession), role=svc_role
    ).validation_error(
        workflow,
        error=TracecatDSLError("synthetic-private-input", ref="build_payload"),
    )
    assert (
        error.diagnostics[0].message
        == "Check the 'build_payload' action before pushing."
    )
    assert "synthetic-private-input" not in str(error)
