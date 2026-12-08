"""Unit tests for in-process admission waits (live agent tool calls)."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from tracecat.admission import live
from tracecat.admission.limits import LOOKUP_TIMEOUT_SECONDS
from tracecat.admission.live import CapacityBusyError, holding, run_with_capacity_wait
from tracecat.admission.types import (
    UNKNOWN_COUNT,
    ConcurrencyResource,
    NotAdmitted,
    NotAdmittedReason,
)

ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
RESOURCE = ConcurrencyResource.TOOL_CALLS


class FakeStore:
    """Lease store whose ``in_use`` answers come from a list."""

    def __init__(self, counts: list[int | Exception]) -> None:
        self.counts = counts
        self.reads = 0

    async def in_use(self, org_id: uuid.UUID, resource: ConcurrencyResource) -> int:
        assert (org_id, resource) == (ORG_ID, RESOURCE)
        self.reads += 1
        answer = self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


@dataclass
class Harness:
    """Flag on, a configurable limit and store, and a captured logger."""

    monkeypatch: pytest.MonkeyPatch
    logger: MagicMock
    resolve_limit: AsyncMock = field(default_factory=AsyncMock)
    create_store: AsyncMock = field(default_factory=AsyncMock)

    def __call__(
        self, *, limit: int | None, counts: list[int | Exception]
    ) -> FakeStore:
        store = FakeStore(counts)
        self.resolve_limit.return_value = limit
        self.create_store.return_value = store
        self.monkeypatch.setattr(live, "resolve_limit", self.resolve_limit)
        self.monkeypatch.setattr(live.LeaseStore, "create", self.create_store)
        return store


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> Harness:
    monkeypatch.setattr(live, "is_feature_enabled", lambda _flag: True)
    monkeypatch.setattr(live, "POLL_INTERVAL_SECONDS", 0.01)
    logger = MagicMock()
    monkeypatch.setattr(live, "logger", logger)
    return Harness(monkeypatch=monkeypatch, logger=logger)


def _not_admitted() -> NotAdmitted:
    return NotAdmitted(resource=RESOURCE, in_use=1, limit=1, attempt=1)


async def _wait(run: AsyncMock, *, wait_seconds: float = 1.0) -> Any:
    return await run_with_capacity_wait(
        run, org_id=ORG_ID, resource=RESOURCE, wait_seconds=wait_seconds
    )


@pytest.mark.anyio
async def test_unlimited_runs_without_touching_redis(setup: Harness) -> None:
    store = setup(limit=None, counts=[0])
    run = AsyncMock(return_value="ok")

    assert await _wait(run) == "ok"
    assert run.await_count == 1
    assert store.reads == 0
    setup.create_store.assert_not_awaited()
    setup.resolve_limit.assert_awaited_once_with(
        ORG_ID, RESOURCE, timeout_seconds=LOOKUP_TIMEOUT_SECONDS
    )


@pytest.mark.anyio
async def test_lost_race_runs_again(setup: Harness) -> None:
    setup(limit=1, counts=[0])
    run = AsyncMock(side_effect=[_not_admitted(), "ok"])

    assert await _wait(run) == "ok"
    assert run.await_count == 2


@pytest.mark.anyio
async def test_store_error_lets_the_gate_decide(setup: Harness) -> None:
    setup(limit=1, counts=[ConnectionError("redis down")])
    run = AsyncMock(return_value="ok")

    assert await _wait(run) == "ok"
    assert run.await_count == 1


@pytest.mark.anyio
async def test_holding_renews_and_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "RENEW_INTERVAL_SECONDS", 0.01)
    lease = MagicMock()
    lease.renew = AsyncMock()
    lease.release = AsyncMock()

    async with holding(lease):
        await asyncio.sleep(0.05)

    assert lease.renew.await_count >= 2
    lease.release.assert_awaited_once()


@pytest.mark.anyio
async def test_overloaded_executor_gives_up_with_a_sane_message(
    setup: Harness,
) -> None:
    """Deferred attempts carry -1 counts; the error must not show them."""
    setup(limit=1, counts=[0])
    deferred = NotAdmitted(
        resource=RESOURCE,
        in_use=UNKNOWN_COUNT,
        limit=UNKNOWN_COUNT,
        attempt=1,
        reason=NotAdmittedReason.EXECUTOR_OVERLOADED,
    )
    run = AsyncMock(return_value=deferred)

    with pytest.raises(CapacityBusyError) as exc_info:
        await _wait(run, wait_seconds=0.05)

    error = exc_info.value
    assert error.reason == NotAdmittedReason.EXECUTOR_OVERLOADED
    assert "-1" not in str(error)
    # The live budget is kept: it retried until the wait ran out.
    assert run.await_count >= 2
