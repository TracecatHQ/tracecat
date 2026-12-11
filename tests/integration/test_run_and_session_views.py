"""Saved run and session views: visibility, edit rights, pins, entitlement."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.agent.session_views.service import AgentSessionViewsService
from tracecat_ee.views.schemas import ViewCreate, ViewUpdate
from tracecat_ee.views.service import (
    SavedViewsService,
    ViewNotFoundError,
    ViewPermissionError,
    delete_personal_views,
)
from tracecat_ee.workflow_run_views.service import WorkflowRunViewsService

from tracecat.agent.common.stream_types import HarnessType
from tracecat.agent.session.builtin_views import BuiltinAgentSessionViewsService
from tracecat.agent.session.search import AgentSessionSearchService
from tracecat.agent.session.types import AgentSessionEntity, AgentSessionStatusGroup
from tracecat.agent.session.view_schemas import (
    AgentSessionViewOrder,
    AgentSessionViewQuery,
)
from tracecat.auth.types import Role
from tracecat.db.models import (
    AgentSession,
    AgentSessionView,
    User,
    Workflow,
    WorkflowRunView,
)
from tracecat.exceptions import (
    EntitlementRequired,
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.pagination import PageParams
from tracecat.service import BaseOrgService
from tracecat.tiers.enums import Entitlement
from tracecat.views.schemas import ViewVisibility
from tracecat.workflow.executions.view_schemas import (
    WorkflowRunViewOrder,
    WorkflowRunViewQuery,
)

pytestmark = [pytest.mark.anyio, pytest.mark.integration, pytest.mark.usefixtures("db")]

type SessionCreate = ViewCreate[AgentSessionViewQuery, AgentSessionViewOrder]
type SessionUpdate = ViewUpdate[AgentSessionViewQuery, AgentSessionViewOrder]
type RunCreate = ViewCreate[WorkflowRunViewQuery, WorkflowRunViewOrder]


@dataclass(frozen=True, slots=True)
class Actors:
    owner: Role
    """Has agent:update and workflow:update."""
    editor: Role
    """Another user with the update scopes."""
    reader: Role
    """Another user with only the read scopes."""
    service: Role
    """A non-user caller."""


async def _user_role(session: AsyncSession, base: Role, scopes: frozenset[str]) -> Role:
    user_id = uuid.uuid4()
    session.add(
        User(
            id=user_id,
            email=f"views-{user_id.hex[:8]}@example.com",
            hashed_password="synthetic",
            settings={},
        )
    )
    await session.flush()
    return base.model_copy(update={"user_id": user_id, "scopes": scopes})


@pytest.fixture(autouse=True)
def entitled(monkeypatch: pytest.MonkeyPatch) -> None:
    async def has_entitlement(self: BaseOrgService, entitlement: Entitlement) -> bool:
        return True

    monkeypatch.setattr(BaseOrgService, "has_entitlement", has_entitlement)


@pytest.fixture
async def actors(session: AsyncSession, svc_role: Role) -> Actors:
    full = frozenset({"agent:read", "agent:update", "workflow:read", "workflow:update"})
    read = frozenset({"agent:read", "workflow:read"})
    return Actors(
        owner=await _user_role(session, svc_role, full),
        editor=await _user_role(session, svc_role, full),
        reader=await _user_role(session, svc_role, read),
        service=svc_role.model_copy(
            update={"type": "service", "user_id": None, "scopes": full}
        ),
    )


def _session_create(
    name: str = "Failed runs",
    visibility: ViewVisibility = ViewVisibility.PERSONAL,
) -> SessionCreate:
    return ViewCreate[AgentSessionViewQuery, AgentSessionViewOrder](
        name=name,
        visibility=visibility,
        query=AgentSessionViewQuery(
            status=[AgentSessionStatusGroup.ERROR], created_by="me"
        ),
        order_by="created_at",
        sort="asc",
        columns=["title", "updated_at"],
    )


def _session_update(**fields: object) -> SessionUpdate:
    return ViewUpdate[AgentSessionViewQuery, AgentSessionViewOrder].model_validate(
        fields
    )


async def _names(service: SavedViewsService, *, pinned: bool = False) -> list[str]:
    page = await service.list_views(PageParams(), pinned_only=pinned)
    return [view.name for view in page.items]


async def test_session_view_round_trips_query_sort_and_columns(
    session: AsyncSession, actors: Actors
) -> None:
    views = AgentSessionViewsService(session, actors.owner)
    created = await views.create_view(_session_create())

    read = await views.get_view(uuid.UUID(created.id))
    assert read.kind == "custom"
    assert read.query.status == [AgentSessionStatusGroup.ERROR]
    assert read.query.created_by == "me"
    assert (read.order_by, read.sort) == ("created_at", "asc")
    assert read.columns == ["title", "updated_at"]
    assert read.can_edit and not read.pinned

    updated = await views.update_view(
        uuid.UUID(created.id),
        _session_update(name="  Renamed  ", order_by=None, sort=None, columns=None),
    )
    assert updated.name == "Renamed"
    assert (updated.order_by, updated.sort, updated.columns) == (None, None, None)
    # The query was not in the update, so it is unchanged.
    assert updated.query.status == [AgentSessionStatusGroup.ERROR]


async def test_run_view_round_trips_and_is_separate_from_session_views(
    session: AsyncSession, actors: Actors
) -> None:
    runs = WorkflowRunViewsService(session, actors.owner)
    params: RunCreate = ViewCreate[WorkflowRunViewQuery, WorkflowRunViewOrder](
        name="My failures",
        query=WorkflowRunViewQuery.model_validate(
            {
                "status": ["FAILED", "TIMED_OUT"],
                "trigger": ["manual"],
                "user_id": "me",
                "start_time": {"preset": "1w"},
                "duration_gte_seconds": 60,
            }
        ),
        order_by="close_time",
        sort="desc",
    )
    created = await runs.create_view(params)

    read = await runs.get_view(uuid.UUID(created.id))
    assert read.query.status == ["FAILED", "TIMED_OUT"]
    assert read.query.user_id == "me"
    assert read.query.start_time is not None
    assert read.query.start_time.preset == "1w"
    assert read.order_by == "close_time"

    assert await _names(runs) == ["My failures"]
    assert await _names(AgentSessionViewsService(session, actors.owner)) == []
    with pytest.raises(ViewNotFoundError):
        await AgentSessionViewsService(session, actors.owner).get_view(
            uuid.UUID(created.id)
        )


async def test_personal_view_is_invisible_to_other_users(
    session: AsyncSession, actors: Actors
) -> None:
    created = await AgentSessionViewsService(session, actors.owner).create_view(
        _session_create()
    )
    view_id = uuid.UUID(created.id)

    for other in (actors.editor, actors.reader, actors.service):
        views = AgentSessionViewsService(session, other)
        assert await _names(views) == []
        with pytest.raises(ViewNotFoundError):
            await views.get_view(view_id)
        with pytest.raises(ViewNotFoundError):
            await views.update_view(view_id, _session_update(name="Taken"))
        with pytest.raises(ViewNotFoundError):
            await views.delete_view(view_id)


async def test_sharing_requires_the_update_scope(
    session: AsyncSession, actors: Actors
) -> None:
    reader = AgentSessionViewsService(session, actors.reader)
    with pytest.raises(ViewPermissionError):
        await reader.create_view(_session_create(visibility=ViewVisibility.WORKSPACE))
    personal = await reader.create_view(_session_create())
    with pytest.raises(ViewPermissionError):
        await reader.update_view(
            uuid.UUID(personal.id),
            _session_update(visibility=ViewVisibility.WORKSPACE),
        )


async def test_shared_view_edit_rights(session: AsyncSession, actors: Actors) -> None:
    owner = AgentSessionViewsService(session, actors.owner)
    shared = await owner.create_view(
        _session_create(name="Shared", visibility=ViewVisibility.WORKSPACE)
    )
    view_id = uuid.UUID(shared.id)

    reader = AgentSessionViewsService(session, actors.reader)
    assert (await reader.get_view(view_id)).can_edit is False
    with pytest.raises(ViewPermissionError):
        await reader.update_view(view_id, _session_update(name="Nope"))
    with pytest.raises(ViewPermissionError):
        await reader.delete_view(view_id)

    editor = AgentSessionViewsService(session, actors.editor)
    assert (await editor.update_view(view_id, _session_update(name="Edited"))).name == (
        "Edited"
    )
    # Only the owner can hide a shared view from everyone else.
    with pytest.raises(ViewPermissionError):
        await editor.update_view(
            view_id, _session_update(visibility=ViewVisibility.PERSONAL)
        )
    await editor.delete_view(view_id)
    assert await _names(owner) == []


async def test_non_user_caller_reads_shared_views_but_owns_none(
    session: AsyncSession, actors: Actors
) -> None:
    await AgentSessionViewsService(session, actors.owner).create_view(
        _session_create(name="Shared", visibility=ViewVisibility.WORKSPACE)
    )
    service = AgentSessionViewsService(session, actors.service)
    assert await _names(service) == ["Shared"]
    with pytest.raises(ViewPermissionError):
        await service.create_view(_session_create())


async def test_pins_are_per_user_and_ordered(
    session: AsyncSession, actors: Actors
) -> None:
    owner = AgentSessionViewsService(session, actors.owner)
    ids = [
        uuid.UUID(
            (
                await owner.create_view(
                    _session_create(name=name, visibility=ViewVisibility.WORKSPACE)
                )
            ).id
        )
        for name in ("A", "B", "C")
    ]
    await owner.pin_view(ids[2])
    await owner.pin_view(ids[0])
    assert await _names(owner, pinned=True) == ["C", "A"]

    # Pinning again keeps the place; an explicit position moves it.
    assert (await owner.pin_view(ids[2])).pin_position == 0
    await owner.pin_view(ids[2], position=5)
    assert await _names(owner, pinned=True) == ["A", "C"]

    editor = AgentSessionViewsService(session, actors.editor)
    assert await _names(editor, pinned=True) == []
    await editor.pin_view(ids[1])
    assert await _names(editor, pinned=True) == ["B"]

    await owner.unpin_view(ids[0])
    assert await _names(owner, pinned=True) == ["C"]
    # Deleting a view removes every user's pin on it.
    await owner.delete_view(ids[1])
    assert await _names(editor, pinned=True) == []


async def test_builtin_view_is_read_only_and_pins_in_the_shared_order(
    session: AsyncSession, actors: Actors
) -> None:
    builtins = BuiltinAgentSessionViewsService(session, actors.owner)
    saved = AgentSessionViewsService(session, actors.owner)

    [approval] = await builtins.list_builtins()
    assert (approval.id, approval.name) == ("approval_required", "Approval required")
    assert approval.kind == "builtin"
    assert approval.can_edit is False and approval.pinned is False
    assert approval.query.status == [AgentSessionStatusGroup.APPROVAL_REQUIRED]

    custom = await saved.create_view(_session_create())
    await saved.pin_view(uuid.UUID(custom.id))
    assert (await builtins.pin("approval_required")).pin_position == 1
    assert (await builtins.pin("approval_required")).pin_position == 1

    # Pins are per user.
    [other] = await BuiltinAgentSessionViewsService(
        session, actors.editor
    ).list_builtins()
    assert other.pinned is False

    await builtins.unpin("approval_required")
    assert (await builtins.list_builtins())[0].pinned is False
    with pytest.raises(TracecatNotFoundError):
        await builtins.pin("no_such_view")
    with pytest.raises(TracecatAuthorizationError):
        await BuiltinAgentSessionViewsService(session, actors.service).pin(
            "approval_required"
        )


async def test_saved_views_need_custom_views_but_builtins_do_not(
    session: AsyncSession, actors: Actors, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = AgentSessionViewsService(session, actors.owner)
    runs = WorkflowRunViewsService(session, actors.owner)
    view_id = uuid.UUID((await saved.create_view(_session_create())).id)

    async def has_entitlement(self: BaseOrgService, entitlement: Entitlement) -> bool:
        # Case add-ons do not unlock run or session views.
        return entitlement != Entitlement.CUSTOM_VIEWS

    monkeypatch.setattr(BaseOrgService, "has_entitlement", has_entitlement)

    for service in (saved, runs):
        with pytest.raises(EntitlementRequired):
            await service.list_views(PageParams())
    with pytest.raises(EntitlementRequired):
        await saved.get_view(view_id)
    with pytest.raises(EntitlementRequired):
        await saved.create_view(_session_create())
    with pytest.raises(EntitlementRequired):
        await saved.update_view(view_id, _session_update(name="Nope"))
    with pytest.raises(EntitlementRequired):
        await saved.delete_view(view_id)
    with pytest.raises(EntitlementRequired):
        await saved.pin_view(view_id)
    with pytest.raises(EntitlementRequired):
        await saved.unpin_view(view_id)

    builtins = BuiltinAgentSessionViewsService(session, actors.owner)
    assert (await builtins.pin("approval_required")).pinned is True
    assert [view.id for view in await builtins.list_builtins()] == ["approval_required"]


async def test_deleting_a_user_removes_only_their_personal_views(
    session: AsyncSession, actors: Actors
) -> None:
    owner_id = actors.owner.user_id
    assert owner_id is not None
    sessions = AgentSessionViewsService(session, actors.owner)
    runs = WorkflowRunViewsService(session, actors.owner)
    await sessions.create_view(_session_create(name="Personal"))
    await sessions.create_view(
        _session_create(name="Shared", visibility=ViewVisibility.WORKSPACE)
    )
    await runs.create_view(
        ViewCreate[WorkflowRunViewQuery, WorkflowRunViewOrder](
            name="Personal run view", query=WorkflowRunViewQuery()
        )
    )

    await delete_personal_views(session, owner_id)
    await session.flush()

    names = (await session.execute(select(AgentSessionView.name))).scalars().all()
    assert names == ["Shared"]
    assert (await session.execute(select(WorkflowRunView.id))).first() is None


async def test_unreadable_stored_query_is_a_validation_error(
    session: AsyncSession, actors: Actors
) -> None:
    views = AgentSessionViewsService(session, actors.owner)
    view_id = uuid.UUID((await views.create_view(_session_create())).id)
    row = (
        await session.execute(
            select(AgentSessionView).where(AgentSessionView.id == view_id)
        )
    ).scalar_one()
    row.query = {"status": ["not_a_status"]}
    await session.flush()

    with pytest.raises(TracecatValidationError):
        await views.get_view(view_id)


def test_view_requests_are_validated() -> None:
    create = ViewCreate[AgentSessionViewQuery, AgentSessionViewOrder]
    with pytest.raises(ValidationError, match="sort requires order_by"):
        create.model_validate({"name": "x", "query": {}, "sort": "asc"})
    with pytest.raises(ValidationError):
        create.model_validate({"name": "   ", "query": {}})
    with pytest.raises(ValidationError):
        create.model_validate({"name": "x", "query": {}, "order_by": "start_time"})
    with pytest.raises(ValidationError):
        create.model_validate({"name": "x", "query": {"unknown": 1}})
    with pytest.raises(ValidationError, match="name cannot be null"):
        _session_update(name=None)
    assert create.model_validate(
        {"name": "x", "query": {}, "columns": ["a", "a", "b"]}
    ).columns == ["a", "b"]


async def test_session_search_names_the_workflow_run_that_started_it(
    session: AsyncSession, actors: Actors
) -> None:
    workspace_id = actors.owner.workspace_id
    assert workspace_id is not None
    workflow = Workflow(
        workspace_id=workspace_id, title="Alert triage", description="", alias="triage"
    )
    session.add(workflow)
    await session.flush()
    wf_exec_id = f"wf_synthetic/exec_{uuid.uuid4().hex}"
    for source in (wf_exec_id, None):
        session.add(
            AgentSession(
                workspace_id=workspace_id,
                title="Agent action",
                entity_type=AgentSessionEntity.WORKFLOW.value,
                entity_id=workflow.id,
                harness_type=HarnessType.CLAUDE_CODE.value,
                source_wf_exec_id=source,
            )
        )
    await session.flush()

    page = await AgentSessionSearchService(session, actors.owner).list_items(
        entity_type=AgentSessionEntity.WORKFLOW
    )

    summaries = [item.workflow for item in page.items if item.workflow is not None]
    assert {summary.alias for summary in summaries} == {"triage"}
    assert {summary.wf_exec_id for summary in summaries} == {wf_exec_id, None}


async def test_session_search_names_the_workflow_run_behind_a_channel_thread(
    session: AsyncSession, actors: Actors
) -> None:
    workspace_id = actors.owner.workspace_id
    assert workspace_id is not None
    workflow = Workflow(
        workspace_id=workspace_id, title="Alert triage", description="", alias="triage"
    )
    session.add(workflow)
    await session.flush()
    wf_exec_id = generate_exec_id(WorkflowUUID.new(workflow.id))
    for title, source in (("Workflow thread", wf_exec_id), ("Slack thread", None)):
        session.add(
            AgentSession(
                workspace_id=workspace_id,
                title=title,
                entity_type=AgentSessionEntity.EXTERNAL_CHANNEL.value,
                entity_id=uuid.uuid4(),
                harness_type=HarnessType.CLAUDE_CODE.value,
                source_wf_exec_id=source,
            )
        )
    await session.flush()

    page = await AgentSessionSearchService(session, actors.owner).list_items(
        entity_type=AgentSessionEntity.EXTERNAL_CHANNEL
    )

    items = {item.title: item for item in page.items}
    started = items["Workflow thread"].workflow
    assert started is not None
    assert (started.id, started.alias, started.wf_exec_id) == (
        workflow.id,
        "triage",
        wf_exec_id,
    )
    assert items["Slack thread"].workflow is None

    agent_only = actors.owner.model_copy(update={"scopes": frozenset({"agent:read"})})
    hidden = await AgentSessionSearchService(session, agent_only).list_items(
        entity_type=AgentSessionEntity.EXTERNAL_CHANNEL
    )
    assert [item.workflow for item in hidden.items] == [None, None]
