"""Database-backed first-push behavior using an in-memory Git provider."""

from unittest.mock import AsyncMock, patch

import pytest
import yaml
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.support.fake_vcs import FakeVcsServer, FakeVcsTransport
from tracecat.auth.types import Role
from tracecat.db.models import (
    Action,
    Workflow,
    WorkflowDefinition,
    Workspace,
    WorkspaceSyncResourceMapping,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.workflow.management.definitions import WorkflowDefinitionsService
from tracecat.workflow.store.router import publish_workflow
from tracecat.workflow.store.schemas import WorkflowDslPublish, WorkflowDslPublishResult
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.exceptions import WorkflowExportValidationError
from tracecat.workspace_sync.schemas import (
    ResourceRef,
    WorkspaceSyncExportError,
    WorkspaceSyncExportPreviewRequest,
    WorkspaceSyncExportRequest,
)
from tracecat.workspace_sync.service import WorkspaceSyncService


async def _workflow(
    session: AsyncSession,
    role: Role,
    title: str,
    *,
    alias: str,
    child: str | None = None,
    empty: bool = False,
) -> Workflow:
    workflow = Workflow(
        workspace_id=role.workspace_id,
        title=title,
        description="Synthetic Git export fixture",
        alias=alias,
    )
    session.add(workflow)
    await session.flush()
    if not empty:
        session.add(
            Action(
                workspace_id=role.workspace_id,
                workflow_id=workflow.id,
                title="Start",
                description="Synthetic action",
                type="core.workflow.execute" if child else "core.transform.passthrough",
                inputs=f"workflow_alias: {child}" if child else "value: example",
            )
        )
        await session.flush()
    return workflow


@pytest.mark.anyio
@pytest.mark.parametrize("published_version", [1, None])
async def test_workflow_push_requires_publish_then_preserves_saved_version(
    session: AsyncSession, svc_role: Role, published_version: int | None
) -> None:
    workspace = await session.scalar(
        select(Workspace).where(Workspace.id == svc_role.workspace_id)
    )
    assert workspace is not None
    workspace.settings = {
        **(workspace.settings or {}),
        "git_repo_url": "git+ssh://git@github.com/example/synthetic-sync.git",
    }
    workflow = await _workflow(
        session, svc_role, "Synthetic published workflow", alias="synthetic-published"
    )
    await session.commit()
    vcs = FakeVcsServer()
    sync = WorkspaceSyncService(
        session=session, role=svc_role, transport_factory=vcs.transport_factory
    )
    params = WorkflowDslPublish(branch="sync/example", create_pr=False)
    with patch(
        "tracecat.workflow.store.service.WorkspaceSyncService.for_workspace",
        AsyncMock(return_value=sync),
    ):
        with patch.object(
            FakeVcsTransport, "write_files", new_callable=AsyncMock
        ) as writes:
            response = await publish_workflow(
                role=svc_role,
                session=session,
                workflow_id=WorkflowUUID.new(workflow.id),
                params=params,
            )
            writes.assert_not_awaited()
        assert isinstance(response, JSONResponse)
        assert response.status_code == 400
        error = WorkspaceSyncExportError.model_validate_json(bytes(response.body))
        assert error.diagnostics[0].code == "publish_required"
        assert workflow.version is None
        assert workflow.git_sync_branch is None
        assert (
            await session.scalar(select(func.count()).select_from(WorkflowDefinition))
            == 0
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(WorkspaceSyncResourceMapping)
            )
            == 0
        )

        # Use the existing version-creation service, then edit the draft.
        dsl = await sync._get_workflow_dsl(workflow)
        saved = await WorkflowDefinitionsService(
            session=session, role=svc_role
        ).create_workflow_definition(WorkflowUUID.new(workflow.id), dsl)
        assert saved.version == 1
        workflow.version = published_version
        workflow.title = "Newer unpublished title"
        await session.commit()
        result = await publish_workflow(
            role=svc_role,
            session=session,
            workflow_id=WorkflowUUID.new(workflow.id),
            params=params,
        )
        assert isinstance(result, WorkflowDslPublishResult)
        assert result.status == "committed"
        projection = await sync.project_workspace(
            workflow_ids=[WorkflowUUID.new(workflow.id)], create_missing_mappings=False
        )
        definitions = [
            yaml.safe_load(content)
            for path, content in projection.files.items()
            if path.endswith("definition.yml")
        ]
        assert definitions[0]["definition"]["title"] == "Synthetic published workflow"
        assert workflow.version == published_version


@pytest.mark.anyio
async def test_dependency_validation_names_each_workflow_before_mapping_writes(
    session: AsyncSession, svc_role: Role
) -> None:
    workspace = await session.scalar(
        select(Workspace).where(Workspace.id == svc_role.workspace_id)
    )
    assert workspace is not None
    workspace.settings = {
        **(workspace.settings or {}),
        "git_repo_url": "git+ssh://git@github.com/example/synthetic-sync.git",
    }
    workflows = [
        await _workflow(
            session, svc_role, "Synthetic duplicate title", alias=f"synthetic-{index}"
        )
        for index in range(2)
    ]
    for workflow in workflows:
        action = await session.scalar(
            select(Action).where(Action.workflow_id == workflow.id)
        )
        assert action is not None
        action.type = "ai.preset_agent"
        action.inputs = "preset: synthetic-missing-preset"
    session.add(
        WorkspaceSyncResourceMapping(
            workspace_id=svc_role.workspace_id,
            provider="github",
            resource_type="workflow",
            local_id=workflows[0].id,
            source_id="synthetic-existing",
            source_path="workflows/synthetic-existing/definition.yml",
        )
    )
    await session.commit()
    transport = AsyncMock()
    sync = WorkspaceSyncService(
        session=session,
        role=svc_role,
        transport_factory=lambda *_args, **_kwargs: transport,
    )
    selection = [
        ResourceRef(resource_type=SyncResourceType.WORKFLOW, local_id=workflow.id)
        for workflow in workflows
    ]
    errors = []
    for operation in [
        sync.preview_export_workspace(
            WorkspaceSyncExportPreviewRequest(resources=selection)
        ),
        sync.export_workspace(
            WorkspaceSyncExportRequest(
                resources=selection, message="Synthetic sync", branch="sync/example"
            )
        ),
    ]:
        with pytest.raises(WorkflowExportValidationError) as raised:
            await operation
        diagnostics = {item.workflow_id: item for item in raised.value.diagnostics}
        assert set(diagnostics) == {workflow.id for workflow in workflows}
        assert all(item.stage == "dependency" for item in diagnostics.values())
        assert diagnostics[workflows[0].id].source_id == "synthetic-existing"
        assert (
            diagnostics[workflows[0].id].source_path
            == "workflows/synthetic-existing/definition.yml"
        )
        assert diagnostics[workflows[1].id].source_id is None
        assert diagnostics[workflows[1].id].source_path is None
        assert "synthetic-missing-preset" not in str(raised.value)
        assert (
            await session.scalar(
                select(func.count()).select_from(WorkspaceSyncResourceMapping)
            )
            == 1
        )
        transport.write_files.assert_not_awaited()
        errors.append(raised.value.diagnostics)
    assert errors[0] == errors[1]


@pytest.mark.anyio
async def test_workflow_push_rejects_missing_selected_version_with_older_definition(
    session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(
        session,
        svc_role,
        "Synthetic missing version",
        alias="synthetic-missing-version",
    )
    sync = WorkspaceSyncService(session=session, role=svc_role)
    dsl = await sync._get_workflow_dsl(workflow)
    saved = await WorkflowDefinitionsService(
        session=session, role=svc_role
    ).create_workflow_definition(WorkflowUUID.new(workflow.id), dsl)
    workflow.version = saved.version + 1
    await session.commit()

    with patch("tracecat.workflow.store.router.WorkflowStoreService") as store:
        response = await publish_workflow(
            role=svc_role,
            session=session,
            workflow_id=WorkflowUUID.new(workflow.id),
            params=WorkflowDslPublish(branch="sync/example", create_pr=False),
        )
        store.assert_not_called()
    assert isinstance(response, JSONResponse)
    assert response.status_code == 400
    error = WorkspaceSyncExportError.model_validate_json(bytes(response.body))
    assert error.diagnostics[0].code == "missing_definition"
    assert error.diagnostics[0].workflow_id == workflow.id
    assert workflow.git_sync_branch is None
