from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from contextlib import asynccontextmanager
from typing import Any

import sqlalchemy as sa
from sqlalchemy import and_, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from temporalio.exceptions import WorkflowAlreadyStartedError

from tracecat.agent.approvals.enums import ApprovalStatus
from tracecat.agent.backends.registry import DEFAULT_AGENT_BACKEND
from tracecat.agent.session.schemas import AgentSessionCreate
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.authz.controls import require_scope
from tracecat.case_types.references import CaseTypeErrorCode, response_action_case_types
from tracecat.cases.agent_sessions.service import CaseAgentSessionInteractionService
from tracecat.cases.enums import CaseAgentSessionInteractionOperation
from tracecat.db.models import (
    AgentPreset,
    AgentSession,
    Approval,
    CaseTask,
    ResponseAction,
    ResponseActionCheck,
    ResponseActionRevert,
    Workflow,
)
from tracecat.dsl.common import DSLEntrypoint, DSLInput
from tracecat.dsl.enums import PlatformAction
from tracecat.dsl.schemas import ActionStatement
from tracecat.exceptions import (
    RegistryLockInvalidDataError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import (
    AnyWorkflowID,
    WorkflowUUID,
    exec_id_to_parts,
)
from tracecat.managed_resources.guard import ensure_unmanaged, hold_for_customer_write
from tracecat.pagination import Page, PageParams, paginate
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.registry.actions.types import IndexEntry
from tracecat.registry.lock.service import RegistryLockService
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.calls import (
    agent_call_args,
    validate_call_args,
    validate_prompt,
)
from tracecat.response_actions.defend import (
    defend_technique_ids_under,
    normalize_defend_technique_ids,
    to_defend_technique_read,
)
from tracecat.response_actions.enums import (
    DefendTactic,
    ResponseActionCallKind,
    ResponseActionErrorCode,
    ResponseActionKind,
    ResponseActionSortBy,
)
from tracecat.response_actions.refs import derive_ref, parse_identifier
from tracecat.response_actions.schemas import (
    LUCIDE_ICON_PREFIX,
    ResponseActionCall,
    ResponseActionCallRead,
    ResponseActionClassification,
    ResponseActionClassificationRead,
    ResponseActionCreate,
    ResponseActionRead,
    ResponseActionUpdate,
)
from tracecat.response_actions.types import (
    AgentRunSession,
    AgentSummary,
    ResponseActionCommonFields,
    ResponseActionRunTarget,
    ResponseActionTarget,
    RunKey,
    RunRevertState,
    StoredClassification,
    WorkflowSummary,
)
from tracecat.service import BaseWorkspaceService
from tracecat.workflow.management.definitions import WorkflowDefinitionsService
from tracecat.workspace_sync.enums import SyncResourceType

ACTION_RUN_REF = "run"


def _name_expr() -> sa.ColumnElement[str]:
    return sa.func.lower(
        sa.func.coalesce(
            ResponseAction.title, Workflow.title, ResponseAction.action_name, ""
        ),
        type_=sa.String(),
    )


def _has_call(kind: ResponseActionCallKind) -> sa.ColumnElement[bool]:
    """Whether a response action has a revert or a check."""
    match kind:
        case ResponseActionCallKind.REVERT:
            workflow_id = ResponseAction.revert_workflow_id
            action_name = ResponseAction.revert_action_name
            agent_preset_id = ResponseAction.revert_agent_preset_id
        case ResponseActionCallKind.CHECK:
            workflow_id = ResponseAction.check_workflow_id
            action_name = ResponseAction.check_action_name
            agent_preset_id = ResponseAction.check_agent_preset_id
    return sa.or_(
        workflow_id.is_not(None),
        action_name.is_not(None),
        agent_preset_id.is_not(None),
    )


def call_of(
    response_action: ResponseAction, kind: ResponseActionCallKind
) -> ResponseActionTarget:
    """What a revert or a check of a response action runs."""
    match kind:
        case ResponseActionCallKind.REVERT:
            return ResponseActionTarget(
                workflow_id=response_action.revert_workflow_id,
                action_name=response_action.revert_action_name,
                agent_preset_id=response_action.revert_agent_preset_id,
                prompt=response_action.revert_prompt,
                args=response_action.revert_args,
            )
        case ResponseActionCallKind.CHECK:
            return ResponseActionTarget(
                workflow_id=response_action.check_workflow_id,
                action_name=response_action.check_action_name,
                agent_preset_id=response_action.check_agent_preset_id,
                prompt=response_action.check_prompt,
                args=response_action.check_args,
            )


def set_call(
    response_action: ResponseAction,
    kind: ResponseActionCallKind,
    target: ResponseActionTarget,
) -> None:
    match kind:
        case ResponseActionCallKind.REVERT:
            response_action.revert_workflow_id = target.workflow_id
            response_action.revert_action_name = target.action_name
            response_action.revert_agent_preset_id = target.agent_preset_id
            response_action.revert_prompt = target.prompt
            response_action.revert_args = target.args
        case ResponseActionCallKind.CHECK:
            response_action.check_workflow_id = target.workflow_id
            response_action.check_action_name = target.action_name
            response_action.check_agent_preset_id = target.agent_preset_id
            response_action.check_prompt = target.prompt
            response_action.check_args = target.args


def _merge_classification(
    requested: ResponseActionClassification | None, *, saved: Mapping[str, list[str]]
) -> StoredClassification:
    """Build the classification to store from a request and the saved value.

    A framework set on ``requested`` replaces its saved list, and an empty list
    drops the framework. Frameworks left out keep their saved list. ``None``
    clears every framework.

    Raises:
        TracecatValidationError: A new ID is not in its bundled catalog.
    """
    if requested is None:
        return {}
    classification: StoredClassification = {}
    if (saved_defend := saved.get("defend")) is not None:
        classification["defend"] = list(saved_defend)
    if "defend" in requested.model_fields_set:
        technique_ids = normalize_defend_technique_ids(
            requested.defend, saved=saved.get("defend", ())
        )
        if technique_ids:
            classification["defend"] = technique_ids
        else:
            classification.pop("defend", None)
    return classification


def _classification_to_dict(
    classification: StoredClassification,
    *,
    saved: Mapping[str, list[str]],
) -> dict[str, list[str]]:
    merged = {key: list(values) for key, values in saved.items() if key != "defend"}
    if "defend" in classification:
        merged["defend"] = classification["defend"]
    return merged


class ResponseActionsService(BaseWorkspaceService):
    """Workflows, registry actions and agents that case tasks and comment commands may run."""

    service_name = "response_actions"

    @require_scope("case:read")
    async def list_response_actions(
        self,
        *,
        page: PageParams,
        search: str | None = None,
        kind: ResponseActionKind | None = None,
        defend_technique: str | None = None,
        defend_tactic: DefendTactic | None = None,
        revertible: bool | None = None,
        sort_by: ResponseActionSortBy = ResponseActionSortBy.NAME,
        descending: bool = False,
    ) -> Page[ResponseActionRead]:
        """List the workspace's response actions, one page at a time.

        ``defend_technique`` also matches the techniques below it in the
        D3FEND tree, and ``defend_tactic`` matches any technique in the tactic.
        ``revertible`` keeps the ones that have a revert, or the ones
        that have none.
        """
        statement = (
            select(ResponseAction)
            .outerjoin(Workflow, Workflow.id == ResponseAction.workflow_id)
            .where(ResponseAction.workspace_id == self.workspace_id)
        )
        if kind is not None:
            statement = statement.where(ResponseAction.kind == kind.value)
        if defend_technique is not None or defend_tactic is not None:
            technique_ids = defend_technique_ids_under(
                technique_id=defend_technique, tactic=defend_tactic
            )
            statement = statement.where(
                ResponseAction.classification["defend"].has_any(
                    sa.cast(sorted(technique_ids), ARRAY(sa.Text))
                )
            )
        if revertible is not None:
            has_revert = _has_call(ResponseActionCallKind.REVERT)
            statement = statement.where(has_revert if revertible else ~has_revert)
        if search and (term := search.strip()):
            pattern = f"%{term}%"
            statement = statement.where(
                sa.or_(
                    Workflow.title.ilike(pattern, escape="\\"),
                    Workflow.alias.ilike(pattern, escape="\\"),
                    ResponseAction.title.ilike(pattern, escape="\\"),
                    ResponseAction.ref.ilike(pattern, escape="\\"),
                    ResponseAction.action_name.ilike(pattern, escape="\\"),
                )
            )
        match sort_by:
            case ResponseActionSortBy.NAME:
                key = _name_expr()
                sort_key = key.desc() if descending else key.asc()
            case ResponseActionSortBy.CREATED_AT:
                column = ResponseAction.created_at
                sort_key = column.desc() if descending else column.asc()
            case ResponseActionSortBy.UPDATED_AT:
                column = ResponseAction.updated_at
                sort_key = column.desc() if descending else column.asc()
        rows = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(sort_key, ResponseAction.id.asc()),
        )
        return Page(
            items=await self.to_read(rows.items),
            next_cursor=rows.next_cursor,
            prev_cursor=rows.prev_cursor,
        )

    async def to_read(
        self, response_actions: list[ResponseAction]
    ) -> list[ResponseActionRead]:
        """Build read models, loading registry metadata and task counts in bulk."""
        if not response_actions:
            return []
        entries = await self._index_entries(
            {
                response_action.action_name
                for response_action in response_actions
                if response_action.action_name is not None
            }
        )
        counts_result = await self.session.execute(
            select(CaseTask.response_action_id, sa.func.count())
            .where(
                CaseTask.workspace_id == self.workspace_id,
                CaseTask.response_action_id.in_([ta.id for ta in response_actions]),
            )
            .group_by(CaseTask.response_action_id)
        )
        counts = dict(counts_result.tuples().all())
        call_workflow_ids = {
            workflow_id
            for response_action in response_actions
            for workflow_id in (
                response_action.revert_workflow_id,
                response_action.check_workflow_id,
            )
            if workflow_id is not None
        }
        call_workflows: dict[uuid.UUID, WorkflowSummary] = {}
        if call_workflow_ids:
            workflow_rows = await self.session.execute(
                select(Workflow.id, Workflow.alias, Workflow.title).where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.id.in_(call_workflow_ids),
                )
            )
            call_workflows = {
                workflow_id: WorkflowSummary(alias=alias, title=title)
                for workflow_id, alias, title in workflow_rows.tuples().all()
            }

        agents = await self._agents(
            {
                agent_preset_id
                for response_action in response_actions
                for agent_preset_id in (
                    response_action.agent_preset_id,
                    response_action.revert_agent_preset_id,
                    response_action.check_agent_preset_id,
                )
                if agent_preset_id is not None
            }
        )

        def call_read(target: ResponseActionTarget) -> ResponseActionCallRead | None:
            if target.workflow_id is not None:
                workflow_summary = call_workflows.get(target.workflow_id)
                return ResponseActionCallRead(
                    workflow_id=WorkflowUUID.new(target.workflow_id).short(),
                    workflow_alias=workflow_summary.alias
                    if workflow_summary is not None
                    else None,
                    workflow_title=workflow_summary.title
                    if workflow_summary is not None
                    else None,
                    args=target.args,
                )
            if target.action_name is not None:
                return ResponseActionCallRead(
                    action_name=target.action_name, args=target.args
                )
            if target.agent_preset_id is not None:
                agent_summary = agents.get(target.agent_preset_id)
                return ResponseActionCallRead(
                    agent=agent_summary.slug if agent_summary is not None else None,
                    agent_preset_id=target.agent_preset_id,
                    agent_name=agent_summary.name
                    if agent_summary is not None
                    else None,
                    prompt=target.prompt,
                )
            return None

        items: list[ResponseActionRead] = []
        for response_action in response_actions:
            common: ResponseActionCommonFields = {
                "id": response_action.id,
                "ref": response_action.ref,
                "kind": ResponseActionKind(response_action.kind),
                "args": response_action.args,
                "icon": response_action.icon,
                "icon_color": response_action.icon_color,
                "classification": ResponseActionClassificationRead(
                    defend=[
                        to_defend_technique_read(technique_id)
                        for technique_id in response_action.classification.get(
                            "defend", []
                        )
                    ]
                ),
                "revert": (
                    revert := call_read(
                        call_of(response_action, ResponseActionCallKind.REVERT)
                    )
                ),
                "check": call_read(
                    call_of(response_action, ResponseActionCallKind.CHECK)
                ),
                "revertible": revert is not None,
                "task_count": counts.get(response_action.id, 0),
                "created_at": response_action.created_at,
                "updated_at": response_action.updated_at,
            }
            if (workflow := response_action.workflow) is not None:
                items.append(
                    ResponseActionRead(
                        **common,
                        title=response_action.title or workflow.title,
                        description=response_action.description
                        or workflow.description
                        or None,
                        workflow_id=WorkflowUUID.new(workflow.id).short(),
                        workflow_alias=workflow.alias,
                        workflow_published=workflow.version is not None,
                    )
                )
                continue
            if (agent_preset_id := response_action.agent_preset_id) is not None:
                agent_summary = agents.get(agent_preset_id)
                items.append(
                    ResponseActionRead(
                        **common,
                        title=response_action.title
                        or (agent_summary.name if agent_summary is not None else None)
                        or "Agent",
                        description=response_action.description,
                        agent=agent_summary.slug if agent_summary is not None else None,
                        agent_preset_id=agent_preset_id,
                        agent_name=agent_summary.name
                        if agent_summary is not None
                        else None,
                        prompt=response_action.prompt,
                        available=agent_summary is not None,
                    )
                )
                continue
            action_name = response_action.action_name or ""
            entry = entries.get(action_name)
            items.append(
                ResponseActionRead(
                    **common,
                    title=response_action.title
                    or (entry.default_title if entry else None)
                    or action_name,
                    description=response_action.description
                    or ((entry.description or None) if entry else None),
                    action_name=action_name,
                    action_type=entry.action_type if entry else None,
                    action_group=entry.display_group if entry else None,
                    available=entry is not None,
                )
            )
        return items

    async def _agents(
        self, agent_preset_ids: Collection[uuid.UUID]
    ) -> dict[uuid.UUID, AgentSummary]:
        """Slug and name of these agents, leaving out deleted ones."""
        if not agent_preset_ids:
            return {}
        rows = await self.session.execute(
            select(AgentPreset.id, AgentPreset.slug, AgentPreset.name).where(
                AgentPreset.workspace_id == self.workspace_id,
                AgentPreset.id.in_(agent_preset_ids),
                AgentPreset.deleted_at.is_(None),
            )
        )
        return {
            agent_preset_id: AgentSummary(slug=slug, name=name)
            for agent_preset_id, slug, name in rows.tuples().all()
        }

    async def _agent_by_slug(self, slug: str) -> tuple[uuid.UUID, str]:
        """ID and name of the agent with this slug.

        Raises:
            TracecatValidationError: If the workspace has no such agent.
        """
        row = (
            await self.session.execute(
                select(AgentPreset.id, AgentPreset.name).where(
                    AgentPreset.workspace_id == self.workspace_id,
                    AgentPreset.slug == slug,
                    AgentPreset.deleted_at.is_(None),
                )
            )
        ).first()
        if row is None:
            raise TracecatValidationError(f"Agent {slug!r} not found")
        return row.id, row.name

    async def _resolve_call(
        self, kind: ResponseActionCallKind, call: ResponseActionCall | None
    ) -> ResponseActionTarget:
        """What to save for a revert or check.

        Raises:
            TracecatValidationError: If the workflow, action or agent does not
                exist in the workspace, or the arguments or prompt read a
                context they may not.
        """
        if call is None:
            return ResponseActionTarget()
        if call.agent is not None:
            assert call.prompt is not None
            agent_preset_id, _ = await self._agent_by_slug(call.agent)
            validate_prompt(call.prompt, call=kind, what=f"{kind.value} prompt")
            return ResponseActionTarget(
                agent_preset_id=agent_preset_id, prompt=call.prompt
            )
        workflow_id: uuid.UUID | None = None
        action_name: str | None = None
        if call.workflow_id is not None:
            workflow_id = WorkflowUUID.new(call.workflow_id)
            found = await self.session.scalar(
                select(Workflow.id).where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.id == workflow_id,
                )
            )
            if found is None:
                raise TracecatValidationError(
                    f"{kind.value.capitalize()} workflow not found"
                )
        else:
            assert call.action_name is not None
            action_name = call.action_name
            await self._resolve_lock(action_name)
        validate_call_args(call.args, call=kind, is_action=action_name is not None)
        return ResponseActionTarget(
            workflow_id=workflow_id, action_name=action_name, args=call.args or None
        )

    async def _index_entries(self, action_names: set[str]) -> dict[str, IndexEntry]:
        """Registry index entries for these actions, keyed by action name."""
        if not action_names:
            return {}
        indexed = await RegistryActionsService(
            self.session, role=self.role
        ).list_actions_from_index(
            include_marked=True, include_keys=action_names, include_locked=True
        )
        return {f"{entry.namespace}.{entry.name}": entry for entry, _ in indexed}

    async def get_response_action(self, identifier: uuid.UUID | str) -> ResponseAction:
        """Load a response action by its ID or its ref.

        Raises:
            TracecatNotFoundError: If the workspace has no such response action.
        """
        key = parse_identifier(identifier)
        match = (
            ResponseAction.id == key
            if isinstance(key, uuid.UUID)
            else ResponseAction.ref == key
        )
        response_action = await self.session.scalar(
            select(ResponseAction).where(
                ResponseAction.workspace_id == self.workspace_id, match
            )
        )
        if response_action is None:
            raise TracecatNotFoundError(f"Response action {identifier} not found")
        return response_action

    async def _taken_refs(self) -> set[str]:
        refs = await self.session.scalars(
            select(ResponseAction.ref).where(
                ResponseAction.workspace_id == self.workspace_id
            )
        )
        return set(refs)

    async def new_ref(self, source: str, *, reserved: Collection[str] = ()) -> str:
        """Build a ref from ``source`` that no response action in the workspace has.

        Args:
            source: Text the ref is built from.
            reserved: Refs to leave free, as well as the ones in use.
        """
        return derive_ref(source, taken={*await self._taken_refs(), *reserved})

    async def change_ref(self, response_action: ResponseAction, ref: str) -> None:
        """Rename a response action's ref without committing.

        Raises:
            TracecatConflictError: See ``check_ref_change``.
        """
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.RESPONSE_ACTION,
            local_id=response_action.id,
        )
        await self.check_ref_change(response_action, ref)
        response_action.ref = ref

    async def check_ref_change(self, response_action: ResponseAction, ref: str) -> None:
        """Refuse a ref rename that would break something naming the old ref.

        Case types, synced files and API callers name a response action by its
        ref, so the ref of one that is in use does not change.

        Raises:
            TracecatConflictError: If a case type or case task uses the
                response action, or another response action has the ref.
        """
        if response_action.ref == ref:
            return
        await self._ensure_unused(
            response_action,
            action=f"Ref '{response_action.ref}' cannot change: the response action",
        )
        await self.check_ref_free(ref)

    async def check_ref_free(self, ref: str) -> None:
        """Refuse a ref that a response action in the workspace already has.

        Raises:
            TracecatConflictError: If the ref is taken.
        """
        taken = await self.session.scalar(
            select(ResponseAction.id).where(
                ResponseAction.workspace_id == self.workspace_id,
                ResponseAction.ref == ref,
            )
        )
        if taken is not None:
            raise TracecatConflictError(
                f"Response action ref '{ref}' is already taken",
                detail={"code": ResponseActionErrorCode.REF_TAKEN.value},
            )

    async def _ensure_unused(
        self, response_action: ResponseAction, *, action: str
    ) -> None:
        """Refuse when a case task or a case type's latest version uses it.

        Raises:
            TracecatConflictError: With what uses it in ``detail``.
        """
        task_ids = (
            await self.session.scalars(
                select(CaseTask.id)
                .where(
                    CaseTask.workspace_id == self.workspace_id,
                    # A task written by an app version from before task
                    # actions links its workflow through workflow_id only
                    sa.or_(
                        CaseTask.response_action_id == response_action.id,
                        sa.and_(
                            sa.literal(response_action.workflow_id is not None),
                            CaseTask.workflow_id == response_action.workflow_id,
                        ),
                    ),
                )
                .limit(20)
            )
        ).all()
        if task_ids:
            raise TracecatConflictError(
                f"{action} is used by case tasks",
                detail={
                    "code": ResponseActionErrorCode.IN_USE.value,
                    "referenced_by": [str(task_id) for task_id in task_ids],
                },
            )
        if case_types := await response_action_case_types(
            self.session, self.workspace_id, response_action.id
        ):
            raise TracecatConflictError(
                f"{action} is used by case types: {', '.join(case_types)}",
                detail={
                    "code": CaseTypeErrorCode.REFERENCED.value,
                    "referenced_by": case_types,
                },
            )

    async def require_for_workflow(self, workflow_id: AnyWorkflowID) -> ResponseAction:
        """Return the response action for a workflow, or reject the workflow."""
        response_action = await self.session.scalar(
            select(ResponseAction).where(
                ResponseAction.workspace_id == self.workspace_id,
                ResponseAction.workflow_id == WorkflowUUID.new(workflow_id),
            )
        )
        if response_action is None:
            raise TracecatValidationError(
                "Workflow is not a response action. Add it under Response actions first.",
                detail={"code": ResponseActionErrorCode.NOT_A_RESPONSE_ACTION.value},
            )
        return response_action

    @require_scope("workflow:update")
    async def create_response_action(
        self, params: ResponseActionCreate
    ) -> ResponseAction:
        """Add a workflow, registry action or agent to the workspace's response actions."""
        await hold_for_customer_write(self.session, self.workspace_id)
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "workspace_id": self.workspace_id,
            "title": params.title,
            "description": params.description or None,
            "classification": (
                {}
                if params.classification is None
                else _classification_to_dict(
                    _merge_classification(params.classification, saved={}), saved={}
                )
            ),
        }
        if params.workflow_id is not None:
            workflow_id = WorkflowUUID.new(params.workflow_id)
            workflow = (
                await self.session.execute(
                    select(Workflow.alias, Workflow.title).where(
                        Workflow.workspace_id == self.workspace_id,
                        Workflow.id == workflow_id,
                    )
                )
            ).first()
            if workflow is None:
                raise TracecatNotFoundError("Workflow not found")
            ref_source = workflow.alias or params.title or workflow.title
            values |= {
                "kind": ResponseActionKind.WORKFLOW.value,
                "workflow_id": workflow_id,
                "icon": params.icon,
                "icon_color": params.icon_color,
                "args": params.args,
            }
        elif params.agent is not None:
            assert params.prompt is not None
            agent_preset_id, agent_name = await self._agent_by_slug(params.agent)
            validate_prompt(params.prompt)
            title = params.title or agent_name
            values |= {
                "kind": ResponseActionKind.AGENT.value,
                "agent_preset_id": agent_preset_id,
                "prompt": params.prompt,
                "title": title,
            }
            ref_source = title
        else:
            assert params.action_name is not None
            await self._resolve_lock(params.action_name)
            entry = (await self._index_entries({params.action_name})).get(
                params.action_name
            )
            title = params.title or (entry.default_title if entry else None)
            values |= {
                "kind": ResponseActionKind.ACTION.value,
                "action_name": params.action_name,
                "title": title,
                "args": params.args,
            }
            ref_source = title or params.action_name
        for kind, call in (
            (ResponseActionCallKind.REVERT, params.revert),
            (ResponseActionCallKind.CHECK, params.check),
        ):
            target = await self._resolve_call(kind, call)
            values |= {
                f"{kind.value}_workflow_id": target.workflow_id,
                f"{kind.value}_action_name": target.action_name,
                f"{kind.value}_agent_preset_id": target.agent_preset_id,
                f"{kind.value}_prompt": target.prompt,
                f"{kind.value}_args": target.args,
            }
        if params.ref is None:
            values["ref"] = await self.new_ref(ref_source or "")
        else:
            await self.check_ref_free(params.ref)
            values["ref"] = params.ref
        created_id = await self.session.scalar(
            pg_insert(ResponseAction)
            .values(**values)
            .on_conflict_do_nothing()
            .returning(ResponseAction.id)
        )
        if created_id is None:
            raise TracecatConflictError(
                "Already a response action",
                detail={"code": ResponseActionErrorCode.ALREADY_EXISTS.value},
            )
        await self.session.commit()
        return await self.get_response_action(created_id)

    @require_scope("workflow:update")
    async def update_response_action(
        self, response_action_id: uuid.UUID | str, params: ResponseActionUpdate
    ) -> ResponseAction:
        """Update the fields set on ``params``; the others keep their value.

        The custom icon applies to workflows. A color is kept only with a
        lucide icon.
        """
        response_action = await self.get_response_action(response_action_id)
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.RESPONSE_ACTION,
            local_id=response_action.id,
        )
        is_action = response_action.kind == ResponseActionKind.ACTION.value
        is_agent = response_action.kind == ResponseActionKind.AGENT.value
        fields = params.model_fields_set
        # A value equal to the workflow's own is not an override, so the
        # response action keeps following the workflow when it is renamed
        workflow = response_action.workflow
        if "ref" in fields:
            if params.ref is None:
                raise TracecatValidationError("ref cannot be null")
            await self.change_ref(response_action, params.ref)
        if "title" in fields:
            title = params.title
            if workflow is not None and title == workflow.title:
                title = None
            response_action.title = title or await self._default_title(response_action)
        if "description" in fields:
            description = params.description or None
            if workflow is not None and description == (workflow.description or None):
                description = None
            response_action.description = description
        if "args" in fields:
            if is_agent and params.args:
                raise TracecatValidationError("An agent takes a prompt, not args")
            response_action.args = params.args
        if "agent" in fields or "prompt" in fields:
            if not is_agent:
                raise TracecatValidationError(
                    "agent and prompt apply to a response action that runs an agent"
                )
            if "agent" in fields:
                if params.agent is None:
                    raise TracecatValidationError("agent cannot be null")
                (
                    response_action.agent_preset_id,
                    _,
                ) = await self._agent_by_slug(params.agent)
            if "prompt" in fields:
                if params.prompt is None:
                    raise TracecatValidationError("prompt cannot be null")
                validate_prompt(params.prompt)
                response_action.prompt = params.prompt
        if "classification" in fields:
            response_action.classification = (
                {}
                if params.classification is None
                else _classification_to_dict(
                    _merge_classification(
                        params.classification, saved=response_action.classification
                    ),
                    saved=response_action.classification,
                )
            )
        if "revert" in fields:
            set_call(
                response_action,
                ResponseActionCallKind.REVERT,
                await self._resolve_call(ResponseActionCallKind.REVERT, params.revert),
            )
        if "check" in fields:
            set_call(
                response_action,
                ResponseActionCallKind.CHECK,
                await self._resolve_call(ResponseActionCallKind.CHECK, params.check),
            )
        if "icon" in fields:
            if (is_action or is_agent) and params.icon is not None:
                raise TracecatValidationError("A custom icon applies to workflows only")
            response_action.icon = params.icon
        if "icon_color" in fields:
            response_action.icon_color = params.icon_color
        if not (response_action.icon or "").startswith(LUCIDE_ICON_PREFIX):
            if "icon_color" in fields and params.icon_color is not None:
                raise TracecatValidationError("icon_color applies to lucide icons only")
            response_action.icon_color = None
        await self.session.commit()
        await self.session.refresh(response_action)
        return response_action

    async def _default_title(self, response_action: ResponseAction) -> str | None:
        """Title stored when no custom one is set: the registry title or agent name."""
        if (agent_preset_id := response_action.agent_preset_id) is not None:
            agent = (await self._agents({agent_preset_id})).get(agent_preset_id)
            return agent.name if agent is not None else None
        if (action_name := response_action.action_name) is None:
            return None
        entry = (await self._index_entries({action_name})).get(action_name)
        return entry.default_title if entry else None

    @require_scope("workflow:update")
    async def delete_response_action(self, response_action_id: uuid.UUID | str) -> None:
        """Remove a response action that nothing uses.

        Raises:
            TracecatConflictError: If a case task or case type uses it.
        """
        response_action = await self.get_response_action(response_action_id)
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.RESPONSE_ACTION,
            local_id=response_action.id,
        )
        # Wait out any task that is being linked right now, so the usage check
        # below sees it instead of the delete nulling the new link
        await self.session.execute(
            select(ResponseAction.id)
            .where(ResponseAction.id == response_action.id)
            .with_for_update()
        )
        await self._ensure_unused(response_action, action="Response action")
        await self.session.delete(response_action)
        await self.session.commit()

    async def response_action_of_run(self, wf_exec_id: str) -> ResponseAction:
        """The response action a run belongs to.

        A workflow has at most one response action, and an action runs as a
        workflow whose ID is its response action's ID.

        Raises:
            TracecatNotFoundError: If the run is not of a response action.
        """
        try:
            wf_id, _ = exec_id_to_parts(wf_exec_id)
        except ValueError as e:
            raise TracecatNotFoundError("Run not found") from e
        response_action = await self.session.scalar(
            select(ResponseAction).where(
                ResponseAction.workspace_id == self.workspace_id,
                sa.or_(ResponseAction.id == wf_id, ResponseAction.workflow_id == wf_id),
            )
        )
        if response_action is None:
            raise TracecatNotFoundError("The run is not of a response action")
        return response_action

    async def claim_revert(
        self,
        wf_exec_id: str,
        run_id: str,
        *,
        replace: ResponseActionRevert | None = None,
    ) -> ResponseActionRevert:
        """Reserve the revert of a run, so that only one revert of it starts.

        Args:
            wf_exec_id: The run to revert.
            run_id: Its Temporal run ID.
            replace: The run's latest revert, which did not succeed. It is
                kept, and the new revert becomes the next attempt.

        Raises:
            TracecatConflictError: If the run already has a revert.
        """
        revert = ResponseActionRevert(
            workspace_id=self.workspace_id,
            wf_exec_id=wf_exec_id,
            run_id=run_id,
            attempt=1 if replace is None else replace.attempt + 1,
        )
        self.session.add(revert)
        try:
            await self.session.commit()
        except IntegrityError as e:
            await self.session.rollback()
            raise TracecatConflictError(
                "The run is already reverted or being reverted",
                detail={"code": ResponseActionErrorCode.ALREADY_REVERTED.value},
            ) from e
        return revert

    async def record_check(self, wf_exec_id: str) -> None:
        """Mark a run as a check, so it lists as one and cannot be reverted."""
        self.session.add(
            ResponseActionCheck(workspace_id=self.workspace_id, wf_exec_id=wf_exec_id)
        )
        await self.session.commit()

    async def get_revert(
        self, wf_exec_id: str, run_id: str
    ) -> ResponseActionRevert | None:
        """The latest revert of a run, if one was started.

        A reset gives a run a new run ID, and with it a revert of its own.
        """
        return await self.session.scalar(
            select(ResponseActionRevert)
            .where(
                ResponseActionRevert.workspace_id == self.workspace_id,
                ResponseActionRevert.wf_exec_id == wf_exec_id,
                ResponseActionRevert.run_id == run_id,
            )
            .order_by(ResponseActionRevert.attempt.desc())
            .limit(1)
        )

    async def revert_states(
        self, runs: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str], RunRevertState]:
        """What the given runs revert, are reverted by, and whether they can be.

        A run can be reverted when its response action has a revert, it has no
        revert yet, and it is not itself a revert or a check. It can be
        checked when its response action has a check and it is not itself a
        revert or a check. The caller still checks that it completed.

        Args:
            runs: The execution ID and Temporal run ID of each run.
        """
        run_keys = [
            RunKey(wf_exec_id=wf_exec_id, run_id=run_id) for wf_exec_id, run_id in runs
        ]
        states_by_key = {key: RunRevertState() for key in run_keys}
        if not states_by_key:
            return {}
        wf_exec_ids = {key.wf_exec_id for key in states_by_key}
        reverts = await self.session.execute(
            select(
                ResponseActionRevert.wf_exec_id,
                ResponseActionRevert.run_id,
                ResponseActionRevert.revert_wf_exec_id,
                ResponseActionRevert.updated_at,
            )
            .where(
                ResponseActionRevert.workspace_id == self.workspace_id,
                sa.or_(
                    ResponseActionRevert.wf_exec_id.in_(wf_exec_ids),
                    ResponseActionRevert.revert_wf_exec_id.in_(wf_exec_ids),
                ),
            )
            # Oldest first, so a run ends up reverted by its latest attempt
            .order_by(ResponseActionRevert.attempt)
        )
        for reverted, run_id, revert, started_at in reverts.tuples().all():
            # A reset run is a new run that the earlier revert does not cover
            if (
                state := states_by_key.get(RunKey(wf_exec_id=reverted, run_id=run_id))
            ) is not None:
                state.revert_started_at = started_at
                state.reverted_by = revert
            for key, state in states_by_key.items():
                if key.wf_exec_id == revert:
                    state.reverts = reverted
                    state.reverts_run_id = run_id
        checks = await self.session.scalars(
            select(ResponseActionCheck.wf_exec_id).where(
                ResponseActionCheck.workspace_id == self.workspace_id,
                ResponseActionCheck.wf_exec_id.in_(wf_exec_ids),
            )
        )
        check_ids = set(checks.all())
        for key, state in states_by_key.items():
            state.is_check = key.wf_exec_id in check_ids
        workflow_ids: dict[RunKey, uuid.UUID] = {}
        for key in states_by_key:
            try:
                workflow_ids[key] = exec_id_to_parts(key.wf_exec_id)[0]
            except ValueError:
                continue
        has_revert = _has_call(ResponseActionCallKind.REVERT)
        has_check = _has_call(ResponseActionCallKind.CHECK)
        with_calls = await self.session.execute(
            select(
                ResponseAction.id,
                ResponseAction.workflow_id,
                has_revert,
                has_check,
            ).where(
                ResponseAction.workspace_id == self.workspace_id,
                sa.or_(
                    ResponseAction.id.in_(workflow_ids.values()),
                    ResponseAction.workflow_id.in_(workflow_ids.values()),
                ),
            )
        )
        response_action_ids: dict[uuid.UUID, uuid.UUID] = {}
        revertible_ids: set[uuid.UUID] = set()
        checkable_ids: set[uuid.UUID] = set()
        for id_, workflow_id, revertible, checkable in with_calls.tuples().all():
            ids = {wf_id for wf_id in (id_, workflow_id) if wf_id}
            response_action_ids |= dict.fromkeys(ids, id_)
            if revertible:
                revertible_ids |= ids
            if checkable:
                checkable_ids |= ids
        for key, wf_id in workflow_ids.items():
            state = states_by_key[key]
            state.response_action_id = response_action_ids.get(wf_id)
            # A revert or a check is not a run of the response action
            is_run = state.reverts is None and not state.is_check
            state.has_revert = wf_id in revertible_ids and is_run
            state.has_check = wf_id in checkable_ids and is_run
        return {
            (key.wf_exec_id, key.run_id): state for key, state in states_by_key.items()
        }

    async def workflow_trigger_defaults(self, workflow_id: uuid.UUID) -> dict[str, Any]:
        """Saved ``args`` of a workflow's response action: the base of its trigger payload."""
        args = await self.session.scalar(
            select(ResponseAction.args).where(
                ResponseAction.workspace_id == self.workspace_id,
                ResponseAction.workflow_id == workflow_id,
            )
        )
        return dict(args or {})

    async def _resolve_lock(self, action_name: str) -> RegistryLock:
        try:
            return await RegistryLockService(
                self.session, role=self.role
            ).resolve_lock_with_bindings({action_name})
        except RegistryLockInvalidDataError as e:
            raise TracecatValidationError(
                f"Action {action_name!r} is not available in this workspace"
            ) from e

    async def agent_run_sessions(
        self, wf_exec_ids: Collection[str]
    ) -> dict[str, AgentRunSession]:
        """The session each of these runs ran its agent in.

        A run is missing only until its start is recorded on its session.
        """
        response_action_ids: set[uuid.UUID] = set()
        for wf_exec_id in wf_exec_ids:
            try:
                wf_id, _ = exec_id_to_parts(wf_exec_id)
            except ValueError:
                continue
            response_action_ids.add(wf_id)
        if not response_action_ids:
            return {}
        awaiting_approval = (
            select(Approval.id)
            .where(
                Approval.workspace_id == self.workspace_id,
                Approval.session_id == AgentSession.id,
                Approval.status == ApprovalStatus.PENDING,
            )
            .exists()
        )
        rows = await self.session.execute(
            select(
                AgentSession.source_wf_exec_id,
                AgentSession.id,
                awaiting_approval,
                AgentSession.agent_preset_id,
                AgentPreset.name,
            )
            # A workflow's agent steps file their sessions under the workflow,
            # so a run of a deleted workflow is not mistaken for an agent run
            .join(
                ResponseAction,
                and_(
                    ResponseAction.id == AgentSession.entity_id,
                    ResponseAction.workspace_id == self.workspace_id,
                ),
            )
            .outerjoin(AgentPreset, AgentPreset.id == AgentSession.agent_preset_id)
            .where(
                AgentSession.workspace_id == self.workspace_id,
                # Sessions of a response action are filed under its ID
                AgentSession.entity_type == AgentSessionEntity.WORKFLOW.value,
                AgentSession.entity_id.in_(response_action_ids),
                AgentSession.source_wf_exec_id.in_(wf_exec_ids),
            )
        )
        return {
            wf_exec_id: AgentRunSession(
                session_id=session_id,
                awaiting_approval=is_awaiting,
                agent_preset_id=agent_preset_id,
                agent_name=agent_name,
            )
            for wf_exec_id, session_id, is_awaiting, agent_preset_id, agent_name in (
                rows.tuples().all()
            )
            if wf_exec_id is not None
        }

    async def build_run_target(
        self, response_action: ResponseAction, *, case_id: uuid.UUID | None = None
    ) -> ResponseActionRunTarget:
        """Resolve what to start for a run of this response action.

        A workflow runs its published definition. An action or an agent runs
        as a one-step workflow whose ID is the response action's ID, so its
        runs list and correlate the way workflow runs do. The action's
        arguments are the response action's saved ``args``, and the agent's
        prompt is its saved ``prompt``. Both read the run's inputs from
        ``TRIGGER``.

        Args:
            case_id: The case the run is for. An agent's session is listed
                under it.
        """
        return await self._build_target(
            response_action,
            ResponseActionTarget(
                workflow_id=response_action.workflow_id,
                action_name=response_action.action_name,
                agent_preset_id=response_action.agent_preset_id,
                prompt=response_action.prompt,
                args=response_action.args,
            ),
            case_id=case_id,
        )

    async def build_call_target(
        self,
        response_action: ResponseAction,
        kind: ResponseActionCallKind,
        *,
        action_args: dict[str, Any] | None = None,
        agent_prompt: str | None = None,
        case_id: uuid.UUID | None = None,
    ) -> ResponseActionRunTarget:
        """Resolve what to start for a revert or a check of this response action.

        Args:
            action_args: Arguments of an action target, in place of the saved
                ones.
            agent_prompt: Rewritten prompt of an agent target, in place of the
                saved prompt.
            case_id: The case the run is for. An agent's session is listed
                under it.

        Raises:
            TracecatValidationError: If the response action has no such call.
        """
        target = call_of(response_action, kind)
        if not target.is_set:
            raise TracecatValidationError(f"The response action has no {kind.value}")
        prompt = (
            agent_prompt
            if agent_prompt is not None and target.agent_preset_id is not None
            else target.prompt
        )
        return await self._build_target(
            response_action,
            ResponseActionTarget(
                workflow_id=target.workflow_id,
                action_name=target.action_name,
                agent_preset_id=target.agent_preset_id,
                prompt=prompt,
                args=target.args if action_args is None else action_args,
            ),
            case_id=case_id,
            title_suffix=kind.value,
        )

    async def _create_agent_session(
        self,
        response_action: ResponseAction,
        *,
        agent_preset_id: uuid.UUID,
        title: str,
        case_id: uuid.UUID | None,
    ) -> uuid.UUID:
        """Create the session an agent target runs in, listed under the case.

        The session exists before the run starts, so the run can be opened
        from the case while the agent works or waits for an approval.
        """
        agent_session = await AgentSessionService(
            self.session, self.role
        ).create_session(
            AgentSessionCreate(
                title=title[:200],
                entity_type=AgentSessionEntity.WORKFLOW,
                entity_id=response_action.id,
                agent_preset_id=agent_preset_id,
                # The run continues it in the built-in durable workflow
                backend_id=DEFAULT_AGENT_BACKEND,
            )
        )
        if case_id is not None:
            await CaseAgentSessionInteractionService(self.session, self.role).record(
                case_id=case_id,
                agent_session_id=agent_session.id,
                operation=CaseAgentSessionInteractionOperation.UPDATE,
            )
            await self.session.commit()
        return agent_session.id

    @asynccontextmanager
    async def starting(self, target: ResponseActionRunTarget) -> AsyncIterator[None]:
        """Wrap the start of a run, deleting its agent session if the start fails.

        The session of an agent target is created before the run, so a run
        that never starts would leave an empty session listed under the case.
        """
        try:
            yield
        except WorkflowAlreadyStartedError:
            # The run exists, so its session is in use
            raise
        except Exception:
            if target.agent_session_id is not None:
                await self._delete_agent_session(target.agent_session_id)
            raise

    def background_start_cleanup(
        self, target: ResponseActionRunTarget
    ) -> Callable[[Exception], Awaitable[None]] | None:
        """What deletes the target's agent session when its run fails to start
        in the background, after this service's database session is closed."""
        agent_session_id = target.agent_session_id
        if agent_session_id is None:
            return None
        role = self.role

        async def delete_agent_session(error: Exception) -> None:
            # The run that holds the execution ID is using the session
            if isinstance(error, WorkflowAlreadyStartedError):
                return
            async with ResponseActionsService.with_session(role=role) as service:
                await service._delete_agent_session(agent_session_id)

        return delete_agent_session

    async def record_agent_run(
        self, target: ResponseActionRunTarget, wf_exec_id: str
    ) -> None:
        """Record the run on its agent session as soon as the run is started.

        The agent records it too, but only once it starts, and the run's row
        links to its session before that.
        """
        if target.agent_session_id is None:
            return
        await self.session.execute(
            update(AgentSession)
            .where(
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.id == target.agent_session_id,
            )
            .values(source_wf_exec_id=wf_exec_id)
        )
        await self.session.commit()

    async def _delete_agent_session(self, agent_session_id: uuid.UUID) -> None:
        sessions = AgentSessionService(self.session, self.role)
        try:
            if agent_session := await sessions.get_session(agent_session_id):
                await sessions.delete_session(agent_session)
        except Exception as e:
            # The start failure is the error to report
            self.logger.warning(
                "Could not delete the agent session of a run that did not start",
                agent_session_id=str(agent_session_id),
                error_type=type(e).__name__,
            )

    async def _build_target(
        self,
        response_action: ResponseAction,
        target: ResponseActionTarget,
        *,
        case_id: uuid.UUID | None = None,
        title_suffix: str | None = None,
    ) -> ResponseActionRunTarget:
        if target.workflow_id is not None:
            wf_id = WorkflowUUID.new(target.workflow_id)
            defn = await WorkflowDefinitionsService(
                self.session, role=self.role
            ).get_definition_by_workflow_id(
                wf_id, load_relationships=False, load_workflow=True
            )
            if defn is None or not defn.content:
                raise TracecatValidationError("Workflow is not published")
            workflow = defn.workflow
            return ResponseActionRunTarget(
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

        agent_session_id: uuid.UUID | None = None
        if target.agent_preset_id is not None:
            agent = (await self._agents({target.agent_preset_id})).get(
                target.agent_preset_id
            )
            if agent is None:
                raise TracecatValidationError("The agent no longer exists")
            action_name = PlatformAction.AI_PRESET_AGENT.value
            title = response_action.title or agent.name
            if title_suffix is not None:
                title = f"{title} ({title_suffix})"
            registry_lock = await self._resolve_lock(action_name)
            agent_session_id = await self._create_agent_session(
                response_action,
                agent_preset_id=target.agent_preset_id,
                title=title,
                case_id=case_id,
            )
            args: dict[str, Any] = dict(
                agent_call_args(
                    agent=agent.slug, prompt=target.prompt, session_id=agent_session_id
                )
            )
        elif target.action_name is not None:
            action_name = title = target.action_name
            registry_lock = await self._resolve_lock(action_name)
            args = dict(target.args or {})
        else:
            raise TracecatValidationError("Response action has no action")
        dsl = DSLInput(
            title=title,
            description=f"Response action run of {action_name}",
            entrypoint=DSLEntrypoint(ref=ACTION_RUN_REF),
            actions=[
                ActionStatement(ref=ACTION_RUN_REF, action=action_name, args=args)
            ],
            returns=f"${{{{ ACTIONS.{ACTION_RUN_REF}.result }}}}",
        )
        return ResponseActionRunTarget(
            wf_id=WorkflowUUID.new(response_action.id),
            dsl=dsl,
            registry_lock=registry_lock,
            title=title,
            alias=None,
            agent_session_id=agent_session_id,
        )
