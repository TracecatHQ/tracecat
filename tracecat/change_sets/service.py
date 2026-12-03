"""Change sets: one receipt per transaction that records who made its changes.

Every change line (today a case event) carries the ID of a change set. The
change set names its actor, always a user, an agent, a service account or
Tracecat itself, and how the actor made the change (directly, via a workflow
or via an MCP client). It also records the person an agent acted for and the
run, session or triggers that led to it.
"""

from __future__ import annotations

import uuid
import weakref
from collections.abc import Iterable

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.orm import SessionTransaction

from tracecat.agent.session.types import is_session_owner
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.contexts import (
    ExecutorProvenance,
    ctx_agent_session_id,
    ctx_executor_provenance,
    ctx_run,
)
from tracecat.db.models import (
    AgentPreset,
    AgentSession,
    ChangeSet,
    ServiceAccount,
    Workflow,
)
from tracecat.dsl.schemas import RunContext
from tracecat.service import BaseWorkspaceService
from tracecat.triggers.chain_context import current_trigger_chain

_CACHE_KEY = "tracecat.change_sets"
"""``Session.info`` key: change set IDs per open transaction or savepoint."""

type _Cache = weakref.WeakKeyDictionary[
    SessionTransaction, dict[tuple[uuid.UUID, bool], uuid.UUID]
]


def _resolve_actor(
    role: Role | None,
    *,
    provenance: ExecutorProvenance | None,
    agent_session_id: uuid.UUID | None,
    agent_session: AgentSession | None,
    run_context: RunContext | None,
) -> ChangeSet:
    """Build the actor fields of a change set from a request's verified identity.

    The actor is always a user, an agent, a service account or Tracecat
    itself. An agent tool call is the agent, acting for the run's user. A
    workflow action is whoever the run acts as (its user, the service account
    that started it, or Tracecat for a run with neither), via the workflow.
    An external MCP client is an agent with no Tracecat session, via MCP.
    """
    if agent_session_id is not None:
        return ChangeSet(
            actor_type=ChangeActorType.AGENT,
            actor_id=agent_session_id,
            on_behalf_of_user_id=role.user_id if role else None,
            # The tool call's own run is made up per call; record the run
            # that started the session instead.
            wf_exec_id=agent_session.source_wf_exec_id if agent_session else None,
            agent_session_id=agent_session_id,
            agent_preset_id=agent_session.agent_preset_id if agent_session else None,
            agent_preset_version_id=(
                agent_session.agent_preset_version_id if agent_session else None
            ),
            tool_call_id=provenance.tool_call_id if provenance else None,
        )
    if provenance is not None:
        change_set = _run_principal(
            role.user_id if role else None, provenance.service_account_id
        )
        change_set.via = ChangeVia.WORKFLOW
        change_set.wf_id = _uuid_or_none(provenance.wf_id)
        change_set.wf_exec_id = provenance.wf_exec_id
        return change_set
    if run_context is not None:
        change_set = _run_principal(
            role.user_id if role else None,
            role.service_account_id if role else None,
        )
        change_set.via = ChangeVia.WORKFLOW
        change_set.wf_id = _uuid_or_none(str(run_context.wf_id))
        change_set.wf_exec_id = run_context.wf_exec_id
        return change_set
    match role:
        case Role(type="service_account", service_account_id=service_account_id):
            return ChangeSet(
                actor_type=ChangeActorType.SERVICE_ACCOUNT, actor_id=service_account_id
            )
        case Role(type="user", service_id="tracecat-mcp", user_id=user_id):
            return ChangeSet(
                actor_type=ChangeActorType.AGENT,
                on_behalf_of_user_id=user_id,
                via=ChangeVia.MCP,
            )
        case Role(type="user", user_id=user_id) if user_id is not None:
            return ChangeSet(actor_type=ChangeActorType.USER, actor_id=user_id)
        case _:
            return ChangeSet(actor_type=ChangeActorType.SYSTEM)


def _run_principal(
    user_id: uuid.UUID | None, service_account_id: uuid.UUID | None
) -> ChangeSet:
    """The actor a workflow run acts as: its service account, its user, or Tracecat."""
    if service_account_id is not None:
        return ChangeSet(
            actor_type=ChangeActorType.SERVICE_ACCOUNT, actor_id=service_account_id
        )
    if user_id is not None:
        return ChangeSet(actor_type=ChangeActorType.USER, actor_id=user_id)
    return ChangeSet(actor_type=ChangeActorType.SYSTEM)


def _uuid_or_none(value: str) -> uuid.UUID | None:
    """The workflow ID claim as a UUID; None if a test or old token sent junk."""
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


class ChangeSetService(BaseWorkspaceService):
    """Write and reuse the change set of the current transaction."""

    service_name = "change_sets"

    async def current_id(self, *, system: bool = False) -> uuid.UUID:
        """Return the change set ID for the current transaction, writing it if needed.

        The row goes out with the caller's next flush, so it commits or rolls
        back with the lines that use it. It is cached on the transaction or
        savepoint that wrote it and reused there and in savepoints inside it,
        so a rolled-back savepoint's change set is never reused.

        Args:
            system: Use a separate change set for changes the caller marks as
                Tracecat's own, so they are not credited to the request's actor.
        """
        sync_session = self.session.sync_session
        cache: _Cache = sync_session.info.setdefault(
            _CACHE_KEY, weakref.WeakKeyDictionary()
        )
        key = (self.workspace_id, system)
        if sync_session.get_transaction() is None:
            # Begin now (no I/O) so the change set is cached on the transaction
            # the caller's flush would otherwise start lazily.
            sync_session.begin()
        current = (
            sync_session.get_nested_transaction() or sync_session.get_transaction()
        )
        transaction = current
        while transaction is not None:
            if (cached := cache.get(transaction, {}).get(key)) is not None:
                return cached
            transaction = transaction.parent

        if system:
            change_set = ChangeSet(actor_type=ChangeActorType.SYSTEM)
            trigger_chain: tuple[uuid.UUID, ...] = ()
        else:
            change_set = await self._resolve_request_actor()
            trigger_chain = await current_trigger_chain(self.session, self.workspace_id)
        change_set.id = uuid.uuid4()
        change_set.workspace_id = self.workspace_id
        change_set.trigger_chain = list(trigger_chain)
        self.session.add(change_set)
        if current is not None:
            cache.setdefault(current, {})[key] = change_set.id
        return change_set.id

    async def _resolve_request_actor(self) -> ChangeSet:
        agent_session_id = ctx_agent_session_id.get()
        agent_session = (
            await self.session.scalar(
                select(AgentSession).where(
                    AgentSession.workspace_id == self.workspace_id,
                    AgentSession.id == agent_session_id,
                )
            )
            if agent_session_id is not None
            else None
        )
        return _resolve_actor(
            self.role,
            provenance=ctx_executor_provenance.get(),
            agent_session_id=agent_session_id,
            agent_session=agent_session,
            run_context=ctx_run.get(),
        )

    async def display_names(
        self, change_sets: Iterable[ChangeSet]
    ) -> dict[uuid.UUID, str]:
        """Current names of the agents, service accounts and workflows the viewer may see, by ID.

        Read when events are listed, not stored: the agent's preset name (or
        its session title, for the session's owner), the service account
        name, and the title of the workflow a change was made via. Each needs
        the scope that reads that resource (``agent:read``, service account
        read or ``workflow:read``), so a viewer with only ``case:read`` gets
        no names. A renamed one shows its new name; a deleted one has no entry.
        """
        ids: dict[ChangeActorType, set[uuid.UUID]] = {}
        workflow_ids: set[uuid.UUID] = set()
        for change_set in change_sets:
            if change_set.actor_id is not None:
                ids.setdefault(change_set.actor_type, set()).add(change_set.actor_id)
            if change_set.wf_id is not None:
                workflow_ids.add(change_set.wf_id)

        names: dict[uuid.UUID, str] = {}
        agent_ids = ids.get(ChangeActorType.AGENT)
        if agent_ids and self._can_read("agent:read"):
            rows = await self.session.execute(
                select(
                    AgentSession.id,
                    AgentPreset.name,
                    AgentSession.title,
                    AgentSession.created_by,
                )
                .outerjoin(AgentPreset, AgentPreset.id == AgentSession.agent_preset_id)
                .where(
                    AgentSession.workspace_id == self.workspace_id,
                    AgentSession.id.in_(agent_ids),
                )
            )
            for session_id, preset, title, created_by in rows.tuples():
                # Session titles are private to the session's owner.
                if name := preset or (
                    title if is_session_owner(self.role, created_by) else None
                ):
                    names[session_id] = name
        if workflow_ids and self._can_read("workflow:read"):
            rows = await self.session.execute(
                select(Workflow.id, Workflow.title).where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.id.in_(workflow_ids),
                )
            )
            names.update(dict(rows.tuples().all()))
        # Workspace and organization service accounts need their own read
        # scope, matching the service accounts API.
        readable_accounts: list[ColumnElement[bool]] = []
        if self._can_read("workspace:service_account:read"):
            readable_accounts.append(ServiceAccount.workspace_id == self.workspace_id)
        if self._can_read("org:service_account:read"):
            readable_accounts.append(
                and_(
                    ServiceAccount.organization_id == self.role.organization_id,
                    ServiceAccount.workspace_id.is_(None),
                )
            )
        account_ids = ids.get(ChangeActorType.SERVICE_ACCOUNT)
        if account_ids and readable_accounts:
            rows = await self.session.execute(
                select(ServiceAccount.id, ServiceAccount.name).where(
                    ServiceAccount.id.in_(account_ids), or_(*readable_accounts)
                )
            )
            names.update(dict(rows.tuples().all()))
        return names

    def _can_read(self, *scopes: str) -> bool:
        """Whether the viewer holds any of these scopes."""
        granted = self.role.scopes
        return granted is not None and any(has_scope(granted, s) for s in scopes)
