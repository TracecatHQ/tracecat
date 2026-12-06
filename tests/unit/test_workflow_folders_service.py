from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import ResponseAction, Workflow, WorkflowFolder, Workspace
from tracecat.exceptions import TracecatValidationError
from tracecat.identifiers.workflow import WorkflowID, WorkflowUUID
from tracecat.workflow.management.folders.schemas import WorkflowFolderCreate
from tracecat.workflow.management.folders.service import (
    WorkflowFolderErrorCode,
    WorkflowFolderService,
)

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
async def folder_service(
    session: AsyncSession, svc_role: Role
) -> WorkflowFolderService:
    """Create a workflow folder service instance for testing."""
    return WorkflowFolderService(session=session, role=svc_role)


@pytest.fixture
def folder_create_params() -> WorkflowFolderCreate:
    """Sample folder creation parameters."""
    return WorkflowFolderCreate(
        name="test-folder",
        parent_path="/",
    )


@pytest.fixture
async def workflow_id(
    session: AsyncSession, svc_workspace: Workspace
) -> AsyncGenerator[WorkflowID, None]:
    """Create a test workflow in the database and return its ID."""
    # Create a test workflow
    workflow = Workflow(
        title="test-workflow",
        workspace_id=svc_workspace.id,
        description="Test workflow for folders testing",
        status="active",
        entrypoint=None,
        returns=None,
    )
    session.add(workflow)
    await session.commit()
    try:
        yield WorkflowID.new(workflow.id)
    finally:
        # Clean up the workflow after tests
        await session.delete(workflow)
        await session.commit()


@pytest.mark.anyio
class TestWorkflowFolderService:
    async def test_create_and_get_folder(
        self,
        folder_service: WorkflowFolderService,
        folder_create_params: WorkflowFolderCreate,
    ) -> None:
        """Test creating and retrieving a folder."""
        # Create folder
        created_folder = await folder_service.create_folder(
            name=folder_create_params.name, parent_path=folder_create_params.parent_path
        )
        assert created_folder.name == folder_create_params.name
        assert created_folder.path == f"/{folder_create_params.name}/"
        assert created_folder.workspace_id == folder_service.workspace_id

        # Retrieve folder by ID
        retrieved_folder = await folder_service.get_folder(created_folder.id)
        assert retrieved_folder is not None
        assert retrieved_folder.id == created_folder.id
        assert retrieved_folder.name == folder_create_params.name
        assert retrieved_folder.path == f"/{folder_create_params.name}/"

        # Retrieve folder by path
        path_folder = await folder_service.get_folder_by_path(
            f"/{folder_create_params.name}/"
        )
        assert path_folder is not None
        assert path_folder.id == created_folder.id

    async def test_create_nested_folders(
        self, folder_service: WorkflowFolderService
    ) -> None:
        """Test creating nested folders."""
        # Create parent folder
        parent = await folder_service.create_folder(name="parent", parent_path="/")
        assert parent.path == "/parent/"

        # Create child folder
        child = await folder_service.create_folder(name="child", parent_path="/parent/")
        assert child.path == "/parent/child/"

        # Create grandchild folder
        grandchild = await folder_service.create_folder(
            name="grandchild", parent_path="/parent/child/"
        )
        assert grandchild.path == "/parent/child/grandchild/"

        # Verify paths through parent_path property
        assert parent.parent_path == "/"
        assert child.parent_path == "/parent/"
        assert grandchild.parent_path == "/parent/child/"

    async def test_create_nested_folder_with_parent_path_without_trailing_slash(
        self, folder_service: WorkflowFolderService
    ) -> None:
        """Test creating a nested folder when the parent path omits the trailing slash."""
        parent = await folder_service.create_folder(name="parent", parent_path="/")

        child = await folder_service.create_folder(name="child", parent_path="/parent")

        assert parent.path == "/parent/"
        assert child.path == "/parent/child/"

    async def test_create_folder_trims_name_and_rejects_blank(
        self, folder_service: WorkflowFolderService
    ) -> None:
        """Test folder names are normalized before persistence."""
        folder = await folder_service.create_folder(name="  trimmed  ", parent_path="/")

        assert folder.name == "trimmed"
        assert folder.path == "/trimmed/"

        with pytest.raises(
            TracecatValidationError, match="Folder name cannot be empty"
        ):
            await folder_service.create_folder(name="   ", parent_path="/")

    async def test_list_folders(self, folder_service: WorkflowFolderService) -> None:
        """Test listing folders in a hierarchy."""
        # Create multiple folders
        await folder_service.create_folder(name="folder1", parent_path="/")
        await folder_service.create_folder(name="folder2", parent_path="/")

        # Create nested folders
        await folder_service.create_folder(name="parent", parent_path="/")
        await folder_service.create_folder(name="child1", parent_path="/parent/")
        await folder_service.create_folder(name="child2", parent_path="/parent/")

        # List all folders (the service now returns all matching folders in the subtree)
        all_folders = await folder_service.list_folders(parent_path="/")
        assert len(all_folders) == 5  # All 5 folders we created

        # List folders in /parent/ subtree
        parent_subtree = await folder_service.list_folders(parent_path="/parent/")
        assert len(parent_subtree) == 3  # parent, child1, child2

        # To get only root folders, we can filter the results
        root_folders = [
            f for f in all_folders if f.path.count("/") == 2
        ]  # Root folders have exactly 2 slashes
        assert len(root_folders) == 3
        root_names = {folder.name for folder in root_folders}
        assert {"folder1", "folder2", "parent"} == root_names

        # To get only direct children of parent, we can filter by path structure
        parent_children = [
            f
            for f in parent_subtree
            if f.path.count("/") == 3 and f.path.startswith("/parent/")
        ]
        assert len(parent_children) == 2
        child_names = {folder.name for folder in parent_children}
        assert {"child1", "child2"} == child_names

    async def test_rename_folder(self, folder_service: WorkflowFolderService) -> None:
        """Test renaming a folder and updating its path."""
        # Create a folder to rename
        folder = await folder_service.create_folder(name="old-name", parent_path="/")
        assert folder.path == "/old-name/"

        # Create a child folder to verify path updates
        child = await folder_service.create_folder(
            name="child", parent_path="/old-name/"
        )
        assert child.path == "/old-name/child/"

        # Rename the folder
        renamed = await folder_service.rename_folder(folder.id, "new-name")
        assert renamed.name == "new-name"
        assert renamed.path == "/new-name/"

        # Check that child path was updated
        updated_child = await folder_service.get_folder(child.id)
        assert updated_child is not None
        assert updated_child.path == "/new-name/child/"

    async def test_rename_folder_conflict_fails(
        self, folder_service: WorkflowFolderService
    ) -> None:
        """Test renaming onto an existing sibling path fails."""
        folder = await folder_service.create_folder(name="old-name", parent_path="/")
        await folder_service.create_folder(name="existing", parent_path="/")

        with pytest.raises(TracecatValidationError) as exc_info:
            await folder_service.rename_folder(folder.id, "existing")

        assert exc_info.value.detail == {"code": WorkflowFolderErrorCode.CONFLICT.value}
        unchanged = await folder_service.get_folder(folder.id)
        assert unchanged is not None
        assert unchanged.path == "/old-name/"

    async def test_move_folder(self, folder_service: WorkflowFolderService) -> None:
        """Test moving a folder to a new parent."""
        # Create folders
        await folder_service.create_folder(name="parent1", parent_path="/")
        parent2 = await folder_service.create_folder(name="parent2", parent_path="/")
        child = await folder_service.create_folder(
            name="child", parent_path="/parent1/"
        )
        grandchild = await folder_service.create_folder(
            name="grandchild", parent_path="/parent1/child/"
        )

        # Get IDs to use for move operation
        parent2_id = parent2.id
        child_id = child.id

        # Move the child folder from parent1 to parent2
        moved = await folder_service.move_folder(child_id, parent2_id)
        assert moved.path == "/parent2/child/"

        # Check that grandchild path was updated
        updated_grandchild = await folder_service.get_folder(grandchild.id)
        assert updated_grandchild is not None
        assert updated_grandchild.path == "/parent2/child/grandchild/"

    async def test_folder_tree(self, folder_service: WorkflowFolderService) -> None:
        """Test retrieving folder tree."""
        # Create a folder hierarchy
        await folder_service.create_folder(name="folder1", parent_path="/")
        await folder_service.create_folder(name="parent", parent_path="/")
        await folder_service.create_folder(name="child1", parent_path="/parent/")
        await folder_service.create_folder(name="child2", parent_path="/parent/")
        await folder_service.create_folder(
            name="grandchild", parent_path="/parent/child1/"
        )

        # Get full tree
        tree = await folder_service.get_folder_tree()
        assert len(tree) == 5  # All folders

        # Get subtree
        subtree = await folder_service.get_folder_tree("/parent/")
        assert len(subtree) == 4  # parent, child1, child2, grandchild

        # Get deeper subtree
        deep_subtree = await folder_service.get_folder_tree("/parent/child1/")
        assert len(deep_subtree) == 2  # child1, grandchild

    async def test_delete_folder_non_recursive(
        self, folder_service: WorkflowFolderService
    ) -> None:
        """Test deleting an empty folder."""
        # Create a folder to delete
        folder = await folder_service.create_folder(name="to-delete", parent_path="/")

        # Delete the folder
        await folder_service.delete_folder(folder.id, recursive=False)

        # Verify deletion
        deleted = await folder_service.get_folder(folder.id)
        assert deleted is None

    async def test_delete_folder_with_children_fails(
        self, folder_service: WorkflowFolderService
    ) -> None:
        """Test deleting a folder with children without recursive flag fails."""
        # Create parent folder
        parent = await folder_service.create_folder(name="parent", parent_path="/")

        # Create child folder
        await folder_service.create_folder(name="child", parent_path="/parent/")

        # Try to delete parent non-recursively - should fail
        with pytest.raises(TracecatValidationError):
            await folder_service.delete_folder(parent.id, recursive=False)

        # Parent should still exist
        assert await folder_service.get_folder(parent.id) is not None

    async def test_delete_folder_recursive_clears_workflows(
        self,
        folder_service: WorkflowFolderService,
        workflow_id: WorkflowID,
        session: AsyncSession,
    ) -> None:
        """Test recursive folder delete removes the folder tree and moves
        contained workflows to root."""
        parent = await folder_service.create_folder(name="parent", parent_path="/")
        child = await folder_service.create_folder(name="child", parent_path="/parent/")
        grandchild = await folder_service.create_folder(
            name="grandchild", parent_path="/parent/child/"
        )
        workflow = await folder_service.move_workflow(workflow_id, child)
        assert workflow.folder_id == child.id

        await folder_service.delete_folder(parent.id, recursive=True)

        workflow_folder_id = await session.scalar(
            select(Workflow.folder_id).where(Workflow.id == workflow_id)
        )
        remaining_child = await session.scalar(
            select(WorkflowFolder.id).where(WorkflowFolder.id == child.id)
        )
        assert workflow_folder_id is None
        assert remaining_child is None
        assert await folder_service.get_folder(parent.id) is None
        assert await folder_service.get_folder(grandchild.id) is None

    async def test_delete_folder_recursive_deletes_workflows(
        self,
        folder_service: WorkflowFolderService,
        workflow_id: WorkflowID,
        session: AsyncSession,
    ) -> None:
        """Test recursive folder delete with delete_workflows removes the
        folder tree and every contained workflow."""
        parent = await folder_service.create_folder(name="parent", parent_path="/")
        child = await folder_service.create_folder(name="child", parent_path="/parent/")
        await folder_service.move_workflow(workflow_id, child)

        await folder_service.delete_folder(
            parent.id, recursive=True, delete_workflows=True
        )

        remaining_workflow = await session.scalar(
            select(Workflow.id).where(Workflow.id == workflow_id)
        )
        assert remaining_workflow is None
        assert await folder_service.get_folder(parent.id) is None
        assert await folder_service.get_folder(child.id) is None

    async def test_delete_folder_deletes_workflows_that_revert_each_other(
        self,
        folder_service: WorkflowFolderService,
        session: AsyncSession,
        svc_workspace: Workspace,
    ) -> None:
        """Workflows whose response actions revert each other go together."""
        folder = await folder_service.create_folder(name="parent", parent_path="/")
        workflows = [
            Workflow(
                title=title,
                workspace_id=svc_workspace.id,
                description="",
                status="active",
                entrypoint=None,
                returns=None,
                folder_id=folder.id,
            )
            for title in ("Isolate host", "Unisolate host")
        ]
        session.add_all(workflows)
        await session.flush()
        isolate, unisolate = (
            ResponseAction(
                workspace_id=svc_workspace.id,
                kind="workflow",
                workflow_id=workflow.id,
                ref=ref,
            )
            for workflow, ref in zip(
                workflows, ("isolate_host", "unisolate_host"), strict=True
            )
        )
        session.add_all([isolate, unisolate])
        await session.flush()
        isolate.revert_action_id = unisolate.id
        unisolate.revert_action_id = isolate.id
        await session.commit()
        workflow_ids = [workflow.id for workflow in workflows]

        await folder_service.delete_folder(
            folder.id, recursive=True, delete_workflows=True
        )

        remaining = await session.scalars(
            select(Workflow.id).where(Workflow.id.in_(workflow_ids))
        )
        assert remaining.all() == []

    async def test_workflows_in_folder(
        self,
        folder_service: WorkflowFolderService,
        workflow_id: WorkflowID,
        session: AsyncSession,
    ) -> None:
        """Test adding workflows to a folder and retrieving them."""
        # Create a folder
        folder = await folder_service.create_folder(name="test-folder", parent_path="/")

        # Move workflow to folder
        updated_workflow = await folder_service.move_workflow(workflow_id, folder)
        assert updated_workflow.folder_id == folder.id

        # Verify workflow is in folder
        workflows = await folder_service.get_workflows_in_folder(folder.id)
        assert len(workflows) == 1
        assert workflows[0].id == workflow_id

    async def test_move_workflow_between_folders(
        self, folder_service: WorkflowFolderService, workflow_id: WorkflowID
    ) -> None:
        """Test moving a workflow between folders."""
        # Create two folders
        folder1 = await folder_service.create_folder(name="folder1", parent_path="/")
        folder2 = await folder_service.create_folder(name="folder2", parent_path="/")

        # Move workflow to first folder
        workflow = await folder_service.move_workflow(workflow_id, folder1)
        assert workflow.folder_id == folder1.id

        # Move workflow to second folder
        workflow = await folder_service.move_workflow(workflow_id, folder2)
        assert workflow.folder_id == folder2.id

        # Verify workflow is in the second folder
        workflows_in_folder1 = await folder_service.get_workflows_in_folder(folder1.id)
        assert len(workflows_in_folder1) == 0

        workflows_in_folder2 = await folder_service.get_workflows_in_folder(folder2.id)
        assert len(workflows_in_folder2) == 1
        assert workflows_in_folder2[0].id == workflow_id

    async def test_get_directory_items_returns_real_direct_item_counts(
        self,
        folder_service: WorkflowFolderService,
        session: AsyncSession,
        svc_workspace: Workspace,
    ) -> None:
        """Folder rows should report direct child counts, not boolean presence."""
        parent = await folder_service.create_folder(name="parent", parent_path="/")
        child_a = await folder_service.create_folder(
            name="child-a", parent_path="/parent/"
        )
        await folder_service.create_folder(name="child-b", parent_path="/parent/")
        await folder_service.create_folder(
            name="grandchild", parent_path="/parent/child-a/"
        )

        session.add_all(
            [
                Workflow(
                    title=f"workflow-{i}",
                    workspace_id=svc_workspace.id,
                    description="",
                    status="active",
                    folder_id=parent.id,
                )
                for i in range(3)
            ]
        )
        session.add(
            Workflow(
                title="nested-workflow",
                workspace_id=svc_workspace.id,
                description="",
                status="active",
                folder_id=child_a.id,
            )
        )
        await session.commit()

        directory_items = await folder_service.get_directory_items("/")
        parent_item = next(
            item
            for item in directory_items
            if item.type == "folder" and item.id == parent.id
        )
        assert parent_item.num_items == 5
        assert parent_item.num_workflows == 4

        child_items = await folder_service.get_directory_items("/parent/")
        counts = {
            item.name: item.num_items for item in child_items if item.type == "folder"
        }
        assert counts == {"child-a": 2, "child-b": 0}
        workflow_counts = {
            item.name: item.num_workflows
            for item in child_items
            if item.type == "folder"
        }
        assert workflow_counts == {"child-a": 1, "child-b": 0}


@pytest.mark.anyio
async def test_get_workflow_titles_returns_only_existing_workflows(
    folder_service: WorkflowFolderService, workflow_id: WorkflowID
) -> None:
    missing = WorkflowUUID.new_uuid4()

    titles = await folder_service.get_workflow_titles(
        {WorkflowUUID.new(workflow_id), missing}
    )

    assert titles == {WorkflowUUID.new(workflow_id): "test-workflow"}
    assert await folder_service.get_managed_workflow_ids(titles.keys()) == set()
