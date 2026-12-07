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
