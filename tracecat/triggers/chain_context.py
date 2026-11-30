"""Read the trigger chain of whatever is making the current change.

A service that writes a trigger event (a table row write, a case update) calls
``current_trigger_chain`` to learn which triggers led to the change, so the
event can carry that chain onward. See ``tracecat.triggers.chain``.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.contexts import ctx_agent_session_id, ctx_run, ctx_trigger_chain
from tracecat.db.models import AgentSession


async def current_trigger_chain(
    session: AsyncSession, workspace_id: uuid.UUID | None
) -> tuple[uuid.UUID, ...]:
    """The trigger chain of the current request or run, oldest first.

    Looked up in this order, first match wins:

    1. An API call from a workflow action: the chain claim of its verified
       executor token.
    2. An agent's tool call: the chain stored on its verified agent session.
       This costs one primary-key read, only when called. Agent sessions
       created by a person (chat, forks, API, MCP, channels) have an empty
       chain: a person's action starts no chain.
    3. Code running inside a workflow run (the workflow worker or the
       executor): the run context's chain.

    Anything else, such as a person's API call, has an empty chain.

    Args:
        session: Database session used for the agent session lookup.
        workspace_id: The caller's workspace (``role.workspace_id``). The
            session lookup is limited to it explicitly, since row-level
            security may be off or bypassed; a session in another workspace,
            or no workspace, reads as an empty chain.
    """
    if chain := ctx_trigger_chain.get():
        return chain
    if (agent_session_id := ctx_agent_session_id.get()) is not None:
        if workspace_id is None:
            return ()
        stored = await session.scalar(
            select(AgentSession.trigger_chain).where(
                AgentSession.id == agent_session_id,
                AgentSession.workspace_id == workspace_id,
            )
        )
        return tuple(stored or ())
    if (run_context := ctx_run.get()) is not None:
        return tuple(run_context.trigger_chain)
    return ()
