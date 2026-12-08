"""Schedule registration must never take the background worker down."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from temporalio.client import Client, ScheduleAlreadyRunningError

from tracecat.search import indexing_schedule as schedule


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["create", "update", "timeout"])
async def test_schedule_failure_retries_without_exiting_worker(monkeypatch, failure):
    client = Mock(spec=Client)
    recovered = asyncio.Event()
    calls = 0

    async def create(*args):
        nonlocal calls
        calls += 1
        if failure == "update":
            raise ScheduleAlreadyRunningError()
        if calls == 1:
            if failure == "timeout":
                await asyncio.Event().wait()
            raise RuntimeError("synthetic private RPC details")
        recovered.set()

    async def update(*args):
        if calls == 1:
            raise RuntimeError("synthetic private update details")
        recovered.set()

    client.create_schedule = AsyncMock(side_effect=create)
    client.get_schedule_handle.return_value.update = AsyncMock(side_effect=update)
    client.get_schedule_handle.return_value.describe = AsyncMock(
        return_value=Mock(info=Mock(running_actions=[]))
    )
    monkeypatch.setattr(schedule, "_RECONCILE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(schedule, "_RETRY_DELAY_SECONDS", 0)
    warning = Mock()
    monkeypatch.setattr(schedule.logger, "warning", warning)
    async with schedule.search_schedule_lifespan(client, "synthetic-queue"):
        await asyncio.wait_for(recovered.wait(), 1)
    assert calls == 2
    warning.assert_called_once_with(
        "Search schedule reconciliation failed; retrying in 30 seconds",
        error_type="TimeoutError" if failure == "timeout" else "RuntimeError",
    )
