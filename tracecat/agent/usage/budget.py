"""Multi-scope, dual-cap run budgets, clamping, reservations, and agent status text."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import IntEnum
from typing import Any
from uuid import UUID

from tracecat.agent.common.config import TRACECAT__AGENT_BUDGET_GRACE_RATIO
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
    AgentModelUnpricedError,
)
from tracecat.agent.usage.enums import AgentBudgetPeriod, AgentBudgetScope
from tracecat.agent.usage.types import LLMUsage, ModelPrice, ResolvedScopeBudget
from tracecat.logger import logger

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
_DEFAULT_REQUEST_MAX_TOKENS = 4096
# Anthropic rejects enabled thinking with a budget below 1024 tokens.
_MIN_THINKING_BUDGET_TOKENS = 1024
# Conservative character-to-token ratio for fast pre-call input estimation.
_CHARS_PER_TOKEN_ESTIMATE = 4

type BudgetRefreshCallback = Callable[[], Awaitable[Sequence[ResolvedScopeBudget]]]


class _BudgetStage(IntEnum):
    """Budget directives already given; each is given once, in order."""

    NONE = 0
    HALF = 1
    WRAP = 2


def _format_usd(amount: Decimal) -> str:
    # Round first so $0.9995 renders as $1.00, not $1.000.
    rounded = amount.quantize(Decimal("0.001"))
    return f"${rounded:,.3f}" if rounded < 1 else f"${amount:,.2f}"


def _format_tokens(count: int) -> str:
    return f"{count:,}"


type _ScopeKey = tuple[AgentBudgetScope, UUID, AgentBudgetPeriod, date | None]


def _scope_key(scope: ResolvedScopeBudget) -> _ScopeKey:
    return (scope.scope_type, scope.scope_id, scope.period, scope.period_start)


@dataclass(slots=True)
class _ScopeState:
    scope: ResolvedScopeBudget
    baseline_usd: Decimal
    baseline_tokens: int
    baseline_local_usd_mark: Decimal = Decimal(0)
    baseline_local_tokens_mark: int = 0


@dataclass(slots=True)
class BudgetReservation:
    """In-flight budget reservation for one LLM request; release in a finally block."""

    clamped_data: dict[str, Any]
    reserved_usd: Decimal
    reserved_tokens: int
    _release_fn: Callable[[Decimal, int], None]
    _released: bool = False

    def release(self) -> None:
        """Release the reservation exactly once."""
        if self._released:
            return
        self._released = True
        self._release_fn(self.reserved_usd, self.reserved_tokens)


def _output_limit_field(route_path: str, data: Mapping[str, Any]) -> str:
    if route_path == "/v1/responses":
        return "max_output_tokens"
    if route_path in {"/v1/chat/completions", "/v1/completions"}:
        if "max_completion_tokens" in data:
            return "max_completion_tokens"
        return "max_tokens"
    return "max_tokens"


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _estimate_input_tokens(body_bytes: int) -> int:
    return max(body_bytes // _CHARS_PER_TOKEN_ESTIMATE, 1)


def _clamp_thinking(data: dict[str, Any], *, max_tokens: int) -> dict[str, Any]:
    """Clamp Anthropic thinking.budget_tokens so it fits strictly under max_tokens."""
    thinking = data.get("thinking")
    if not isinstance(thinking, dict):
        return data
    budget_tokens = _positive_int(thinking.get("budget_tokens"))
    if budget_tokens is None:
        return data
    # Leave room for the final assistant answer text after thinking.
    reserve_for_answer = max(1, min(512, max_tokens // 4))
    max_thinking = max_tokens - reserve_for_answer
    if budget_tokens <= max_thinking:
        return data
    updated = dict(data)
    if max_thinking < _MIN_THINKING_BUDGET_TOKENS:
        updated.pop("thinking", None)
    else:
        updated["thinking"] = {**thinking, "budget_tokens": max_thinking}
    return updated


class RunBudget:
    """Track every model call of one run against all covering budgets.

    Owned by the host-side LLM proxy, which sees every call: root, subagents,
    and runtime side calls. Initialized from durable spend read from Postgres
    at activity/slice start and refreshed periodically for shared scopes.
    """

    def __init__(
        self,
        scopes: Sequence[ResolvedScopeBudget],
        *,
        root_price: ModelPrice | None,
        prices_by_model: Mapping[str, ModelPrice],
        grace_ratio: Decimal | None = None,
        refresh: BudgetRefreshCallback | None = None,
        refresh_interval_seconds: float = DEFAULT_SHARED_BUDGET_REFRESH_SECONDS,
    ) -> None:
        if not scopes:
            raise ValueError("RunBudget requires at least one active scope")
        self._scopes: dict[_ScopeKey, _ScopeState] = {
            _scope_key(scope): _ScopeState(
                scope=scope,
                baseline_usd=scope.spent_usd,
                baseline_tokens=scope.spent_tokens,
            )
            for scope in scopes
        }
        self._root_price = root_price
        self._prices_by_model = dict(prices_by_model)
        self._grace_ratio = (
            Decimal(str(TRACECAT__AGENT_BUDGET_GRACE_RATIO))
            if grace_ratio is None
            else grace_ratio
        )
        self._refresh = refresh
        self._refresh_interval_seconds = refresh_interval_seconds
        self._last_refresh_at = time.monotonic()
        self._refresh_lock = asyncio.Lock()

        self._local_spent_usd = Decimal(0)
        self._local_spent_tokens = 0
        self._reserved_usd = Decimal(0)
        self._reserved_tokens = 0
        self._latest_cost = Decimal(0)
        self._latest_tokens = 0
        self._stage = self._initial_stage()

    @classmethod
    def for_single_usd_cap(
        cls,
        budget_usd: Decimal,
        *,
        root_price: ModelPrice,
        prices_by_model: Mapping[str, ModelPrice],
        initial_spent_usd: Decimal = Decimal(0),
        grace_ratio: Decimal | None = None,
    ) -> RunBudget:
        """Convenience constructor for a single session USD cap."""
        scope = ResolvedScopeBudget(
            scope_type=AgentBudgetScope.SESSION,
            scope_id=UUID(int=0),
            period=AgentBudgetPeriod.CUMULATIVE,
            cap_usd=budget_usd,
            cap_tokens=None,
            spent_usd=initial_spent_usd,
            spent_tokens=0,
        )
        return cls(
            [scope],
            root_price=root_price,
            prices_by_model=prices_by_model,
            grace_ratio=grace_ratio,
        )

    def _initial_stage(self) -> _BudgetStage:
        # Pre-advance past HALF when resuming an already-half-spent budget so
        # approval continuations and slice rotations do not repeat the 50% hint.
        if self._max_spent_ratio() >= _HALF_SPENT:
            return _BudgetStage.HALF
        return _BudgetStage.NONE

    @property
    def has_usd_cap(self) -> bool:
        """Whether any active covering scope enforces a USD cap."""
        return any(s.scope.cap_usd is not None for s in self._scopes.values())

    @property
    def has_token_cap(self) -> bool:
        """Whether any active covering scope enforces a token cap."""
        return any(s.scope.cap_tokens is not None for s in self._scopes.values())

    @property
    def spent_usd(self) -> Decimal:
        """Effective USD spend on the tightest USD-capped scope (or local spend)."""
        tightest = self._tightest_usd_scope()
        if tightest is None:
            return self._local_spent_usd
        return self._recorded_usd(tightest)

    @property
    def spent_tokens(self) -> int:
        """Effective token spend on the tightest token-capped scope (or local spend)."""
        tightest = self._tightest_token_scope()
        if tightest is None:
            return self._local_spent_tokens
        return self._recorded_tokens(tightest)

    @property
    def local_spent_usd(self) -> Decimal:
        """USD spend recorded locally inside this proxy since start."""
        return self._local_spent_usd

    @property
    def local_spent_tokens(self) -> int:
        """Tokens recorded locally inside this proxy since start."""
        return self._local_spent_tokens

    @property
    def is_soft_exhausted(self) -> bool:
        """Whether any active covering scope has reached 100% of its cap."""
        for state in self._scopes.values():
            if (
                state.scope.cap_usd is not None
                and self._recorded_usd(state) >= state.scope.cap_usd
            ):
                return True
            if (
                state.scope.cap_tokens is not None
                and self._recorded_tokens(state) >= state.scope.cap_tokens
            ):
                return True
        return False

    @property
    def is_hard_exhausted(self) -> bool:
        """Whether any active covering scope has reached cap * (1 + grace)."""
        for state in self._scopes.values():
            if state.scope.cap_usd is not None:
                hard_cap = state.scope.cap_usd * (Decimal(1) + self._grace_ratio)
                if self._recorded_usd(state) + self._reserved_usd >= hard_cap:
                    return True
            if state.scope.cap_tokens is not None:
                hard_tokens = int(
                    Decimal(state.scope.cap_tokens) * (Decimal(1) + self._grace_ratio)
                )
                if self._recorded_tokens(state) + self._reserved_tokens >= hard_tokens:
                    return True
        return False

    def _recorded_usd(self, state: _ScopeState) -> Decimal:
        return state.baseline_usd + (
            self._local_spent_usd - state.baseline_local_usd_mark
        )

    def _recorded_tokens(self, state: _ScopeState) -> int:
        return state.baseline_tokens + (
            self._local_spent_tokens - state.baseline_local_tokens_mark
        )

    def _tightest_usd_scope(self) -> _ScopeState | None:
        usd_scopes = [
            state for state in self._scopes.values() if state.scope.cap_usd is not None
        ]
        if not usd_scopes:
            return None
        return min(
            usd_scopes,
            key=lambda s: (
                max(
                    (s.scope.cap_usd or Decimal(0)) - self._recorded_usd(s), Decimal(0)
                ),
                s.scope.cap_usd or Decimal(0),
            ),
        )

    def _tightest_token_scope(self) -> _ScopeState | None:
        token_scopes = [
            state
            for state in self._scopes.values()
            if state.scope.cap_tokens is not None
        ]
        if not token_scopes:
            return None
        return min(
            token_scopes,
            key=lambda s: (
                max((s.scope.cap_tokens or 0) - self._recorded_tokens(s), 0),
                s.scope.cap_tokens or 0,
            ),
        )

    def _max_spent_ratio(self) -> Decimal:
        ratios: list[Decimal] = []
        for state in self._scopes.values():
            if state.scope.cap_usd is not None and state.scope.cap_usd > 0:
                ratios.append(self._recorded_usd(state) / state.scope.cap_usd)
            if state.scope.cap_tokens is not None and state.scope.cap_tokens > 0:
                ratios.append(
                    Decimal(self._recorded_tokens(state))
                    / Decimal(state.scope.cap_tokens)
                )
        return max(ratios, default=Decimal(0))

    async def refresh_if_stale(self) -> None:
        """Re-read durable counters from Postgres if the refresh window elapsed."""
        if self._refresh is None:
            return
        if (time.monotonic() - self._last_refresh_at) < self._refresh_interval_seconds:
            return
        async with self._refresh_lock:
            if (
                time.monotonic() - self._last_refresh_at
            ) < self._refresh_interval_seconds:
                return
            local_usd_before = self._local_spent_usd
            local_tokens_before = self._local_spent_tokens
            try:
                fresh = await self._refresh()
            except Exception as exc:
                logger.warning(
                    "Failed to refresh shared budget counters; keeping local state",
                    error_type=type(exc).__name__,
                )
                self._last_refresh_at = time.monotonic()
                return
            self._apply_refresh(
                fresh,
                local_usd_before=local_usd_before,
                local_tokens_before=local_tokens_before,
            )
            self._last_refresh_at = time.monotonic()

    def _apply_refresh(
        self,
        fresh: Sequence[ResolvedScopeBudget],
        *,
        local_usd_before: Decimal,
        local_tokens_before: int,
    ) -> None:
        updated: dict[_ScopeKey, _ScopeState] = {}
        for scope in fresh:
            key = _scope_key(scope)
            if (existing := self._scopes.get(key)) is not None:
                local_eff_usd = existing.baseline_usd + (
                    local_usd_before - existing.baseline_local_usd_mark
                )
                local_eff_tokens = existing.baseline_tokens + (
                    local_tokens_before - existing.baseline_local_tokens_mark
                )
                updated[key] = _ScopeState(
                    scope=scope,
                    baseline_usd=max(scope.spent_usd, local_eff_usd),
                    baseline_tokens=max(scope.spent_tokens, local_eff_tokens),
                    baseline_local_usd_mark=local_usd_before,
                    baseline_local_tokens_mark=local_tokens_before,
                )
            else:
                updated[key] = _ScopeState(
                    scope=scope,
                    baseline_usd=scope.spent_usd,
                    baseline_tokens=scope.spent_tokens,
                    baseline_local_usd_mark=local_usd_before,
                    baseline_local_tokens_mark=local_tokens_before,
                )
        self._scopes = updated

    def _price_for_model(self, request_model: str | None) -> ModelPrice | None:
        if request_model and (price := self._prices_by_model.get(request_model)):
            return price
        return self._root_price

    def record(self, request_model: str | None, usage: LLMUsage) -> None:
        """Add one completed call's cost and tokens."""
        price = self._price_for_model(request_model)
        cost: Decimal | None = None
        if price is not None:
            cost = price.cost_of(usage)
        if cost is None and self._root_price is not None:
            cost = self._root_price.cost_of(usage)
        self._latest_cost = cost or Decimal(0)
        self._local_spent_usd += self._latest_cost
        tokens = usage.total_tokens
        self._latest_tokens = tokens
        self._local_spent_tokens += tokens

    def _release_reservation(self, usd: Decimal, tokens: int) -> None:
        self._reserved_usd = max(self._reserved_usd - usd, Decimal(0))
        self._reserved_tokens = max(self._reserved_tokens - tokens, 0)

    def reserve_request(
        self,
        *,
        request_model: str | None,
        route_path: str,
        data: dict[str, Any] | None,
        body_bytes: int,
    ) -> BudgetReservation:
        """Enforce hard cap + grace, clamp output/thinking tokens, and reserve cost.

        Called once per client inference request, outside any retry loop.

        Raises:
            AgentBudgetExceededError: The call exceeds hard cap + grace or uses an
                unpriced model under an active USD budget.
        """
        if not self._scopes:
            return BudgetReservation(
                clamped_data=data if data is not None else {},
                reserved_usd=Decimal(0),
                reserved_tokens=0,
                _release_fn=self._release_reservation,
            )
        if self.is_hard_exhausted:
            raise AgentBudgetExceededError(
                "LLM budget exhausted; hard spend limit reached."
            )

        hard_remaining_usd: Decimal | None = None
        hard_remaining_tokens: int | None = None
        for state in self._scopes.values():
            if state.scope.cap_usd is not None:
                hard_cap = state.scope.cap_usd * (Decimal(1) + self._grace_ratio)
                rem = hard_cap - self._recorded_usd(state) - self._reserved_usd
                hard_remaining_usd = (
                    rem if hard_remaining_usd is None else min(hard_remaining_usd, rem)
                )
            if state.scope.cap_tokens is not None:
                hard_cap_tokens = int(
                    Decimal(state.scope.cap_tokens) * (Decimal(1) + self._grace_ratio)
                )
                rem_tok = (
                    hard_cap_tokens
                    - self._recorded_tokens(state)
                    - self._reserved_tokens
                )
                hard_remaining_tokens = (
                    rem_tok
                    if hard_remaining_tokens is None
                    else min(hard_remaining_tokens, rem_tok)
                )

        if hard_remaining_usd is not None and hard_remaining_usd <= 0:
            raise AgentBudgetExceededError(
                "LLM USD budget exhausted; hard spend limit reached."
            )
        if hard_remaining_tokens is not None and hard_remaining_tokens <= 0:
            raise AgentBudgetExceededError(
                "LLM token budget exhausted; hard token limit reached."
            )

        est_input_tokens = _estimate_input_tokens(body_bytes)
        affordable_outputs: list[int] = []
        reserved_usd = Decimal(0)
        rates = None

        if hard_remaining_usd is not None:
            price = self._price_for_model(request_model)
            if price is None or price.rates is None:
                raise AgentBudgetExceededError(
                    "LLM call blocked: model has no price under an active USD budget."
                )
            rates = price.rates
            input_rate = Decimal(str(rates.input_cost_per_token))
            cache_read_rate = Decimal(str(rates.cache_read_input_token_cost))
            output_rate = Decimal(str(rates.output_cost_per_token))

            est_input_cost = est_input_tokens * input_rate
            output_budget_usd = hard_remaining_usd - est_input_cost
            if output_budget_usd <= 0:
                # Cached prompts pay the cache-read rate; allow if cache-read fits.
                min_input_cost = est_input_tokens * min(input_rate, cache_read_rate)
                output_budget_usd = hard_remaining_usd - min_input_cost
                if output_budget_usd <= 0:
                    raise AgentBudgetExceededError(
                        "LLM USD budget exhausted; request input exceeds remaining limit."
                    )
                est_input_cost = min_input_cost
            if output_rate > 0:
                usd_max_output = int(output_budget_usd / output_rate)
                if usd_max_output < 1:
                    raise AgentBudgetExceededError(
                        "LLM USD budget exhausted; insufficient headroom for output."
                    )
                affordable_outputs.append(usd_max_output)

        if hard_remaining_tokens is not None:
            token_max_output = hard_remaining_tokens - est_input_tokens
            if token_max_output < 1:
                raise AgentBudgetExceededError(
                    "LLM token budget exhausted; request exceeds remaining tokens."
                )
            affordable_outputs.append(token_max_output)

        clamped_data = data if data is not None else {}
        requested_max: int | None = None
        limit_field = _output_limit_field(route_path, clamped_data)
        if data is not None:
            requested_max = _positive_int(data.get(limit_field))

        effective_max_output = (
            requested_max if requested_max is not None else _DEFAULT_REQUEST_MAX_TOKENS
        )
        if affordable_outputs:
            max_affordable = min(affordable_outputs)
            clamped = max_affordable < effective_max_output
            if clamped:
                effective_max_output = max_affordable
            if data is not None and (clamped or requested_max is None):
                clamped_data = {**data, limit_field: effective_max_output}
                clamped_data = _clamp_thinking(
                    clamped_data, max_tokens=effective_max_output
                )

        if hard_remaining_usd is not None and rates is not None:
            input_rate = Decimal(str(rates.input_cost_per_token))
            cache_read_rate = Decimal(str(rates.cache_read_input_token_cost))
            output_rate = Decimal(str(rates.output_cost_per_token))
            base_input_cost = min(
                est_input_tokens * input_rate,
                hard_remaining_usd,
            )
            if base_input_cost >= hard_remaining_usd:
                base_input_cost = est_input_tokens * min(input_rate, cache_read_rate)
            reserved_usd = min(
                hard_remaining_usd,
                base_input_cost + effective_max_output * output_rate,
            )
        reserved_tokens = (
            min(hard_remaining_tokens, est_input_tokens + effective_max_output)
            if hard_remaining_tokens is not None
            else 0
        )

        self._reserved_usd += reserved_usd
        self._reserved_tokens += reserved_tokens
        return BudgetReservation(
            clamped_data=clamped_data,
            reserved_usd=reserved_usd,
            reserved_tokens=reserved_tokens,
            _release_fn=self._release_reservation,
        )

    def status(self) -> str:
        """Render spend against the tightest active USD and/or token budget."""
        usd_scope = self._tightest_usd_scope()
        token_scope = self._tightest_token_scope()
        if usd_scope is None and token_scope is None:
            return ""

        if usd_scope is not None and token_scope is None:
            cap = usd_scope.scope.cap_usd or Decimal(0)
            spent = self._recorded_usd(usd_scope)
            rem = max(cap - spent, Decimal(0))
            return (
                f"Budget: {_format_usd(spent)} of {_format_usd(cap)} "
                f"used; {_format_usd(rem)} remaining."
            )

        if token_scope is not None and usd_scope is None:
            cap_tok = token_scope.scope.cap_tokens or 0
            spent_tok = self._recorded_tokens(token_scope)
            rem_tok = max(cap_tok - spent_tok, 0)
            return (
                f"Budget: {_format_tokens(spent_tok)} of {_format_tokens(cap_tok)} "
                f"tokens used; {_format_tokens(rem_tok)} remaining."
            )

        if usd_scope is None or token_scope is None:
            return ""
        cap_u = usd_scope.scope.cap_usd or Decimal(0)
        spent_u = self._recorded_usd(usd_scope)
        rem_u = max(cap_u - spent_u, Decimal(0))
        cap_t = token_scope.scope.cap_tokens or 0
        spent_t = self._recorded_tokens(token_scope)
        rem_t = max(cap_t - spent_t, 0)
        return (
            f"Budget: {_format_usd(spent_u)} of {_format_usd(cap_u)} used "
            f"({_format_usd(rem_u)} remaining); "
            f"{_format_tokens(spent_t)} of {_format_tokens(cap_t)} tokens used "
            f"({_format_tokens(rem_t)} remaining)."
        )

    def take_directive(self) -> str | None:
        """Return the directive newly due, if any; each is given once."""
        if not self._scopes:
            return None
        ratio = self._max_spent_ratio()
        near_end = ratio >= _WRAP_SPENT
        if not near_end and (usd_scope := self._tightest_usd_scope()) is not None:
            rem_u = max(
                (usd_scope.scope.cap_usd or Decimal(0)) - self._recorded_usd(usd_scope),
                Decimal(0),
            )
            near_end = self._latest_cost > 0 and rem_u < _WRAP_CALLS * self._latest_cost
        if not near_end and (tok_scope := self._tightest_token_scope()) is not None:
            rem_t = max(
                (tok_scope.scope.cap_tokens or 0) - self._recorded_tokens(tok_scope),
                0,
            )
            near_end = (
                self._latest_tokens > 0 and rem_t < _WRAP_CALLS * self._latest_tokens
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


def build_run_budget(
    scopes: Sequence[ResolvedScopeBudget],
    *,
    root_model: str,
    agents: Mapping[str, BudgetedAgent],
    prices: Mapping[UUID, ModelPrice],
    grace_ratio: Decimal | None = None,
    refresh: BudgetRefreshCallback | None = None,
) -> RunBudget | None:
    """Build a ``RunBudget`` from active scopes, failing closed on unpriced USD caps.

    Token-only budgets allow unpriced models. When any scope sets ``cap_usd``,
    every agent in the run must have a known catalog price.

    Raises:
        AgentModelUnpricedError: An agent's model has no price under a USD cap.
    """
    if not scopes:
        return None
    has_usd_cap = any(scope.cap_usd is not None for scope in scopes)
    by_model = {
        model: price
        for model, agent in agents.items()
        if agent.catalog_id
        and (price := prices.get(agent.catalog_id)) is not None
        and price.is_priced
    }
    if has_usd_cap:
        if unpriced := [
            agent.name for model, agent in agents.items() if model not in by_model
        ]:
            raise AgentModelUnpricedError(
                "This run has a budget, but these models have no price: "
                + ", ".join(unpriced)
            )
    return RunBudget(
        scopes,
        root_price=by_model.get(root_model),
        prices_by_model=by_model,
        grace_ratio=grace_ratio,
        refresh=refresh,
    )
