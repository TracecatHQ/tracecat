"""Saved views of workflow runs and agent sessions: storage, visibility, pins."""

from __future__ import annotations

import uuid
from typing import Any, ClassVar, cast

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from tracecat.authz.controls import has_scope
from tracecat.db.models import (
    AgentSessionView,
    AgentSessionViewPin,
    WorkflowRunView,
    WorkflowRunViewPin,
    Workspace,
)
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import CursorPaginatedResponse, PageParams, paginate
from tracecat.service import BaseWorkspaceService, requires_entitlement
from tracecat.tiers.enums import Entitlement
from tracecat.views.schemas import ViewRead, ViewSort, ViewVisibility
from tracecat_ee.views.schemas import ViewCreate, ViewUpdate

VIEW_QUERY_VERSION = 1

type SavedView = AgentSessionView | WorkflowRunView
type SavedViewPin = AgentSessionViewPin | WorkflowRunViewPin


class ViewNotFoundError(TracecatNotFoundError):
    """The view does not exist, or the requesting user cannot see it."""

    def __init__(self) -> None:
        super().__init__("View not found")


class ViewPermissionError(TracecatAuthorizationError):
    """The requesting user can see the view but may not change it."""


class SavedViewsService[QueryT: BaseModel, OrderT: str](BaseWorkspaceService):
    """Manage saved views of one resource for the requesting user and workspace.

    Saved views are an enterprise feature: every method needs the custom views
    entitlement. Subclasses name the tables, the query model, and the scope
    that lets a user share a view with the workspace.
    """

    view_model: ClassVar[type[SavedView]]
    pin_model: ClassVar[type[SavedViewPin]]
    query_model: ClassVar[type[BaseModel]]
    shared_view_scope: ClassVar[str]
    default_view_setting_key: ClassVar[str]

    # Visibility and permissions

    @property
    def _user_id(self) -> uuid.UUID | None:
        # Only user roles own personal views; other callers see shared views.
        return self.role.user_id if self.role.type == "user" else None

    @property
    def _can_edit_shared(self) -> bool:
        return has_scope(self.role.scopes or frozenset(), self.shared_view_scope)

    def _visible(self) -> ColumnElement[bool]:
        """Shared views, plus the requesting user's personal views."""
        shared = self.view_model.visibility == ViewVisibility.WORKSPACE
        if self._user_id is None:
            return shared
        return sa.or_(shared, self.view_model.owner_id == self._user_id)

    def _can_edit(self, view: SavedView) -> bool:
        is_owner = self._user_id is not None and view.owner_id == self._user_id
        if view.visibility == ViewVisibility.PERSONAL:
            return is_owner
        return is_owner or self._can_edit_shared

    def _require_user(self) -> uuid.UUID:
        if self._user_id is None:
            raise ViewPermissionError("Saved views belong to a signed-in user")
        return self._user_id

    # Reads

    @requires_entitlement(Entitlement.CUSTOM_VIEWS)
    async def list_views(
        self, page: PageParams, *, pinned_only: bool = False
    ) -> CursorPaginatedResponse[ViewRead[QueryT, OrderT]]:
        """Page through saved views the requesting user can see.

        Args:
            page: Page size and continuation cursor.
            pinned_only: Only the user's pinned views, in pin order.
        """
        view, pin_model = self.view_model, self.pin_model
        pin_stmt = select(pin_model.view_id, pin_model.position).where(
            pin_model.workspace_id == self.workspace_id,
            sa.false() if self._user_id is None else pin_model.user_id == self._user_id,
        )
        pin = pin_stmt.subquery("pin")
        statement = (
            select(view, pin.c.position)
            .outerjoin(pin, pin.c.view_id == view.id)
            .where(view.workspace_id == self.workspace_id, self._visible())
        )
        if pinned_only:
            statement = statement.where(pin.c.position.is_not(None))
            order_by = (pin.c.position.asc(), view.id.asc())
        else:
            order_by = (view.created_at.asc(), view.id.asc())
        result = await paginate(
            self.session,
            statement,
            page=page,
            order_by=order_by,
            row_factory=lambda row: self._read(
                cast(SavedView, row[0]), cast(int | None, row[1])
            ),
        )
        return CursorPaginatedResponse(
            items=result.items,
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
        )

    @requires_entitlement(Entitlement.CUSTOM_VIEWS)
    async def get_view(self, view_id: uuid.UUID) -> ViewRead[QueryT, OrderT]:
        """Return one saved view the requesting user can see."""
        view = await self._get_visible(view_id)
        return self._read(view, await self._pin_position(view.id))

    # Writes

    @requires_entitlement(Entitlement.CUSTOM_VIEWS)
    async def create_view(
        self, params: ViewCreate[QueryT, OrderT]
    ) -> ViewRead[QueryT, OrderT]:
        """Save a new view owned by the requesting user."""
        owner_id = self._require_user()
        if params.visibility == ViewVisibility.WORKSPACE and not self._can_edit_shared:
            raise ViewPermissionError(
                f"Sharing a view with the workspace requires {self.shared_view_scope}"
            )
        view = self.view_model(
            workspace_id=self.workspace_id,
            owner_id=owner_id,
            name=params.name,
            visibility=params.visibility,
            query=params.query.model_dump(mode="json", exclude_defaults=True),
            query_version=VIEW_QUERY_VERSION,
            order_by=params.order_by,
            sort=params.sort,
            columns=params.columns,
        )
        self.session.add(view)
        await self.session.commit()
        await self.session.refresh(view)
        return self._read(view, None)

    @requires_entitlement(Entitlement.CUSTOM_VIEWS)
    async def update_view(
        self, view_id: uuid.UUID, params: ViewUpdate[QueryT, OrderT]
    ) -> ViewRead[QueryT, OrderT]:
        """Change a view the requesting user may edit."""
        view = await self._get_editable(view_id)
        changes = params.model_fields_set
        if (
            "visibility" in changes
            and params.visibility is not None
            and params.visibility != view.visibility
        ):
            self._check_visibility_change(view, params.visibility)
            view.visibility = params.visibility
            if params.visibility == ViewVisibility.PERSONAL:
                await self._clear_workspace_default(view.id)
        if "name" in changes and params.name is not None:
            view.name = params.name
        if "query" in changes and params.query is not None:
            view.query = params.query.model_dump(mode="json", exclude_defaults=True)
            view.query_version = VIEW_QUERY_VERSION
        if "order_by" in changes:
            view.order_by = params.order_by
        if "sort" in changes:
            view.sort = params.sort
        if "columns" in changes:
            view.columns = params.columns
        if view.sort is not None and view.order_by is None:
            raise TracecatValidationError("sort requires order_by")
        await self.session.commit()
        await self.session.refresh(view)
        return self._read(view, await self._pin_position(view.id))

    @requires_entitlement(Entitlement.CUSTOM_VIEWS)
    async def delete_view(self, view_id: uuid.UUID) -> None:
        """Delete a view the requesting user may edit. Pins go with it."""
        view = await self._get_editable(view_id)
        await self._clear_workspace_default(view.id)
        await self.session.delete(view)
        await self.session.commit()

    async def _clear_workspace_default(self, view_id: uuid.UUID) -> None:
        """Clear the workspace default view setting if it points to ``view_id``."""
        setting_key = self.default_view_setting_key
        await self.session.execute(
            sa.update(Workspace)
            .where(
                Workspace.id == self.workspace_id,
                Workspace.settings[setting_key].astext == str(view_id),
            )
            .values(
                settings=Workspace.settings.op("||")(
                    sa.cast({setting_key: None}, JSONB)
                )
            )
        )

    @requires_entitlement(Entitlement.CUSTOM_VIEWS)
    async def pin_view(
        self, view_id: uuid.UUID, *, position: int | None = None
    ) -> ViewRead[QueryT, OrderT]:
        """Show a saved view in the requesting user's sidebar."""
        user_id = self._require_user()
        view = await self._get_visible(view_id)
        # An upsert, so two pin requests at once cannot both insert and hit
        # the unique (user_id, view_id) constraint. Without an explicit
        # position, an existing pin keeps its place.
        statement = pg_insert(self.pin_model).values(
            workspace_id=self.workspace_id,
            user_id=user_id,
            view_id=view.id,
            position=(
                position
                if position is not None
                else await self._next_pin_position(user_id)
            ),
        )
        conflict = ["user_id", "view_id"]
        statement = (
            statement.on_conflict_do_update(
                index_elements=conflict,
                set_={"position": statement.excluded.position},
            )
            if position is not None
            else statement.on_conflict_do_nothing(index_elements=conflict)
        )
        await self.session.execute(statement)
        await self.session.commit()
        await self.session.refresh(view)
        return self._read(view, await self._pin_position(view.id))

    @requires_entitlement(Entitlement.CUSTOM_VIEWS)
    async def unpin_view(self, view_id: uuid.UUID) -> None:
        """Remove a saved view from the requesting user's sidebar."""
        user_id = self._require_user()
        pin = self.pin_model
        await self.session.execute(
            sa.delete(pin).where(
                pin.workspace_id == self.workspace_id,
                pin.user_id == user_id,
                pin.view_id == view_id,
            )
        )
        await self.session.commit()

    # Helpers

    def _read(
        self, view: SavedView, pin_position: int | None
    ) -> ViewRead[QueryT, OrderT]:
        return ViewRead[QueryT, OrderT](
            id=str(view.id),
            kind="custom",
            name=view.name,
            visibility=ViewVisibility(view.visibility),
            owner_id=view.owner_id,
            query=self._stored_query(view),
            order_by=cast(OrderT | None, view.order_by),
            sort=cast(ViewSort | None, view.sort),
            columns=view.columns,
            can_edit=self._can_edit(view),
            pinned=pin_position is not None,
            pin_position=pin_position,
            created_at=view.created_at,
            updated_at=view.updated_at,
        )

    def _stored_query(self, view: SavedView) -> QueryT:
        if view.query_version > VIEW_QUERY_VERSION:
            raise TracecatValidationError(
                f"View {view.name!r} was saved by a newer version of Tracecat"
            )
        try:
            return cast(QueryT, self.query_model.model_validate(view.query))
        except ValueError as exc:
            raise TracecatValidationError(
                f"View {view.name!r} has a query this version cannot read: {exc}"
            ) from exc

    def _check_visibility_change(
        self, view: SavedView, visibility: ViewVisibility
    ) -> None:
        if visibility == ViewVisibility.WORKSPACE and not self._can_edit_shared:
            raise ViewPermissionError(
                f"Sharing a view with the workspace requires {self.shared_view_scope}"
            )
        if visibility == ViewVisibility.PERSONAL and view.owner_id != self._user_id:
            # Making it personal would hide it from everyone but its owner.
            raise ViewPermissionError("Only the owner can make a view personal")

    async def _pin_position(self, view_id: uuid.UUID) -> int | None:
        if self._user_id is None:
            return None
        pin = self.pin_model
        return (
            await self.session.execute(
                select(pin.position).where(
                    pin.workspace_id == self.workspace_id,
                    pin.user_id == self._user_id,
                    pin.view_id == view_id,
                )
            )
        ).scalar_one_or_none()

    async def _next_pin_position(self, user_id: uuid.UUID) -> int:
        pin = self.pin_model
        current = (
            await self.session.execute(
                select(func.max(pin.position)).where(
                    pin.workspace_id == self.workspace_id,
                    pin.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        return 0 if current is None else current + 1

    async def _get_visible(self, view_id: uuid.UUID) -> Any:
        view = self.view_model
        found = (
            await self.session.execute(
                select(view).where(
                    view.workspace_id == self.workspace_id,
                    view.id == view_id,
                    self._visible(),
                )
            )
        ).scalar_one_or_none()
        if found is None:
            raise ViewNotFoundError()
        return found

    async def _get_editable(self, view_id: uuid.UUID) -> Any:
        view = await self._get_visible(view_id)
        if not self._can_edit(view):
            raise ViewPermissionError("You cannot change this view")
        return view


async def delete_personal_views(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Delete a user's personal run and session views, before the user is deleted.

    Only its owner can see a personal view, so once the owner is gone nobody
    could read, change, or delete it. Shared views stay, and the foreign key
    sets their ``owner_id`` to null. Pins on the deleted views cascade.
    """
    for model in (AgentSessionView, WorkflowRunView):
        await session.execute(
            sa.delete(model).where(
                model.owner_id == user_id,
                model.visibility == ViewVisibility.PERSONAL,
            )
        )
