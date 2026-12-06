import uuid
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.case_types.schemas import (
    MAX_FIELDS,
    CaseTypeCreate,
    CaseTypeDefinition,
    CaseTypePreviewCreate,
    CaseTypeTask,
    CaseTypeTaskGroup,
    CaseTypeUpdate,
)
from tracecat.case_types.service import (
    CaseTypesService,
    read_case_task_run_texts,
    read_case_tasks,
    record_case_task_run,
    render_case_task_run_text,
)
from tracecat.case_types.store import read_case_type_ref
from tracecat.cases.enums import (
    CaseEventType,
    CaseFieldReadType,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseTaskStatus,
)
from tracecat.cases.rows.schemas import CaseTableRowInsertCreate
from tracecat.cases.rows.service import CaseTableRowsService
from tracecat.cases.schemas import (
    CaseCreate,
    CaseFieldCreate,
    CaseFieldReadMinimal,
    CaseFieldUpdate,
    CaseTaskCreate,
    CaseTaskUpdate,
    CaseUpdate,
)
from tracecat.cases.service import CaseFieldsService, CasesService, CaseTasksService
from tracecat.db.models import (
    Case,
    CaseEvent,
    CaseTask,
    CaseTypeVersion,
    ResponseAction,
    Workflow,
)
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import PageParams
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.schemas import (
    ResponseActionCreate,
    ResponseActionUpdate,
)
from tracecat.response_actions.service import ResponseActionsService
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableCreate,
    TableRowInsert,
    TableUpdate,
)
from tracecat.tables.service import TablesService
from tracecat.workflow.management.folders.service import WorkflowFolderService
from tracecat.workflow.management.management import WorkflowsManagementService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


@pytest.fixture
def service(session: AsyncSession, svc_role: Role) -> CaseTypesService:
    return CaseTypesService(session=session, role=svc_role)


@pytest.fixture
def cases(session: AsyncSession, svc_role: Role) -> CasesService:
    return CasesService(session=session, role=svc_role)


@pytest.fixture
def tasks(session: AsyncSession, svc_role: Role) -> CaseTasksService:
    return CaseTasksService(session=session, role=svc_role)


@pytest.fixture
async def response_action(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> ResponseAction:
    actions = ResponseActionsService(session=session, role=svc_role)

    async def resolve_lock(action_name: str) -> RegistryLock:
        return RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={action_name: "tracecat_registry"},
        )

    monkeypatch.setattr(actions, "_resolve_lock", resolve_lock)
    return await actions.create_response_action(
        ResponseActionCreate(action_name="core.transform.reshape")
    )


@pytest.fixture
async def workspace_resources(session: AsyncSession, svc_role: Role) -> None:
    """Three case fields and an ``iocs`` table."""
    fields = CaseFieldsService(session=session, role=svc_role)
    for name in ("sender_domain", "reporter_email", "unrelated"):
        await fields.create_field(CaseFieldCreate(name=name, type=SqlType.TEXT))
    tables = TablesService(session=session, role=svc_role)
    await tables.create_table(
        TableCreate(
            name="iocs",
            columns=[
                TableColumnCreate(name="indicator", type=SqlType.TEXT),
                TableColumnCreate(name="kind", type=SqlType.TEXT),
            ],
        )
    )


def _definition(response_action_id: uuid.UUID | None = None) -> CaseTypeDefinition:
    return CaseTypeDefinition(
        fields=["sender_domain", "reporter_email"],
        tables=["iocs"],
        task_groups=[
            CaseTypeTaskGroup(
                title="Triage ${{ case.fields.sender_domain }}",
                tasks=[
                    CaseTypeTask(
                        title="Check reputation of ${{ case.fields.sender_domain }}",
                        description=(
                            "Reporter: ${{ case.fields.reporter_email }}\n\n"
                            "${{ case.tables.iocs }}"
                        ),
                        priority=CasePriority.HIGH,
                        response_action=response_action_id,
                        args={"value": 1} if response_action_id else None,
                    ),
                    CaseTypeTask(title="Quarantine the email"),
                ],
            )
        ],
        tasks=[CaseTypeTask(title="Notify reporter")],
    )


def _case_create(case_type: str | None = None, **fields: str) -> CaseCreate:
    return CaseCreate(
        summary="Reported email",
        description="An email was reported",
        status=CaseStatus.NEW,
        priority=CasePriority.MEDIUM,
        severity=CaseSeverity.LOW,
        case_type=case_type,
        fields=fields or None,
    )


async def test_case_types_and_typed_cases_are_available_without_case_addons(
    service: CaseTypesService,
    cases: CasesService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        CaseTypesService, "has_entitlement", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(CasesService, "has_entitlement", AsyncMock(return_value=False))

    created = await service.create_case_type(
        CaseTypeCreate(ref="public_type", name="Public type")
    )
    listed = await service.list_case_types(page=PageParams(limit=10))
    read = await service.get_case_type("public_type")
    case = await cases.create_case(_case_create("public_type"))

    assert created.ref == read.ref == "public_type"
    assert [item.ref for item in listed.items] == ["public_type"]
    assert case.case_type_version_id is not None


@pytest.fixture
async def phishing(
    service: CaseTypesService,
    workspace_resources: None,
    response_action: ResponseAction,
) -> None:
    await service.create_case_type(
        CaseTypeCreate(
            ref="phishing",
            name="Phishing",
            definition=_definition(response_action.id),
        )
    )


@pytest.mark.parametrize(
    "task",
    [
        {"title": "${{ FN.concat('a', 'b') }}"},
        {"title": "${{ SECRETS.api.KEY }}"},
        {"title": "${{ case.fields.sender_domain.__class__ }}"},
        {"title": "${{ case.fields.sender_domain | upper }}"},
        {"title": "${{ case.fields.sender_domain"},
        {"title": "${{ case.summary }}"},
        # A table belongs in a description, not a title.
        {"title": "${{ case.tables.iocs }}"},
        # A field the type does not list.
        {"title": "${{ case.fields.unrelated }}"},
        {"title": "ok", "description": "${{ case.tables.other }}"},
        {"title": "ok", "args": {"a": 1}},
    ],
)
def test_definition_rejects_unsafe_or_unknown_expressions(task: dict) -> None:
    with pytest.raises(ValidationError):
        CaseTypeDefinition.model_validate(
            {"fields": ["sender_domain"], "tables": ["iocs"], "tasks": [task]}
        )


async def test_create_rejects_references_missing_from_the_workspace(
    service: CaseTypesService, workspace_resources: None
) -> None:
    with pytest.raises(TracecatValidationError) as exc_info:
        await service.create_case_type(
            CaseTypeCreate(
                ref="broken",
                name="Broken",
                definition=CaseTypeDefinition(
                    fields=["nope"],
                    tables=["missing"],
                    tasks=[CaseTypeTask(title="t", response_action=uuid.uuid4())],
                ),
            )
        )
    message = str(exc_info.value)
    assert "Case field 'nope'" in message
    assert "Table 'missing'" in message
    assert "Response action" in message


async def test_versions_are_immutable_and_cases_keep_theirs(
    service: CaseTypesService,
    cases: CasesService,
    session: AsyncSession,
    phishing: None,
) -> None:
    created = await service.get_case_type("phishing")
    assert (created.version, created.latest_version) == (1, 1)
    assert [field.id for field in created.eligible_fields] == [
        "sender_domain",
        "reporter_email",
    ]
    with pytest.raises(TracecatConflictError):
        await service.create_case_type(CaseTypeCreate(ref="phishing", name="Again"))

    case = await cases.create_case(_case_create("phishing"))

    # A name change alone is not a new version.
    retitled = await service.update_case_type(
        "phishing",
        CaseTypeUpdate(
            name="Phishing email", icon="lucide:mail-warning", icon_color="#ef4444"
        ),
    )
    assert retitled.version == 1
    assert (retitled.icon, retitled.icon_color) == ("lucide:mail-warning", "#ef4444")
    # The case reports its type's current icon.
    assert (await cases.get_case(case.id)) is not None
    with pytest.raises(ValidationError):
        CaseTypeUpdate(name="x" * 65)
    with pytest.raises(ValidationError):
        CaseTypeUpdate(icon="shield")
    with pytest.raises(ValidationError):
        CaseTypeUpdate(icon_color="red")
    unchanged = await service.update_case_type(
        "phishing", CaseTypeUpdate(definition=created.definition)
    )
    assert unchanged.version == 1

    changed = await service.update_case_type(
        "phishing",
        CaseTypeUpdate(definition=CaseTypeDefinition(fields=["unrelated"])),
    )
    assert (changed.version, changed.latest_version) == (2, 2)
    assert (await service.get_case_type("phishing", 1)).definition == created.definition
    with pytest.raises(TracecatNotFoundError):
        await service.get_case_type("phishing", 3)

    ref = await read_case_type_ref(session, case)
    assert (ref.ref, ref.name, ref.version) == ("phishing", "Phishing email", 1)
    newer = await cases.create_case(_case_create("phishing"))
    assert (await read_case_type_ref(session, newer)).version == 2

    listed = await service.list_case_types(page=PageParams(limit=10))
    assert [(item.ref, item.version, item.case_count) for item in listed.items] == [
        ("phishing", 2, 2)
    ]
    with pytest.raises(TracecatConflictError):
        await service.delete_case_type("phishing")


async def test_default_type_is_every_field_and_no_row(
    service: CaseTypesService,
    cases: CasesService,
    session: AsyncSession,
    workspace_resources: None,
) -> None:
    default = await service.get_case_type("default")
    assert default.id is None
    assert {field.id for field in default.eligible_fields} == {
        "sender_domain",
        "reporter_email",
        "unrelated",
    }
    case = await cases.create_case(_case_create(unrelated="x"))
    assert case.case_type_version_id is None
    assert (await read_case_type_ref(session, case)).ref == "default"
    with pytest.raises(TracecatNotFoundError):
        await cases.create_case(_case_create("missing"))


async def test_typed_case_tasks_render_live_in_order(
    cases: CasesService,
    tasks: CaseTasksService,
    session: AsyncSession,
    svc_role: Role,
    phishing: None,
    response_action: ResponseAction,
) -> None:
    case = await cases.create_case(
        _case_create("phishing", sender_domain="evil*.example")
    )
    listed = await tasks.list_tasks(case.id)
    reads = await read_case_tasks(session, svc_role, listed)

    assert [read.position for read in reads] == [0, 1, 2]
    assert [read.title for read in reads] == [
        "Check reputation of evil*.example",
        "Quarantine the email",
        "Notify reporter",
    ]
    first = reads[0]
    assert first.group is not None
    assert (first.group.index, first.group.title) == (0, "Triage evil*.example")
    assert reads[2].group is None
    assert first.response_action_id == response_action.id
    assert first.default_trigger_values == {"value": 1}
    assert first.priority == CasePriority.HIGH
    # Markdown in a value is escaped; an empty field and table read as empty.
    assert first.description is not None
    assert first.description.startswith("Reporter: \n\n")
    # The stored task keeps the expression.
    assert "${{ case.fields.sender_domain }}" in listed[0].title

    await cases.update_case(case, CaseUpdate(fields={"sender_domain": "good.example"}))
    rows = CaseTableRowsService(session=session, role=svc_role)
    table = await TablesService(session=session, role=svc_role).get_table_by_name(
        "iocs"
    )
    await rows.insert_row_to_case(
        case=case,
        params=CaseTableRowInsertCreate(
            table_id=table.id,
            row=TableRowInsert(data={"indicator": "1.2.3.4|x", "kind": "ip"}),
        ),
    )
    reads = await read_case_tasks(session, svc_role, await tasks.list_tasks(case.id))
    assert reads[0].title == "Check reputation of good.example"
    assert reads[0].description is not None
    assert "| indicator | kind |" in reads[0].description
    assert "1.2.3.4\\|x" in reads[0].description


async def test_typed_case_fields_are_limited_to_the_type(
    cases: CasesService, phishing: None
) -> None:
    with pytest.raises(TracecatValidationError, match="unrelated"):
        await cases.create_case(_case_create("phishing", unrelated="x"))

    case = await cases.create_case(_case_create("phishing", sender_domain="a.example"))
    with pytest.raises(TracecatValidationError, match="unrelated"):
        await cases.update_case(
            case, CaseUpdate(summary="changed", fields={"unrelated": "x"})
        )
    await cases.session.refresh(case)
    assert case.summary == "Reported email"

    fields = await cases.fields.read_fields(case)
    custom = [field for field in fields if not field.reserved]
    assert [(field.id, field.value) for field in custom] == [
        ("sender_domain", "a.example"),
        ("reporter_email", None),
    ]


async def test_batch_update_fails_only_cases_whose_type_lacks_the_field(
    cases: CasesService, phishing: None
) -> None:
    typed = await cases.create_case(_case_create("phishing"))
    default = await cases.create_case(_case_create())
    typed_id, default_id = typed.id, default.id

    response = await cases.batch_update_cases(
        [typed_id, default_id],
        CaseUpdate(priority=CasePriority.HIGH, fields={"unrelated": "x"}),
    )

    results = {result.case_id: result for result in response.results}
    assert (response.succeeded, response.failed) == (1, 1)
    assert results[default_id].success
    assert not results[typed_id].success
    assert "unrelated" in (results[typed_id].error or "")
    priorities = dict(
        (
            await cases.session.execute(
                select(Case.id, Case.priority).where(
                    Case.id.in_([typed_id, default_id])
                )
            )
        )
        .tuples()
        .all()
    )
    assert priorities == {
        typed_id: CasePriority.MEDIUM,
        default_id: CasePriority.HIGH,
    }


async def test_typed_case_tasks_cannot_be_added_removed_or_rewritten(
    cases: CasesService, tasks: CaseTasksService, phishing: None
) -> None:
    case = await cases.create_case(_case_create("phishing"))
    task = (await tasks.list_tasks(case.id))[0]

    with pytest.raises(TracecatValidationError):
        await tasks.create_task(case.id, CaseTaskCreate(title="Extra"))
    with pytest.raises(TracecatValidationError):
        await tasks.delete_task(task.id)
    for locked in (
        CaseTaskUpdate(title="Changed"),
        CaseTaskUpdate(description="Changed"),
        CaseTaskUpdate(response_action_id=None),
    ):
        with pytest.raises(TracecatValidationError):
            await tasks.update_task(task.id, locked)

    updated = await tasks.update_task(
        task.id,
        CaseTaskUpdate(status=CaseTaskStatus.COMPLETED, priority=CasePriority.LOW),
    )
    assert updated.status == CaseTaskStatus.COMPLETED
    assert updated.priority == CasePriority.LOW

    # Default cases are unchanged.
    default = await cases.create_case(_case_create())
    plain = await tasks.create_task(
        default.id, CaseTaskCreate(title="${{ case.fields.sender_domain }}")
    )
    assert plain.position is None
    renamed = await tasks.update_task(plain.id, CaseTaskUpdate(title="Renamed"))
    assert renamed.title == "Renamed"
    await tasks.delete_task(plain.id)


async def test_default_case_task_text_is_never_rendered(
    cases: CasesService,
    tasks: CaseTasksService,
    session: AsyncSession,
    svc_role: Role,
    workspace_resources: None,
) -> None:
    case = await cases.create_case(_case_create(sender_domain="a.example"))
    task = await tasks.create_task(
        case.id, CaseTaskCreate(title="${{ case.fields.sender_domain }}")
    )
    (read,) = await read_case_tasks(session, svc_role, [task])
    assert read.title == "${{ case.fields.sender_domain }}"
    assert read.group is None


async def test_always_linked_tables_show_with_no_rows(
    cases: CasesService, session: AsyncSession, svc_role: Role, phishing: None
) -> None:
    rows = CaseTableRowsService(session=session, role=svc_role)
    typed = await cases.create_case(_case_create("phishing"))
    default = await cases.create_case(_case_create())

    linked = await rows.list_linked_tables(case_id=typed.id)
    assert [(table.table_name, table.row_count) for table in linked] == [("iocs", 0)]
    assert [column.name for column in linked[0].columns] == ["indicator", "kind"]
    assert await rows.list_linked_tables(case_id=default.id) == []


async def test_referenced_resources_cannot_be_deleted_or_renamed(
    service: CaseTypesService,
    session: AsyncSession,
    svc_role: Role,
    phishing: None,
    response_action: ResponseAction,
) -> None:
    fields = CaseFieldsService(session=session, role=svc_role)
    tables = TablesService(session=session, role=svc_role)
    actions = ResponseActionsService(session=session, role=svc_role)
    table = await tables.get_table_by_name("iocs")

    with pytest.raises(TracecatConflictError) as exc_info:
        await fields.delete_field("sender_domain")
    assert exc_info.value.detail == {
        "code": "referenced_by_case_type",
        "referenced_by": ["phishing"],
    }
    with pytest.raises(TracecatConflictError):
        await fields.update_field("sender_domain", CaseFieldUpdate(name="renamed"))
    with pytest.raises(TracecatConflictError):
        await tables.update_table(table, TableUpdate(name="indicators"))
    with pytest.raises(TracecatConflictError):
        await tables.delete_table(table)
    with pytest.raises(TracecatConflictError):
        await actions.delete_response_action(response_action.id)
    with pytest.raises(TracecatConflictError) as exc_info:
        await actions.update_response_action(
            response_action.id, ResponseActionUpdate(ref="renamed")
        )
    assert exc_info.value.detail == {
        "code": "referenced_by_case_type",
        "referenced_by": ["phishing"],
    }

    # Once the latest version stops naming them they are free again.
    await service.update_case_type(
        "phishing", CaseTypeUpdate(definition=CaseTypeDefinition())
    )
    await fields.delete_field("unrelated")
    await fields.delete_field("sender_domain")
    await actions.update_response_action(
        response_action.id, ResponseActionUpdate(ref="renamed")
    )
    await actions.delete_response_action(response_action.id)


async def test_tasks_name_response_actions_by_ref_or_id(
    service: CaseTypesService,
    session: AsyncSession,
    workspace_resources: None,
    response_action: ResponseAction,
) -> None:
    def definition(name: uuid.UUID | str) -> CaseTypeDefinition:
        return CaseTypeDefinition(
            tasks=[CaseTypeTask(title="Run", response_action=name)]
        )

    by_ref = await service.create_case_type(
        CaseTypeCreate(
            ref="by_ref", name="By ref", definition=definition(response_action.ref)
        )
    )
    by_id = await service.create_case_type(
        CaseTypeCreate(
            ref="by_id", name="By ID", definition=definition(response_action.id)
        )
    )

    # Either way a version stores the ID and reads back with the ref
    stored = await session.scalars(select(CaseTypeVersion.definition))
    assert [row["tasks"][0]["response_action"] for row in stored] == [
        str(response_action.id)
    ] * 2
    for read in (by_ref, by_id):
        assert read.definition.tasks[0].response_action == response_action.ref

    # Naming the same response action the other way is not a new version
    same = await service.update_case_type(
        "by_id", CaseTypeUpdate(definition=definition(response_action.ref))
    )
    assert same.version == 1

    with pytest.raises(TracecatValidationError, match="missing_ref"):
        await service.create_case_type(
            CaseTypeCreate(ref="bad", name="Bad", definition=definition("missing_ref"))
        )
    preview = await service.preview(
        CaseTypePreviewCreate(definition=definition(response_action.id))
    )
    assert preview.tasks[0].response_action == response_action.ref
    assert preview.tasks[0].response_action_id == response_action.id


async def test_preview_with_and_without_a_case(
    service: CaseTypesService, cases: CasesService, phishing: None
) -> None:
    placeholder = await service.preview(CaseTypePreviewCreate(ref="phishing"))
    group = placeholder.task_groups[0]
    assert group.title.raw == "Triage ${{ case.fields.sender_domain }}"
    assert group.title.rendered == "Triage {sender_domain}"
    assert [(e.expression, e.resolved) for e in group.tasks[0].title.expressions] == [
        ("case.fields.sender_domain", False)
    ]
    assert placeholder.problems == []
    assert [task.position for task in group.tasks] == [0, 1]
    assert placeholder.tasks[0].position == 2

    case = await cases.create_case(_case_create(sender_domain="a.example"))
    rendered = await service.preview(
        CaseTypePreviewCreate(
            definition=CaseTypeDefinition(
                fields=["sender_domain", "missing_field"],
                tasks=[CaseTypeTask(title="Look at ${{ case.fields.sender_domain }}")],
            ),
            case_id=case.id,
        )
    )
    assert rendered.tasks[0].title.rendered == "Look at a.example"
    assert rendered.tasks[0].title.expressions[0].resolved
    assert [(p.message, p.path) for p in rendered.problems] == [
        ("Case field 'missing_field' does not exist", ["fields", 1])
    ]


async def test_task_run_keeps_the_text_it_started_with(
    cases: CasesService,
    tasks: CaseTasksService,
    session: AsyncSession,
    svc_role: Role,
    phishing: None,
) -> None:
    case = await cases.create_case(_case_create("phishing", sender_domain="a.example"))
    task = (await tasks.list_tasks(case.id))[0]

    # Rendered before the run starts, so the run's own update does not reach it
    text = await render_case_task_run_text(session, svc_role, task)
    await cases.update_case(case, CaseUpdate(fields={"sender_domain": "b.example"}))
    await record_case_task_run(session, task, "wf_1/exec_1", text)
    text = await render_case_task_run_text(session, svc_role, task)
    await record_case_task_run(session, task, "wf_1/exec_2", text)

    assert svc_role.workspace_id is not None
    texts = await read_case_task_run_texts(
        session, svc_role.workspace_id, ["wf_1/exec_1", "wf_1/exec_2", "other"]
    )
    assert {key: run.title for key, run in texts.items()} == {
        "wf_1/exec_1": "Check reputation of a.example",
        "wf_1/exec_2": "Check reputation of b.example",
    }
    stored = await session.scalar(select(CaseTask).where(CaseTask.id == task.id))
    assert stored is not None
    assert "${{" in stored.title


async def test_case_type_delete_needs_no_cases(
    service: CaseTypesService, session: AsyncSession, workspace_resources: None
) -> None:
    await service.create_case_type(CaseTypeCreate(ref="unused", name="Unused"))
    await service.delete_case_type("unused")
    with pytest.raises(TracecatNotFoundError):
        await service.get_case_type("unused")
    assert await session.scalar(select(Case.id).limit(1)) is None


async def test_case_type_tasks_record_created_events(
    cases: CasesService, tasks: CaseTasksService, session: AsyncSession, phishing: None
) -> None:
    case = await cases.create_case(_case_create("phishing", sender_domain="a.example"))

    events = (
        await session.scalars(
            select(CaseEvent).where(
                CaseEvent.case_id == case.id,
                CaseEvent.type == CaseEventType.TASK_CREATED,
            )
        )
    ).all()
    task_ids = {str(task.id) for task in await tasks.list_tasks(case.id)}
    assert {event.data["task_id"] for event in events} == task_ids
    # The event carries the title rendered from the case's fields
    assert "Check reputation of a.example" in {e.data["title"] for e in events}


async def test_closing_typed_parent_keeps_sub_case_requirements(
    service: CaseTypesService,
    cases: CasesService,
    session: AsyncSession,
    svc_role: Role,
    workspace_resources: None,
) -> None:
    fields = CaseFieldsService(session=session, role=svc_role)
    await fields.create_field(
        CaseFieldCreate(name="root_cause", type=SqlType.TEXT, required_on_closure=True)
    )
    # The parent's type has no root_cause, so the parent may close without it
    await service.create_case_type(
        CaseTypeCreate(
            ref="plain",
            name="Plain",
            definition=CaseTypeDefinition(fields=["sender_domain"]),
        )
    )
    parent = await cases.create_case(_case_create("plain"))
    sub_case = await cases.create_case(
        _case_create().model_copy(update={"parent_id": parent.id})
    )

    with pytest.raises(TracecatValidationError, match="root_cause"):
        await cases.update_case(parent, CaseUpdate(status=CaseStatus.CLOSED))
    await session.rollback()

    await session.refresh(parent)
    await session.refresh(sub_case)
    assert sub_case.status == CaseStatus.NEW
    await cases.update_case(sub_case, CaseUpdate(fields={"root_cause": "spam"}))
    await cases.update_case(parent, CaseUpdate(status=CaseStatus.CLOSED))
    await session.refresh(sub_case)
    assert sub_case.status == CaseStatus.CLOSED


async def test_default_type_lists_more_fields_than_a_type_may_hold(
    service: CaseTypesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"field_{index}" for index in range(MAX_FIELDS + 1)]

    async def list_fields() -> list[CaseFieldReadMinimal]:
        return [
            CaseFieldReadMinimal(
                id=name,
                name=name,
                display_name=name,
                type=CaseFieldReadType.TEXT,
                description="",
                nullable=True,
                default=None,
                reserved=False,
            )
            for name in names
        ]

    monkeypatch.setattr(service, "_field_definitions", list_fields)

    default = await service.get_case_type("default")

    assert default.definition.fields == names
    # It still serializes, as the API, UDF and MCP responses do
    assert len(default.model_dump(mode="json")["definition"]["fields"]) == len(names)


def _workflow(svc_role: Role, title: str) -> Workflow:
    return Workflow(
        title=title,
        description="",
        status="offline",
        alias=None,
        workspace_id=svc_role.workspace_id,
    )


async def test_workflow_delete_is_refused_while_a_case_type_runs_it(
    service: CaseTypesService,
    session: AsyncSession,
    svc_role: Role,
    workspace_resources: None,
) -> None:
    workflow = _workflow(svc_role, "Isolate endpoint")
    session.add(workflow)
    await session.commit()
    action = await ResponseActionsService(
        session=session, role=svc_role
    ).create_response_action(
        ResponseActionCreate(workflow_id=WorkflowUUID.new(workflow.id))
    )
    await service.create_case_type(
        CaseTypeCreate(
            ref="phishing", name="Phishing", definition=_definition(action.id)
        )
    )

    with pytest.raises(TracecatConflictError, match="phishing"):
        await WorkflowsManagementService(session, role=svc_role).delete_workflow(
            WorkflowUUID.new(workflow.id)
        )

    # A caller who cannot read cases is refused without the case type's name
    deleter = svc_role.model_copy(update={"scopes": frozenset({"workflow:delete"})})
    with pytest.raises(TracecatConflictError) as exc_info:
        await WorkflowsManagementService(session, role=deleter).delete_workflow(
            WorkflowUUID.new(workflow.id)
        )
    assert "phishing" not in str(exc_info.value)
    assert exc_info.value.detail == {"code": "referenced_by_case_type"}


async def test_folder_delete_keeps_every_workflow_when_a_case_type_runs_one(
    service: CaseTypesService,
    session: AsyncSession,
    svc_role: Role,
    workspace_resources: None,
) -> None:
    plain = _workflow(svc_role, "Plain")
    used = _workflow(svc_role, "Isolate endpoint")
    session.add_all([plain, used])
    await session.commit()
    folders = WorkflowFolderService(session, role=svc_role)
    folder = await folders.create_folder(name="response", parent_path="/")
    for workflow in (plain, used):
        await folders.move_workflow(WorkflowUUID.new(workflow.id), folder)
    action = await ResponseActionsService(
        session=session, role=svc_role
    ).create_response_action(
        ResponseActionCreate(workflow_id=WorkflowUUID.new(used.id))
    )
    await service.create_case_type(
        CaseTypeCreate(
            ref="phishing", name="Phishing", definition=_definition(action.id)
        )
    )

    with pytest.raises(TracecatConflictError, match="phishing"):
        await folders.delete_folder(folder.id, recursive=True, delete_workflows=True)

    remaining = await session.scalars(
        select(Workflow.id).where(Workflow.id.in_([plain.id, used.id]))
    )
    assert set(remaining.all()) == {plain.id, used.id}
