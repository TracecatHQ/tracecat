"""Session views defined in code. Every workspace has them, on every tier."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal, cast, get_args

import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tracecat.agent.session.types import AgentSessionStatusGroup
from tracecat.agent.session.view_schemas import (
    AgentSessionViewOrder,
    AgentSessionViewQuery,
    AgentSessionViewRead,
)
from tracecat.db.models import AgentSessionViewPin
from tracecat.exceptions import TracecatAuthorizationError, TracecatNotFoundError
from tracecat.service import BaseWorkspaceService
from tracecat.views.schemas import ViewRead, ViewVisibility

type BuiltinAgentSessionViewId = Literal["approval_required"]
"""Stable IDs of the built-in views. They are never stored as rows."""

BUILTIN_AGENT_SESSION_VIEW_IDS: tuple[BuiltinAgentSessionViewId, ...] = get_args(
    BuiltinAgentSessionViewId.__value__
)


@dataclass(frozen=True, slots=True)
class BuiltinAgentSessionView:
    """One built-in view's name, query, and default sort."""

    id: BuiltinAgentSessionViewId
    name: str
    query: AgentSessionViewQuery
    order_by: AgentSessionViewOrder
    sort: Literal["asc", "desc"]


BUILTIN_AGENT_SESSION_VIEWS: dict[
    BuiltinAgentSessionViewId, BuiltinAgentSessionView
] = {
    view.id: view
    for view in (
        BuiltinAgentSessionView(
            id="approval_required",
            name="Approval required",
            query=AgentSessionViewQuery(
                status=[AgentSessionStatusGroup.APPROVAL_REQUIRED]
            ),
            order_by="updated_at",
            sort="desc",
        ),
    )
}


class BuiltinAgentSessionViewsService(BaseWorkspaceService):
    """List the built-in session views and pin them to the user's sidebar.

    Built-in views need no entitlement. Saved views live in the enterprise
    package and share this pin table, so positions stay in one sequence.
    """

    service_name = "agent_session_builtin_views"

    @property
    def _user_id(self) -> uuid.UUID | None:
        return self.role.user_id if self.role.type == "user" else None

    async def list_builtins(self) -> list[AgentSessionViewRead]:
        """Return every built-in view, with the requesting user's pins."""
        positions = await self._pin_positions()
        return [
            self._read(view_id, positions.get(view_id))
            for view_id in BUILTIN_AGENT_SESSION_VIEW_IDS
        ]

    async def pin(
        self, view_id: str, *, position: int | None = None
    ) -> AgentSessionViewRead:
        """Show a built-in view in the requesting user's sidebar.

        Without an explicit position, an existing pin keeps its place.
        """
        builtin_id = self._parse(view_id)
        user_id = self._require_user()
        statement = pg_insert(AgentSessionViewPin).values(
            workspace_id=self.workspace_id,
            user_id=user_id,
            builtin_view_id=builtin_id,
            position=(
                position
                if position is not None
                else await self._next_pin_position(user_id)
            ),
        )
        conflict = ["workspace_id", "user_id", "builtin_view_id"]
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
        positions = await self._pin_positions()
        return self._read(builtin_id, positions.get(builtin_id))

    async def unpin(self, view_id: str) -> None:
        """Remove a built-in view from the requesting user's sidebar."""
        builtin_id = self._parse(view_id)
        user_id = self._require_user()
        await self.session.execute(
            sa.delete(AgentSessionViewPin).where(
                AgentSessionViewPin.workspace_id == self.workspace_id,
                AgentSessionViewPin.user_id == user_id,
                AgentSessionViewPin.builtin_view_id == builtin_id,
            )
        )
        await self.session.commit()

    @staticmethod
    def _parse(view_id: str) -> BuiltinAgentSessionViewId:
        if view_id not in BUILTIN_AGENT_SESSION_VIEW_IDS:
            raise TracecatNotFoundError("Session view not found")
        return cast(BuiltinAgentSessionViewId, view_id)

    def _require_user(self) -> uuid.UUID:
        if self._user_id is None:
            raise TracecatAuthorizationError("Pins belong to a signed-in user")
        return self._user_id

    @staticmethod
    def _read(
        view_id: BuiltinAgentSessionViewId, pin_position: int | None
    ) -> AgentSessionViewRead:
        builtin = BUILTIN_AGENT_SESSION_VIEWS[view_id]
        return ViewRead[AgentSessionViewQuery, AgentSessionViewOrder](
            id=builtin.id,
            kind="builtin",
            name=builtin.name,
            visibility=ViewVisibility.WORKSPACE,
            query=builtin.query,
            order_by=builtin.order_by,
            sort=builtin.sort,
            can_edit=False,
            pinned=pin_position is not None,
            pin_position=pin_position,
        )

    async def _pin_positions(self) -> dict[BuiltinAgentSessionViewId, int]:
        if self._user_id is None:
            return {}
        rows = (
            await self.session.execute(
                select(
                    AgentSessionViewPin.builtin_view_id, AgentSessionViewPin.position
                ).where(
                    AgentSessionViewPin.workspace_id == self.workspace_id,
                    AgentSessionViewPin.user_id == self._user_id,
                    AgentSessionViewPin.builtin_view_id.is_not(None),
                )
            )
        ).tuples()
        return {
            cast(BuiltinAgentSessionViewId, view_id): position
            for view_id, position in rows
            if view_id in BUILTIN_AGENT_SESSION_VIEW_IDS
        }

    async def _next_pin_position(self, user_id: uuid.UUID) -> int:
        current = (
            await self.session.execute(
                select(func.max(AgentSessionViewPin.position)).where(
                    AgentSessionViewPin.workspace_id == self.workspace_id,
                    AgentSessionViewPin.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        return 0 if current is None else current + 1
