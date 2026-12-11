"""Peer membership checks and the loop-budget ledger.

The session service and the agent gateway use this module; it never imports
the session service, so both may depend on it.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, func, select

from tracecat.agent.peers.constants import PEER_BUDGET_WINDOW
from tracecat.agent.peers.types import (
    PeerAccessError,
    PeerBudget,
    PeerBudgetExceededError,
    PeerInfo,
    PeerTicket,
)
from tracecat.db.models import (
    AgentPeerGroup,
    AgentPeerGroupMember,
    AgentPeerMessage,
    AgentSession,
)
from tracecat.exceptions import TracecatValidationError
from tracecat.service import BaseWorkspaceService


class AgentPeerRosterService(BaseWorkspaceService):
    """Who a session may message, and whether a group's budgets allow it."""

    service_name = "agent_peer_roster"

    async def group_of(self, session_id: uuid.UUID) -> uuid.UUID | None:
        """The peer group the session belongs to, if any."""
        return await self.session.scalar(
            select(AgentPeerGroupMember.group_id).where(
                AgentPeerGroupMember.workspace_id == self.workspace_id,
                AgentPeerGroupMember.session_id == session_id,
            )
        )

    async def list_peers(self, session_id: uuid.UUID) -> list[PeerInfo]:
        """The other sessions in the session's group, oldest member first.

        Raises:
            PeerAccessError: If the session is in no peer group.
        """
        if (group_id := await self.group_of(session_id)) is None:
            raise PeerAccessError("This session is not in a peer group")
        rows = await self.session.execute(
            select(AgentSession.id, AgentSession.title)
            .join(
                AgentPeerGroupMember,
                AgentPeerGroupMember.session_id == AgentSession.id,
            )
            .where(
                AgentPeerGroupMember.workspace_id == self.workspace_id,
                AgentPeerGroupMember.group_id == group_id,
                AgentPeerGroupMember.session_id != session_id,
            )
            .order_by(
                AgentPeerGroupMember.created_at.asc(),
                AgentPeerGroupMember.session_id.asc(),
            )
        )
        return [
            PeerInfo(session_id=peer_id, title=title)
            for peer_id, title in rows.tuples().all()
        ]

    async def shared_group(
        self, *, from_session_id: uuid.UUID, to_session_id: uuid.UUID
    ) -> uuid.UUID:
        """The group both sessions are in, read fresh on every call.

        Raises:
            TracecatValidationError: If the sender messages itself.
            PeerAccessError: If both sessions are not in the same group.
        """
        if from_session_id == to_session_id:
            raise TracecatValidationError("A session cannot message itself")
        rows = await self.session.execute(
            select(
                AgentPeerGroupMember.session_id, AgentPeerGroupMember.group_id
            ).where(
                AgentPeerGroupMember.workspace_id == self.workspace_id,
                AgentPeerGroupMember.session_id.in_([from_session_id, to_session_id]),
            )
        )
        groups = dict(rows.tuples().all())
        if (group_id := groups.get(from_session_id)) is None:
            raise PeerAccessError("This session is not in a peer group")
        if groups.get(to_session_id) != group_id:
            raise PeerAccessError(
                f"Session {to_session_id} is not a peer in this session's group"
            )
        return group_id

    async def admit(
        self, *, from_session_id: uuid.UUID, to_session_id: uuid.UUID
    ) -> PeerTicket:
        """Check membership and budgets, then record the message in the ledger.

        The message's hop count is one more than the highest hop count of any
        peer message the sender received in the budget window; a sender no peer
        has messaged recently starts a new chain at hop 1. A hop count at or over
        the group's ``max_hops`` is refused, so any oversized count fails closed.
        The group row is
        locked while counting, so concurrent senders cannot overrun a budget.
        Commits, so the caller never awaits delivery mid-transaction.

        Raises:
            TracecatValidationError: If the sender messages itself.
            PeerAccessError: If both sessions are not in the same group.
            PeerBudgetExceededError: If the hop or turn budget is spent.
        """
        group_id = await self.shared_group(
            from_session_id=from_session_id, to_session_id=to_session_id
        )
        try:
            ticket = await self._record(
                group_id=group_id,
                from_session_id=from_session_id,
                to_session_id=to_session_id,
            )
        except BaseException:
            # Release the group lock before the error leaves the service.
            await self.session.rollback()
            raise
        await self.session.commit()
        return ticket

    async def _record(
        self,
        *,
        group_id: uuid.UUID,
        from_session_id: uuid.UUID,
        to_session_id: uuid.UUID,
    ) -> PeerTicket:
        group = await self.session.scalar(
            select(AgentPeerGroup)
            .where(
                AgentPeerGroup.workspace_id == self.workspace_id,
                AgentPeerGroup.id == group_id,
            )
            .with_for_update()
        )
        if group is None:
            raise PeerAccessError("This session is not in a peer group")
        since = datetime.now(UTC) - PEER_BUDGET_WINDOW
        in_window = (
            AgentPeerMessage.workspace_id == self.workspace_id,
            AgentPeerMessage.group_id == group_id,
            AgentPeerMessage.created_at >= since,
        )

        received_hops = await self.session.scalar(
            select(func.coalesce(func.max(AgentPeerMessage.hop_count), 0)).where(
                *in_window, AgentPeerMessage.to_session_id == from_session_id
            )
        )
        hop_count = (received_hops or 0) + 1
        if hop_count >= group.max_hops:
            raise PeerBudgetExceededError(
                f"This message chain reached the group's hop limit of"
                f" {group.max_hops}. Wait for a person to continue the conversation.",
                budget=PeerBudget.HOPS,
            )

        delivered = await self.session.scalar(
            select(func.count()).select_from(AgentPeerMessage).where(*in_window)
        )
        if (delivered or 0) >= group.max_turns:
            raise PeerBudgetExceededError(
                f"The group already delivered {group.max_turns} peer messages in"
                " the last hour, its limit. Try again later.",
                budget=PeerBudget.TURNS,
            )

        message_id = uuid.uuid4()
        self.session.add(
            AgentPeerMessage(
                id=message_id,
                workspace_id=self.workspace_id,
                group_id=group_id,
                from_session_id=from_session_id,
                to_session_id=to_session_id,
                hop_count=hop_count,
            )
        )
        await self.session.flush()
        return PeerTicket(message_id=message_id, group_id=group_id, hop_count=hop_count)

    async def withdraw(self, message_id: uuid.UUID) -> None:
        """Drop a ledger entry whose delivery was definitively refused."""
        await self.session.execute(
            delete(AgentPeerMessage).where(
                AgentPeerMessage.workspace_id == self.workspace_id,
                AgentPeerMessage.id == message_id,
            )
        )
        await self.session.commit()
