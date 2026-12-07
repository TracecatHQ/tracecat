"""Change sets: one receipt per transaction that records who made its changes.

Every change line (a case event, a table row change or a table schema event)
carries the ID of a change set. The change set names its actor, always a
user, an agent, a service account or Tracecat itself, and how the actor made
the change (directly, via a workflow or via an MCP client). It also records
the person an agent acted for and the run, session or triggers that led to it.
"""

from __future__ import annotations

import uuid
import weakref
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import SessionTransaction, load_only
from sqlalchemy.orm.util import AliasedClass

from tracecat.agent.session.types import is_session_owner
from tracecat.auth.schemas import UserRead
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.change_sets.schemas import ChangeSetRead
from tracecat.change_sets.types import AgentActor, CurrentChangeSet
from tracecat.contexts import (
    ExecutorProvenance,
    ctx_agent_session_id,
    ctx_executor_provenance,
    ctx_run,
    ctx_trigger_chain,
)
from tracecat.db.models import (
    AgentPreset,
    AgentSession,
    ChangeSet,
    ServiceAccount,
    User,
    Workflow,
)
from tracecat.service import BaseWorkspaceService
from tracecat.tables.common import coerce_to_utc_datetime
from tracecat.triggers.chain_context import current_trigger_chain

_CACHE_KEY = "tracecat.change_sets"
"""``Session.info`` key: change sets per open transaction or savepoint."""

type _CacheKey = tuple[uuid.UUID, bool, uuid.UUID | None, uuid.UUID | None]
"""Workspace, system flag, and named agent session and the person it acted for."""

type _Cache = weakref.WeakKeyDictionary[
    SessionTransaction, dict[_CacheKey, CurrentChangeSet]
]


def _resolve_actor(
    role: Role | None,
    *,
    provenance: ExecutorProvenance | None,
    agent_session_id: uuid.UUID | None,
    agent_session: AgentSession | None,
) -> ChangeSet:
    """Build the actor fields of a change set from a request's verified identity.

    The actor is always a user, an agent, a service account or Tracecat
    itself. An agent tool call is the agent, acting for the run's user. A
    workflow action is whoever the run acts as (the service account that
    started it, its user, or Tracecat for a run with neither), via the
    workflow. An external MCP client is an agent with no Tracecat session,
    via MCP.
    """
    if agent_session_id is not None:
        return ChangeSet(
            actor_type=ChangeActorType.AGENT,
            actor_id=agent_session_id,
            on_behalf_of_user_id=role.user_id if role else None,
            # The tool call's own run is made up per call; record the run
            # that started the session instead.
            wf_exec_id=agent_session.source_wf_exec_id if agent_session else None,
            agent_preset_id=agent_session.agent_preset_id if agent_session else None,
            agent_preset_version_id=(
                agent_session.agent_preset_version_id if agent_session else None
            ),
            tool_call_id=provenance.tool_call_id if provenance else None,
        )
    if provenance is not None:
        if provenance.service_account_id is not None:
            actor_type, actor_id = (
                ChangeActorType.SERVICE_ACCOUNT,
                provenance.service_account_id,
            )
        elif role is not None and role.user_id is not None:
            actor_type, actor_id = ChangeActorType.USER, role.user_id
        else:
            actor_type, actor_id = ChangeActorType.SYSTEM, None
        return ChangeSet(
            actor_type=actor_type,
            actor_id=actor_id,
            via=ChangeVia.WORKFLOW,
            wf_id=_uuid_or_none(provenance.wf_id),
            wf_exec_id=provenance.wf_exec_id,
        )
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


def _uuid_or_none(value: str) -> uuid.UUID | None:
    """The workflow ID claim as a UUID; None if a test or old token sent junk."""
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


# Overrides sort change sets three ways:
#
# - direct person (``is_direct_human``): a user, not via a workflow or MCP.
#   Only these lines look up the line they supersede.
# - automated (``is_automated``): an agent (MCP clients included), or anyone
#   via a workflow. A direct person's line that supersedes one is an override.
# - neither: a service account or Tracecat itself acting directly. Their
#   lines neither override nor can be overridden.


def is_automated(
    change_set: type[ChangeSet] | AliasedClass[ChangeSet],
) -> ColumnElement[bool]:
    """Whether a change set is one a person can override: an agent's, or via a workflow.

    Agents include external MCP clients. A workflow counts whoever it ran as.

    Args:
        change_set: ``ChangeSet`` or an alias of it.
    """
    return or_(
        change_set.actor_type == ChangeActorType.AGENT,
        change_set.via == ChangeVia.WORKFLOW,
    )


def is_direct_human(change_set: ChangeSet) -> bool:
    """Whether a person made the change set directly: a user, not via a workflow or MCP."""
    return change_set.actor_type == ChangeActorType.USER and change_set.via is None


async def as_of(session: AsyncSession, at: datetime | None) -> datetime:
    """The moment to rebuild at: ``at`` (UTC if it has no zone), or now.

    Now is read from the database's clock, which stamps every change line,
    so a change committed just before is always included.
    """
    if at is None:
        now = await session.scalar(select(func.clock_timestamp()))
        assert isinstance(now, datetime)
        return now
    return coerce_to_utc_datetime(at)


def _read_change_set(
    change_set: ChangeSet, names: dict[uuid.UUID, str]
) -> ChangeSetRead:
    """A change set as the API returns it, with the names the viewer may see."""
    actor = ChangeSetRead.model_validate(change_set)
    # Only agents, service accounts and workflows have names here.
    if change_set.actor_id is not None:
        actor.actor_name = names.get(change_set.actor_id)
    if change_set.wf_id is not None:
        actor.wf_title = names.get(change_set.wf_id)
    return actor


def _actor_user_ids(actor: ChangeSetRead) -> set[uuid.UUID]:
    """The people an actor names: the user who acted, and whom an agent acted for."""
    user_ids: set[uuid.UUID] = set()
    if actor.actor_type == ChangeActorType.USER and actor.actor_id is not None:
        user_ids.add(actor.actor_id)
    if actor.on_behalf_of_user_id is not None:
        user_ids.add(actor.on_behalf_of_user_id)
    return user_ids


def with_change_set[T](
    model: type[T],
) -> Callable[[tuple[object, ...]], tuple[T, ChangeSet | None]]:
    """A ``paginate`` row factory for ``select(model, ChangeSet)`` rows.

    The change set is null when the line has none, or it was not found.
    """

    def row(values: tuple[object, ...]) -> tuple[T, ChangeSet | None]:
        match values:
            case (item, ChangeSet() | None as change_set) if isinstance(item, model):
                return item, change_set
            case _:
                raise TypeError(f"Expected a {model.__name__} and its change set")

    return row


class ChangeSetService(BaseWorkspaceService):
    """Write and reuse the change set of the current transaction."""

    service_name = "change_sets"

    async def current_id(
        self, *, system: bool = False, agent: AgentActor | None = None
    ) -> uuid.UUID:
        """Return the change set ID for the current transaction, writing it if needed.

        See ``current``.
        """
        return (await self.current(system=system, agent=agent)).id

    async def current(
        self, *, system: bool = False, agent: AgentActor | None = None
    ) -> CurrentChangeSet:
        """Return the change set for the current transaction, writing it if needed.

        The row goes out with the caller's next flush, so it commits or rolls
        back with the lines that use it. It is cached on the transaction or
        savepoint that wrote it and reused there and in savepoints inside it,
        so a rolled-back savepoint's change set is never reused.

        Args:
            system: Use a separate change set for changes the caller marks as
                Tracecat's own, so they are not credited to the request's actor.
            agent: Credit the changes to this agent instead of the request's
                actor, for an agent's work that runs outside its tool calls.
                Takes precedence over ``system``.
        """
        sync_session = self.session.sync_session
        cache: _Cache = sync_session.info.setdefault(
            _CACHE_KEY, weakref.WeakKeyDictionary()
        )
        # A named agent takes precedence over ``system``, so ``system`` is
        # left out of its key.
        key: _CacheKey = (
            (self.workspace_id, False, agent.session_id, agent.on_behalf_of_user_id)
            if agent is not None
            else (self.workspace_id, system, None, None)
        )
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

        if agent is not None:
            change_set = await self._resolve_agent(agent)
        elif system:
            change_set = ChangeSet(actor_type=ChangeActorType.SYSTEM, trigger_chain=[])
        else:
            change_set = await self._resolve_request_actor()
        change_set.id = uuid.uuid4()
        change_set.workspace_id = self.workspace_id
        self.session.add(change_set)
        result = CurrentChangeSet(id=change_set.id, human=is_direct_human(change_set))
        if current is not None:
            cache.setdefault(current, {})[key] = result
        return result

    async def _resolve_agent(self, agent: AgentActor) -> ChangeSet:
        agent_session = await self.session.scalar(
            select(AgentSession)
            .where(
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.id == agent.session_id,
            )
            .options(
                load_only(
                    AgentSession.agent_preset_id,
                    AgentSession.agent_preset_version_id,
                    AgentSession.source_wf_exec_id,
                    AgentSession.trigger_chain,
                )
            )
        )
        change_set = _resolve_actor(
            None,
            provenance=None,
            agent_session_id=agent.session_id,
            agent_session=agent_session,
        )
        change_set.on_behalf_of_user_id = agent.on_behalf_of_user_id
        change_set.trigger_chain = list(
            agent_session.trigger_chain or [] if agent_session is not None else []
        )
        return change_set

    async def _resolve_request_actor(self) -> ChangeSet:
        """The request's actor, with the trigger chain that led to the change."""
        agent_session_id = ctx_agent_session_id.get()
        agent_session = (
            await self.session.scalar(
                select(AgentSession)
                .where(
                    AgentSession.workspace_id == self.workspace_id,
                    AgentSession.id == agent_session_id,
                )
                .options(
                    load_only(
                        AgentSession.agent_preset_id,
                        AgentSession.agent_preset_version_id,
                        AgentSession.source_wf_exec_id,
                        AgentSession.trigger_chain,
                    )
                )
            )
            if agent_session_id is not None
            else None
        )
        provenance = ctx_executor_provenance.get()
        if provenance is None and (run := ctx_run.get()) is not None:
            # Inside a worker or executor process, the run itself vouches.
            provenance = ExecutorProvenance(
                wf_id=str(run.wf_id),
                wf_exec_id=run.wf_exec_id,
                service_account_id=self.role.service_account_id,
                tool_call_id=None,
            )
        change_set = _resolve_actor(
            self.role,
            provenance=provenance,
            agent_session_id=agent_session_id,
            agent_session=agent_session,
        )
        # The agent session is already loaded, so read its chain from it
        # rather than looking the session up again.
        change_set.trigger_chain = list(
            ctx_trigger_chain.get()
            or (
                agent_session.trigger_chain or []
                if agent_session is not None
                else await current_trigger_chain(self.session, self.workspace_id)
            )
        )
        return change_set

    async def named_actors(
        self, change_sets: Sequence[ChangeSet]
    ) -> dict[uuid.UUID, ChangeSetRead]:
        """Each change set as the API returns it, by ID, with the names the viewer may see.

        Each history API (case events, table rows, table schemas) returns its
        lines' actors this way, with ``users_named`` for the people they name.
        """
        names = await self._display_names(change_sets)
        return {
            change_set.id: _read_change_set(change_set, names)
            for change_set in change_sets
        }

    async def named_actors_by_id(
        self, ids: Iterable[uuid.UUID]
    ) -> dict[uuid.UUID, ChangeSetRead]:
        """``named_actors`` for change sets given by ID, read in one query.

        IDs of change sets outside the workspace are left out.
        """
        return await self.named_actors(await self.by_id(ids))

    async def by_id(self, ids: Iterable[uuid.UUID]) -> Sequence[ChangeSet]:
        """The workspace's change sets with these IDs, in one query.

        IDs of change sets outside the workspace are left out.
        """
        unique_ids = set(ids)
        if not unique_ids:
            return []
        change_sets = await self.session.scalars(
            select(ChangeSet).where(
                ChangeSet.workspace_id == self.workspace_id,
                ChangeSet.id.in_(unique_ids),
            )
        )
        return change_sets.all()

    async def users_named(
        self, actors: Iterable[ChangeSetRead], extra_ids: Iterable[uuid.UUID] = ()
    ) -> list[UserRead]:
        """The users some actors name, in one query; unknown IDs are left out.

        An actor names the user who acted, and the person an agent acted for.
        Any viewer of a history sees the people it names, as on the case feed.

        Args:
            actors: The actors a history returns.
            extra_ids: Other users the history names, such as assignees.
        """
        ids = set(extra_ids)
        for actor in actors:
            ids |= _actor_user_ids(actor)
        if not ids:
            return []
        # Same query as auth.users.search_users, which can't be imported here
        # without a cycle (auth.users -> organization -> cases.service).
        users = await self.session.scalars(
            select(User).where(User.__table__.c.id.in_(ids))
        )
        return [UserRead.model_validate(user, from_attributes=True) for user in users]

    async def _display_names(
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

    def _can_read(self, scope: str) -> bool:
        """Whether the viewer holds this scope."""
        granted = self.role.scopes
        return granted is not None and has_scope(granted, scope)
