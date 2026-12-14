"""Who made a change: the actor rules shared by change sets and notifications."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from tracecat.auth.types import Role
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.contexts import (
    ExecutorProvenance,
    ctx_agent_session_id,
    ctx_executor_provenance,
    ctx_run,
)


@dataclass(frozen=True, slots=True)
class ActorIdentity:
    """The actor of a request, and how it acted."""

    type: ChangeActorType
    id: uuid.UUID | None = None
    via: ChangeVia | None = None
    on_behalf_of_user_id: uuid.UUID | None = None


def current_provenance(role: Role | None) -> ExecutorProvenance | None:
    """The verified workflow run behind the current request, if any.

    An executor token sets it; inside a worker or executor process the run
    itself vouches.
    """
    if (provenance := ctx_executor_provenance.get()) is not None:
        return provenance
    if (run := ctx_run.get()) is None:
        return None
    return ExecutorProvenance(
        wf_id=str(run.wf_id),
        wf_exec_id=run.wf_exec_id,
        service_account_id=role.service_account_id if role else None,
        tool_call_id=None,
    )


def resolve_actor_identity(
    role: Role | None,
    *,
    provenance: ExecutorProvenance | None,
    agent_session_id: uuid.UUID | None,
) -> ActorIdentity:
    """Resolve the actor from a request's verified identity.

    The actor is always a user, an agent, a service account or Tracecat
    itself. An agent tool call is the agent, acting for the run's user. A
    workflow action is whoever the run acts as (the service account that
    started it, its user, or Tracecat for a run with neither), via the
    workflow. An external MCP client is an agent with no Tracecat session,
    via MCP.
    """
    if agent_session_id is not None:
        return ActorIdentity(
            type=ChangeActorType.AGENT,
            id=agent_session_id,
            on_behalf_of_user_id=role.user_id if role else None,
        )
    if provenance is not None:
        if provenance.service_account_id is not None:
            return ActorIdentity(
                type=ChangeActorType.SERVICE_ACCOUNT,
                id=provenance.service_account_id,
                via=ChangeVia.WORKFLOW,
            )
        if role is not None and role.user_id is not None:
            return ActorIdentity(
                type=ChangeActorType.USER, id=role.user_id, via=ChangeVia.WORKFLOW
            )
        return ActorIdentity(type=ChangeActorType.SYSTEM, via=ChangeVia.WORKFLOW)
    match role:
        case Role(type="service_account", service_account_id=service_account_id):
            return ActorIdentity(
                type=ChangeActorType.SERVICE_ACCOUNT, id=service_account_id
            )
        case Role(type="user", service_id="tracecat-mcp", user_id=user_id):
            return ActorIdentity(
                type=ChangeActorType.AGENT,
                via=ChangeVia.MCP,
                on_behalf_of_user_id=user_id,
            )
        case Role(type="user", user_id=user_id) if user_id is not None:
            return ActorIdentity(type=ChangeActorType.USER, id=user_id)
        case _:
            return ActorIdentity(type=ChangeActorType.SYSTEM)


def current_actor_identity(role: Role | None) -> ActorIdentity:
    """Resolve the actor of the current request from its context."""
    return resolve_actor_identity(
        role,
        provenance=current_provenance(role),
        agent_session_id=ctx_agent_session_id.get(),
    )
