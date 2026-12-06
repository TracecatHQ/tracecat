import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.case_types.references import ensure_workflows_not_referenced
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate, CaseTaskCreate
from tracecat.cases.service import CasesService, CaseTasksService
from tracecat.db.models import ResponseAction, Workflow, Workspace
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import PageParams
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.enums import (
    DefendTactic,
    ResponseActionErrorCode,
    ResponseActionKind,
    ResponseActionSortBy,
)
from tracecat.response_actions.schemas import (
    ResponseActionClassification,
    ResponseActionCreate,
    ResponseActionUpdate,
)
from tracecat.response_actions.service import ResponseActionsService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

ACTION_NAME = "core.transform.reshape"


@pytest.fixture
def service(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> ResponseActionsService:
    service = ResponseActionsService(session=session, role=svc_role)

    # The test database has no synced registry; availability is the lock
    # service's concern and is covered by its own tests.
    async def resolve_lock(action_name: str) -> RegistryLock:
        if not action_name.startswith("core."):
            raise TracecatValidationError(f"Action {action_name!r} is not available")
        return RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={action_name: "tracecat_registry"},
        )

    monkeypatch.setattr(service, "_resolve_lock", resolve_lock)
    return service


async def _workflow(session: AsyncSession, role: Role, title: str) -> Workflow:
    workflow = Workflow(
        title=title,
        description="",
        status="offline",
        alias=None,
        workspace_id=role.workspace_id,
    )
    session.add(workflow)
    await session.commit()
    await session.refresh(workflow)
    return workflow


async def test_create_workflow_response_action_and_reject_duplicate(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Isolate endpoint")
    params = ResponseActionCreate(workflow_id=WorkflowUUID.new(workflow.id))

    created = await service.create_response_action(params)

    assert created.kind == ResponseActionKind.WORKFLOW.value
    assert created.workflow_id == workflow.id
    assert (
        await service.require_for_workflow(WorkflowUUID.new(workflow.id))
    ).id == created.id
    with pytest.raises(TracecatConflictError) as exc_info:
        await service.create_response_action(params)
    assert exc_info.value.detail == {
        "code": ResponseActionErrorCode.ALREADY_EXISTS.value
    }


async def test_create_rejects_unknown_workflow_and_unavailable_action(
    service: ResponseActionsService,
) -> None:
    with pytest.raises(TracecatNotFoundError):
        await service.create_response_action(
            ResponseActionCreate(workflow_id=WorkflowUUID.new(uuid.uuid4()))
        )
    with pytest.raises(TracecatValidationError, match="not available"):
        await service.create_response_action(
            ResponseActionCreate(action_name="tools.missing.action")
        )


async def test_workflow_outside_response_actions_is_rejected(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Unlisted")

    with pytest.raises(TracecatValidationError, match="not a response action"):
        await service.require_for_workflow(WorkflowUUID.new(workflow.id))


async def test_list_filters_searches_and_sorts(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    for title in ("Bravo reset", "Alpha isolate"):
        workflow = await _workflow(session, svc_role, title)
        await service.create_response_action(
            ResponseActionCreate(workflow_id=WorkflowUUID.new(workflow.id))
        )
    await service.create_response_action(ResponseActionCreate(action_name=ACTION_NAME))

    by_name = await service.list_response_actions(page=PageParams(limit=10))
    assert [item.title for item in by_name.items] == [
        "Alpha isolate",
        "Bravo reset",
        ACTION_NAME,
    ]

    newest_first = await service.list_response_actions(
        page=PageParams(limit=10),
        sort_by=ResponseActionSortBy.CREATED_AT,
        descending=True,
    )
    # The test session is one transaction, so timestamps tie and ID breaks it
    assert len(newest_first.items) == 3

    actions = await service.list_response_actions(
        page=PageParams(limit=10), kind=ResponseActionKind.ACTION
    )
    assert [item.action_name for item in actions.items] == [ACTION_NAME]

    found = await service.list_response_actions(
        page=PageParams(limit=10), search="ISOL"
    )
    assert [item.title for item in found.items] == ["Alpha isolate"]


async def test_list_pages_with_cursor(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    for title in ("A", "B", "C"):
        workflow = await _workflow(session, svc_role, title)
        await service.create_response_action(
            ResponseActionCreate(workflow_id=WorkflowUUID.new(workflow.id))
        )

    first = await service.list_response_actions(page=PageParams(limit=2))
    assert [item.title for item in first.items] == ["A", "B"]
    assert first.next_cursor is not None

    second = await service.list_response_actions(
        page=PageParams(limit=2, cursor=first.next_cursor)
    )
    assert [item.title for item in second.items] == ["C"]
    assert second.next_cursor is None


async def test_delete_is_blocked_while_a_case_task_uses_it(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    response_action = await service.create_response_action(
        ResponseActionCreate(action_name=ACTION_NAME)
    )
    case = await CasesService(session=session, role=svc_role).create_case(
        CaseCreate(
            summary="Case",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    tasks = CaseTasksService(session=session, role=svc_role)
    task = await tasks.create_task(
        case.id, CaseTaskCreate(title="Run it", response_action_id=response_action.id)
    )
    assert task.response_action_id == response_action.id
    assert task.workflow_id is None

    with pytest.raises(TracecatConflictError) as exc_info:
        await service.delete_response_action(response_action.id)
    assert exc_info.value.detail == {
        "code": ResponseActionErrorCode.IN_USE.value,
        "referenced_by": [str(task.id)],
    }
    listed = await service.list_response_actions(page=PageParams(limit=10))
    assert listed.items[0].task_count == 1

    await tasks.delete_task(task.id)
    await service.delete_response_action(response_action.id)
    remaining = await session.scalar(
        select(ResponseAction.id).where(ResponseAction.id == response_action.id)
    )
    assert remaining is None


async def test_action_runs_as_one_step_workflow_with_saved_args(
    service: ResponseActionsService,
) -> None:
    response_action = await service.create_response_action(
        ResponseActionCreate(
            action_name=ACTION_NAME, args={"value": "${{ TRIGGER.case_id }}"}
        )
    )

    target = await service.build_run_target(response_action)

    assert target.wf_id == WorkflowUUID.new(response_action.id)
    assert isinstance(target.dsl, DSLInput)
    assert [(a.action, a.args) for a in target.dsl.actions] == [
        (ACTION_NAME, {"value": "${{ TRIGGER.case_id }}"})
    ]
    assert target.registry_lock is not None


async def test_workflow_response_action_args_are_its_trigger_defaults(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Workflow")
    response_action = await service.create_response_action(
        ResponseActionCreate(workflow_id=WorkflowUUID.new(workflow.id))
    )

    updated = await service.update_response_action(
        response_action.id, ResponseActionUpdate(args={"a": 1})
    )
    assert updated.args == {"a": 1}
    assert await service.workflow_trigger_defaults(workflow.id) == {"a": 1}
    with pytest.raises(TracecatValidationError, match="not published"):
        await service.build_run_target(response_action)


async def test_workflow_custom_icon_is_saved_and_color_follows_lucide(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Workflow")
    response_action = await service.create_response_action(
        ResponseActionCreate(
            workflow_id=WorkflowUUID.new(workflow.id),
            icon="lucide:shield-check",
            icon_color="#ef4444",
        )
    )
    read = (await service.to_read([response_action]))[0]
    assert (read.icon, read.icon_color) == ("lucide:shield-check", "#ef4444")

    # Leaving a field out keeps it.
    updated = await service.update_response_action(
        response_action.id, ResponseActionUpdate(icon_color="#22c55e")
    )
    assert (updated.icon, updated.icon_color) == ("lucide:shield-check", "#22c55e")

    # A logo has no color, so the saved one is dropped.
    updated = await service.update_response_action(
        response_action.id, ResponseActionUpdate(icon="logo:tools.slack")
    )
    assert (updated.icon, updated.icon_color) == ("logo:tools.slack", None)
    with pytest.raises(TracecatValidationError):
        await service.update_response_action(
            response_action.id, ResponseActionUpdate(icon_color="#22c55e")
        )

    updated = await service.update_response_action(
        response_action.id, ResponseActionUpdate(icon=None)
    )
    assert (updated.icon, updated.icon_color) == (None, None)


async def test_custom_icon_is_rejected_for_registry_actions(
    service: ResponseActionsService,
) -> None:
    with pytest.raises(ValueError):
        ResponseActionCreate(action_name=ACTION_NAME, icon="lucide:zap")
    with pytest.raises(ValueError):
        ResponseActionCreate(action_name=ACTION_NAME, icon="shield")
    response_action = await service.create_response_action(
        ResponseActionCreate(action_name=ACTION_NAME)
    )
    with pytest.raises(TracecatValidationError):
        await service.update_response_action(
            response_action.id, ResponseActionUpdate(icon="lucide:zap")
        )


async def test_actions_search_and_sort_by_their_displayed_title(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Isolate endpoint")
    await service.create_response_action(
        ResponseActionCreate(workflow_id=WorkflowUUID.new(workflow.id))
    )
    # Sorts under its identifier ("tools...") unless the title is used
    session.add(
        ResponseAction(
            workspace_id=svc_role.workspace_id,
            kind="action",
            action_name="tools.example.lookup_host",
            title="Find host",
        )
    )
    await session.commit()

    by_name = await service.list_response_actions(page=PageParams(limit=10))
    assert [item.title for item in by_name.items] == ["Find host", "Isolate endpoint"]

    found = await service.list_response_actions(
        page=PageParams(limit=10), search="find host"
    )
    assert [item.action_name for item in found.items] == ["tools.example.lookup_host"]


async def test_title_and_description_override_the_workflow_until_cleared(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Isolate endpoint")
    response_action = await service.create_response_action(
        ResponseActionCreate(
            workflow_id=WorkflowUUID.new(workflow.id),
            title="Contain host",
            description="Network-isolate the host on the case.",
        )
    )
    read = (await service.to_read([response_action]))[0]
    assert (read.title, read.description) == (
        "Contain host",
        "Network-isolate the host on the case.",
    )

    found = await service.list_response_actions(
        page=PageParams(limit=10), search="contain"
    )
    assert [item.id for item in found.items] == [response_action.id]

    # Saving the workflow's own title is not an override
    updated = await service.update_response_action(
        response_action.id,
        ResponseActionUpdate(title="Isolate endpoint", description=None),
    )
    assert updated.title is None
    assert updated.description is None
    read = (await service.to_read([updated]))[0]
    assert (read.title, read.description) == ("Isolate endpoint", None)


async def test_classification_is_validated_resolved_and_filterable(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Isolate endpoint")
    isolate = await service.create_response_action(
        ResponseActionCreate(
            workflow_id=WorkflowUUID.new(workflow.id),
            classification=ResponseActionClassification(
                defend=["D3-FRIDL", "D3-NI", "D3-NI"]
            ),
        )
    )
    assert isolate.classification == {"defend": ["D3-FRIDL", "D3-NI"]}
    reshape = await service.create_response_action(
        ResponseActionCreate(action_name=ACTION_NAME)
    )
    assert reshape.classification == {}

    read = (await service.to_read([isolate]))[0]
    assert [(t.id, t.name, t.tactic) for t in read.classification.defend] == [
        ("D3-FRIDL", "Forward Resolution IP Denylisting", DefendTactic.ISOLATE),
        ("D3-NI", "Network Isolation", DefendTactic.ISOLATE),
    ]

    with pytest.raises(TracecatValidationError, match="D3-NOPE"):
        await service.create_response_action(
            ResponseActionCreate(
                action_name="core.transform.filter",
                classification=ResponseActionClassification(defend=["D3-NOPE"]),
            )
        )

    async def ids(**filters) -> list[uuid.UUID]:
        page = await service.list_response_actions(page=PageParams(limit=10), **filters)
        return [item.id for item in page.items]

    # A parent technique matches the techniques stored below it
    assert await ids(defend_technique="D3-DNSDL") == [isolate.id]
    assert await ids(defend_tactic=DefendTactic.ISOLATE) == [isolate.id]
    assert await ids(defend_tactic=DefendTactic.EVICT) == []
    assert len(await ids()) == 2

    # Omitted keeps the techniques; an empty list clears them
    kept = await service.update_response_action(
        isolate.id, ResponseActionUpdate(title="Contain host")
    )
    assert kept.classification == {"defend": ["D3-FRIDL", "D3-NI"]}
    updated = await service.update_response_action(
        reshape.id,
        ResponseActionUpdate(
            classification=ResponseActionClassification(defend=["D3-PT"])
        ),
    )
    assert updated.classification == {"defend": ["D3-PT"]}
    assert await ids(defend_tactic=DefendTactic.EVICT) == [reshape.id]
    cleared = await service.update_response_action(
        isolate.id,
        ResponseActionUpdate(classification=ResponseActionClassification(defend=[])),
    )
    assert cleared.classification == {}


async def test_defend_ids_from_a_newer_catalog_survive_other_edits(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    response_action = await service.create_response_action(
        ResponseActionCreate(action_name=ACTION_NAME)
    )
    # Git sync stores IDs it cannot resolve
    response_action.classification = {"defend": ["D3-NEWER"]}
    await session.commit()

    updated = await service.update_response_action(
        response_action.id,
        ResponseActionUpdate(
            title="Reshape",
            classification=ResponseActionClassification(defend=["D3-NEWER", "D3-NI"]),
        ),
    )
    assert updated.classification == {"defend": ["D3-NEWER", "D3-NI"]}
    with pytest.raises(TracecatValidationError, match="D3-OTHER"):
        await service.update_response_action(
            response_action.id,
            ResponseActionUpdate(
                classification=ResponseActionClassification(
                    defend=["D3-NEWER", "D3-OTHER"]
                )
            ),
        )


async def test_ref_defaults_to_the_alias_or_title_and_is_unique(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Isolate endpoint")
    by_title = await service.create_response_action(
        ResponseActionCreate(workflow_id=WorkflowUUID.new(workflow.id))
    )
    assert by_title.ref == "isolate_endpoint"

    aliased = await _workflow(session, svc_role, "Isolate endpoint")
    aliased.alias = "isolate-host"
    await session.commit()
    by_alias = await service.create_response_action(
        ResponseActionCreate(workflow_id=WorkflowUUID.new(aliased.id))
    )
    assert by_alias.ref == "isolate_host"

    # A default that is taken gets a numeric suffix
    again = await _workflow(session, svc_role, "Isolate endpoint")
    suffixed = await service.create_response_action(
        ResponseActionCreate(workflow_id=WorkflowUUID.new(again.id))
    )
    assert suffixed.ref == "isolate_endpoint_2"

    # A ref the caller picks is not changed to fit
    with pytest.raises(TracecatConflictError) as exc_info:
        await service.create_response_action(
            ResponseActionCreate(action_name=ACTION_NAME, ref="isolate_host")
        )
    assert exc_info.value.detail == {"code": ResponseActionErrorCode.REF_TAKEN.value}
    picked = await service.create_response_action(
        ResponseActionCreate(action_name=ACTION_NAME, ref="reshape_case")
    )
    assert picked.ref == "reshape_case"
    (read,) = await service.to_read([picked])
    assert read.ref == "reshape_case"


@pytest.mark.parametrize("ref", ["Isolate", "isolate-host", "1st", "", "a" * 65])
def test_ref_must_be_a_snake_case_slug(ref: str) -> None:
    with pytest.raises(ValueError):
        ResponseActionCreate(action_name=ACTION_NAME, ref=ref)
    with pytest.raises(ValueError):
        ResponseActionUpdate(ref=ref)


async def test_response_action_is_found_by_ref_or_id(
    service: ResponseActionsService,
) -> None:
    created = await service.create_response_action(
        ResponseActionCreate(action_name=ACTION_NAME, ref="reshape")
    )

    for name in ("reshape", created.id, str(created.id)):
        assert (await service.get_response_action(name)).id == created.id
    with pytest.raises(TracecatNotFoundError):
        await service.get_response_action("missing")
    with pytest.raises(TracecatNotFoundError):
        await service.get_response_action(uuid.uuid4())

    updated = await service.update_response_action(
        "reshape", ResponseActionUpdate(title="Reshape case")
    )
    assert (updated.id, updated.ref) == (created.id, "reshape")
    searched = await service.list_response_actions(
        page=PageParams(limit=10), search="resha"
    )
    assert [item.ref for item in searched.items] == ["reshape"]


async def test_ref_changes_only_while_the_response_action_is_unused(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    created = await service.create_response_action(
        ResponseActionCreate(action_name=ACTION_NAME, ref="reshape")
    )
    other = await service.create_response_action(
        ResponseActionCreate(action_name="core.http_request", ref="http_request")
    )

    renamed = await service.update_response_action(
        created.id, ResponseActionUpdate(ref="reshape_case")
    )
    assert renamed.ref == "reshape_case"
    with pytest.raises(TracecatConflictError) as exc_info:
        await service.update_response_action(
            other.id, ResponseActionUpdate(ref="reshape_case")
        )
    assert exc_info.value.detail == {"code": ResponseActionErrorCode.REF_TAKEN.value}
    with pytest.raises(TracecatNotFoundError):
        await service.get_response_action("reshape")

    case = await CasesService(session=session, role=svc_role).create_case(
        CaseCreate(
            summary="Case",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    tasks = CaseTasksService(session=session, role=svc_role)
    task = await tasks.create_task(
        case.id, CaseTaskCreate(title="Run it", response_action_id="reshape_case")
    )
    assert task.response_action_id == created.id

    with pytest.raises(TracecatConflictError) as exc_info:
        await service.update_response_action(
            "reshape_case", ResponseActionUpdate(ref="renamed")
        )
    assert exc_info.value.detail == {
        "code": ResponseActionErrorCode.IN_USE.value,
        "referenced_by": [str(task.id)],
    }
    # Saving the same ref with other fields is not a rename
    kept = await service.update_response_action(
        "reshape_case", ResponseActionUpdate(ref="reshape_case", title="Reshape")
    )
    assert (kept.ref, kept.title) == ("reshape_case", "Reshape")

    await tasks.delete_task(task.id)
    freed = await service.update_response_action(
        "reshape_case", ResponseActionUpdate(ref="renamed")
    )
    assert freed.ref == "renamed"


async def test_revert_action_is_set_listed_filtered_and_cleared(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    unisolate = await service.create_response_action(
        ResponseActionCreate(action_name=ACTION_NAME, ref="unisolate_host")
    )
    workflow = await _workflow(session, svc_role, "Isolate host")
    isolate = await service.create_response_action(
        ResponseActionCreate(
            workflow_id=WorkflowUUID.new(workflow.id),
            ref="isolate_host",
            revert_action="unisolate_host",
        )
    )
    assert isolate.revert_action_id == unisolate.id

    reads = {read.ref: read for read in await service.to_read([isolate, unisolate])}
    assert (reads["isolate_host"].revert_action, reads["isolate_host"].revertible) == (
        "unisolate_host",
        True,
    )
    assert (
        reads["unisolate_host"].revert_action,
        reads["unisolate_host"].revertible,
    ) == (None, False)

    page = PageParams(limit=10)
    revertible = await service.list_response_actions(page=page, revertible=True)
    assert [item.ref for item in revertible.items] == ["isolate_host"]
    rest = await service.list_response_actions(page=page, revertible=False)
    assert [item.ref for item in rest.items] == ["unisolate_host"]
    assert len((await service.list_response_actions(page=page)).items) == 2

    # The revert action cannot be removed while another names it
    with pytest.raises(TracecatConflictError) as exc_info:
        await service.delete_response_action(unisolate.id)
    assert exc_info.value.detail == {
        "code": ResponseActionErrorCode.REVERTS_ANOTHER.value,
        "referenced_by": ["isolate_host"],
    }
    # Refs are left out for a caller who may not list response actions
    without_case_read = ResponseActionsService(
        session=session,
        role=svc_role.model_copy(update={"scopes": frozenset({"workflow:update"})}),
    )
    with pytest.raises(TracecatConflictError) as exc_info:
        await without_case_read.delete_response_action(unisolate.id)
    assert exc_info.value.detail == {
        "code": ResponseActionErrorCode.REVERTS_ANOTHER.value
    }

    # An edit that leaves it out keeps it; null removes it; an ID also names it
    await service.update_response_action(
        isolate.id, ResponseActionUpdate(title="Isolate")
    )
    assert isolate.revert_action_id == unisolate.id
    await service.update_response_action(
        isolate.id, ResponseActionUpdate(revert_action=None)
    )
    assert isolate.revert_action_id is None
    await service.update_response_action(
        isolate.id, ResponseActionUpdate(revert_action=unisolate.id)
    )
    assert isolate.revert_action_id == unisolate.id


async def test_workflow_of_a_revert_action_cannot_be_deleted_alone(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    unisolate_workflow = await _workflow(session, svc_role, "Unisolate host")
    isolate_workflow = await _workflow(session, svc_role, "Isolate host")
    await service.create_response_action(
        ResponseActionCreate(
            workflow_id=WorkflowUUID.new(unisolate_workflow.id), ref="unisolate_host"
        )
    )
    await service.create_response_action(
        ResponseActionCreate(
            workflow_id=WorkflowUUID.new(isolate_workflow.id),
            ref="isolate_host",
            revert_action="unisolate_host",
        )
    )

    with pytest.raises(TracecatConflictError) as exc_info:
        await ensure_workflows_not_referenced(
            session, workspace_id, [unisolate_workflow.id], show_names=True
        )
    assert exc_info.value.detail == {
        "code": ResponseActionErrorCode.REVERTS_ANOTHER.value,
        "referenced_by": ["isolate_host"],
    }
    with pytest.raises(TracecatConflictError) as exc_info:
        await ensure_workflows_not_referenced(
            session, workspace_id, [unisolate_workflow.id], show_names=False
        )
    assert exc_info.value.detail == {
        "code": ResponseActionErrorCode.REVERTS_ANOTHER.value
    }

    # Deleting both, or only the one that is reverted, loses no revert action
    await ensure_workflows_not_referenced(
        session,
        workspace_id,
        [unisolate_workflow.id, isolate_workflow.id],
        show_names=True,
    )
    await ensure_workflows_not_referenced(
        session, workspace_id, [isolate_workflow.id], show_names=True
    )


async def test_revert_action_must_be_another_response_action_in_the_workspace(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    isolate = await service.create_response_action(
        ResponseActionCreate(action_name=ACTION_NAME, ref="isolate_host")
    )
    with pytest.raises(TracecatValidationError, match="own revert action"):
        await service.update_response_action(
            isolate.id, ResponseActionUpdate(revert_action="isolate_host")
        )
    with pytest.raises(TracecatValidationError, match="not a response action"):
        await service.update_response_action(
            isolate.id, ResponseActionUpdate(revert_action="missing")
        )

    # One in another workspace is not found
    other_workspace = Workspace(name="other", organization_id=svc_role.organization_id)
    session.add(other_workspace)
    await session.flush()
    foreign = ResponseAction(
        workspace_id=other_workspace.id,
        kind=ResponseActionKind.ACTION.value,
        action_name="core.http_request",
        ref="unisolate_host",
    )
    session.add(foreign)
    await session.flush()
    for identifier in ("unisolate_host", foreign.id):
        with pytest.raises(TracecatValidationError, match="not a response action"):
            await service.update_response_action(
                isolate.id, ResponseActionUpdate(revert_action=identifier)
            )
    assert isolate.revert_action_id is None
