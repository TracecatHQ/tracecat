from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from enum import StrEnum
from typing import Literal

import sqlalchemy as sa
from sqlalchemy import and_, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from tracecat.authz.controls import has_scope, require_scope
from tracecat.case_types.references import ensure_workflows_not_referenced
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import (
    CaseTrigger,
    Schedule,
    Webhook,
    Workflow,
    WorkflowDefinition,
    WorkflowFolder,
)
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.identifiers import WorkflowID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.managed_resources.guard import (
    bypass_active,
    ensure_none_managed,
    ensure_unmanaged,
    managed_local_ids,
)
from tracecat.service import BaseWorkspaceService
from tracecat.tags.schemas import TagRead
from tracecat.workflow.management.folders.schemas import (
    DirectoryItem,
    FolderDirectoryItem,
    WorkflowDirectoryItem,
)
from tracecat.workflow.management.schemas import (
    WorkflowDefinitionReadMinimal,
    WorkflowTriggerSummary,
)
from tracecat.workflow.management.types import build_workflow_trigger_summary
from tracecat.workspace_sync.enums import SyncResourceType


class WorkflowFolderErrorCode(StrEnum):
    """Machine-readable workflow folder validation error codes."""

    CONFLICT = "workflow_folder_conflict"
    NOT_FOUND = "workflow_folder_not_found"
    PARENT_NOT_FOUND = "workflow_folder_parent_not_found"
    INVALID = "workflow_folder_invalid"


class WorkflowFolderService(BaseWorkspaceService):
    """Service for managing workflow folders using materialized path pattern."""

    service_name = "workflow_folders"

    @staticmethod
    def _normalize_folder_path(path: str) -> str:
        """Normalize folder paths to materialized-path format."""
        if not path or path == "/":
            return "/"
        return path if path.endswith("/") else f"{path}/"

    @staticmethod
    def _folder_validation_error(
        message: str,
        *,
        code: WorkflowFolderErrorCode,
    ) -> TracecatValidationError:
        return TracecatValidationError(message, detail={"code": code.value})

    @staticmethod
    def _normalize_folder_name(name: str) -> str:
        """Trim folder names and reject blank values."""
        normalized_name = name.strip()
        if not normalized_name:
            raise WorkflowFolderService._folder_validation_error(
                "Folder name cannot be empty",
                code=WorkflowFolderErrorCode.INVALID,
            )
        if "/" in normalized_name:
            raise WorkflowFolderService._folder_validation_error(
                "Folder name cannot contain slashes",
                code=WorkflowFolderErrorCode.INVALID,
            )
        return normalized_name

    @classmethod
    def _get_parent_path(cls, path: str) -> str:
        """Return the immediate parent path for a normalized folder path."""
        path = cls._normalize_folder_path(path)
        if path == "/":
            return "/"

        parent_path, _, _ = path.rstrip("/").rpartition("/")
        return f"{parent_path}/" if parent_path else "/"

    async def _write_folder_change(
        self,
        *,
        conflict_path: str,
        commit: bool,
        old_path: str | None = None,
    ) -> None:
        """Persist a folder write and translate unique conflicts cleanly."""
        try:
            if old_path is not None and old_path != conflict_path:
                await self._update_descendant_paths(old_path, conflict_path)
            if commit:
                await self.session.commit()
            else:
                await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            if not is_unique_violation(exc, "uq_workflow_folder_path_workspace"):
                raise
            raise self._folder_validation_error(
                f"Folder {conflict_path} already exists",
                code=WorkflowFolderErrorCode.CONFLICT,
            ) from exc

    @require_scope("workflow:create")
    async def create_folder(
        self, name: str, parent_path: str = "/", commit: bool = True
    ) -> WorkflowFolder:
        """Create a new workflow folder.

        Args:
            name: The name of the folder
            parent_path: Path of the parent folder, defaults to root

        Returns:
            The created folder
        """
        normalized_name = self._normalize_folder_name(name)

        parent_path = self._normalize_folder_path(parent_path)

        # Ensure parent path exists if not root
        if parent_path != "/":
            # We want to create the nested folders if not
            parent_exists = await self._folder_path_exists(parent_path)
            if not parent_exists:
                raise self._folder_validation_error(
                    f"Parent path {parent_path} not found",
                    code=WorkflowFolderErrorCode.PARENT_NOT_FOUND,
                )

        # Create full path
        full_path = (
            f"{parent_path}{normalized_name}/"
            if parent_path != "/"
            else f"/{normalized_name}/"
        )

        # Check if path already exists
        path_exists = await self._folder_path_exists(full_path)
        if path_exists:
            raise self._folder_validation_error(
                f"Folder {full_path} already exists",
                code=WorkflowFolderErrorCode.CONFLICT,
            )

        folder = WorkflowFolder(
            name=normalized_name,
            path=full_path,
            workspace_id=self.workspace_id,
        )
        self.session.add(folder)
        await self._write_folder_change(conflict_path=full_path, commit=commit)
        await self.session.refresh(folder)
        return folder

    async def get_folder(self, folder_id: uuid.UUID) -> WorkflowFolder | None:
        """Get a folder by ID.

        Args:
            folder_id: The ID of the folder

        Returns:
            The folder or None if not found
        """
        statement = select(WorkflowFolder).where(
            WorkflowFolder.workspace_id == self.workspace_id,
            WorkflowFolder.id == folder_id,
        )
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    async def get_folder_by_path(self, path: str) -> WorkflowFolder | None:
        """Get a folder by its path.

        Args:
            path: The path of the folder

        Returns:
            The folder or None if not found
        """
        path = self._normalize_folder_path(path)

        statement = select(WorkflowFolder).where(
            WorkflowFolder.workspace_id == self.workspace_id,
            WorkflowFolder.path == path,
        )
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    async def list_folders(self, parent_path: str = "/") -> Sequence[WorkflowFolder]:
        """List all folders within the specified parent path subtree, or all folders if no path is specified.

        Args:
            parent_path: Optional path of the parent folder. If None or "/", lists all folders.
                         Otherwise, lists all folders whose path starts with parent_path.

        Returns:
            List of folders within the specified subtree or all folders.
        """
        parent_path = self._normalize_folder_path(parent_path)

        statement = select(WorkflowFolder).where(
            WorkflowFolder.workspace_id == self.workspace_id,
            WorkflowFolder.path.startswith(parent_path, autoescape=True),
        )

        # Execute the query and return all matching folders
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def get_workflows_in_folder(
        self, folder_id: uuid.UUID | None = None
    ) -> Sequence[Workflow]:
        """Get workflows in the specified folder.

        If folder_id is None, returns workflows not in any folder.

        Args:
            folder_id: Optional ID of the folder

        Returns:
            List of workflows in the folder
        """
        statement = select(Workflow).where(
            Workflow.workspace_id == self.workspace_id,
            Workflow.folder_id == folder_id,
        )
        result = await self.session.execute(statement)
        return result.scalars().all()

    @require_scope("workflow:read")
    async def get_workflow_titles(
        self, workflow_ids: Collection[WorkflowUUID]
    ) -> dict[WorkflowUUID, str]:
        """Return titles of the given workflows that exist in this workspace."""
        if not workflow_ids:
            return {}
        result = await self.session.execute(
            select(Workflow.id, Workflow.title).where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id.in_(workflow_ids),
            )
        )
        return {
            WorkflowUUID.new(workflow_id): title
            for workflow_id, title in result.tuples().all()
        }

    @require_scope("workflow:read")
    async def get_managed_workflow_ids(
        self, workflow_ids: Collection[WorkflowUUID]
    ) -> set[uuid.UUID]:
        """Return which of the given workflows are locked by workspace sync."""
        if bypass_active():
            return set()
        return await managed_local_ids(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.WORKFLOW,
            local_ids=workflow_ids,
        )

    @require_scope("workflow:update")
    async def move_workflow(
        self, workflow_id: WorkflowID, folder: WorkflowFolder | None = None
    ) -> Workflow:
        """Move a workflow to a different folder.

        Args:
            workflow_id: ID of the workflow to move
            folder_id: ID of the destination folder

        Returns:
            The updated workflow
        """
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.WORKFLOW,
            local_id=WorkflowUUID.new(workflow_id),
        )
        # Update the workflow
        statement = select(Workflow).where(
            Workflow.workspace_id == self.workspace_id,
            Workflow.id == workflow_id,
        )
        result = await self.session.execute(statement)
        workflow = result.scalar_one_or_none()
        if not workflow:
            raise TracecatNotFoundError(f"Workflow {workflow_id} not found")

        workflow.folder_id = folder.id if folder else None

        self.session.add(workflow)
        await self.session.commit()
        await self.session.refresh(workflow)
        return workflow

    @require_scope("workflow:update")
    async def rename_folder(
        self, folder_id: uuid.UUID, new_name: str
    ) -> WorkflowFolder:
        """Rename a folder. Updates the folder name and path.

        Args:
            folder_id: ID of the folder to rename
            new_name: New name for the folder

        Returns:
            The updated folder
        """
        normalized_name = self._normalize_folder_name(new_name)

        folder = await self.get_folder(folder_id)
        if not folder:
            raise self._folder_validation_error(
                f"Folder {folder_id} not found",
                code=WorkflowFolderErrorCode.NOT_FOUND,
            )

        old_path = folder.path
        parent_path = self._get_parent_path(folder.path)

        # Create the new path
        new_path = (
            f"{parent_path}{normalized_name}/"
            if parent_path != "/"
            else f"/{normalized_name}/"
        )

        # Check if new path already exists
        if new_path != old_path:
            path_exists = await self._folder_path_exists(new_path)
            if path_exists:
                raise self._folder_validation_error(
                    f"Folder {new_path} already exists",
                    code=WorkflowFolderErrorCode.CONFLICT,
                )

        # Update this folder
        folder.name = normalized_name
        folder.path = new_path
        self.session.add(folder)

        await self._write_folder_change(
            conflict_path=new_path, commit=True, old_path=old_path
        )
        await self.session.refresh(folder)
        return folder

    @require_scope("workflow:update")
    async def move_folder(
        self, folder_id: uuid.UUID, new_parent_id: uuid.UUID | None
    ) -> WorkflowFolder:
        """Move a folder to a different parent.

        Args:
            folder_id: ID of the folder to move
            new_parent_id: ID of the new parent folder, or None for root

        Returns:
            The updated folder
        """
        folder = await self.get_folder(folder_id)
        if not folder:
            raise self._folder_validation_error(
                f"Folder {folder_id} not found",
                code=WorkflowFolderErrorCode.NOT_FOUND,
            )

        # Determine new parent path
        new_parent_path = "/"
        if new_parent_id is not None:
            new_parent = await self.get_folder(new_parent_id)
            if not new_parent:
                raise self._folder_validation_error(
                    f"Parent folder {new_parent_id} not found",
                    code=WorkflowFolderErrorCode.PARENT_NOT_FOUND,
                )
            new_parent_path = new_parent.path

            # Check if we're trying to make a folder its own descendant
            if folder.path == new_parent_path:
                raise self._folder_validation_error(
                    "Cannot make a folder its own child",
                    code=WorkflowFolderErrorCode.INVALID,
                )

            # Check if new parent is a descendant of the folder (would create a cycle)
            if new_parent.path.startswith(folder.path):
                raise self._folder_validation_error(
                    "Cannot create cyclic folder structure",
                    code=WorkflowFolderErrorCode.INVALID,
                )

        old_path = folder.path
        old_name = folder.name

        # Create the new path
        new_path = (
            f"{new_parent_path}{old_name}/"
            if new_parent_path != "/"
            else f"/{old_name}/"
        )

        # Check if new path already exists
        if new_path != old_path:
            path_exists = await self._folder_path_exists(new_path)
            if path_exists:
                raise self._folder_validation_error(
                    f"Folder {new_path} already exists",
                    code=WorkflowFolderErrorCode.CONFLICT,
                )

        # Update this folder
        folder.path = new_path
        self.session.add(folder)

        await self._write_folder_change(
            conflict_path=new_path, commit=True, old_path=old_path
        )
        await self.session.refresh(folder)
        return folder

    @require_scope("workflow:delete")
    async def delete_folder(
        self,
        folder_id: uuid.UUID,
        recursive: bool = False,
        delete_workflows: bool = False,
    ) -> None:
        """Delete a folder.

        Args:
            folder_id: ID of the folder to delete
            recursive: If True, also delete subfolders. Contained workflows are
                moved to root unless `delete_workflows` is set.
                If False, will fail if folder has children or workflows
            delete_workflows: With `recursive`, delete every workflow in the
                folder subtree, including its schedules.
        """
        folder = await self.get_folder(folder_id)
        if not folder:
            raise self._folder_validation_error(
                f"Folder {folder_id} not found",
                code=WorkflowFolderErrorCode.NOT_FOUND,
            )

        # Prevent deletion of root folder
        if folder.path == "/":
            raise self._folder_validation_error(
                "Cannot delete root folder",
                code=WorkflowFolderErrorCode.INVALID,
            )

        if not recursive:
            # Check if folder has children or workflows
            has_children = await self._has_children(folder.path)
            has_workflows = await self._has_workflows(folder_id)

            if has_children or has_workflows:
                raise self._folder_validation_error(
                    "Folder is not empty. Please move or delete its contents first.",
                    code=WorkflowFolderErrorCode.INVALID,
                )
        else:
            folder_ids = select(WorkflowFolder.id).where(
                WorkflowFolder.workspace_id == self.workspace_id,
                WorkflowFolder.path.startswith(folder.path, autoescape=True),
            )
            # Moving or deleting the subtree's workflows edits each one, so
            # a managed workflow anywhere in it blocks the delete.
            await ensure_none_managed(
                self.session,
                workspace_id=self.workspace_id,
                resource_type=SyncResourceType.WORKFLOW,
                local_ids=list(
                    await self.session.scalars(
                        select(Workflow.id).where(
                            Workflow.workspace_id == self.workspace_id,
                            Workflow.folder_id.in_(folder_ids),
                        )
                    )
                ),
            )
            if delete_workflows:
                await self._delete_workflows_in_folders(folder_ids)
                # Those deletes commit, which releases the ownership lock the
                # check above took. Check again so it is held through the move.
                await ensure_none_managed(
                    self.session,
                    workspace_id=self.workspace_id,
                    resource_type=SyncResourceType.WORKFLOW,
                    local_ids=list(
                        await self.session.scalars(
                            select(Workflow.id).where(
                                Workflow.workspace_id == self.workspace_id,
                                Workflow.folder_id.in_(folder_ids),
                            )
                        )
                    ),
                )
            await self.session.execute(
                sa.update(Workflow)
                .where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.folder_id.in_(folder_ids),
                )
                .values(folder_id=None)
                .execution_options(synchronize_session=False)
            )
            await self.session.execute(
                sa.delete(WorkflowFolder)
                .where(
                    WorkflowFolder.workspace_id == self.workspace_id,
                    WorkflowFolder.path.startswith(folder.path, autoescape=True),
                    WorkflowFolder.path != folder.path,
                )
                .execution_options(synchronize_session=False)
            )

        # Delete the folder
        await self.session.delete(folder)
        await self.session.commit()

    async def _delete_workflows_in_folders(
        self, folder_ids: sa.Select[tuple[uuid.UUID]]
    ) -> None:
        # Imported here to avoid a circular import with the management service.
        from tracecat.workflow.management.management import WorkflowsManagementService

        result = await self.session.execute(
            select(Workflow.id).where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.folder_id.in_(folder_ids),
            )
        )
        workflow_ids = list(result.scalars().all())
        # Each delete below commits, so check every workflow before the first
        await ensure_workflows_not_referenced(
            self.session,
            self.workspace_id,
            workflow_ids,
            show_names=has_scope(self.role.scopes or frozenset(), "case:read"),
        )
        management = WorkflowsManagementService(self.session, role=self.role)
        for workflow_id in workflow_ids:
            # Checked together above: one of these may revert another
            await management.delete_workflow(
                WorkflowUUID.new(workflow_id), check_references=False
            )

    async def get_folder_tree(self, root_path: str = "/") -> Sequence[WorkflowFolder]:
        """Get the full folder tree starting from the given root path.

        Args:
            root_path: Path of the root folder, defaults to "/"

        Returns:
            List of folders in the tree
        """
        root_path = self._normalize_folder_path(root_path)

        statement = (
            select(WorkflowFolder)
            .where(
                WorkflowFolder.workspace_id == self.workspace_id,
                or_(
                    WorkflowFolder.path.startswith(root_path, autoescape=True),
                    WorkflowFolder.path == root_path,
                ),
            )
            .order_by(WorkflowFolder.path)
        )

        result = await self.session.execute(statement)
        return result.scalars().all()

    async def _folder_path_exists(self, path: str) -> bool:
        """Check if a folder path exists."""
        path = self._normalize_folder_path(path)
        exists_clause = sa.exists().where(
            WorkflowFolder.workspace_id == self.workspace_id,
            WorkflowFolder.path == path,
        )
        return bool(await self.session.scalar(select(exists_clause)))

    async def _has_children(self, path: str) -> bool:
        """Check if a folder has any child folders."""
        path = self._normalize_folder_path(path)

        statement = select(
            sa.exists().where(
                WorkflowFolder.workspace_id == self.workspace_id,
                WorkflowFolder.path.startswith(path, autoescape=True),
                WorkflowFolder.path != path,
            )
        )
        result = await self.session.execute(statement)
        return bool(result.scalar_one())

    async def _has_workflows(self, folder_id: uuid.UUID) -> bool:
        """Check if a folder contains any workflows."""
        statement = (
            select(func.count())
            .select_from(Workflow)
            .where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.folder_id == folder_id,
            )
        )
        result = await self.session.execute(statement)
        return result.scalar_one() > 0

    async def _count_workflows_by_folder(
        self, folder_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        """Count workflows directly contained in each of the given folders."""
        if not folder_ids:
            return {}
        statement = (
            select(Workflow.folder_id, func.count(Workflow.id))
            .where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.folder_id.in_(folder_ids),
            )
            .group_by(Workflow.folder_id)
        )
        result = await self.session.execute(statement)
        return {
            folder_id: count
            for folder_id, count in result.tuples().all()
            if folder_id is not None
        }

    async def _count_child_folders_by_path(
        self, folder_paths: Sequence[str]
    ) -> dict[str, int]:
        """Count direct child folders for each of the given folder paths."""
        if not folder_paths:
            return {}
        parent_paths = set(folder_paths)
        # All folders here share a parent, so direct children sit one level below.
        child_depth = next(iter(parent_paths)).count("/") + 1
        statement = select(WorkflowFolder.path).where(
            WorkflowFolder.workspace_id == self.workspace_id,
            or_(
                *(
                    WorkflowFolder.path.startswith(parent_path, autoescape=True)
                    for parent_path in parent_paths
                )
            ),
            func.length(WorkflowFolder.path)
            - func.length(func.replace(WorkflowFolder.path, "/", ""))
            == child_depth,
        )
        result = await self.session.execute(statement)
        counts: dict[str, int] = {}
        for child_path in result.scalars().all():
            parent_path = self._get_parent_path(child_path)
            if parent_path in parent_paths:
                counts[parent_path] = counts.get(parent_path, 0) + 1
        return counts

    async def _count_workflows_in_subtrees(
        self, folder_paths: Sequence[str]
    ) -> dict[str, int]:
        """Count workflows anywhere under each of the given sibling folder paths."""
        if not folder_paths:
            return {}
        parent_paths = set(folder_paths)
        # All folders here share a parent, so each subtree root has the same depth.
        root_depth = next(iter(parent_paths)).count("/")
        statement = (
            select(WorkflowFolder.path, func.count(Workflow.id))
            .join(Workflow, Workflow.folder_id == WorkflowFolder.id)
            .where(
                WorkflowFolder.workspace_id == self.workspace_id,
                Workflow.workspace_id == self.workspace_id,
                or_(
                    *(
                        WorkflowFolder.path.startswith(parent_path, autoescape=True)
                        for parent_path in parent_paths
                    )
                ),
            )
            .group_by(WorkflowFolder.path)
        )
        result = await self.session.execute(statement)
        counts: dict[str, int] = {}
        for folder_path, count in result.tuples().all():
            segments = folder_path.split("/")
            root_path = "/".join(segments[:root_depth]) + "/"
            if root_path in parent_paths:
                counts[root_path] = counts.get(root_path, 0) + count
        return counts

    async def _get_descendants(self, path: str) -> Sequence[WorkflowFolder]:
        """Get all descendant folders of a given path."""
        path = self._normalize_folder_path(path)

        statement = select(WorkflowFolder).where(
            WorkflowFolder.workspace_id == self.workspace_id,
            WorkflowFolder.path.startswith(path, autoescape=True),
            WorkflowFolder.path != path,
        )
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def _update_descendant_paths(self, old_path: str, new_path: str) -> None:
        """Update all descendant materialized paths after a folder path changes."""
        old_path = self._normalize_folder_path(old_path)
        new_path = self._normalize_folder_path(new_path)
        await self.session.execute(
            sa.update(WorkflowFolder)
            .where(
                WorkflowFolder.workspace_id == self.workspace_id,
                WorkflowFolder.path.startswith(old_path, autoescape=True),
                WorkflowFolder.path != old_path,
            )
            .values(
                path=func.concat(
                    new_path,
                    func.substring(WorkflowFolder.path, len(old_path) + 1),
                )
            )
            .execution_options(synchronize_session="fetch")
        )

    async def get_directory_items(
        self, path: str = "/", *, order_by: Literal["asc", "desc"] = "desc"
    ) -> Sequence[DirectoryItem]:
        """Get all directory items (workflows and folders) in the given path.

        Args:
            path: The folder path to list items from. Use "/" for root level items.

        Returns:
            Sequence of DirectoryItems (workflows and folders) in the path
        """
        path = self._normalize_folder_path(path)

        # Subquery to get the latest definition for each workflow
        latest_defn_subq = (
            select(
                WorkflowDefinition.workflow_id,
                sa.func.max(WorkflowDefinition.version).label("latest_version"),
            )
            .group_by(cast(WorkflowDefinition.workflow_id, sa.UUID))
            .subquery()
        )

        schedule_count_subq = (
            select(
                Schedule.workflow_id.label("workflow_id"),
                sa.func.count(Schedule.id).label("online_schedule_count"),
            )
            .where(Schedule.status == "online")
            .group_by(Schedule.workflow_id)
            .subquery()
        )
        ranked_schedule_subq = select(
            Schedule.workflow_id.label("workflow_id"),
            Schedule.cron.label("schedule_cron"),
            Schedule.every.label("schedule_every"),
            sa.func.row_number()
            .over(
                partition_by=Schedule.workflow_id,
                order_by=(
                    sa.case((Schedule.status == "online", 0), else_=1).asc(),
                    Schedule.updated_at.desc(),
                    Schedule.id.desc(),
                ),
            )
            .label("row_num"),
        ).subquery()
        schedule_preview_subq = (
            select(
                ranked_schedule_subq.c.workflow_id,
                ranked_schedule_subq.c.schedule_cron,
                ranked_schedule_subq.c.schedule_every,
            )
            .where(ranked_schedule_subq.c.row_num == 1)
            .subquery()
        )
        webhook_summary_subq = (
            select(
                Webhook.workflow_id.label("workflow_id"),
                sa.func.bool_or(Webhook.status == "online").label("webhook_active"),
            )
            .group_by(Webhook.workflow_id)
            .subquery()
        )
        if path != "/":
            folder = await self.get_folder_by_path(path)
            if not folder:
                raise TracecatNotFoundError(f"Folder {path} not found")
            folder_id = folder.id
        else:
            folder_id = None

        workflow_statement = (
            select(
                Workflow,
                WorkflowDefinition.id,
                WorkflowDefinition.version,
                WorkflowDefinition.created_at,
                webhook_summary_subq.c.webhook_active,
                CaseTrigger.event_types.label("case_trigger_event_types"),
                schedule_count_subq.c.online_schedule_count,
                schedule_preview_subq.c.schedule_cron,
                schedule_preview_subq.c.schedule_every,
            )
            .where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.folder_id == folder_id,
            )
            .outerjoin(
                latest_defn_subq,
                cast(Workflow.id, sa.UUID) == latest_defn_subq.c.workflow_id,
            )
            .outerjoin(
                WorkflowDefinition,
                and_(
                    WorkflowDefinition.workflow_id == Workflow.id,
                    WorkflowDefinition.version == latest_defn_subq.c.latest_version,
                ),
            )
            .outerjoin(
                CaseTrigger,
                and_(
                    cast(Workflow.id, sa.UUID) == CaseTrigger.workflow_id,
                    CaseTrigger.status == "online",
                ),
            )
            .outerjoin(
                webhook_summary_subq,
                cast(Workflow.id, sa.UUID) == webhook_summary_subq.c.workflow_id,
            )
            .outerjoin(
                schedule_count_subq,
                cast(Workflow.id, sa.UUID) == schedule_count_subq.c.workflow_id,
            )
            .outerjoin(
                schedule_preview_subq,
                cast(Workflow.id, sa.UUID) == schedule_preview_subq.c.workflow_id,
            )
            .order_by(
                Workflow.created_at.desc()
                if order_by == "desc"
                else Workflow.created_at.asc()
            )
            .options(selectinload(Workflow.tags))
        )

        workflow_result = await self.session.execute(workflow_statement)
        workflows_with_defns = workflow_result.tuples().all()
        # For root path, get workflows with no folder_id
        if path == "/":
            # Get root-level folders
            folder_statement = (
                select(WorkflowFolder)
                .where(
                    WorkflowFolder.workspace_id == self.workspace_id,
                    func.length(WorkflowFolder.path)
                    - func.length(func.replace(WorkflowFolder.path, "/", ""))
                    == 2,  # folders with exactly two slashes
                )
                .order_by(WorkflowFolder.path)
            )
            folder_result = await self.session.execute(folder_statement)
            folders = folder_result.scalars().all()
        else:
            # Get direct child folders
            folder_statement = (
                select(WorkflowFolder)
                .where(
                    WorkflowFolder.workspace_id == self.workspace_id,
                    WorkflowFolder.path.startswith(path, autoescape=True),
                    WorkflowFolder.path != path,
                    ~WorkflowFolder.path.like(f"{path}%/%/"),  # Exclude nested folders
                )
                .order_by(WorkflowFolder.path)
            )
            folder_result = await self.session.execute(folder_statement)
            folders = folder_result.scalars().all()

        # Convert to directory items
        directory_items: list[DirectoryItem] = []

        workflow_counts_by_folder_id = await self._count_workflows_by_folder(
            [folder.id for folder in folders]
        )
        child_folder_counts_by_path = await self._count_child_folders_by_path(
            [folder.path for folder in folders]
        )
        subtree_workflow_counts_by_path = await self._count_workflows_in_subtrees(
            [folder.path for folder in folders]
        )

        for folder in folders:
            num_items = child_folder_counts_by_path.get(
                folder.path, 0
            ) + workflow_counts_by_folder_id.get(folder.id, 0)

            directory_items.append(
                FolderDirectoryItem(
                    type="folder",
                    num_items=num_items,
                    num_workflows=subtree_workflow_counts_by_path.get(folder.path, 0),
                    id=folder.id,
                    name=folder.name,
                    path=folder.path,
                    workspace_id=folder.workspace_id,
                    created_at=folder.created_at,
                    updated_at=folder.updated_at,
                )
            )

        # Add workflows
        for (
            workflow,
            defn_id,
            defn_version,
            defn_created,
            webhook_active,
            case_trigger_event_types,
            online_schedule_count,
            schedule_cron,
            schedule_every,
        ) in workflows_with_defns:
            if all((defn_id, defn_version, defn_created)):
                latest_definition = WorkflowDefinitionReadMinimal(
                    id=defn_id,
                    version=defn_version,
                    created_at=defn_created,
                )
            else:
                latest_definition = None
            trigger_summary = build_workflow_trigger_summary(
                online_schedule_count=online_schedule_count,
                schedule_cron=schedule_cron,
                schedule_every=schedule_every,
                webhook_active=webhook_active,
                case_trigger_event_types=case_trigger_event_types,
            )
            directory_items.append(
                WorkflowDirectoryItem(
                    type="workflow",
                    id=WorkflowUUID.new(workflow.id).short(),
                    alias=workflow.alias,
                    created_at=workflow.created_at,
                    updated_at=workflow.updated_at,
                    version=workflow.version,
                    title=workflow.title,
                    description=workflow.description,
                    status=workflow.status,
                    latest_definition=latest_definition,
                    icon_url=workflow.icon_url,
                    tags=[
                        TagRead.model_validate(tag, from_attributes=True)
                        for tag in workflow.tags
                    ],
                    trigger_summary=(
                        WorkflowTriggerSummary.model_validate(
                            trigger_summary, from_attributes=True
                        )
                        if trigger_summary
                        else None
                    ),
                )
            )

        return directory_items
