"""API schemas for agent peer groups."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from tracecat.agent.peers.constants import (
    DEFAULT_PEER_MAX_HOPS,
    DEFAULT_PEER_MAX_TURNS,
    PEER_MAX_HOPS_LIMIT,
    PEER_MAX_TURNS_LIMIT,
)
from tracecat.core.schemas import Schema


class AgentPeerGroupCreate(BaseModel):
    """A new peer group and its loop budgets."""

    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2_000)
    max_hops: int = Field(
        default=DEFAULT_PEER_MAX_HOPS,
        ge=1,
        le=PEER_MAX_HOPS_LIMIT,
        description=(
            "Most peer-to-peer hops one message chain may take in the budget window."
        ),
    )
    max_turns: int = Field(
        default=DEFAULT_PEER_MAX_TURNS,
        ge=1,
        le=PEER_MAX_TURNS_LIMIT,
        description="Most peer messages the group may deliver in the budget window.",
    )


class AgentPeerGroupRead(Schema):
    """A peer group."""

    id: uuid.UUID
    name: str
    description: str | None
    max_hops: int
    max_turns: int
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class AgentPeerGroupMemberCreate(BaseModel):
    """A root agent session to add to a peer group."""

    session_id: uuid.UUID


class AgentPeerGroupMemberRead(Schema):
    """A session in a peer group."""

    group_id: uuid.UUID
    session_id: uuid.UUID
    title: str
    created_at: datetime
