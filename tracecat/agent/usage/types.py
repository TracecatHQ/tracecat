"""Domain types for LLM usage and cost accounting."""

import uuid
from dataclasses import dataclass
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from tracecat.agent.gateway_providers import reports_billed_cost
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


@dataclass(frozen=True, slots=True)
class LLMUsageAttribution:
    """Agent session, and its tenant, that LLM call usage is recorded against."""

    session_id: uuid.UUID
    workspace_id: WorkspaceID
    organization_id: OrganizationID


class TokenRates(BaseModel):
    """USD per token for each usage kind, cache fallbacks already applied."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_cost_per_token: float = Field(ge=0)
    output_cost_per_token: float = Field(ge=0)
    cache_read_input_token_cost: float = Field(ge=0)
    cache_creation_input_token_cost: float = Field(ge=0)

    def cost_of(self, usage: LLMUsage) -> Decimal:
        """Price one call's tokens."""
        return (
            usage.input_tokens * Decimal(str(self.input_cost_per_token))
            + usage.output_tokens * Decimal(str(self.output_cost_per_token))
            + usage.cache_read_tokens * Decimal(str(self.cache_read_input_token_cost))
            + usage.cache_write_tokens
            * Decimal(str(self.cache_creation_input_token_cost))
        )


def billed_cost(usage: LLMUsage, model_provider: str) -> Decimal | None:
    """Return the call's reported cost when its provider reports its bill."""
    return usage.reported_cost_usd if reports_billed_cost(model_provider) else None


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """How one model's calls are priced."""

    model_provider: str
    rates: TokenRates | None

    @property
    def is_priced(self) -> bool:
        """Whether calls can be priced at all."""
        return self.rates is not None or reports_billed_cost(self.model_provider)

    def cost_of(self, usage: LLMUsage) -> Decimal | None:
        """Price one call: its reported bill, else its tokens at the rates."""
        if (cost := billed_cost(usage, self.model_provider)) is not None:
            return cost
        return self.rates.cost_of(usage) if self.rates is not None else None
