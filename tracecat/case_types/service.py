from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from tracecat.auth.schemas import UserRead
from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.case_types.expressions import (
    MAX_TABLE_ROWS,
    ExpressionKind,
    Reference,
    RenderValues,
    TableData,
    parse_references,
    render,
)
from tracecat.case_types.references import MAX_REFERENCED_BY, CaseTypeErrorCode
from tracecat.case_types.schemas import (
    DEFAULT_CASE_TYPE_REF,
    CaseTypeCreate,
    CaseTypeDefinition,
    CaseTypePreviewCreate,
    CaseTypePreviewRead,
    CaseTypeProblem,
    CaseTypeRead,
    CaseTypeReadMinimal,
    CaseTypeTask,
    CaseTypeTaskGroupPreview,
    CaseTypeTaskPreview,
    CaseTypeUpdate,
    PreviewExpression,
    PreviewText,
)
from tracecat.case_types.store import (
    PinnedCaseType,
    get_case_type_version,
    get_pinned_case_type,
)
from tracecat.cases.rows.service import CaseTableRowsService
from tracecat.cases.schemas import (
    DEFAULT_CASE_TYPE,
    CaseFieldReadMinimal,
    CaseTaskGroupRead,
    CaseTaskRead,
)
from tracecat.cases.service import CaseFieldsService
from tracecat.db.models import (
    Case,
    CaseTask,
    CaseTaskRun,
    CaseType,
    CaseTypeVersion,
    ResponseAction,
    Table,
)
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.logger import logger
from tracecat.pagination import Page, PageParams, paginate
from tracecat.service import BaseWorkspaceService


@dataclass(frozen=True, slots=True)
class RenderedTask:
    """A case type task's text rendered from its case's current values."""

    title: str
    description: str | None
    group: CaseTaskGroupRead | None


def _task_references(tasks: Sequence[CaseTypeTask]) -> list[Reference]:
    references: list[Reference] = []
    for task in tasks:
        references.extend(parse_references(task.title, allow_tables=True))
        if task.description is not None:
            references.extend(parse_references(task.description, allow_tables=True))
    return references


async def load_render_values(
    session: AsyncSession,
    role: Role | None,
    case: Case,
    definition: CaseTypeDefinition,
    *,
    tables: set[str],
) -> RenderValues:
    """Read what a case's expressions resolve against.

    One read for the case's field values and, for each table in ``tables``
    that still exists, one capped read of the rows linked to the case.
    """
    allowed = set(definition.fields)
    field_values = await CaseFieldsService(session, role).get_fields(case) or {}
    fields = {name: value for name, value in field_values.items() if name in allowed}

    table_data: dict[str, TableData] = {}
    wanted = tables & set(definition.tables)
    if wanted:
        found = (
            await session.scalars(
                select(Table)
                .options(selectinload(Table.columns))
                .where(Table.workspace_id == case.workspace_id, Table.name.in_(wanted))
            )
        ).all()
        rows_service = CaseTableRowsService(session, role)
        for table in found:
            page = await rows_service.list_rows(
                case_id=case.id, limit=MAX_TABLE_ROWS, table_id=table.id
            )
            table_data[table.name] = TableData(
                columns=[column.name for column in table.columns],
                rows=[row.row_data for row in page.items if row.row_data is not None],
                total=page.total_estimate or len(page.items),
            )
    return RenderValues(fields=fields, tables=table_data)


async def render_case_tasks(
    session: AsyncSession, role: Role | None, tasks: Sequence[CaseTask]
) -> dict[uuid.UUID, RenderedTask]:
    """Render the tasks that come from a case type, keyed by task ID.

    Tasks of default-type cases are skipped without a query. The tasks of one
    case cost one case type read, one field read and one read per table their
    descriptions reference.
    """
    by_case: dict[uuid.UUID, list[CaseTask]] = {}
    for task in tasks:
        if task.position is not None:
            by_case.setdefault(task.case_id, []).append(task)
    if not by_case:
        return {}

    cases = (
        await session.scalars(
            select(Case).where(
                Case.id.in_(by_case), Case.case_type_version_id.is_not(None)
            )
        )
    ).all()
    rendered: dict[uuid.UUID, RenderedTask] = {}
    for case in cases:
        if case.case_type_version_id is None:
            continue
        pinned = await get_pinned_case_type(
            session, case.workspace_id, case.case_type_version_id
        )
        definition = pinned.definition
        ordered = definition.ordered_tasks()
        case_tasks = [
            task
            for task in by_case[case.id]
            if task.position is not None and task.position < len(ordered)
        ]
        tables = {
            reference.name
            for reference in _task_references(
                [
                    ordered[task.position]
                    for task in case_tasks
                    if task.position is not None
                ]
            )
            if reference.kind is ExpressionKind.TABLE
        }
        values = await load_render_values(
            session, role, case, definition, tables=tables
        )
        group_titles: dict[int, str] = {}
        for task in case_tasks:
            if task.position is None:
                continue
            spec = ordered[task.position]
            group: CaseTaskGroupRead | None = None
            if (index := definition.group_index_of(task.position)) is not None:
                if index not in group_titles:
                    group_titles[index] = render(
                        definition.task_groups[index].title, values, markdown=False
                    )
                group = CaseTaskGroupRead(index=index, title=group_titles[index])
            rendered[task.id] = RenderedTask(
                title=render(spec.title, values, markdown=False),
                description=None
                if spec.description is None
                else render(spec.description, values, markdown=True),
                group=group,
            )
    return rendered


async def read_case_tasks(
    session: AsyncSession, role: Role | None, tasks: Sequence[CaseTask]
) -> list[CaseTaskRead]:
    """Build the API read model of tasks, rendering case type task text."""
    rendered = await render_case_tasks(session, role, tasks)
    reads: list[CaseTaskRead] = []
    for task in tasks:
        text = rendered.get(task.id)
        reads.append(
            CaseTaskRead(
                id=task.id,
                created_at=task.created_at,
                updated_at=task.updated_at,
                case_id=task.case_id,
                title=text.title if text is not None else task.title,
                description=text.description if text is not None else task.description,
                priority=task.priority,
                status=task.status,
                assignee=UserRead.model_validate(task.assignee, from_attributes=True)
                if task.assignee
                else None,
                workflow_id=WorkflowUUID.new(task.workflow_id).short()
                if task.workflow_id
                else None,
                default_trigger_values=task.default_trigger_values,
                response_action_id=task.response_action_id,
                action_name=task.response_action.action_name
                if task.response_action
                else None,
                position=task.position,
                group=text.group if text is not None else None,
            )
        )
    return reads


async def read_case_task(
    session: AsyncSession, role: Role | None, task: CaseTask
) -> CaseTaskRead:
    return (await read_case_tasks(session, role, [task]))[0]


async def render_case_task_run_text(
    session: AsyncSession, role: Role | None, task: CaseTask
) -> RenderedTask | None:
    """Render a case type task's text for a run that is about to start.

    Called before the run starts, so the run's own case updates cannot reach
    the text kept for it. Returns None for a task of a default-type case.
    """
    if task.position is None:
        return None
    return (await render_case_tasks(session, role, [task])).get(task.id)


async def record_case_task_run(
    session: AsyncSession,
    task: CaseTask,
    wf_exec_id: str,
    text: RenderedTask | None,
) -> None:
    """Keep the task text rendered for the run that just started.

    The run has already started, so a database failure here is logged and the
    run is left without its text rather than reported as a failed run.
    """
    if text is None:
        return
    try:
        session.add(
            CaseTaskRun(
                workspace_id=task.workspace_id,
                task_id=task.id,
                wf_exec_id=wf_exec_id,
                title=text.title,
                description=text.description,
            )
        )
        await session.commit()
    except SQLAlchemyError as e:
        await session.rollback()
        logger.warning(
            "Could not keep the case task text of a run",
            task_id=task.id,
            wf_exec_id=wf_exec_id,
            error=type(e).__name__,
        )


async def read_case_task_run_texts(
    session: AsyncSession, workspace_id: uuid.UUID, wf_exec_ids: Sequence[str]
) -> dict[str, CaseTaskRun]:
    """Return the kept task text of runs, keyed by workflow execution ID."""
    if not wf_exec_ids:
        return {}
    runs = await session.scalars(
        select(CaseTaskRun).where(
            CaseTaskRun.workspace_id == workspace_id,
            CaseTaskRun.wf_exec_id.in_(wf_exec_ids),
        )
    )
    return {run.wf_exec_id: run for run in runs}


class CaseTypesService(BaseWorkspaceService):
    """Case types: the fields, always-linked tables and tasks of a kind of case."""

    service_name = "case_types"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.fields = CaseFieldsService(session=self.session, role=self.role)

    async def _field_definitions(self) -> list[CaseFieldReadMinimal]:
        return [
            definition
            for definition in await self.fields.list_field_definitions()
            if not definition.reserved
        ]

    async def find_problems(
        self, definition: CaseTypeDefinition
    ) -> list[CaseTypeProblem]:
        """Return the fields, tables and response actions that do not exist."""
        problems: list[CaseTypeProblem] = []
        known_fields = {field.id for field in await self._field_definitions()}
        problems.extend(
            CaseTypeProblem(
                message=f"Case field '{name}' does not exist", path=["fields", index]
            )
            for index, name in enumerate(definition.fields)
            if name not in known_fields
        )
        if definition.tables:
            known_tables = set(
                (
                    await self.session.scalars(
                        select(Table.name).where(
                            Table.workspace_id == self.workspace_id,
                            Table.name.in_(definition.tables),
                        )
                    )
                ).all()
            )
            problems.extend(
                CaseTypeProblem(
                    message=f"Table '{name}' does not exist", path=["tables", index]
                )
                for index, name in enumerate(definition.tables)
                if name not in known_tables
            )
        if definition.response_actions():
            known_actions = await self._response_action_ids(definition)
            located: list[tuple[list[str | int], CaseTypeTask]] = [
                (["task_groups", group_index, "tasks", task_index], task)
                for group_index, group in enumerate(definition.task_groups)
                for task_index, task in enumerate(group.tasks)
            ]
            located.extend(
                (["tasks", task_index], task)
                for task_index, task in enumerate(definition.tasks)
            )
            problems.extend(
                CaseTypeProblem(
                    message=f"Response action '{task.response_action}' does not exist",
                    path=[*path, "response_action"],
                )
                for path, task in located
                if task.response_action is not None
                and task.response_action not in known_actions
            )
        return problems

    async def _response_action_ids(
        self, definition: CaseTypeDefinition
    ) -> dict[uuid.UUID | str, uuid.UUID]:
        """Map each ref or ID the definition names to the response action's ID.

        A name with no response action in the workspace is left out.
        """
        names = definition.response_actions()
        if not names:
            return {}
        rows = (
            await self.session.execute(
                select(ResponseAction.id, ResponseAction.ref).where(
                    ResponseAction.workspace_id == self.workspace_id,
                    sa.or_(
                        ResponseAction.id.in_(
                            [name for name in names if isinstance(name, uuid.UUID)]
                        ),
                        ResponseAction.ref.in_(
                            [name for name in names if isinstance(name, str)]
                        ),
                    ),
                )
            )
        ).tuples()
        found: dict[uuid.UUID | str, uuid.UUID] = {}
        for action_id, ref in rows:
            if action_id in names:
                found[action_id] = action_id
            if ref in names:
                found[ref] = action_id
        return found

    async def _response_action_refs(
        self, action_ids: Collection[uuid.UUID]
    ) -> dict[uuid.UUID | str, uuid.UUID | str]:
        """Map response action IDs to their refs."""
        if not action_ids:
            return {}
        rows = await self.session.execute(
            select(ResponseAction.id, ResponseAction.ref).where(
                ResponseAction.workspace_id == self.workspace_id,
                ResponseAction.id.in_(action_ids),
            )
        )
        return dict(rows.tuples().all())

    async def _with_refs(self, definition: CaseTypeDefinition) -> CaseTypeDefinition:
        """Return a stored definition as it is read: response actions by ref."""
        return definition.with_response_actions(
            await self._response_action_refs(definition.response_action_ids())
        )

    async def _to_stored(self, definition: CaseTypeDefinition) -> CaseTypeDefinition:
        """Check a definition and return it as it is saved: response actions by ID.

        A response action keeps its ID when its ref is renamed, and case tasks
        link to the ID, so the ID is what a version stores.

        Raises:
            TracecatValidationError: If the definition names something missing.
        """
        if problems := await self.find_problems(definition):
            raise TracecatValidationError(
                "; ".join(problem.message for problem in problems)
            )
        stored = definition.with_response_actions(
            await self._response_action_ids(definition)
        )
        # A ref renamed since the check above would be saved as a dangling name
        if unresolved := stored.response_actions() - stored.response_action_ids():
            names = ", ".join(repr(str(name)) for name in sorted(unresolved, key=str))
            raise TracecatValidationError(f"Response action {names} does not exist")
        return stored

    async def _to_read(self, pinned: PinnedCaseType) -> CaseTypeRead:
        allowed = set(pinned.definition.fields)
        position = {name: index for index, name in enumerate(pinned.definition.fields)}
        eligible = sorted(
            (field for field in await self._field_definitions() if field.id in allowed),
            key=lambda field: position[field.id],
        )
        case_type = pinned.case_type
        return CaseTypeRead(
            id=case_type.id,
            ref=case_type.ref,
            name=case_type.name,
            description=case_type.description,
            icon=case_type.icon,
            icon_color=case_type.icon_color,
            version=pinned.version.version,
            latest_version=case_type.latest_version,
            definition=await self._with_refs(pinned.definition),
            eligible_fields=eligible,
            created_at=case_type.created_at,
            updated_at=case_type.updated_at,
        )

    async def _read_default(self) -> CaseTypeRead:
        fields = await self._field_definitions()
        return CaseTypeRead(
            id=None,
            ref=DEFAULT_CASE_TYPE.ref,
            name=DEFAULT_CASE_TYPE.name,
            description="Every custom field, no predefined tasks.",
            version=DEFAULT_CASE_TYPE.version,
            latest_version=DEFAULT_CASE_TYPE.version,
            # Not an authored definition, so its size limits do not apply
            definition=CaseTypeDefinition.model_construct(
                fields=[field.id for field in fields]
            ),
            eligible_fields=fields,
        )

    @require_scope("case:read")
    async def list_case_types(
        self, *, page: PageParams, search: str | None = None
    ) -> Page[CaseTypeReadMinimal]:
        """List the workspace's case types by ref. The default type is not listed."""
        statement = select(CaseType).where(CaseType.workspace_id == self.workspace_id)
        if search and (term := search.strip()):
            pattern = f"%{term}%"
            statement = statement.where(
                sa.or_(
                    CaseType.ref.ilike(pattern, escape="\\"),
                    CaseType.name.ilike(pattern, escape="\\"),
                )
            )
        rows = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(CaseType.ref.asc(), CaseType.id.asc()),
        )
        counts: dict[uuid.UUID, int] = {}
        if rows.items:
            counts = dict(
                (
                    await self.session.execute(
                        select(CaseTypeVersion.case_type_id, func.count(Case.id))
                        .join(Case, Case.case_type_version_id == CaseTypeVersion.id)
                        .where(
                            CaseTypeVersion.case_type_id.in_(
                                [case_type.id for case_type in rows.items]
                            )
                        )
                        .group_by(CaseTypeVersion.case_type_id)
                    )
                )
                .tuples()
                .all()
            )
        return Page(
            items=[
                CaseTypeReadMinimal(
                    id=case_type.id,
                    ref=case_type.ref,
                    name=case_type.name,
                    description=case_type.description,
                    icon=case_type.icon,
                    icon_color=case_type.icon_color,
                    version=case_type.latest_version,
                    case_count=counts.get(case_type.id, 0),
                    created_at=case_type.created_at,
                    updated_at=case_type.updated_at,
                )
                for case_type in rows.items
            ],
            next_cursor=rows.next_cursor,
            prev_cursor=rows.prev_cursor,
        )

    @require_scope("case:read")
    async def get_case_type(self, ref: str, version: int | None = None) -> CaseTypeRead:
        """Read a case type version with the field definitions it allows.

        ``default`` reads the built-in default type, which allows every field.

        Raises:
            TracecatNotFoundError: If the type or version does not exist.
        """
        if ref == DEFAULT_CASE_TYPE_REF:
            return await self._read_default()
        return await self._to_read(
            await get_case_type_version(self.session, self.workspace_id, ref, version)
        )

    async def add_case_type(self, params: CaseTypeCreate) -> PinnedCaseType:
        """Add a case type at version 1 without committing.

        Raises:
            TracecatValidationError: If the definition names something missing.
            TracecatConflictError: If the ref is taken.
        """
        definition = await self._to_stored(params.definition)
        taken = await self.session.scalar(
            select(CaseType.id).where(
                CaseType.workspace_id == self.workspace_id,
                CaseType.ref == params.ref,
            )
        )
        if taken is not None:
            raise TracecatConflictError(f"Case type '{params.ref}' already exists")
        case_type = CaseType(
            workspace_id=self.workspace_id,
            ref=params.ref,
            name=params.name,
            description=params.description,
            icon=params.icon,
            icon_color=params.icon_color,
            latest_version=1,
        )
        self.session.add(case_type)
        await self.session.flush()
        version = CaseTypeVersion(
            workspace_id=self.workspace_id,
            case_type_id=case_type.id,
            version=1,
            definition=definition.model_dump(mode="json"),
        )
        self.session.add(version)
        await self.session.flush()
        return PinnedCaseType(
            case_type=case_type, version=version, definition=definition
        )

    async def change_case_type(
        self, ref: str, params: CaseTypeUpdate
    ) -> PinnedCaseType:
        """Change a case type without committing.

        A changed definition is saved as a new version; an unchanged one is not.

        Raises:
            TracecatNotFoundError: If the type does not exist.
            TracecatValidationError: If the definition names something missing.
        """
        case_type = await self.session.scalar(
            select(CaseType)
            .where(CaseType.workspace_id == self.workspace_id, CaseType.ref == ref)
            .with_for_update()
        )
        if case_type is None:
            raise TracecatNotFoundError(f"Case type '{ref}' not found")
        if "name" in params.model_fields_set and params.name is not None:
            case_type.name = params.name
        if "description" in params.model_fields_set:
            case_type.description = params.description
        if "icon" in params.model_fields_set:
            case_type.icon = params.icon
        if "icon_color" in params.model_fields_set:
            case_type.icon_color = params.icon_color
        if params.definition is not None:
            latest = await get_case_type_version(self.session, self.workspace_id, ref)
            definition = await self._to_stored(params.definition)
            if definition != latest.definition:
                case_type.latest_version += 1
                self.session.add(
                    CaseTypeVersion(
                        workspace_id=self.workspace_id,
                        case_type_id=case_type.id,
                        version=case_type.latest_version,
                        definition=definition.model_dump(mode="json"),
                    )
                )
        await self.session.flush()
        return await get_case_type_version(self.session, self.workspace_id, ref)

    @require_scope("case:create")
    async def create_case_type(self, params: CaseTypeCreate) -> CaseTypeRead:
        """Create a case type at version 1.

        Raises:
            TracecatValidationError: If the definition names something missing.
            TracecatConflictError: If the ref is taken.
        """
        try:
            pinned = await self.add_case_type(params)
            await self.session.commit()
        except IntegrityError as e:
            # A concurrent create took the ref
            await self.session.rollback()
            raise TracecatConflictError(
                f"Case type '{params.ref}' already exists"
            ) from e
        await self.session.refresh(pinned.case_type)
        return await self._to_read(pinned)

    @require_scope("case:update")
    async def update_case_type(self, ref: str, params: CaseTypeUpdate) -> CaseTypeRead:
        """Update a case type; a changed definition becomes a new version.

        Existing cases keep the version they were created with.
        """
        await self.change_case_type(ref, params)
        await self.session.commit()
        return await self._to_read(
            await get_case_type_version(self.session, self.workspace_id, ref)
        )

    @require_scope("case:delete")
    async def delete_case_type(self, ref: str) -> None:
        """Delete a case type that no case uses.

        Raises:
            TracecatConflictError: If cases of any version of the type exist.
        """
        case_type = await self.session.scalar(
            select(CaseType)
            .where(CaseType.workspace_id == self.workspace_id, CaseType.ref == ref)
            .with_for_update()
        )
        if case_type is None:
            raise TracecatNotFoundError(f"Case type '{ref}' not found")
        case_ids = (
            await self.session.scalars(
                select(Case.id)
                .join(CaseTypeVersion, CaseTypeVersion.id == Case.case_type_version_id)
                .where(CaseTypeVersion.case_type_id == case_type.id)
                .limit(MAX_REFERENCED_BY)
            )
        ).all()
        if case_ids:
            raise TracecatConflictError(
                f"Case type '{ref}' is used by cases",
                detail={
                    "code": CaseTypeErrorCode.IN_USE.value,
                    "referenced_by": [str(case_id) for case_id in case_ids],
                },
            )
        await self.session.delete(case_type)
        await self.session.commit()

    @require_scope("case:read")
    async def preview(self, params: CaseTypePreviewCreate) -> CaseTypePreviewRead:
        """Render a saved type or an unsaved definition, optionally with a case.

        Nothing is written. Without a case every expression renders as a
        ``{name}`` placeholder.

        Raises:
            TracecatNotFoundError: If the named type or the case does not exist.
        """
        if params.definition is not None:
            definition = params.definition
        else:
            assert params.ref is not None  # enforced by CaseTypePreviewCreate
            definition = (
                await get_case_type_version(
                    self.session, self.workspace_id, params.ref, params.version
                )
            ).definition

        values: RenderValues | None = None
        if params.case_id is not None:
            case = await self.session.scalar(
                select(Case).where(
                    Case.workspace_id == self.workspace_id, Case.id == params.case_id
                )
            )
            if case is None:
                raise TracecatNotFoundError(f"Case {params.case_id} not found")
            values = await load_render_values(
                self.session,
                self.role,
                case,
                definition,
                tables={
                    reference.name
                    for reference in _task_references(definition.ordered_tasks())
                    if reference.kind is ExpressionKind.TABLE
                },
            )

        action_ids = await self._response_action_ids(definition)
        action_refs = await self._response_action_refs(set(action_ids.values()))

        def text(raw: str, *, markdown: bool) -> PreviewText:
            expressions: list[PreviewExpression] = []
            for reference in dict.fromkeys(parse_references(raw, allow_tables=True)):
                if values is None:
                    resolved = False
                elif reference.kind is ExpressionKind.TABLE:
                    table = values.tables.get(reference.name)
                    resolved = table is not None and bool(table.rows)
                else:
                    resolved = values.fields.get(reference.name) is not None
                expressions.append(
                    PreviewExpression(
                        expression=reference.path,
                        kind=reference.kind,
                        name=reference.name,
                        resolved=resolved,
                    )
                )
            return PreviewText(
                raw=raw,
                rendered=render(raw, values, markdown=markdown),
                expressions=expressions,
            )

        def task_preview(position: int, task: CaseTypeTask) -> CaseTypeTaskPreview:
            action_id = (
                action_ids.get(task.response_action)
                if task.response_action is not None
                else None
            )
            return CaseTypeTaskPreview(
                position=position,
                title=text(task.title, markdown=False),
                description=None
                if task.description is None
                else text(task.description, markdown=True),
                priority=task.priority,
                response_action=action_refs.get(action_id, task.response_action)
                if action_id is not None
                else task.response_action,
                response_action_id=action_id,
            )

        position = 0
        groups: list[CaseTypeTaskGroupPreview] = []
        for group in definition.task_groups:
            tasks = [
                task_preview(position + offset, task)
                for offset, task in enumerate(group.tasks)
            ]
            position += len(group.tasks)
            groups.append(
                CaseTypeTaskGroupPreview(
                    title=text(group.title, markdown=False), tasks=tasks
                )
            )
        return CaseTypePreviewRead(
            case_id=params.case_id,
            fields=definition.fields,
            tables=definition.tables,
            task_groups=groups,
            tasks=[
                task_preview(position + offset, task)
                for offset, task in enumerate(definition.tasks)
            ],
            problems=await self.find_problems(definition),
        )
