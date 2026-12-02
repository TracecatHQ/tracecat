"""Change sets: one receipt per transaction that records who made its changes.

Every change line (today a case event) carries the ID of a change set. The
change set says what chose the new values (a person, an agent, a workflow, an
API key, an external MCP client or Tracecat itself), whose authority it ran
under, how it arrived, and which run, session or trigger led to it.

The receipt is written lazily, in the caller's transaction, the first time a
line asks for it, and reused by every later line in the same transaction.
Follow-on changes in that transaction (for example sub-cases closed with their
parent) therefore share the receipt that caused them.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from tracecat.auth.types import Role
from tracecat.change_sets.enums import ChangeActorType, ChangeChannel
from tracecat.change_sets.types import ResolvedActor
from tracecat.contexts import (
    ExecutorProvenance,
    ctx_executor_provenance,
    ctx_run,
    ctx_trigger_chain,
)
from tracecat.db.models import AgentSession, ChangeSet
from tracecat.dsl.schemas import RunContext
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.service import BaseWorkspaceService

_CACHE_KEY = "tracecat.change_set_ids"
"""``Session.info`` key holding this transaction's change set IDs."""

MCP_SERVICE_ID = "tracecat-mcp"


def resolve_actor(
    role: Role | None,
    *,
    provenance: ExecutorProvenance | None,
    run_context: RunContext | None,
    trigger_chain: Sequence[uuid.UUID],
    system: bool = False,
) -> ResolvedActor:
    """Work out who made a change from a request's verified identity.

    The actor is the nearest thing that chose the new value, checked in this
    order: an agent tool call, a workflow action, a service account key, an
    external MCP client, a signed-in user, then Tracecat itself.

    A run that a trigger started (non-empty ``trigger_chain``), such as a
    scheduled run, acts on behalf of nobody: the chain explains why it ran.

    Args:
        role: The request's role.
        provenance: Verified executor-token claims, for executor requests.
        run_context: The workflow run context, for code inside a run.
        trigger_chain: The triggers that led to the change, oldest first.
        system: Whether the caller marks this change as Tracecat's own.

    Returns:
        The resolved actor. Agent fields that need a database read (preset
        and source workflow run) are filled in by ``ChangeSetService``.
    """
    user_id = role.user_id if role is not None else None
    run_user_id = None if trigger_chain else user_id

    if system:
        return ResolvedActor(
            actor_type=ChangeActorType.SYSTEM,
            actor_id=None,
            on_behalf_of_user_id=None,
            channel=ChangeChannel.INTERNAL,
        )

    if provenance is not None and provenance.agent_session_id is not None:
        return ResolvedActor(
            actor_type=ChangeActorType.AGENT,
            actor_id=provenance.agent_session_id,
            on_behalf_of_user_id=run_user_id,
            channel=ChangeChannel.AGENT_TOOL,
            agent_session_id=provenance.agent_session_id,
            tool_call_id=provenance.tool_call_id,
        )

    if provenance is not None:
        return _workflow_actor(
            provenance.wf_id, provenance.wf_exec_id, on_behalf_of=run_user_id
        )

    if run_context is not None:
        return _workflow_actor(
            str(run_context.wf_id), run_context.wf_exec_id, on_behalf_of=run_user_id
        )

    match role:
        case Role(type="service_account", service_account_id=service_account_id):
            return ResolvedActor(
                actor_type=ChangeActorType.SERVICE_ACCOUNT,
                actor_id=service_account_id,
                on_behalf_of_user_id=None,
                channel=ChangeChannel.API,
            )
        case Role(type="user", service_id=service_id, user_id=uid) if (
            service_id == MCP_SERVICE_ID
        ):
            return ResolvedActor(
                actor_type=ChangeActorType.EXTERNAL_AGENT,
                actor_id=None,
                on_behalf_of_user_id=uid,
                channel=ChangeChannel.MCP,
            )
        case Role(type="user", user_id=uid) if uid is not None:
            return ResolvedActor(
                actor_type=ChangeActorType.USER,
                actor_id=uid,
                on_behalf_of_user_id=uid,
                channel=ChangeChannel.UI,
            )
        case _:
            return ResolvedActor(
                actor_type=ChangeActorType.SYSTEM,
                actor_id=None,
                on_behalf_of_user_id=None,
                channel=ChangeChannel.INTERNAL,
            )


def _workflow_actor(
    wf_id: str, wf_exec_id: str, *, on_behalf_of: uuid.UUID | None
) -> ResolvedActor:
    return ResolvedActor(
        actor_type=ChangeActorType.WORKFLOW,
        actor_id=_workflow_uuid(wf_id),
        on_behalf_of_user_id=on_behalf_of,
        channel=ChangeChannel.WORKFLOW_ACTION,
        wf_id=wf_id,
        wf_exec_id=wf_exec_id,
    )


def _workflow_uuid(wf_id: str | None) -> uuid.UUID | None:
    """The workflow ID as a plain UUID, or None if it doesn't parse."""
    if wf_id is None:
        return None
    try:
        return uuid.UUID(int=WorkflowUUID.new(wf_id).int)
    except ValueError:
        return None


class ChangeSetService(BaseWorkspaceService):
    """Write and reuse this transaction's change set."""

    service_name = "change_sets"

    async def current_id(self, *, system: bool = False) -> uuid.UUID:
        """Return this transaction's change set ID, writing the row if needed.

        The row is added to the session and goes out with the caller's next
        flush, so it commits or rolls back with the lines that use it.

        Args:
            system: Use a separate change set for changes the caller marks as
                Tracecat's own, so they are not credited to the request's actor.
        """
        cache: dict[tuple[uuid.UUID, bool], uuid.UUID] = self.session.info.setdefault(
            _CACHE_KEY, {}
        )
        key = (self.workspace_id, system)
        if (cached := cache.get(key)) is not None:
            return cached

        trigger_chain = ctx_trigger_chain.get()
        run_context = ctx_run.get()
        if not trigger_chain and run_context is not None:
            trigger_chain = tuple(run_context.trigger_chain)
        actor = resolve_actor(
            self.role,
            provenance=ctx_executor_provenance.get(),
            run_context=run_context,
            trigger_chain=trigger_chain,
            system=system,
        )
        change_set = ChangeSet(
            id=uuid.uuid4(),
            workspace_id=self.workspace_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            on_behalf_of_user_id=actor.on_behalf_of_user_id,
            channel=actor.channel,
            wf_id=actor.wf_id,
            wf_exec_id=actor.wf_exec_id,
            agent_session_id=actor.agent_session_id,
            tool_call_id=actor.tool_call_id,
            trigger_chain=list(trigger_chain),
        )
        if actor.agent_session_id is not None:
            await self._add_agent_session_details(change_set, actor)
        self.session.add(change_set)
        cache[key] = change_set.id
        return change_set.id

    async def _add_agent_session_details(
        self, change_set: ChangeSet, actor: ResolvedActor
    ) -> None:
        """Copy the agent session's preset, source run and trigger chain."""
        row = (
            await self.session.execute(
                select(
                    AgentSession.agent_preset_id,
                    AgentSession.agent_preset_version_id,
                    AgentSession.source_wf_exec_id,
                    AgentSession.trigger_chain,
                ).where(
                    AgentSession.workspace_id == self.workspace_id,
                    AgentSession.id == actor.agent_session_id,
                )
            )
        ).one_or_none()
        if row is None:
            return
        preset_id, preset_version_id, source_wf_exec_id, trigger_chain = row
        change_set.agent_preset_id = preset_id
        change_set.agent_preset_version_id = preset_version_id
        if source_wf_exec_id is not None:
            change_set.wf_exec_id = source_wf_exec_id
            change_set.wf_id = source_wf_exec_id.split("/", 1)[0]
        if trigger_chain:
            change_set.trigger_chain = list(trigger_chain)
            # A trigger-started agent acts on behalf of nobody.
            change_set.on_behalf_of_user_id = None

    async def get_many(
        self, change_set_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, ChangeSet]:
        """Read change sets by ID in one query."""
        if not change_set_ids:
            return {}
        result = await self.session.execute(
            select(ChangeSet).where(
                ChangeSet.workspace_id == self.workspace_id,
                ChangeSet.id.in_(set(change_set_ids)),
            )
        )
        return {cs.id: cs for cs in result.scalars().all()}


def _clear_after_commit(session: Session) -> None:
    """Start a new change set in the next transaction."""
    session.info.pop(_CACHE_KEY, None)


def _clear_after_rollback(session: Session, previous_transaction: object) -> None:
    """Forget change sets a rollback may have discarded."""
    session.info.pop(_CACHE_KEY, None)


event.listen(Session, "after_commit", _clear_after_commit)
event.listen(Session, "after_soft_rollback", _clear_after_rollback)
