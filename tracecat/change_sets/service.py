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

import dataclasses
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import event, select
from sqlalchemy.orm import Session, SessionTransaction

from tracecat.auth.types import Role
from tracecat.change_sets.enums import ChangeActorType, ChangeChannel
from tracecat.change_sets.types import AgentSessionDetails, ResolvedActor
from tracecat.contexts import (
    ExecutorProvenance,
    ctx_agent_session_id,
    ctx_executor_provenance,
    ctx_run,
)
from tracecat.db.models import AgentSession, ChangeSet
from tracecat.dsl.schemas import RunContext
from tracecat.identifiers.workflow import WorkflowUUID, exec_id_to_parts
from tracecat.service import BaseWorkspaceService
from tracecat.triggers.chain_context import current_trigger_chain

_CACHE_KEY = "tracecat.change_sets"
"""``Session.info`` key holding the change sets of the session's transaction."""

_SYSTEM_ACTOR = ResolvedActor(
    actor_type=ChangeActorType.SYSTEM,
    actor_id=None,
    on_behalf_of_user_id=None,
    channel=ChangeChannel.INTERNAL,
)


def resolve_actor(
    role: Role | None,
    *,
    provenance: ExecutorProvenance | None,
    agent_session_id: uuid.UUID | None,
    agent_session: AgentSessionDetails | None,
    run_context: RunContext | None,
    trigger_chain: Sequence[uuid.UUID],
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
        agent_session_id: Verified agent session of an agent's tool call.
        agent_session: Details read from that agent session, if it exists.
        run_context: The workflow run context, for code inside a run.
        trigger_chain: The triggers that led to the change, oldest first.
    """
    user_id = role.user_id if role is not None else None
    run_user_id = None if trigger_chain else user_id

    if agent_session_id is not None:
        source_wf_exec_id = agent_session.source_wf_exec_id if agent_session else None
        source_wf_id = _workflow_of_execution(source_wf_exec_id)
        return ResolvedActor(
            actor_type=ChangeActorType.AGENT,
            actor_id=agent_session_id,
            on_behalf_of_user_id=run_user_id,
            channel=ChangeChannel.AGENT_TOOL,
            wf_id=source_wf_id.short() if source_wf_id else None,
            wf_exec_id=source_wf_exec_id,
            agent_session_id=agent_session_id,
            agent_preset_id=agent_session.agent_preset_id if agent_session else None,
            agent_preset_version_id=(
                agent_session.agent_preset_version_id if agent_session else None
            ),
            tool_call_id=provenance.tool_call_id if provenance else None,
        )

    if provenance is not None:
        return _workflow_actor(
            _parse_workflow_id(provenance.wf_id),
            provenance.wf_exec_id,
            on_behalf_of=run_user_id,
        )

    if run_context is not None:
        return _workflow_actor(
            run_context.wf_id, run_context.wf_exec_id, on_behalf_of=run_user_id
        )

    match role:
        case Role(type="service_account", service_account_id=service_account_id):
            return ResolvedActor(
                actor_type=ChangeActorType.SERVICE_ACCOUNT,
                actor_id=service_account_id,
                on_behalf_of_user_id=None,
                channel=ChangeChannel.API,
            )
        case Role(type="user", service_id="tracecat-mcp", user_id=uid):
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
            return _SYSTEM_ACTOR


def _workflow_actor(
    wf_id: WorkflowUUID | None, wf_exec_id: str, *, on_behalf_of: uuid.UUID | None
) -> ResolvedActor:
    return ResolvedActor(
        actor_type=ChangeActorType.WORKFLOW,
        actor_id=uuid.UUID(int=wf_id.int) if wf_id else None,
        on_behalf_of_user_id=on_behalf_of,
        channel=ChangeChannel.WORKFLOW_ACTION,
        wf_id=wf_id.short() if wf_id else None,
        wf_exec_id=wf_exec_id,
    )


def _parse_workflow_id(wf_id: str) -> WorkflowUUID | None:
    """The token's workflow ID, or None if it is not a workflow ID.

    The claim is signed by our own executor, so a bad value is a bug, not an
    attack; recording the change without a workflow ID beats failing it.
    """
    try:
        return WorkflowUUID.new(wf_id)
    except ValueError:
        return None


def _workflow_of_execution(wf_exec_id: str | None) -> WorkflowUUID | None:
    """The workflow of an execution ID (``wf_…/exec_…`` or ``wf_…:exec_…``)."""
    if wf_exec_id is None:
        return None
    try:
        return WorkflowUUID.new(exec_id_to_parts(wf_exec_id)[0])
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class _CachedChangeSet:
    id: uuid.UUID
    owner: SessionTransaction | None
    """The savepoint that inserted the change set; None for the outer transaction."""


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
        sync_session = self.session.sync_session
        cache: dict[tuple[uuid.UUID, bool], _CachedChangeSet] = (
            sync_session.info.setdefault(_CACHE_KEY, {})
        )
        key = (self.workspace_id, system)
        if (cached := cache.get(key)) is not None:
            return cached.id

        if system:
            # Tracecat's own changes credit no request, run or session.
            actor, trigger_chain = _SYSTEM_ACTOR, ()
        else:
            actor, trigger_chain = await self._resolve_request_actor()
        change_set = ChangeSet(
            id=uuid.uuid4(),
            workspace_id=self.workspace_id,
            trigger_chain=list(trigger_chain),
            **dataclasses.asdict(actor),
        )
        self.session.add(change_set)
        cache[key] = _CachedChangeSet(
            id=change_set.id, owner=sync_session.get_nested_transaction()
        )
        return change_set.id

    async def _resolve_request_actor(
        self,
    ) -> tuple[ResolvedActor, tuple[uuid.UUID, ...]]:
        """Resolve the current request's actor and trigger chain."""
        agent_session_id = ctx_agent_session_id.get()
        trigger_chain = await current_trigger_chain(self.session, self.workspace_id)
        actor = resolve_actor(
            self.role,
            provenance=ctx_executor_provenance.get(),
            agent_session_id=agent_session_id,
            agent_session=(
                await self._agent_session_details(agent_session_id)
                if agent_session_id is not None
                else None
            ),
            run_context=ctx_run.get(),
            trigger_chain=trigger_chain,
        )
        return actor, trigger_chain

    async def _agent_session_details(
        self, agent_session_id: uuid.UUID
    ) -> AgentSessionDetails | None:
        """Read what the change set copies from the agent session."""
        row = (
            await self.session.execute(
                select(
                    AgentSession.agent_preset_id,
                    AgentSession.agent_preset_version_id,
                    AgentSession.source_wf_exec_id,
                ).where(
                    AgentSession.workspace_id == self.workspace_id,
                    AgentSession.id == agent_session_id,
                )
            )
        ).one_or_none()
        if row is None:
            return None
        preset_id, preset_version_id, source_wf_exec_id = row
        return AgentSessionDetails(
            agent_preset_id=preset_id,
            agent_preset_version_id=preset_version_id,
            source_wf_exec_id=source_wf_exec_id,
        )


def _clear_after_transaction_end(
    session: Session, transaction: SessionTransaction
) -> None:
    """Start new change sets once the outer transaction ends, however it ends.

    ``after_commit`` is not enough: SQLAlchemy also fires it when a savepoint
    is released, and it does not fire when a session closes without a commit.
    """
    if transaction.parent is None:
        session.info.pop(_CACHE_KEY, None)


def _forget_rolled_back_savepoint(
    session: Session, previous_transaction: SessionTransaction
) -> None:
    """Forget change sets written inside a savepoint that rolled back.

    The outer transaction keeps reusing its own change set. The outer
    transaction's own rollback is handled by ``_clear_after_transaction_end``.
    """
    cache: dict[tuple[uuid.UUID, bool], _CachedChangeSet] | None = session.info.get(
        _CACHE_KEY
    )
    if not cache or previous_transaction.parent is None:
        return
    for key, cached in list(cache.items()):
        if _within(cached.owner, previous_transaction):
            del cache[key]


def _within(
    transaction: SessionTransaction | None, ancestor: SessionTransaction
) -> bool:
    """Whether ``transaction`` is the savepoint ``ancestor`` or nested in it."""
    current = transaction
    while current is not None:
        if current is ancestor:
            return True
        current = current.parent
    return False


# These hooks apply to every Session in the process. The cache lives in
# ``Session.info`` so all services sharing a session reuse one change set, and
# it must be dropped when the transaction that wrote the row ends.
event.listen(Session, "after_transaction_end", _clear_after_transaction_end)
event.listen(Session, "after_soft_rollback", _forget_rolled_back_savepoint)
