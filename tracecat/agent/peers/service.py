"""Peer group configuration: groups and their member sessions."""

import uuid

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only

from tracecat.agent.peers.schemas import (
    AgentPeerGroupCreate,
    AgentPeerGroupMemberRead,
)
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import is_session_owner
from tracecat.audit.logger import audit_log
from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import AgentPeerGroup, AgentPeerGroupMember, AgentSession
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers import UserID
from tracecat.pagination import Page, PageParams, paginate
from tracecat.service import BaseWorkspaceService

_GROUP_NAME_CONSTRAINT = "uq_agent_peer_group_workspace_id_name"
_MEMBER_PK_CONSTRAINT = "pk_agent_peer_group_member"


def owns_peer_group(role: Role, created_by: UserID | None) -> bool:
    """Its creator owns a group; one whose creator is gone belongs to service accounts."""
    if role.type == "service_account":
        return created_by is None
    if role.user_id is not None:
        return created_by == role.user_id
    return True


class AgentPeerGroupService(BaseWorkspaceService):
    """Create peer groups and manage which root sessions are in them."""

    service_name = "agent_peer_groups"

    @require_scope("agent:create")
    @audit_log(resource_type="agent_peer_group", action="create")
    async def create_group(self, params: AgentPeerGroupCreate) -> AgentPeerGroup:
        """Create an empty peer group.

        Raises:
            TracecatConflictError: If the workspace has a group with this name.
        """
        group = AgentPeerGroup(
            workspace_id=self.workspace_id,
            name=params.name,
            description=params.description,
            max_hops=params.max_hops,
            max_turns=params.max_turns,
            created_by=self.role.user_id,
        )
        self.session.add(group)
        try:
            await self.session.commit()
        except IntegrityError as e:
            await self.session.rollback()
            if not is_unique_violation(e, _GROUP_NAME_CONSTRAINT):
                raise
            raise TracecatConflictError(
                f"A peer group named {params.name!r} already exists"
            ) from e
        await self.session.refresh(group)
        return group

    @require_scope("agent:read")
    async def list_groups(self, page: PageParams) -> Page[AgentPeerGroup]:
        """List the workspace's peer groups, newest first."""
        statement = select(AgentPeerGroup).where(
            AgentPeerGroup.workspace_id == self.workspace_id
        )
        return await paginate(
            self.session,
            statement,
            page=page,
            order_by=(AgentPeerGroup.created_at.desc(), AgentPeerGroup.id.desc()),
        )

    @require_scope("agent:read")
    async def get_group(self, group_id: uuid.UUID) -> AgentPeerGroup:
        """Get one peer group.

        Raises:
            TracecatNotFoundError: If no such group is in the workspace.
        """
        return await self._load_group(group_id)

    async def _load_group(self, group_id: uuid.UUID) -> AgentPeerGroup:
        """Load a group for a caller whose own scope check has already passed."""
        group = await self.session.scalar(
            select(AgentPeerGroup).where(
                AgentPeerGroup.workspace_id == self.workspace_id,
                AgentPeerGroup.id == group_id,
            )
        )
        if group is None:
            raise TracecatNotFoundError("Peer group not found")
        return group

    @require_scope("agent:delete")
    @audit_log(
        resource_type="agent_peer_group", action="delete", resource_id_attr="group_id"
    )
    async def delete_group(self, group_id: uuid.UUID) -> None:
        """Delete a peer group; its sessions stay and can no longer message.

        Raises:
            TracecatNotFoundError: If no such group is in the workspace.
            TracecatAuthorizationError: If the caller does not own the group.
        """
        group = await self._load_group(group_id)
        if not owns_peer_group(self.role, group.created_by):
            raise TracecatAuthorizationError(
                "Only the peer group's owner can delete it"
            )
        await self.session.delete(group)
        await self.session.commit()

    @require_scope("agent:read")
    async def list_members(
        self, group_id: uuid.UUID, page: PageParams
    ) -> Page[AgentPeerGroupMemberRead]:
        """List a group's sessions, oldest member first.

        A member's title is shown only when the caller may act on its session,
        since titles carry the session's first prompt.

        Raises:
            TracecatNotFoundError: If no such group is in the workspace.
        """
        await self.get_group(group_id)
        statement = (
            select(
                AgentPeerGroupMember.group_id,
                AgentPeerGroupMember.session_id,
                AgentSession.title,
                AgentPeerGroupMember.created_at,
            )
            .join(AgentSession, AgentSession.id == AgentPeerGroupMember.session_id)
            .where(
                AgentPeerGroupMember.workspace_id == self.workspace_id,
                AgentPeerGroupMember.group_id == group_id,
            )
        )
        result = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(
                AgentPeerGroupMember.created_at.asc(),
                AgentPeerGroupMember.session_id.asc(),
            ),
            row_factory=_member_read,
        )
        if not result.items:
            return result
        member_sessions = await self.session.scalars(
            select(AgentSession).where(
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.id.in_([m.session_id for m in result.items]),
            )
        )
        access = await AgentSessionService(self.session, self.role).sessions_access(
            member_sessions.all()
        )
        items = [
            m
            if (a := access.get(m.session_id)) is not None and a.act
            else m.model_copy(update={"title": None})
            for m in result.items
        ]
        return result.model_copy(update={"items": items})

    @require_scope("agent:execute")
    @audit_log(
        resource_type="agent_peer_group_member",
        action="create",
        resource_id_attr="session_id",
    )
    async def add_member(
        self, group_id: uuid.UUID, session_id: uuid.UUID
    ) -> AgentPeerGroupMemberRead:
        """Add a root session the caller may act on to a group the caller owns.

        A session is in at most one group. Adding it to its own group again
        returns the existing membership.

        Raises:
            TracecatNotFoundError: If the group or session is not in the workspace.
            TracecatValidationError: If the session is a subagent session.
            TracecatAuthorizationError: If the caller does not own the group or
                may not act on the session.
            TracecatConflictError: If the session is already in another group.
        """
        group = await self._load_group(group_id)
        if not owns_peer_group(self.role, group.created_by):
            raise TracecatAuthorizationError(
                "Only the peer group's owner can add sessions to it"
            )
        agent_session = await self._actable_session(session_id)
        if agent_session.spawned_by_session_id is not None:
            raise TracecatValidationError(
                "Only root sessions can join a peer group, not subagent sessions"
            )
        existing = await self.session.scalar(
            select(AgentPeerGroupMember).where(
                AgentPeerGroupMember.workspace_id == self.workspace_id,
                AgentPeerGroupMember.session_id == session_id,
            )
        )
        if existing is not None:
            if existing.group_id != group_id:
                raise TracecatConflictError("Session is already in another peer group")
            return _member_read(
                (group_id, session_id, agent_session.title, existing.created_at)
            )

        member = AgentPeerGroupMember(
            workspace_id=self.workspace_id, group_id=group_id, session_id=session_id
        )
        self.session.add(member)
        try:
            await self.session.commit()
        except IntegrityError as e:
            await self.session.rollback()
            if not is_unique_violation(e, _MEMBER_PK_CONSTRAINT):
                raise
            raise TracecatConflictError("Session is already in a peer group") from e
        await self.session.refresh(member)
        return _member_read(
            (group_id, session_id, agent_session.title, member.created_at)
        )

    @require_scope("agent:execute")
    @audit_log(
        resource_type="agent_peer_group_member",
        action="delete",
        resource_id_attr="session_id",
    )
    async def remove_member(self, group_id: uuid.UUID, session_id: uuid.UUID) -> None:
        """Remove a session from a group the caller owns, or take out their own session.

        Raises:
            TracecatNotFoundError: If the session is not in this group.
            TracecatAuthorizationError: If the caller neither owns the group nor
                owns the session.
        """
        group = await self._load_group(group_id)
        if not owns_peer_group(self.role, group.created_by):
            own = await self.session.scalar(
                select(AgentSession)
                .options(load_only(AgentSession.created_by, AgentSession.is_shared))
                .where(
                    AgentSession.workspace_id == self.workspace_id,
                    AgentSession.id == session_id,
                )
            )
            if own is None or not is_session_owner(self.role, own):
                raise TracecatAuthorizationError(
                    "Only the peer group's owner or the session's owner can remove it"
                )
        result = await self.session.execute(
            delete(AgentPeerGroupMember)
            .where(
                AgentPeerGroupMember.workspace_id == self.workspace_id,
                AgentPeerGroupMember.group_id == group_id,
                AgentPeerGroupMember.session_id == session_id,
            )
            .returning(AgentPeerGroupMember.session_id)
        )
        if result.scalar_one_or_none() is None:
            await self.session.rollback()
            raise TracecatNotFoundError("Session is not in this peer group")
        await self.session.commit()

    async def _actable_session(self, session_id: uuid.UUID) -> AgentSession:
        """Load a workspace session the caller may act on, as the chat API requires."""
        sessions = AgentSessionService(self.session, self.role)
        agent_session = await sessions.get_session(session_id)
        if agent_session is None:
            raise TracecatNotFoundError("Session not found")
        if not (await sessions.session_access(agent_session)).act:
            raise TracecatAuthorizationError("You cannot act on this session")
        return agent_session


def _member_read(row: tuple[object, ...]) -> AgentPeerGroupMemberRead:
    group_id, session_id, title, created_at = row
    return AgentPeerGroupMemberRead.model_validate(
        {
            "group_id": group_id,
            "session_id": session_id,
            "title": title,
            "created_at": created_at,
        }
    )
