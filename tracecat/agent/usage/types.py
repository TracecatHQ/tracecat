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
    def total_input_tokens(self) -> int:
        """Uncached input plus cache reads and writes: the prompt's full length."""
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def is_empty(self) -> bool:
        """Whether the call reported neither tokens nor a cost."""
        return self == LLMUsage()


@dataclass(frozen=True, slots=True)
class LLMUsageAttribution:
    """Agent session, and its tenant, that LLM call usage is recorded against."""

    session_id: uuid.UUID
    workspace_id: WorkspaceID
    organization_id: OrganizationID


class LLMUsageRoute(TypedDict):
    """Route-dependent fields of an LLM call's usage, stashed for its success log."""

    provider: str
    catalog_id: str | None
