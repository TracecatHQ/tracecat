"""Workspace routes for event sources, triggers and trigger bindings.

``TriggerError`` becomes its HTTP response in ``trigger_error_handler``.
"""

import uuid
from collections.abc import Awaitable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.identifiers.workflow import OptionalAnyWorkflowIDQuery
from tracecat.pagination import CursorPaginatedResponse, PageParams, PaginationError
from tracecat.triggers.dependencies import require_event_sources_enabled
from tracecat.triggers.enums import TriggerKind, TriggerStatus
from tracecat.triggers.schemas import (
    TRIGGER_SEARCH_MAX_LENGTH,
    EventSourceCreate,
    EventSourceRead,
    EventSourceUpdate,
    ManagedSnsSettingsRead,
    TriggerBindingCreate,
    TriggerBindingRead,
    TriggerBindingUpdate,
    TriggerCreate,
    TriggerListResponse,
    TriggerOrderBy,
    TriggerRead,
    TriggerSortDirection,
    TriggerUpdate,
)
from tracecat.triggers.service import (
    TriggersService,
    managed_sns_settings,
    read_event_source,
)

event_sources_router = APIRouter(
    prefix="/event-sources",
    tags=["triggers"],
    dependencies=[Depends(require_event_sources_enabled)],
)
# Open to every plan: the service checks each trigger kind's entitlement.
triggers_router = APIRouter(prefix="/triggers", tags=["triggers"])

PageQuery = Annotated[PageParams, Depends()]


def _errors(*codes: int) -> dict[int | str, dict[str, Any]]:
    return {code: {"description": "See detail.code"} for code in codes}


async def _paged[T](items: Awaitable[T]) -> T:
    """Answer a bad pagination cursor with 400."""
    try:
        return await items
    except PaginationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e


# ----- Event sources -----


@event_sources_router.get("")
@require_scope("trigger:read")
async def list_event_sources(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, page: PageQuery
) -> CursorPaginatedResponse[EventSourceRead]:
    """List event sources, newest first."""
    return await _paged(TriggersService(session, role).list_event_sources(page))


@event_sources_router.post(
    "", status_code=status.HTTP_201_CREATED, responses=_errors(400, 409)
)
@require_scope("trigger:create")
async def create_event_source(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, params: EventSourceCreate
) -> EventSourceRead:
    """Create an event source. Its endpoint URL is fixed from now on."""
    source = await TriggersService(session, role).create_event_source(params)
    return read_event_source(source, role)


@event_sources_router.get("/managed-sns")
@require_scope("trigger:read")
async def get_managed_sns_settings(
    *, role: WorkspaceActorRouteRole
) -> ManagedSnsSettingsRead:
    """Whether managed SNS sources (`aws_sns_managed`) can be created, and where."""
    del role
    return managed_sns_settings()


@event_sources_router.get("/{source_id}", responses=_errors(404))
@require_scope("trigger:read")
async def get_event_source(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, source_id: uuid.UUID
) -> EventSourceRead:
    """Get an event source with its endpoint URL and subscription state."""
    source = await TriggersService(session, role).get_event_source(source_id)
    return read_event_source(source, role)


@event_sources_router.patch("/{source_id}", responses=_errors(400, 404, 409))
@require_scope("trigger:update")
async def update_event_source(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    source_id: uuid.UUID,
    params: EventSourceUpdate,
) -> EventSourceRead:
    """Rename a source, change its feed, or take it online or offline."""
    service = TriggersService(session, role)
    source = await service.update_event_source(source_id, params)
    return read_event_source(source, role)


@event_sources_router.delete(
    "/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_errors(404, 409),
)
@require_scope("trigger:delete")
async def delete_event_source(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    source_id: uuid.UUID,
) -> None:
    """Delete an event source and discard its queued and stopped events.

    Refused with 409 while any trigger still references the source.
    """
    await TriggersService(session, role).delete_event_source(source_id)


# ----- Triggers -----


@triggers_router.get("")
@require_scope("trigger:read")
async def list_triggers(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    page: PageQuery,
    workflow_id: OptionalAnyWorkflowIDQuery,
    kind: TriggerKind | None = Query(default=None),
    source_id: uuid.UUID | None = Query(default=None),
    agent_preset_id: uuid.UUID | None = Query(default=None),
    status: TriggerStatus | None = Query(default=None),
    search: str | None = Query(default=None, max_length=TRIGGER_SEARCH_MAX_LENGTH),
    order_by: TriggerOrderBy = Query(
        default="created_at",
        description="Field to sort by: created_at (default), name, kind or status",
    ),
    sort: TriggerSortDirection | None = Query(
        default=None,
        description="asc or desc. Default: desc for created_at, asc otherwise",
    ),
) -> TriggerListResponse:
    """List triggers newest first, each with its config and bindings.

    ``order_by`` and ``sort`` sort by another field; ties keep newest first.
    A cursor only continues the order it came from (400 otherwise).

    ``workflow_id`` or ``agent_preset_id`` keeps the triggers bound to that
    target. ``status`` keeps online or offline triggers, and ``search`` those
    whose name contains it. ``locked`` counts the triggers left out because
    the plan lacks their kind's feature; it follows every filter but
    ``status`` and ``search``. ``counts`` holds the workspace's listable
    triggers per kind, ignoring every filter.
    """
    service = TriggersService(session, role)
    return await _paged(
        service.list_triggers(
            page,
            kind=kind,
            source_id=source_id,
            workflow_id=workflow_id,
            agent_preset_id=agent_preset_id,
            status=status,
            search=search,
            order_by=order_by,
            sort=sort,
        )
    )


@triggers_router.post(
    "", status_code=status.HTTP_201_CREATED, responses=_errors(400, 404, 409)
)
@require_scope("trigger:create")
async def create_trigger(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, params: TriggerCreate
) -> TriggerRead:
    """Create a trigger.

    An ``object_storage`` trigger starts with no bindings. A ``schedule``
    trigger creates the workflow's schedule (as ``POST /schedules`` does) and
    comes bound to that workflow; it also needs ``schedule:create``,
    ``schedule:read`` and ``workflow:execute``.
    """
    service = TriggersService(session, role)
    trigger = await service.create_trigger(params)
    return await service.get_trigger(trigger.id)


@triggers_router.get("/{trigger_id}", responses=_errors(404))
@require_scope("trigger:read")
async def get_trigger(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, trigger_id: uuid.UUID
) -> TriggerRead:
    """Get a trigger with its config and bindings."""
    return await TriggersService(session, role).get_trigger(trigger_id)


@triggers_router.patch("/{trigger_id}", responses=_errors(400, 404))
@require_scope("trigger:update")
async def update_trigger(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    trigger_id: uuid.UUID,
    params: TriggerUpdate,
) -> TriggerRead:
    """Rename a trigger, replace its config, or take it online or offline."""
    service = TriggersService(session, role)
    await service.update_trigger(trigger_id, params)
    return await service.get_trigger(trigger_id)


@triggers_router.delete(
    "/{trigger_id}", status_code=status.HTTP_204_NO_CONTENT, responses=_errors(404)
)
@require_scope("trigger:delete")
async def delete_trigger(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, trigger_id: uuid.UUID
) -> None:
    """Delete a trigger and its bindings.

    For a ``schedule`` trigger this deletes the schedule, and needs
    ``schedule:delete``.
    """
    await TriggersService(session, role).delete_trigger(trigger_id)


# ----- Bindings -----


@triggers_router.post(
    "/{trigger_id}/bindings",
    status_code=status.HTTP_201_CREATED,
    responses=_errors(400, 404, 409),
)
@require_scope("trigger:update")
async def create_trigger_binding(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    trigger_id: uuid.UUID,
    params: TriggerBindingCreate,
) -> TriggerBindingRead:
    """Bind a trigger to a workflow or an agent preset.

    Also needs ``workflow:execute`` for a workflow or ``agent:execute`` for an
    agent: every matching event will run the target.
    """
    service = TriggersService(session, role)
    binding = await service.create_binding(trigger_id, params)
    return await service.read_binding(binding)


@triggers_router.patch(
    "/{trigger_id}/bindings/{binding_id}", responses=_errors(400, 404)
)
@require_scope("trigger:update")
async def update_trigger_binding(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    trigger_id: uuid.UUID,
    binding_id: uuid.UUID,
    params: TriggerBindingUpdate,
) -> TriggerBindingRead:
    """Take a binding online or offline, or change an agent's instruction.

    Turning it online or changing the instruction also needs the target's
    execute scope, as for create.
    """
    service = TriggersService(session, role)
    binding = await service.update_binding(trigger_id, binding_id, params)
    return await service.read_binding(binding)


@triggers_router.delete(
    "/{trigger_id}/bindings/{binding_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_errors(400, 404),
)
@require_scope("trigger:delete")
async def delete_trigger_binding(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    trigger_id: uuid.UUID,
    binding_id: uuid.UUID,
) -> None:
    """Delete one binding of a trigger."""
    await TriggersService(session, role).delete_binding(trigger_id, binding_id)
