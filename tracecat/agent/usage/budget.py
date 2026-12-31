"""Hard agent budgets: one reservation per LLM call, settled by the usage rollup.

The rollup deletes a call's holds in the transaction that counts its ledger
row; a call without usage releases them; a crashed caller's holds lapse.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

import sqlalchemy as sa
from aiocache import Cache
from sqlalchemy.exc import SQLAlchemyError
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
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
from tracecat.agent.usage.types import LLMUsage, LLMUsageAttribution
from tracecat.db.engine import get_async_engine
from tracecat.identifiers import OrganizationID, WorkspaceID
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
_MAX_OUTPUT_KEYS = ("max_tokens", "max_completion_tokens", "max_output_tokens")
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
# Tenants the DB said had no enabled budget, keyed "organization:workspace".
_confirmed_empty: Any = Cache(Cache.MEMORY, ttl=_EMPTY_MEMORY_SECONDS)
_keepers: set[asyncio.Task[None]] = set()


class _Verdict(StrEnum):
    EMPTY = "empty"
    NONE = "none"
    OK = "ok"
    WAIT = "wait"
    REFUSE = "refuse"


@dataclass(frozen=True, slots=True)
class BudgetEstimate:
    """The most one call may cost: input estimate plus its maximum output."""

    usd: Decimal
    tokens: int


@dataclass(frozen=True, slots=True)
class BudgetCall:
    """One LLM call, keyed by its ledger ``call_id``, and the scopes it is charged to."""

    organization_id: OrganizationID
    workspace_id: WorkspaceID
    session_id: uuid.UUID
    root_session_id: uuid.UUID | None
    root_preset_id: uuid.UUID | None
    credential_id: uuid.UUID | None
    call_id: uuid.UUID
    created_at: datetime

    @classmethod
    def for_attribution(
        cls,
        attribution: LLMUsageAttribution,
        *,
        credential_id: uuid.UUID | None,
        call_id: uuid.UUID,
        created_at: datetime,
    ) -> BudgetCall:
        """Charge the call to the root session and preset the ledger writer records.

        Without root lineage the database resolves it, as the ledger writer does.
        """
        root_session_id = attribution.root_session_id
        root_preset_id = None
        if root_session_id is not None:
            is_child = root_session_id != attribution.session_id
            root_preset_id = (
                attribution.root_preset_id
                if is_child
                else attribution.root_preset_id or attribution.agent_preset_id
            )
        return cls(
            organization_id=attribution.organization_id,
            workspace_id=attribution.workspace_id,
            session_id=attribution.session_id,
            root_session_id=root_session_id,
            root_preset_id=root_preset_id,
            credential_id=credential_id,
            call_id=call_id,
            created_at=created_at,
        )


def requested_max_output(data: Mapping[str, Any] | None) -> int | None:
    """The output token limit a request body sets, if any."""
    for key in _MAX_OUTPUT_KEYS:
        value = (data or {}).get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def estimate_llm_call(
    facts: CatalogModelFacts,
    *,
    priced: bool,
    input_bytes: int,
    max_output_tokens: int | None,
) -> BudgetEstimate:
    """Estimate a call at the ledger's catalog rates; unpriced calls cost nothing."""
    input_tokens = math.ceil(input_bytes / _BYTES_PER_TOKEN)
    if facts.max_input_tokens is not None:
        input_tokens = min(input_tokens, facts.max_input_tokens)
    output_tokens = (
        max_output_tokens or facts.max_output_tokens or _UNKNOWN_MAX_OUTPUT_TOKENS
    )
    usage = LLMUsage(input_tokens=input_tokens, output_tokens=output_tokens)
    cost = (
        cost_at_catalog_rates(usage, facts.price_rates)
        if priced and facts.price_rates
        else None
    )
    return BudgetEstimate(usd=cost or Decimal(0), tokens=input_tokens + output_tokens)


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


def _is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, OSError) or _is_transient_usage_write_error(exc)


async def _tenant_scalar(
    statement: sa.TextClause, call: BudgetCall, **params: object
) -> object:
    """Run one autocommit statement in the call's RLS context, retrying briefly."""
    tenant = {
        "tenant_org": str(call.organization_id),
        "tenant_workspace": str(call.workspace_id),
    }
    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(_DB_ATTEMPTS),
        wait=wait_exponential(multiplier=0.1, max=1),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    ):
        with attempt:
            async with get_async_engine().connect() as connection:
                await connection.execution_options(isolation_level="AUTOCOMMIT")
                return await connection.scalar(statement, params | tenant)


async def _admit_during_outage(call: BudgetCall, exc: Exception) -> None:
    """Admit a tenant seen with no budget in the last 60 s, else block the call."""
    admit = await _confirmed_empty.get(f"{call.organization_id}:{call.workspace_id}")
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
    key = f"{call.organization_id}:{call.workspace_id}"
    try:
        raw = await _tenant_scalar(
            _RESERVE_SQL,
            call,
            **asdict(call),
            usd=estimate.usd,
            tokens=estimate.tokens,
            ttl=RESERVATION_TTL_SECONDS,
        )
    except _DB_ERRORS as exc:
        await _admit_during_outage(call, exc)
        return _Verdict.EMPTY
    verdict = _Verdict(str(raw))
    if verdict is _Verdict.EMPTY:
        await _confirmed_empty.set(key, True)
    else:
        await _confirmed_empty.delete(key)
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
        await _tenant_scalar(
            _RELEASE_SQL,
            call,
            organization_id=str(call.organization_id),
            call_id=str(call.call_id),
        )
    except _DB_ERRORS as exc:
        logger.warning(
            "Failed to release an LLM call's budget hold; it lapses at its TTL",
            call_id=str(call.call_id),
            error_type=type(exc).__name__,
        )


async def _keep_alive(call: BudgetCall, task: asyncio.Task[Any] | None) -> None:
    """Extend the holds while ``task`` runs, until they are gone or the cap passes."""
    deadline = time.monotonic() + _MAX_HOLD_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(_EXTEND_EVERY_SECONDS)
        if task is None or task.done():
            return
        try:
            held = await _tenant_scalar(
                _EXTEND_SQL,
                call,
                organization_id=call.organization_id,
                call_id=call.call_id,
                ttl=RESERVATION_TTL_SECONDS,
            )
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
        self.call = call
        self._usage_pending = False
        self._keeper = asyncio.create_task(_keep_alive(call, asyncio.current_task()))
        _keepers.add(self._keeper)
        self._keeper.add_done_callback(_keepers.discard)

    def keep_for_usage(self, usage: LLMUsage | None) -> None:
        """Leave the hold for the rollup when ``usage`` will be recorded."""
        if usage is not None and not usage.is_empty:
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
    max_output_tokens: int | None,
) -> BudgetHold | None:
    """Reserve ``call`` and extend its holds while this task runs; None when unbudgeted.

    Raises AgentBudgetExceededError or AgentBudgetUnavailableError.
    """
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
        max_output_tokens=max_output_tokens,
    )
    if not await reserve_llm_call(call, estimate):
        return None
    return BudgetHold(call)
