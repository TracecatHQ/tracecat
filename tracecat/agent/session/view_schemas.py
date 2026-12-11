"""API models for views of the agent sessions list."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from tracecat.agent.session.types import AgentSessionEntity, AgentSessionStatusGroup
from tracecat.views.schemas import RelativeTimeFilter, ViewRead

type AgentSessionViewOrder = Literal["updated_at", "created_at"]


class AgentSessionViewQuery(BaseModel):
    """The filters a session view applies to `/agent/sessions/search`."""

    model_config = ConfigDict(extra="forbid")

    search: str | None = Field(default=None, max_length=200)
    status: list[AgentSessionStatusGroup] | None = Field(default=None)
    entity_type: AgentSessionEntity | None = Field(default=None)
    created_by: UUID | Literal["me"] | None = Field(
        default=None,
        description="A user ID, or `me` for whoever opens the view.",
    )
    agent_preset_id: UUID | None = Field(default=None)
    updated: RelativeTimeFilter | None = Field(default=None)
    created: RelativeTimeFilter | None = Field(default=None)


type AgentSessionViewRead = ViewRead[AgentSessionViewQuery, AgentSessionViewOrder]
