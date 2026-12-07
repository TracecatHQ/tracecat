"""Price one run's model calls against its budget and tell the agent what is left."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import IntEnum
from uuid import UUID

from tracecat.agent.common.exceptions import AgentModelUnpricedError
from tracecat.agent.usage.types import LLMUsage, ModelPrice

# Static, so the cached prompt prefix survives across turns.
RUN_BUDGET_SYSTEM_PROMPT = (
    "After each tool call you get a status line with what remains of your "
    "budget. Fit the work to it: when it is tight, do the most important work "
    "first, and always leave room to write your final answer."
)

_HALF_SPENT = Decimal("0.5")
_WRAP_SPENT = Decimal("0.9")
# Wrap up once fewer than this many calls of the latest cost still fit.
_WRAP_CALLS = 2


class _BudgetStage(IntEnum):
    """Budget directives already given; each is given once, in order."""

    NONE = 0
    HALF = 1
    WRAP = 2


def _format_usd(amount: Decimal) -> str:
    # Round first so $0.9995 renders as $1.00, not $1.000.
    rounded = amount.quantize(Decimal("0.001"))
    return f"${rounded:,.3f}" if rounded < 1 else f"${amount:,.2f}"


class RunBudget:
    """Price every model call of one run against its budget.

    Owned by the LLM proxy, which sees every call: root, subagents, and the
    runtime's own side calls. Text is shared across runtimes and must reach the
    agent as harness context, never inside a tool result.
    """

    def __init__(
        self,
        budget_usd: Decimal,
        *,
        root_price: ModelPrice,
        prices_by_model: Mapping[str, ModelPrice],
    ) -> None:
        self._budget = budget_usd
        self._root_price = root_price
        self._prices_by_model = dict(prices_by_model)
        self._spent = Decimal(0)
        self._latest_cost = Decimal(0)
        self._stage = _BudgetStage.NONE

    @property
    def spent_usd(self) -> Decimal:
        """Spend so far in this run."""
        return self._spent

    def record(self, request_model: str | None, usage: LLMUsage) -> None:
        """Add one completed call's cost at its model's price.

        Runtime side calls name no agent's model and are priced as the root.
        """
        price = self._prices_by_model.get(request_model or "", self._root_price)
        # A reporting provider that omits the bill falls back to the root's rates.
        if (cost := price.cost_of(usage)) is None:
            cost = self._root_price.cost_of(usage)
        self._latest_cost = cost or Decimal(0)
        self._spent += self._latest_cost

    def status(self) -> str:
        """Render spend against the budget."""
        return (
            f"Budget: {_format_usd(self._spent)} of {_format_usd(self._budget)} "
            f"used; {_format_usd(self._remaining())} remaining."
        )

    def take_directive(self) -> str | None:
        """Return the directive newly due, if any; each is given once."""
        spent, remaining = self._spent, self._remaining()
        near_end = (
            spent >= _WRAP_SPENT * self._budget
            or remaining < _WRAP_CALLS * self._latest_cost
        )
        if near_end and self._stage < _BudgetStage.WRAP:
            self._stage = _BudgetStage.WRAP
            return (
                "The budget is nearly spent. Stop starting new work and write "
                "your final answer now, including what you did not get to."
            )
        if spent >= _HALF_SPENT * self._budget and self._stage < _BudgetStage.HALF:
            self._stage = _BudgetStage.HALF
            return "Half the budget is spent. Plan the rest of the work to fit what remains."
        return None

    def _remaining(self) -> Decimal:
        return max(self._budget - self._spent, Decimal(0))


@dataclass(frozen=True, slots=True)
class BudgetedAgent:
    """An agent whose model calls a run's budget pays for."""

    name: str
    """Shown when the agent's model has no price."""
    catalog_id: UUID | None


def build_run_budget(
    budget_usd: Decimal,
    *,
    root_model: str,
    agents: Mapping[str, BudgetedAgent],
    prices: Mapping[UUID, ModelPrice],
) -> RunBudget:
    """Price each agent at its own model's catalog price.

    A budget is enforced only if every agent can be priced, so the run fails
    closed otherwise.

    Args:
        budget_usd: What the run may spend.
        root_model: The request model of the root agent, a key of ``agents``.
        agents: Every agent in the run, keyed by the model its requests name.
        prices: Catalog prices by catalog ID.

    Raises:
        AgentModelUnpricedError: An agent's model has no price.
    """
    by_model = {
        model: price
        for model, agent in agents.items()
        if agent.catalog_id
        and (price := prices.get(agent.catalog_id)) is not None
        and price.is_priced
    }
    if unpriced := [
        agent.name for model, agent in agents.items() if model not in by_model
    ]:
        raise AgentModelUnpricedError(
            "This run has a budget, but these models have no price: "
            + ", ".join(unpriced)
        )
    return RunBudget(
        budget_usd, root_price=by_model[root_model], prices_by_model=by_model
    )
