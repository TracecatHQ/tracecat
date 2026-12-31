"""Hard agent budgets: one reservation per LLM call, settled by the usage rollup.

The rollup deletes a call's holds in the transaction that counts its ledger
row; a call without usage releases them; a crashed caller's holds lapse.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import random
import time
import uuid
from collections.abc import Mapping
from dataclasses import asdict
from decimal import Decimal
from enum import StrEnum
from typing import Any

import sqlalchemy as sa
from aiocache import Cache
from sqlalchemy.exc import SQLAlchemyError
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from tracecat import config
from tracecat.agent.catalog.model_lookup import load_selected_model_facts
from tracecat.agent.catalog.types import CatalogModelFacts, ModelSelection
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
    AgentBudgetUnavailableError,
)
from tracecat.agent.usage.pricing import cost_at_catalog_rates
from tracecat.agent.usage.service import _is_transient_usage_write_error
from tracecat.agent.usage.types import BudgetCall, BudgetEstimate, LLMUsage
from tracecat.db.engine import get_async_engine
from tracecat.identifiers import OrganizationID
from tracecat.logger import logger

# The Pi runtime treats "out of budget" as final, so it never retries a refusal.
BUDGET_EXCEEDED_MESSAGE = (
    "LLM call refused: this agent is out of budget for the current period. "
    "Raise the budget or wait for the next period."
)
BUDGET_UNAVAILABLE_MESSAGE = (
    "LLM call blocked: budgets could not be checked; retry shortly"
)

RESERVATION_TTL_SECONDS = 120
# Three missed extensions still leave the hold in place.
_EXTEND_EVERY_SECONDS = 30.0
# The longest call the gateway's infrastructure allows, then the hold lapses.
_MAX_HOLD_SECONDS = max(3600, config.TRACECAT__AGENT_SANDBOX_TIMEOUT + 60)
_FULL_WAIT_SECONDS = 30.0
_POLL_SECONDS = (0.25, 1.0)
_DB_ATTEMPTS = 3
# Within this window a DB outage admits calls of a tenant last seen with no budget.
_EMPTY_MEMORY_SECONDS = 60
_BYTES_PER_TOKEN = 4
_UNKNOWN_MAX_OUTPUT_TOKENS = 32_000
_MAX_OUTPUT_KEYS = (
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "maxOutputTokens",
    "maxTokens",
    "num_predict",
    "maxTokenCount",
    "max_gen_len",
)
# Each endpoint's own output limit, the only key that may lower a call's hold.
_ENDPOINT_OUTPUT_LIMIT_KEYS = {
    "/v1/chat/completions": ("max_tokens", "max_completion_tokens"),
    "/v1/completions": ("max_tokens",),
    "/v1/responses": ("max_output_tokens",),
    "/v1/messages": ("max_tokens",),
}
# Keeps summed holds inside Postgres bigint; providers cap far below this.
_MAX_REQUEST_INT = 2**31 - 1
# The provider bills every generated completion; best_of is at least n.
_COMPLETION_COUNT_KEYS = ("best_of", "n", "candidate_count", "candidateCount")
# Pool exhaustion raises sqlalchemy's TimeoutError, which is no DBAPIError.
_DB_ERRORS = (SQLAlchemyError, OSError)

# The tenant context and the call share one autocommit statement, so locks
# are released at its end with no network wait under them.
_TENANT = """
FROM (
    SELECT set_config('app.current_org_id', :tenant_org, true),
           set_config('app.current_workspace_id', :tenant_workspace, true),
           set_config('app.rls_bypass', 'off', true)
) AS tenant
"""
_RESERVE_SQL = sa.text(
    "SELECT public.reserve_agent_budget(:organization_id, :workspace_id,"
    " :session_id, :root_session_id, :root_preset_id, :credential_id, :call_id,"
    " :created_at, :usd, :tokens, :ttl)" + _TENANT
)
_EXTEND_SQL = sa.text(
    "SELECT public.extend_agent_budget_reservation(:organization_id, :call_id, :ttl)"
    + _TENANT
)
_RELEASE_SQL = sa.text(
    "SELECT public.release_agent_budget_reservations("
    "CAST(:organization_id AS uuid), ARRAY[CAST(:call_id AS uuid)])" + _TENANT
)

_model_facts_cache: Any = Cache(
    Cache.MEMORY, ttl=config.TRACECAT__LLM_GATEWAY_CREDENTIAL_CACHE_TTL_SECONDS
)
# Tenants the DB said had no enabled budget, keyed by ``BudgetCall.tenant_key``.
_confirmed_empty: Any = Cache(Cache.MEMORY, ttl=_EMPTY_MEMORY_SECONDS)
_keepers: set[asyncio.Task[None]] = set()


class _Verdict(StrEnum):
    EMPTY = "empty"
    NONE = "none"
    OK = "ok"
    WAIT = "wait"
    REFUSE = "refuse"


def _request_numbers(
    data: Mapping[str, Any] | None,
    keys: tuple[str, ...],
    *,
    numeric_strings: bool = False,
) -> list[float]:
    """The numbers a request body sets under ``keys``; other values count as unset."""
    numbers: list[float] = []
    for key in keys:
        value = (data or {}).get(key)
        if numeric_strings and isinstance(value, str):
            with contextlib.suppress(ValueError):
                value = float(value)
        if isinstance(value, int | float) and not isinstance(value, bool):
            numbers.append(value)
    return numbers


def _is_bounded(value: float) -> bool:
    return value > 0 and (isinstance(value, int) or math.isfinite(value))


def estimate_llm_call(
    facts: CatalogModelFacts,
    *,
    priced: bool,
    input_bytes: int,
    request: Mapping[str, Any] | None,
    endpoint: str,
) -> BudgetEstimate:
    """Estimate a call at the ledger's catalog rates; unpriced calls cost nothing."""
    input_tokens = math.ceil(input_bytes / _BYTES_PER_TOKEN)
    if facts.max_input_tokens is not None:
        input_tokens = min(input_tokens, facts.max_input_tokens)
    fallback = facts.max_output_tokens or _UNKNOWN_MAX_OUTPUT_TOKENS
    # Other endpoints' keys may only raise the hold; an unbounded one (Ollama's -1)
    # lifts it to the model's maximum.
    own = _request_numbers(request, _ENDPOINT_OUTPUT_LIMIT_KEYS.get(endpoint, ()))
    limit = max(own) if own and all(map(_is_bounded, own)) else fallback
    for value in _request_numbers(request, _MAX_OUTPUT_KEYS):
        limit = max(limit, value if _is_bounded(value) else fallback)
    counts = filter(
        _is_bounded,
        _request_numbers(request, _COMPLETION_COUNT_KEYS, numeric_strings=True),
    )
    # A legacy completion generates for each prompt in a batch; token IDs are one prompt.
    prompt = (request or {}).get("prompt")
    batch = (
        len(prompt)
        if endpoint == "/v1/completions"
        and isinstance(prompt, list)
        and not all(isinstance(token, int) for token in prompt)
        else 1
    )
    output_tokens = min(
        math.ceil(limit) * math.ceil(max(counts, default=1)) * batch,
        _MAX_REQUEST_INT,
    )
    rates = facts.price_rates if priced else None
    # Each token may bill at its dearest rate: a cache read or write, or reasoning.
    worst_cases = [
        LLMUsage(
            input_tokens=input_tokens if split == "input" else 0,
            cache_read_tokens=input_tokens if split == "cache_read" else 0,
            cache_write_tokens=input_tokens if split == "cache_write" else 0,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning,
        )
        for split in ("input", "cache_read", "cache_write")
        for reasoning in (0, output_tokens)
    ]
    costs = (
        [cost_at_catalog_rates(usage, rates) for usage in worst_cases] if rates else []
    )
    usd = max((cost for cost in costs if cost is not None), default=Decimal(0))
    return BudgetEstimate(usd=usd, tokens=input_tokens + output_tokens)


async def _model_facts(
    organization_id: OrganizationID, selection: ModelSelection
) -> CatalogModelFacts:
    key = f"{organization_id}:{selection}"
    if isinstance(cached := await _model_facts_cache.get(key), CatalogModelFacts):
        return cached
    [facts] = await load_selected_model_facts(
        organization_id=organization_id, selections=[selection]
    )
    await _model_facts_cache.set(key, facts)
    return facts


async def _tenant_scalar(
    statement: sa.TextClause, call: BudgetCall, **extras: object
) -> object:
    """Run one autocommit statement in the call's RLS context, retrying briefly."""
    params = asdict(call) | extras
    params["tenant_org"] = str(call.organization_id)
    params["tenant_workspace"] = str(call.workspace_id)
    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(_DB_ATTEMPTS),
        wait=wait_exponential(multiplier=0.1, max=1),
        retry=retry_if_exception_type(OSError)
        | retry_if_exception(_is_transient_usage_write_error),
        reraise=True,
    ):
        with attempt:
            async with get_async_engine().connect() as connection:
                await connection.execution_options(isolation_level="AUTOCOMMIT")
                return await connection.scalar(statement, params)


async def _admit_during_outage(call: BudgetCall, exc: Exception) -> None:
    """Admit a tenant seen with no budget in the last 60 s, else block the call."""
    admit = await _confirmed_empty.get(call.tenant_key)
    logger.warning(
        "Budget check failed; admitting a call of a tenant with no budgets"
        if admit
        else "Budget check failed; blocking the LLM call",
        organization_id=str(call.organization_id),
        error_type=type(exc).__name__,
    )
    if not admit:
        raise AgentBudgetUnavailableError(BUDGET_UNAVAILABLE_MESSAGE) from exc


async def _reserve_once(call: BudgetCall, estimate: BudgetEstimate) -> _Verdict:
    try:
        raw = await _tenant_scalar(
            _RESERVE_SQL, call, ttl=RESERVATION_TTL_SECONDS, **asdict(estimate)
        )
    except _DB_ERRORS as exc:
        await _admit_during_outage(call, exc)
        return _Verdict.EMPTY
    verdict = _Verdict(str(raw))
    if verdict is _Verdict.EMPTY:
        await _confirmed_empty.set(call.tenant_key, True)
    else:
        await _confirmed_empty.delete(call.tenant_key)
    return verdict


async def reserve_llm_call(call: BudgetCall, estimate: BudgetEstimate) -> bool:
    """Hold ``estimate`` on every enabled budget covering ``call``; False if none does.

    Waits up to 30 s for calls in flight to free room, then refuses. Retrying a
    ``call_id`` reserves once.
    """
    deadline = time.monotonic() + _FULL_WAIT_SECONDS
    while True:
        verdict = await _reserve_once(call, estimate)
        if verdict is _Verdict.OK:
            return True
        if verdict in (_Verdict.EMPTY, _Verdict.NONE):
            return False
        if verdict is _Verdict.REFUSE or time.monotonic() >= deadline:
            raise AgentBudgetExceededError(BUDGET_EXCEEDED_MESSAGE)
        # No connection is held between polls.
        await asyncio.sleep(random.uniform(*_POLL_SECONDS))


async def release_llm_call(call: BudgetCall) -> None:
    """Release a call's holds now; one that fails lapses at its TTL."""
    try:
        await _tenant_scalar(_RELEASE_SQL, call)
    except _DB_ERRORS as exc:
        logger.warning(
            "Failed to release an LLM call's budget hold; it lapses at its TTL",
            call_id=str(call.call_id),
            error_type=type(exc).__name__,
        )


async def _keep_alive(call: BudgetCall, task: asyncio.Task[Any]) -> None:
    """Extend the holds while ``task`` runs, until they are gone or the cap passes."""
    deadline = time.monotonic() + _MAX_HOLD_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(_EXTEND_EVERY_SECONDS)
        if task.done():
            return
        try:
            held = await _tenant_scalar(_EXTEND_SQL, call, ttl=RESERVATION_TTL_SECONDS)
        except _DB_ERRORS as exc:
            logger.warning(
                "Failed to extend an LLM call's budget hold",
                call_id=str(call.call_id),
                error_type=type(exc).__name__,
            )
            continue
        if not held:
            return


class BudgetHold:
    """A call's holds, extended while the task that reserved them runs, until ``end``."""

    def __init__(self, call: BudgetCall) -> None:
        if (task := asyncio.current_task()) is None:
            raise RuntimeError("A budget hold must be taken inside a task")
        self.call = call
        self.task = task
        self._usage_pending = False
        self._keeper = asyncio.create_task(_keep_alive(call, task))
        _keepers.add(self._keeper)
        self._keeper.add_done_callback(_keepers.discard)

    def keep_for_usage(self, usage: LLMUsage | None) -> None:
        """Leave the hold for the rollup when ``usage`` will be recorded."""
        if usage is not None and not usage.is_empty:
            self._usage_pending = True

    def keep_until_expiry(self) -> None:
        """Let the hold lapse at its expiry: the call may have billed unreported usage."""
        self._usage_pending = True

    async def end(self) -> None:
        """Stop extending; release now unless usage will settle the hold."""
        self._keeper.cancel()
        if not self._usage_pending:
            await release_llm_call(self.call)


async def hold_llm_call(
    call: BudgetCall,
    *,
    catalog_id: uuid.UUID | None,
    model_provider: str,
    model_name: str,
    input_bytes: int,
    request: Mapping[str, Any] | None,
    endpoint: str,
) -> BudgetHold | None:
    """Hold ``call`` while its task runs; None if unbudgeted. Raises on refusal."""
    selection = ModelSelection(catalog_id, model_provider, model_name)
    try:
        facts = await _model_facts(call.organization_id, selection)
    except _DB_ERRORS as exc:
        await _admit_during_outage(call, exc)
        return None
    estimate = estimate_llm_call(
        facts,
        priced=catalog_id is not None,
        input_bytes=input_bytes,
        request=request,
        endpoint=endpoint,
    )
    return BudgetHold(call) if await reserve_llm_call(call, estimate) else None
