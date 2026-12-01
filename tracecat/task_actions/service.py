from __future__ import annotations

import uuid
from typing import Any

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tracecat.authz.controls import require_scope
from tracecat.db.models import CaseTask, TaskAction, Workflow
from tracecat.dsl.common import DSLEntrypoint, DSLInput
from tracecat.dsl.schemas import ActionStatement
from tracecat.exceptions import (
    RegistryLockInvalidDataError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import AnyWorkflowID, WorkflowUUID
from tracecat.pagination import Page, PageParams, paginate
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.registry.actions.types import IndexEntry
from tracecat.registry.lock.service import RegistryLockService
from tracecat.registry.lock.types import RegistryLock
from tracecat.service import BaseWorkspaceService
from tracecat.task_actions.enums import (
    TaskActionErrorCode,
    TaskActionKind,
    TaskActionSortBy,
)
from tracecat.task_actions.schemas import TaskActionCreate, TaskActionRead
from tracecat.task_actions.types import TaskActionRunTarget
from tracecat.workflow.management.definitions import WorkflowDefinitionsService

ACTION_RUN_REF = "run"


def _name_expr() -> sa.ColumnElement[str]:
    return sa.func.lower(
        sa.func.coalesce(Workflow.title, TaskAction.action_name, ""), type_=sa.String()
    )


class TaskActionsService(BaseWorkspaceService):
    """Workflows and registry actions that case tasks and comment commands may run."""

    service_name = "task_actions"

    @require_scope("case:read")
    async def list_task_actions(
        self,
        *,
        page: PageParams,
        search: str | None = None,
        kind: TaskActionKind | None = None,
        sort_by: TaskActionSortBy = TaskActionSortBy.NAME,
        descending: bool = False,
    ) -> Page[TaskActionRead]:
        """List the workspace's task actions, one page at a time."""
        statement = (
            select(TaskAction)
            .outerjoin(Workflow, Workflow.id == TaskAction.workflow_id)
            .where(TaskAction.workspace_id == self.workspace_id)
        )
        if kind is not None:
            statement = statement.where(TaskAction.kind == kind.value)
        if search and (term := search.strip()):
            pattern = f"%{term}%"
            statement = statement.where(
                sa.or_(
                    Workflow.title.ilike(pattern, escape="\\"),
                    Workflow.alias.ilike(pattern, escape="\\"),
                    TaskAction.action_name.ilike(pattern, escape="\\"),
                )
            )
        match sort_by:
            case TaskActionSortBy.NAME:
                key = _name_expr()
                sort_key = key.desc() if descending else key.asc()
            case TaskActionSortBy.CREATED_AT:
                column = TaskAction.created_at
                sort_key = column.desc() if descending else column.asc()
            case TaskActionSortBy.UPDATED_AT:
                column = TaskAction.updated_at
                sort_key = column.desc() if descending else column.asc()
        rows = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(sort_key, TaskAction.id.asc()),
        )
        return Page(
            items=await self.to_read(rows.items),
            next_cursor=rows.next_cursor,
            prev_cursor=rows.prev_cursor,
        )

    async def to_read(self, task_actions: list[TaskAction]) -> list[TaskActionRead]:
        """Build read models, loading registry metadata and task counts in bulk."""
        if not task_actions:
            return []
        action_names = {
            task_action.action_name
            for task_action in task_actions
            if task_action.action_name is not None
        }
        entries: dict[str, IndexEntry] = {}
        if action_names:
            indexed = await RegistryActionsService(
                self.session, role=self.role
            ).list_actions_from_index(
                include_marked=True, include_keys=action_names, include_locked=True
            )
            entries = {f"{entry.namespace}.{entry.name}": entry for entry, _ in indexed}
        counts_result = await self.session.execute(
            select(CaseTask.task_action_id, sa.func.count())
            .where(
                CaseTask.workspace_id == self.workspace_id,
                CaseTask.task_action_id.in_([ta.id for ta in task_actions]),
            )
            .group_by(CaseTask.task_action_id)
        )
        counts = dict(counts_result.tuples().all())

        items: list[TaskActionRead] = []
        for task_action in task_actions:
            common = {
                "id": task_action.id,
                "kind": TaskActionKind(task_action.kind),
                "args": task_action.args,
                "task_count": counts.get(task_action.id, 0),
                "created_at": task_action.created_at,
                "updated_at": task_action.updated_at,
            }
            if (workflow := task_action.workflow) is not None:
                items.append(
                    TaskActionRead(
                        **common,
                        title=workflow.title,
                        description=workflow.description or None,
                        workflow_id=WorkflowUUID.new(workflow.id).short(),
                        workflow_alias=workflow.alias,
                        workflow_published=workflow.version is not None,
                    )
                )
                continue
            action_name = task_action.action_name or ""
            entry = entries.get(action_name)
            items.append(
                TaskActionRead(
                    **common,
                    title=(entry.default_title if entry else None) or action_name,
                    description=(entry.description or None) if entry else None,
                    action_name=action_name,
                    action_type=entry.action_type if entry else None,
                    action_group=entry.display_group if entry else None,
                    available=entry is not None,
                )
            )
        return items

    async def get_task_action(self, task_action_id: uuid.UUID) -> TaskAction:
        task_action = await self.session.scalar(
            select(TaskAction).where(
                TaskAction.workspace_id == self.workspace_id,
                TaskAction.id == task_action_id,
            )
        )
        if task_action is None:
            raise TracecatNotFoundError(f"Task action {task_action_id} not found")
        return task_action

    async def require_for_workflow(self, workflow_id: AnyWorkflowID) -> TaskAction:
        """Return the task action for a workflow, or reject the workflow."""
        task_action = await self.session.scalar(
            select(TaskAction).where(
                TaskAction.workspace_id == self.workspace_id,
                TaskAction.workflow_id == WorkflowUUID.new(workflow_id),
            )
        )
        if task_action is None:
            raise TracecatValidationError(
                "Workflow is not a task action. Add it under Tasks first.",
                detail={"code": TaskActionErrorCode.NOT_A_TASK_ACTION.value},
            )
        return task_action

    @require_scope("workflow:update")
    async def create_task_action(self, params: TaskActionCreate) -> TaskAction:
        """Add a workflow or registry action to the workspace's task actions."""
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "workspace_id": self.workspace_id,
        }
        if params.workflow_id is not None:
            workflow_id = WorkflowUUID.new(params.workflow_id)
            exists = await self.session.scalar(
                select(Workflow.id).where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.id == workflow_id,
                )
            )
            if exists is None:
                raise TracecatNotFoundError("Workflow not found")
            values |= {
                "kind": TaskActionKind.WORKFLOW.value,
                "workflow_id": workflow_id,
            }
        else:
            assert params.action_name is not None
            await self._resolve_lock(params.action_name)
            values |= {
                "kind": TaskActionKind.ACTION.value,
                "action_name": params.action_name,
                "args": params.args,
            }
        created_id = await self.session.scalar(
            pg_insert(TaskAction)
            .values(**values)
            .on_conflict_do_nothing()
            .returning(TaskAction.id)
        )
        if created_id is None:
            raise TracecatConflictError(
                "Already a task action",
                detail={"code": TaskActionErrorCode.ALREADY_EXISTS.value},
            )
        await self.session.commit()
        return await self.get_task_action(created_id)

    @require_scope("workflow:update")
    async def update_task_action_args(
        self, task_action_id: uuid.UUID, args: dict[str, Any] | None
    ) -> TaskAction:
        task_action = await self.get_task_action(task_action_id)
        if task_action.kind != TaskActionKind.ACTION.value:
            raise TracecatValidationError("args apply to actions only")
        task_action.args = args
        await self.session.commit()
        await self.session.refresh(task_action)
        return task_action

    @require_scope("workflow:update")
    async def delete_task_action(self, task_action_id: uuid.UUID) -> None:
        """Remove a task action that no case task uses."""
        task_action = await self.get_task_action(task_action_id)
        # Wait out any task that is being linked right now, so the usage check
        # below sees it instead of the delete nulling the new link
        await self.session.execute(
            select(TaskAction.id)
            .where(TaskAction.id == task_action.id)
            .with_for_update()
        )
        task_ids = (
            await self.session.scalars(
                select(CaseTask.id)
                .where(
                    CaseTask.workspace_id == self.workspace_id,
                    # A task written by an app version from before task
                    # actions links its workflow through workflow_id only
                    sa.or_(
                        CaseTask.task_action_id == task_action.id,
                        sa.and_(
                            sa.literal(task_action.workflow_id is not None),
                            CaseTask.workflow_id == task_action.workflow_id,
                        ),
                    ),
                )
                .limit(20)
            )
        ).all()
        if task_ids:
            raise TracecatConflictError(
                "Task action is used by case tasks",
                detail={
                    "code": TaskActionErrorCode.IN_USE.value,
                    "referenced_by": [str(task_id) for task_id in task_ids],
                },
            )
        await self.session.delete(task_action)
        await self.session.commit()

    async def _resolve_lock(self, action_name: str) -> RegistryLock:
        try:
            return await RegistryLockService(
                self.session, role=self.role
            ).resolve_lock_with_bindings({action_name})
        except RegistryLockInvalidDataError as e:
            raise TracecatValidationError(
                f"Action {action_name!r} is not available in this workspace"
            ) from e

    async def build_run_target(self, task_action: TaskAction) -> TaskActionRunTarget:
        """Resolve what to start for a run of this task action.

        A workflow runs its published definition. An action runs as a one-step
        workflow whose ID is the task action's ID, so its runs list and
        correlate the way workflow runs do. The action's arguments are the
        task action's saved ``args``, which read the run's inputs from
        ``TRIGGER``.
        """
        if task_action.kind == TaskActionKind.WORKFLOW.value:
            if task_action.workflow_id is None:
                raise TracecatValidationError("Task action has no workflow")
            wf_id = WorkflowUUID.new(task_action.workflow_id)
            defn = await WorkflowDefinitionsService(
                self.session, role=self.role
            ).get_definition_by_workflow_id(
                wf_id, load_relationships=False, load_workflow=True
            )
            if defn is None or not defn.content:
                raise TracecatValidationError("Workflow is not published")
            workflow = defn.workflow
            return TaskActionRunTarget(
                wf_id=wf_id,
                dsl=DSLInput.model_validate(defn.content),
                registry_lock=(
                    RegistryLock.model_validate(defn.registry_lock)
                    if defn.registry_lock
                    else None
                ),
                title=workflow.title if workflow else defn.content.get("title", ""),
                alias=workflow.alias if workflow else None,
            )

        action_name = task_action.action_name
        if action_name is None:
            raise TracecatValidationError("Task action has no action")
        registry_lock = await self._resolve_lock(action_name)
        args = dict(task_action.args or {})
        dsl = DSLInput(
            title=action_name,
            description=f"Task action run of {action_name}",
            entrypoint=DSLEntrypoint(ref=ACTION_RUN_REF),
            actions=[
                ActionStatement(ref=ACTION_RUN_REF, action=action_name, args=args)
            ],
            returns=f"${{{{ ACTIONS.{ACTION_RUN_REF}.result }}}}",
        )
        return TaskActionRunTarget(
            wf_id=WorkflowUUID.new(task_action.id),
            dsl=dsl,
            registry_lock=registry_lock,
            title=action_name,
            alias=None,
        )
