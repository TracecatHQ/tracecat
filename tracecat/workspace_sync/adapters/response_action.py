"""Response action resource adapter."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import NotRequired, TypedDict, cast

from pydantic import BaseModel
from slugify import slugify
from sqlalchemy import select

from tracecat.db.models import AgentPreset, ResponseAction, Workflow
from tracecat.exceptions import TracecatConflictError, TracecatValidationError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.response_actions.calls import (
    validate_call_args,
    validate_prompt,
)
from tracecat.response_actions.enums import (
    ResponseActionCallKind,
    ResponseActionErrorCode,
    ResponseActionKind,
)
from tracecat.response_actions.schemas import ResponseActionClassification
from tracecat.response_actions.service import (
    ResponseActionsService,
    call_of,
    set_call,
)
from tracecat.response_actions.types import ResponseActionTarget
from tracecat.sync import PullDiagnostic
from tracecat.workspace_sync.adapters.base import (
    FlatManifestAdapter,
    ImportedResource,
    ProjectedResource,
    ResourceProjection,
    SyncMappingService,
    path_segment,
)
from tracecat.workspace_sync.adapters.workflow import WorkflowAdapter
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    RESPONSE_ACTION_ROOT,
    ResponseActionCallSpec,
    ResponseActionResourceSpec,
    WorkspaceSpec,
)
from tracecat.workspace_sync.types import PathsByType

# Only used to read workflow sync mappings.
_WORKFLOW_MAPPINGS = WorkflowAdapter()


class _RefConflictDetails(TypedDict):
    """Structured diagnostic details for response action ref conflicts."""

    code: NotRequired[str]
    referenced_by: NotRequired[list[str]]


def _ref_conflict_details(detail: object) -> _RefConflictDetails:
    """Extract typed conflict details from a ``TracecatConflictError`` payload."""
    if not isinstance(detail, Mapping):
        return {}
    result: _RefConflictDetails = {}
    code = detail.get("code")
    if isinstance(code, str):
        result["code"] = code
    referenced_by = detail.get("referenced_by")
    if isinstance(referenced_by, list) and all(
        isinstance(item, str) for item in referenced_by
    ):
        result["referenced_by"] = list(referenced_by)
    return result


class ResponseActionAdapter(FlatManifestAdapter):
    """Sync adapter for response actions.

    A response action's Git identity is a UUID, minted from its own row id on
    first push. Its file is named after its title. A workflow target is
    written as the workflow's alias, or its Git source id when it has none,
    and an agent target as the agent preset's slug.
    Case type files name it by its ref, so a pull does not rename the ref of
    one that is in use.
    """

    resource_type = SyncResourceType.RESPONSE_ACTION
    spec_attr = "response_actions"
    model = ResponseActionResourceSpec
    read_scope = "case:read"
    create_scope = "workflow:update"
    update_scope = "workflow:update"
    root = RESPONSE_ACTION_ROOT
    path_name_attr = "title"
    import_identity_noun = "target"

    def path_key(self, source_id: str, spec: BaseModel) -> str:
        """Return the lowercase kebab file stem for a response action's title."""
        title = cast(ResponseActionResourceSpec, spec).title or ""
        return slugify(title, separator="-")[:96].strip("-") or path_segment(source_id)

    def display_name(self, spec: BaseModel) -> str | None:
        """Return the title, else whatever the response action runs."""
        response_action = cast(ResponseActionResourceSpec, spec)
        return (
            response_action.title
            or response_action.action
            or response_action.workflow_alias
            or response_action.workflow_id
            or response_action.agent
        )

    def import_identity(self, spec: BaseModel) -> tuple[str, ...] | None:
        """Return the target: a workspace holds one response action per target.

        Agents are the exception: any number of response actions run the same
        agent with different prompts.
        """
        response_action = cast(ResponseActionResourceSpec, spec)
        if response_action.action is not None:
            return ("action", response_action.action)
        if response_action.workflow_alias is not None:
            return ("workflow_alias", response_action.workflow_alias)
        if response_action.workflow_id is not None:
            return ("workflow_id", response_action.workflow_id)
        return None

    async def project(
        self, workspace_service: SyncMappingService
    ) -> ResourceProjection:
        """Project response actions into specs."""
        rows = (
            (
                await workspace_service.session.execute(
                    select(ResponseAction, Workflow)
                    .outerjoin(Workflow, Workflow.id == ResponseAction.workflow_id)
                    .where(
                        ResponseAction.workspace_id == workspace_service.workspace_id
                    )
                    .order_by(ResponseAction.created_at.asc(), ResponseAction.id.asc())
                )
            )
            .tuples()
            .all()
        )
        call_workflow_ids = {
            workflow_id
            for response_action, _ in rows
            for workflow_id in (
                response_action.revert_workflow_id,
                response_action.check_workflow_id,
            )
            if workflow_id is not None
        }
        aliases: dict[uuid.UUID, str | None] = {}
        if call_workflow_ids:
            alias_rows = await workspace_service.session.execute(
                select(Workflow.id, Workflow.alias).where(
                    Workflow.workspace_id == workspace_service.workspace_id,
                    Workflow.id.in_(call_workflow_ids),
                )
            )
            aliases = dict(alias_rows.tuples().all())
        slug_rows = await workspace_service.session.execute(
            select(AgentPreset.id, AgentPreset.slug).where(
                AgentPreset.workspace_id == workspace_service.workspace_id
            )
        )
        slugs = dict(slug_rows.tuples().all())
        mapped = await self.source_ids_by_local_id(workspace_service)
        workflow_source_ids = await _workflow_source_ids(workspace_service)
        specs: dict[str, BaseModel] = {}
        resources: list[ProjectedResource] = []
        for response_action, workflow in rows:
            source_id = mapped.get(response_action.id) or str(response_action.id)
            if (agent_preset_id := response_action.agent_preset_id) is not None:
                if (slug := slugs.get(agent_preset_id)) is None:
                    # Its agent was deleted: there is nothing to name
                    continue
                spec = ResponseActionResourceSpec(
                    id=source_id,
                    ref=response_action.ref,
                    title=response_action.title,
                    description=response_action.description,
                    agent=slug,
                    prompt=response_action.prompt,
                    classification=ResponseActionClassification.model_validate(
                        response_action.classification
                    ),
                )
            elif workflow is None:
                if response_action.action_name is None:
                    continue
                spec = ResponseActionResourceSpec(
                    id=source_id,
                    ref=response_action.ref,
                    title=response_action.title or response_action.action_name,
                    description=response_action.description,
                    action=response_action.action_name,
                    args=response_action.args or None,
                    classification=ResponseActionClassification.model_validate(
                        response_action.classification
                    ),
                )
            else:
                spec = ResponseActionResourceSpec(
                    id=source_id,
                    ref=response_action.ref,
                    title=response_action.title or workflow.title,
                    description=response_action.description
                    or workflow.description
                    or None,
                    workflow_alias=workflow.alias,
                    workflow_id=(
                        None
                        if workflow.alias
                        else workflow_source_ids.get(workflow.id)
                        or WorkflowUUID.new(workflow.id).short()
                    ),
                    args=response_action.args or None,
                    icon=response_action.icon,
                    icon_color=response_action.icon_color,
                    classification=ResponseActionClassification.model_validate(
                        response_action.classification
                    ),
                )
            spec.check = _call_spec(
                call_of(response_action, ResponseActionCallKind.CHECK),
                aliases=aliases,
                slugs=slugs,
                source_ids=workflow_source_ids,
            )
            spec.revert = _call_spec(
                call_of(response_action, ResponseActionCallKind.REVERT),
                aliases=aliases,
                slugs=slugs,
                source_ids=workflow_source_ids,
            )
            specs[source_id] = spec
            resources.append(self.projected_resource(source_id, response_action.id))
        return ResourceProjection(specs=specs, resources=resources)

    async def referenced_workflow_ids(
        self, workspace_service: SyncMappingService, local_ids: set[uuid.UUID]
    ) -> set[uuid.UUID]:
        """Return the workflows the selected response actions run.

        Includes the workflows that check and revert them. An empty
        ``local_ids`` selects every response action.
        """
        stmt = select(
            ResponseAction.workflow_id,
            ResponseAction.check_workflow_id,
            ResponseAction.revert_workflow_id,
        ).where(ResponseAction.workspace_id == workspace_service.workspace_id)
        if local_ids:
            stmt = stmt.where(ResponseAction.id.in_(local_ids))
        rows = (await workspace_service.session.execute(stmt)).tuples().all()
        return {
            workflow_id
            for row in rows
            for workflow_id in row
            if workflow_id is not None
        }

    async def workflow_reference_diagnostics(
        self,
        workspace_service: SyncMappingService,
        spec: WorkspaceSpec,
        *,
        paths: PathsByType,
    ) -> list[PullDiagnostic]:
        """Block pulls whose response actions name a workflow or agent found nowhere.

        A workflow or an agent resolves in the incoming commit first, then in
        the workspace.
        """
        incoming_agents = {preset.slug for preset in spec.agent_presets.values()}
        incoming_aliases = {
            workflow.alias for workflow in spec.workflows.values() if workflow.alias
        }
        diagnostics: list[PullDiagnostic] = []
        references = [
            (source_id, response_action, target)
            for source_id, response_action in sorted(spec.response_actions.items())
            for target in (
                response_action,
                response_action.check,
                response_action.revert,
            )
            if target is not None
        ]
        for source_id, response_action, target in references:
            if (agent := target.agent) is not None:
                if (
                    agent in incoming_agents
                    or await _local_preset_id(workspace_service, agent) is not None
                ):
                    continue
                diagnostics.append(
                    PullDiagnostic(
                        workflow_path=self.path_in(paths, source_id),
                        workflow_title=self.display_name(response_action),
                        error_type="dependency",
                        message=(
                            f"Response action references an agent with slug "
                            f"{agent!r} that is in neither this commit nor "
                            "the workspace"
                        ),
                        details={
                            "code": "response_action_agent_not_found",
                            "agent": agent,
                        },
                    )
                )
                continue
            alias = target.workflow_alias
            workflow_id = target.workflow_id
            if alias is not None:
                if alias in incoming_aliases:
                    continue
                reference = f"alias {alias!r}"
            elif workflow_id is not None:
                if workflow_id in spec.workflows:
                    continue
                reference = f"id {workflow_id!r}"
            else:
                continue
            if await _local_workflow_id(workspace_service, target) is not None:
                continue
            diagnostics.append(
                PullDiagnostic(
                    workflow_path=self.path_in(paths, source_id),
                    workflow_title=self.display_name(response_action),
                    error_type="dependency",
                    message=(
                        f"Response action references a workflow with {reference} "
                        "that is in neither this commit nor the workspace"
                    ),
                    details={
                        "code": "response_action_workflow_not_found",
                        "workflow_alias": alias,
                        "workflow_id": workflow_id,
                    },
                )
            )
        return diagnostics

    async def ref_diagnostics(
        self,
        workspace_service: SyncMappingService,
        spec: WorkspaceSpec,
        *,
        paths: PathsByType,
    ) -> list[PullDiagnostic]:
        """Block pulls that reuse a ref or rename the ref of one in use."""
        service = _refs_service(workspace_service)
        diagnostics: list[PullDiagnostic] = []
        seen: dict[str, str] = {}
        # Rows the commit's files already own, which no other file adopts
        owned: set[uuid.UUID] = set()
        for source_id in spec.response_actions:
            if owner := await self._row_for_source_id(workspace_service, source_id):
                owned.add(owner.id)
        for source_id, response_action in sorted(spec.response_actions.items()):
            if (ref := response_action.ref) is None:
                continue
            message: str | None = None
            details: _RefConflictDetails = {}
            if ref in seen:
                message = f"Ref {ref!r} is used by more than one response action"
                details = {"code": ResponseActionErrorCode.REF_TAKEN.value}
            else:
                row = await self._row_for_source_id(workspace_service, source_id)
                if row is None:
                    # Not synced before: the import adopts the same target's row
                    row = await self._row_for_target(
                        workspace_service,
                        workflow_id=(
                            None
                            if response_action.action is not None
                            or response_action.agent is not None
                            else await _local_workflow_id(
                                workspace_service, response_action
                            )
                        ),
                        action_name=response_action.action,
                    )
                    if row is not None and row.id in owned:
                        # Its own file moves it to another target
                        row = None
                try:
                    if row is None:
                        await service.check_ref_free(ref)
                    else:
                        await service.check_ref_change(row, ref)
                except TracecatConflictError as e:
                    message = str(e)
                    details = _ref_conflict_details(e.detail)
            seen.setdefault(ref, source_id)
            if message is None:
                continue
            diagnostics.append(
                PullDiagnostic(
                    workflow_path=self.path_in(paths, source_id),
                    workflow_title=self.display_name(response_action),
                    error_type="conflict",
                    message=message,
                    details=dict(details),
                )
            )
        return diagnostics

    async def import_specs(
        self,
        workspace_service: SyncMappingService,
        workspace_spec: WorkspaceSpec,
    ) -> list[ImportedResource]:
        """Reconcile response action specs. Runs after workflows are imported."""
        session = workspace_service.session
        refs = _refs_service(workspace_service)
        # A file from before refs must not take a ref another file asks for
        file_refs = {
            spec.ref
            for spec in workspace_spec.response_actions.values()
            if spec.ref is not None
        }
        imported: list[ImportedResource] = []
        rows: dict[str, ResponseAction] = {}
        synced = {
            source_id
            for source_id in workspace_spec.response_actions
            if await self._row_for_source_id(workspace_service, source_id)
        }
        # Synced rows first: one that moves off a target frees it for a new file
        ordered = sorted(
            workspace_spec.response_actions.items(),
            key=lambda item: (item[0] not in synced, item[0]),
        )
        for source_id, spec in ordered:
            workflow: Workflow | None = None
            agent_preset_id: uuid.UUID | None = None
            if spec.agent is not None:
                agent_preset_id = await _local_preset_id(workspace_service, spec.agent)
                if agent_preset_id is None:
                    raise TracecatValidationError(
                        f"Response action {self.display_name(spec)!r} references "
                        "an agent that does not exist in this workspace"
                    )
                try:
                    validate_prompt(spec.prompt or "")
                except TracecatValidationError as e:
                    raise TracecatValidationError(
                        f"Response action {self.display_name(spec)!r}: {e}"
                    ) from e
            elif spec.action is None:
                workflow_id = await _local_workflow_id(workspace_service, spec)
                if workflow_id is not None:
                    workflow = await session.scalar(
                        select(Workflow).where(
                            Workflow.workspace_id == workspace_service.workspace_id,
                            Workflow.id == workflow_id,
                        )
                    )
                if workflow is None:
                    raise TracecatValidationError(
                        f"Response action {self.display_name(spec)!r} references "
                        "a workflow that does not exist in this workspace"
                    )
            by_target = await self._row_for_target(
                workspace_service,
                workflow_id=workflow.id if workflow is not None else None,
                action_name=spec.action,
            )
            response_action = await self._row_for_source_id(
                workspace_service, source_id
            )
            if response_action is None:
                # Not synced before: adopt the response action for the same target
                response_action = by_target
            elif by_target is not None and by_target.id != response_action.id:
                raise TracecatValidationError(
                    f"Response action {self.display_name(spec)!r} targets a "
                    "workflow or action that another response action already runs"
                )
            if response_action is None:
                if spec.ref is not None:
                    await refs.check_ref_free(spec.ref)
                response_action = ResponseAction(
                    workspace_id=workspace_service.workspace_id,
                    # A file from before refs: the workspace names it
                    ref=spec.ref
                    or await refs.new_ref(
                        spec.workflow_alias or self.display_name(spec) or "",
                        reserved=file_refs,
                    ),
                )
            response_action.agent_preset_id = agent_preset_id
            response_action.prompt = spec.prompt if agent_preset_id else None
            if agent_preset_id is not None:
                response_action.kind = ResponseActionKind.AGENT.value
                response_action.workflow_id = None
                response_action.action_name = None
                response_action.title = spec.title
                response_action.description = spec.description
            elif workflow is not None:
                response_action.kind = ResponseActionKind.WORKFLOW.value
                response_action.workflow_id = workflow.id
                response_action.action_name = None
                # The workflow's own title and description are not overrides
                response_action.title = (
                    None if spec.title == workflow.title else spec.title
                )
                response_action.description = (
                    None
                    if spec.description == (workflow.description or None)
                    else spec.description
                )
            else:
                response_action.kind = ResponseActionKind.ACTION.value
                response_action.workflow_id = None
                response_action.action_name = spec.action
                response_action.title = spec.title
                response_action.description = spec.description
            response_action.args = spec.args or None
            response_action.icon = spec.icon
            response_action.icon_color = spec.icon_color
            response_action.classification = (
                spec.classification.model_dump(exclude_none=True)
                if spec.classification
                else {}
            )
            for kind, call in (
                (ResponseActionCallKind.CHECK, spec.check),
                (ResponseActionCallKind.REVERT, spec.revert),
            ):
                set_call(
                    response_action,
                    kind,
                    await self._import_call(workspace_service, spec, kind, call),
                )
            if spec.ref is not None:
                await refs.change_ref(response_action, spec.ref)
            session.add(response_action)
            await session.flush()
            imported.append(self.imported_resource(source_id, response_action.id))
            rows[source_id] = response_action
        await session.flush()
        return imported

    async def _import_call(
        self,
        workspace_service: SyncMappingService,
        spec: ResponseActionResourceSpec,
        kind: ResponseActionCallKind,
        call: ResponseActionCallSpec | None,
    ) -> ResponseActionTarget:
        """What to save for a revert or check.

        Raises:
            TracecatValidationError: If its workflow or agent is not in the
                workspace, or its arguments or prompt read a context they may
                not.
        """
        if call is None:
            return ResponseActionTarget()
        name = f"Response action {self.display_name(spec)!r}"
        if call.agent is not None:
            agent_preset_id = await _local_preset_id(workspace_service, call.agent)
            if agent_preset_id is None:
                raise TracecatValidationError(
                    f"{name} has a {kind.value} agent that does not exist "
                    "in this workspace"
                )
            try:
                validate_prompt(
                    call.prompt or "",
                    call=kind,
                    what=f"{kind.value} prompt",
                )
            except TracecatValidationError as e:
                raise TracecatValidationError(f"{name}: {e}") from e
            return ResponseActionTarget(
                agent_preset_id=agent_preset_id, prompt=call.prompt
            )
        workflow_id: uuid.UUID | None = None
        if call.action is None:
            workflow_id = await _local_workflow_id(workspace_service, call)
            if workflow_id is None:
                raise TracecatValidationError(
                    f"{name} has a {kind.value} workflow that does not exist "
                    "in this workspace"
                )
        try:
            validate_call_args(call.args, call=kind, is_action=call.action is not None)
        except TracecatValidationError as e:
            raise TracecatValidationError(f"{name}: {e}") from e
        return ResponseActionTarget(
            workflow_id=workflow_id, action_name=call.action, args=call.args or None
        )

    async def _row_for_target(
        self,
        workspace_service: SyncMappingService,
        *,
        workflow_id: uuid.UUID | None,
        action_name: str | None,
    ) -> ResponseAction | None:
        """Load the response action that runs the workflow or registry action."""
        if workflow_id is not None:
            target = ResponseAction.workflow_id == workflow_id
        elif action_name is not None:
            target = ResponseAction.action_name == action_name
        else:
            return None
        return await workspace_service.session.scalar(
            select(ResponseAction).where(
                ResponseAction.workspace_id == workspace_service.workspace_id,
                target,
            )
        )

    async def _row_for_source_id(
        self, workspace_service: SyncMappingService, source_id: str
    ) -> ResponseAction | None:
        """Load the response action synced as ``source_id``.

        Falls back to the row whose own id is ``source_id``: the id a first
        push mints, before any mapping exists.
        """
        if row := await self._row_by_source_id(
            workspace_service,
            source_id=source_id,
            model=ResponseAction,
        ):
            return row
        try:
            response_action_id = uuid.UUID(source_id)
        except ValueError:
            return None
        return await workspace_service.session.scalar(
            select(ResponseAction).where(
                ResponseAction.workspace_id == workspace_service.workspace_id,
                ResponseAction.id == response_action_id,
            )
        )


async def _local_preset_id(
    workspace_service: SyncMappingService, slug: str
) -> uuid.UUID | None:
    """The workspace's live agent preset with this slug."""
    return await workspace_service.session.scalar(
        select(AgentPreset.id).where(
            AgentPreset.workspace_id == workspace_service.workspace_id,
            AgentPreset.slug == slug,
            AgentPreset.deleted_at.is_(None),
        )
    )


def _call_spec(
    target: ResponseActionTarget,
    *,
    aliases: dict[uuid.UUID, str | None],
    slugs: dict[uuid.UUID, str],
    source_ids: dict[uuid.UUID, str],
) -> ResponseActionCallSpec | None:
    """Project a revert or a check, naming its workflow as the target is named."""
    workflow_id, action_name, args = (
        target.workflow_id,
        target.action_name,
        target.args,
    )
    if target.agent_preset_id is not None:
        if (slug := slugs.get(target.agent_preset_id)) is None:
            # Its agent was deleted: there is nothing to name
            return None
        return ResponseActionCallSpec(agent=slug, prompt=target.prompt)
    if action_name is not None:
        return ResponseActionCallSpec(action=action_name, args=args or None)
    if workflow_id is None:
        return None
    if alias := aliases.get(workflow_id):
        return ResponseActionCallSpec(workflow_alias=alias, args=args or None)
    return ResponseActionCallSpec(
        workflow_id=source_ids.get(workflow_id)
        or WorkflowUUID.new(workflow_id).short(),
        args=args or None,
    )


def _refs_service(workspace_service: SyncMappingService) -> ResponseActionsService:
    return ResponseActionsService(
        workspace_service.session, role=workspace_service.role
    )


async def _workflow_source_ids(
    workspace_service: SyncMappingService,
) -> dict[uuid.UUID, str]:
    """Load the Git source id of every synced workflow, keyed by local id."""
    return await _WORKFLOW_MAPPINGS.source_ids_by_local_id(workspace_service)


async def _local_workflow_id(
    workspace_service: SyncMappingService,
    spec: ResponseActionResourceSpec | ResponseActionCallSpec,
) -> uuid.UUID | None:
    """Resolve a spec's workflow reference to a workflow in the workspace."""
    session = workspace_service.session
    if spec.workflow_alias is not None:
        return await session.scalar(
            select(Workflow.id).where(
                Workflow.workspace_id == workspace_service.workspace_id,
                Workflow.alias == spec.workflow_alias,
            )
        )
    if spec.workflow_id is None:
        return None
    if local_id := await _WORKFLOW_MAPPINGS.local_id_for_source_id(
        workspace_service, spec.workflow_id
    ):
        return local_id
    # An unmapped source id is the workflow's own short id
    try:
        legacy_id = WorkflowUUID.new(spec.workflow_id)
    except ValueError:
        return None
    return await session.scalar(
        select(Workflow.id).where(
            Workflow.workspace_id == workspace_service.workspace_id,
            Workflow.id == legacy_id,
        )
    )
