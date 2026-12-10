"""Domain types for LLM usage and cost accounting."""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import TypedDict

from tracecat.identifiers import OrganizationID, WorkspaceID


@dataclass(frozen=True, slots=True)
class LLMUsage:
    """Tokens and any response-reported cost of one LLM call.

    ``input_tokens`` excludes cache reads and writes, so the four counts are
    disjoint and each is billed at its own rate. ``reported_cost_usd`` is
    trusted only for providers that report their billed amount.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reported_cost_usd: Decimal | None = None

    @property
    def is_empty(self) -> bool:
        """Whether the call reported neither tokens nor a cost."""
        return self == LLMUsage()


@dataclass(frozen=True, slots=True)
class LLMUsageAttribution:
    """Agent session, and its tenant, that LLM call usage is recorded against.

    The optional fields say who and what made the call; each writer fills
    them from its own context and leaves what it cannot know as None.
    """

    session_id: uuid.UUID
    workspace_id: WorkspaceID
    organization_id: OrganizationID
    run_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    agent_preset_id: uuid.UUID | None = None
    agent_preset_version_id: uuid.UUID | None = None
    entity_type: str | None = None
    entity_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class AgentPresetVersionRef:
    """A preset and the version of it an agent runs."""

    preset_id: uuid.UUID
    preset_version_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class LLMCallTarget:
    """The model one LLM call went to.

    ``subagent_preset`` names a subagent's preset; the call is then recorded
    against it instead of the attribution's preset.
    """

    model_provider: str
    model_name: str
    catalog_id: uuid.UUID | None = None
    subagent_preset: AgentPresetVersionRef | None = None


class LLMUsageRoute(TypedDict):
    """Route-dependent fields of an LLM call's usage, stashed for its success log."""

    provider: str
    catalog_id: str | None
    model_name: str
    subagent_preset_id: str | None
    subagent_preset_version_id: str | None
