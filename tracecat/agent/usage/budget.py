"""Multi-scope, dual-cap run budgets, hard refusal, and agent status text."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import IntEnum
from types import MappingProxyType
from typing import TYPE_CHECKING
from uuid import UUID

from tracecat.agent.common import config as agent_config
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
    AgentModelUnpricedError,
)
from tracecat.agent.llm_routing import (
    get_agent_request_model,
    get_subagent_request_model,
)
from tracecat.agent.usage.pricing import cost_at_catalog_rates
from tracecat.agent.usage.types import BudgetCap, CapUnit, LLMUsage, ModelPrice
from tracecat.logger import logger

if TYPE_CHECKING:
    from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig

# Static, so the cached prompt prefix survives across turns.
RUN_BUDGET_SYSTEM_PROMPT = (
    "After each tool call you get a status line with what remains of your "
    "budget. Fit the work to it: when it is tight, do the most important work "
    "first, and always leave room to write your final answer."
)

SOFT_BUDGET_EXHAUSTED_MESSAGE = (
    "Budget exhausted. Stop calling tools and write your final answer now, "
    "including what you did not get to."
)

DEFAULT_SHARED_BUDGET_REFRESH_SECONDS = 15.0

_HALF_SPENT = Decimal("0.5")
_WRAP_SPENT = Decimal("0.9")
# Wrap up once fewer than this many calls of the latest cost still fit.
_WRAP_CALLS = 2
_UNITS: tuple[CapUnit, ...] = ("usd", "tokens")

type BudgetRefreshCallback = Callable[[], Awaitable[Sequence[BudgetCap]]]


class _BudgetStage(IntEnum):
    """Budget directives already given; each is given once, in order."""

    NONE = 0
    HALF = 1
    WRAP = 2


def _format_usd(amount: Decimal) -> str:
    # Round first so $0.9995 renders as $1.00, not $1.000.
    cents = amount.quantize(Decimal("0.01"))
    if cents >= Decimal("1"):
        return f"${cents:.2f}"
    return f"${amount:.3f}"


def _format_tokens(count: int) -> str:
    return f"{count:,}"


def _format_cap(unit: CapUnit, spent: Decimal, cap: Decimal) -> tuple[str, str]:
    rem = max(cap - spent, Decimal(0))
    if unit == "usd":
        return (
            f"{_format_usd(spent)} of {_format_usd(cap)} used",
            f"{_format_usd(rem)} remaining",
        )
    return (
        f"{_format_tokens(int(spent))} of {_format_tokens(int(cap))} tokens used",
        f"{_format_tokens(int(rem))} remaining",
    )


def _hard_multiplier() -> Decimal:
    return Decimal(1) + Decimal(str(agent_config.TRACECAT__AGENT_BUDGET_GRACE_RATIO))


def check_hard_caps(
    caps: Sequence[BudgetCap],
    *,
    price: ModelPrice | None,
) -> None:
    """Refuse a call when any cap reached hard limit + grace or USD lacks a price.

    Raises:
        AgentModelUnpricedError: A USD cap is active and ``price`` has no catalog rates.
        AgentBudgetExceededError: Any covering cap reached ``cap * (1 + grace)``.
    """
    if not caps:
        return
    if any(row.unit == "usd" for row in caps) and (
        price is None or not price.is_priced
    ):
        raise AgentModelUnpricedError(
            "LLM call blocked: model has no price under an active USD budget."
        )
    multiplier = _hard_multiplier()
    for row in caps:
        if row.spent >= row.cap * multiplier:
            if row.unit == "usd":
                raise AgentBudgetExceededError(
                    "LLM USD budget exhausted; hard spend limit reached."
                )
            raise AgentBudgetExceededError(
                "LLM token budget exhausted; hard token limit reached."
            )


@dataclass(frozen=True, slots=True)
class _CapRow:
    """One active cap anchored to local spend at the last DB read."""

    unit: CapUnit
    cap: Decimal
    baseline: Decimal
    local_mark: Decimal
    credential_id: UUID | None = None


_EMPTY_CREDENTIALS: Mapping[str, UUID | None] = MappingProxyType({})


class RunBudget:
    """Track every model call of one run against all covering budgets.

    Owned by the host-side LLM proxy, which sees every call: root, subagents,
    and runtime side calls. Initialized from durable spend read from Postgres
    at activity/slice start and refreshed periodically so Postgres remains
    authoritative across shared scopes.
    """

    def __init__(
        self,
        caps: Sequence[BudgetCap],
        *,
        root_price: ModelPrice | None,
        prices_by_model: Mapping[str, ModelPrice | None],
        root_model: str,
        credential_by_model: Mapping[str, UUID | None] = _EMPTY_CREDENTIALS,
        refresh: BudgetRefreshCallback | None = None,
    ) -> None:
        self._root_price = root_price
        self._prices_by_model: dict[str, ModelPrice | None] = dict(prices_by_model)
        self._root_model = root_model
        self._credential_by_model: dict[str, UUID | None] = dict(credential_by_model)
        self._refresh = refresh
        self._last_refresh_at = time.monotonic()
        self._refresh_lock = asyncio.Lock()

        # Keyed by credential_id; None tracks run-wide totals across all calls.
        self._local: dict[UUID | None, dict[CapUnit, Decimal]] = {
            None: {u: Decimal(0) for u in _UNITS}
        }
        self._latest: dict[CapUnit, Decimal] = {u: Decimal(0) for u in _UNITS}
        self._caps = self._anchor(caps)
        self._stage = self._initial_stage()

    @property
    def has_caps(self) -> bool:
        """Whether at least one active cap currently covers this run."""
        return bool(self._caps)

    def _local_for(self, credential_id: UUID | None, unit: CapUnit) -> Decimal:
        bucket = self._local.get(credential_id)
        return bucket[unit] if bucket is not None else Decimal(0)

    def _anchor(self, caps: Sequence[BudgetCap]) -> list[_CapRow]:
        return [
            _CapRow(
                unit=cap.unit,
                cap=cap.cap,
                baseline=cap.spent,
                local_mark=self._local_for(cap.credential_id, cap.unit),
                credential_id=cap.credential_id,
            )
            for cap in caps
        ]

    def _caps_for_credential(self, credential_id: UUID | None) -> list[_CapRow]:
        return [
            row
            for row in self._caps
            if row.credential_id is None or row.credential_id == credential_id
        ]

    def _root_caps(self) -> list[_CapRow]:
        return self._caps_for_credential(
            self._credential_by_model.get(self._root_model)
        )

    def _credential_for_model(self, request_model: str | None) -> UUID | None:
        """Return the pinned direct-route credential for ``request_model``, or None.

        Matches ``LLMRoutingPlan.resolve(None)``: requests without a model string
        route to the managed gateway, never to a materialized direct route.
        """
        if request_model is None:
            return None
        return self._credential_by_model.get(request_model)

    def _initial_stage(self) -> _BudgetStage:
        # Pre-advance past HALF when resuming an already-half-spent budget so
        # approval continuations and slice rotations do not repeat the 50% hint.
        if self._max_spent_ratio() >= _HALF_SPENT:
            return _BudgetStage.HALF
        return _BudgetStage.NONE

    def _effective_spent(self, row: _CapRow) -> Decimal:
        return row.baseline + (
            self._local_for(row.credential_id, row.unit) - row.local_mark
        )

    @property
    def is_soft_exhausted(self) -> bool:
        """Whether any active cap covering the root agent has reached 100%."""
        return any(self._effective_spent(row) >= row.cap for row in self._root_caps())

    @property
    def is_hard_exhausted(self) -> bool:
        """Whether any active cap covering the root agent has reached cap * (1 + grace)."""
        multiplier = _hard_multiplier()
        return any(
            self._effective_spent(row) >= row.cap * multiplier
            for row in self._root_caps()
        )

    def _tightest(self, unit: CapUnit) -> _CapRow | None:
        matching = [row for row in self._root_caps() if row.unit == unit]
        if not matching:
            return None
        return min(
            matching,
            key=lambda row: (
                max(row.cap - self._effective_spent(row), Decimal(0)),
                row.cap,
            ),
        )

    def _max_spent_ratio(self) -> Decimal:
        return max(
            (
                self._effective_spent(row) / row.cap
                for row in self._root_caps()
                if row.cap > 0
            ),
            default=Decimal(0),
        )

    async def refresh_if_stale(self) -> None:
        """Re-read durable counters from Postgres if the refresh window elapsed."""
        if self._refresh is None:
            return
        if (
            time.monotonic() - self._last_refresh_at
        ) < DEFAULT_SHARED_BUDGET_REFRESH_SECONDS:
            return
        async with self._refresh_lock:
            if (
                time.monotonic() - self._last_refresh_at
            ) < DEFAULT_SHARED_BUDGET_REFRESH_SECONDS:
                return
            try:
                fresh = await self._refresh()
            except Exception as exc:
                logger.warning(
                    "Failed to refresh shared budget counters; keeping local state",
                    error_type=type(exc).__name__,
                )
                self._last_refresh_at = time.monotonic()
                return
            # DB counters are authoritative on refresh; without per-call commit IDs,
            # a call committed by the gateway just before refresh whose final chunk
            # records locally afterward can double-count for at most one 15s refresh.
            self._caps = self._anchor(fresh)
            self._last_refresh_at = time.monotonic()

    def _price_for_model(self, request_model: str | None) -> ModelPrice | None:
        """Return the price for ``request_model``, falling back to ``root_price`` when unknown.

        Follows ``_credential_for_model`` for ``request_model=None`` (managed
        fallback route): run-wide USD tracking prices it at ``root_price``.
        """
        if request_model is not None and request_model in self._prices_by_model:
            return self._prices_by_model[request_model]
        return self._root_price

    def record(self, request_model: str | None, usage: LLMUsage) -> None:
        """Add one completed call's cost and tokens to run-wide and route credential buckets."""
        price = self._price_for_model(request_model)
        cost = (
            cost_at_catalog_rates(usage, price.rates)
            if price is not None and price.rates is not None
            else None
        ) or Decimal(0)
        tokens = Decimal(usage.total_tokens)
        self._latest["usd"] = cost
        self._latest["tokens"] = tokens
        self._local[None]["usd"] += cost
        self._local[None]["tokens"] += tokens
        cred_id = self._credential_for_model(request_model)
        if cred_id is not None:
            bucket = self._local.setdefault(cred_id, {u: Decimal(0) for u in _UNITS})
            bucket["usd"] += cost
            bucket["tokens"] += tokens

    def check_can_call(self, request_model: str | None) -> None:
        """Refuse a call when recorded spend hit hard cap + grace or USD lacks a price."""
        cred_id = self._credential_for_model(request_model)
        current = [
            BudgetCap(
                unit=row.unit,
                cap=row.cap,
                spent=self._effective_spent(row),
                credential_id=row.credential_id,
            )
            for row in self._caps_for_credential(cred_id)
        ]
        check_hard_caps(current, price=self._price_for_model(request_model))

    def status(self) -> str:
        """Render spend against the tightest active USD and/or token cap."""
        parts = [
            _format_cap(unit, self._effective_spent(row), row.cap)
            for unit in _UNITS
            if (row := self._tightest(unit)) is not None
        ]
        if not parts:
            return ""
        if len(parts) == 1:
            used, rem = parts[0]
            return f"Budget: {used}; {rem}."
        return "Budget: " + "; ".join(f"{used} ({rem})" for used, rem in parts) + "."

    def take_directive(self) -> str | None:
        """Return the directive newly due, if any; each is given once."""
        root_caps = self._root_caps()
        if not root_caps:
            return None
        ratio = self._max_spent_ratio()
        near_end = ratio >= _WRAP_SPENT or any(
            (latest := self._latest[row.unit]) > 0
            and max(row.cap - self._effective_spent(row), Decimal(0))
            < _WRAP_CALLS * latest
            for row in root_caps
        )
        if near_end and self._stage < _BudgetStage.WRAP:
            self._stage = _BudgetStage.WRAP
            return (
                "The budget is nearly spent. Stop starting new work and write "
                "your final answer now, including what you did not get to."
            )
        if ratio >= _HALF_SPENT and self._stage < _BudgetStage.HALF:
            self._stage = _BudgetStage.HALF
            return "Half the budget is spent. Plan the rest of the work to fit what remains."
        return None


@dataclass(frozen=True, slots=True)
class BudgetedAgent:
    """An agent whose model calls a run's budget pays for."""

    name: str
    """Shown when the agent's model has no price."""
    catalog_id: UUID | None


def budgeted_agents(
    root_config: SandboxAgentConfig,
    subagents: Sequence[SandboxSubagentConfig],
    *,
    root_model: str | None = None,
) -> tuple[str, dict[str, BudgetedAgent]]:
    """Build ``(root_model, model -> BudgetedAgent)`` for executor and Pi runs."""
    resolved_root = root_model or get_agent_request_model(root_config)
    agents = {
        resolved_root: BudgetedAgent(
            root_config.model_name,
            root_config.catalog_id,
        ),
        **{
            get_subagent_request_model(subagent): BudgetedAgent(
                f"{subagent.alias} ({subagent.config.model_name})",
                subagent.config.catalog_id,
            )
            for subagent in subagents
        },
    }
    return resolved_root, agents


def _unpriced_message(agents: Sequence[BudgetedAgent]) -> str:
    # The usage ledger prices by catalog row only, so unlinked models stay unpriced.
    unlinked = [agent.name for agent in agents if agent.catalog_id is None]
    no_rates = [agent.name for agent in agents if agent.catalog_id is not None]
    reasons = []
    if no_rates:
        reasons.append(f"these models have no price: {', '.join(no_rates)}")
    if unlinked:
        reasons.append(
            "these models have no price because they have no catalog model: "
            + ", ".join(unlinked)
        )
    return (
        f"This run has a USD budget, but {'; '.join(reasons)}. "
        "Pick a priced catalog model or use a token budget."
    )


def build_run_budget(
    caps: Sequence[BudgetCap],
    *,
    root_model: str,
    agents: Mapping[str, BudgetedAgent],
    prices: Mapping[UUID, ModelPrice],
    credential_by_model: Mapping[str, UUID | None] = _EMPTY_CREDENTIALS,
    refresh: BudgetRefreshCallback | None = None,
    allow_empty: bool = False,
) -> RunBudget | None:
    """Build a ``RunBudget`` from active caps, failing closed on unpriced USD caps.

    Token-only budgets allow unpriced models. When any USD cap covers an agent
    (run-wide or matching that agent's bound credential), that agent must have a
    known catalog price. When ``allow_empty`` is true (direct passthrough routes),
    returns an empty watcher budget so a budget created mid-run gates the next
    direct call after refresh.

    Raises:
        AgentModelUnpricedError: An agent's model has no price under a covering USD cap.
    """
    if not caps and not allow_empty:
        return None
    creds: dict[str, UUID | None] = {
        model: credential_by_model.get(model) for model in agents
    }
    by_model: dict[str, ModelPrice | None] = {
        model: (
            price
            if agent.catalog_id
            and (price := prices.get(agent.catalog_id)) is not None
            and price.is_priced
            else None
        )
        for model, agent in agents.items()
    }
    unpriced = [
        agent
        for model, agent in agents.items()
        if by_model[model] is None
        and any(
            cap.unit == "usd"
            and (cap.credential_id is None or cap.credential_id == creds[model])
            for cap in caps
        )
    ]
    if unpriced:
        raise AgentModelUnpricedError(_unpriced_message(unpriced))
    return RunBudget(
        caps,
        root_price=by_model.get(root_model),
        prices_by_model=by_model,
        root_model=root_model,
        credential_by_model=creds,
        refresh=refresh,
    )
