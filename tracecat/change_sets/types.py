"""Domain types for change sets."""

from __future__ import annotations

import uuid
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AgentActor:
    """An agent that made changes outside its own tool calls.

    For example, the reply an agent posts when its case comment mention
    finishes. The request has no agent context then, so the caller names it.
    """

    session_id: uuid.UUID
    on_behalf_of_user_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class CurrentChangeSet:
    """The change set of the current transaction, and whether a person made it."""

    id: uuid.UUID
    human: bool
    """A user acting directly: not an agent, and not via a workflow or MCP.

    Only a human's change lines look up the line they supersede, so
    automated writes pay nothing for override tracking.
    """
