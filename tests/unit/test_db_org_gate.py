from __future__ import annotations

import asyncio
import uuid

import pytest

from tracecat.db.exceptions import TenantBusyError
from tracecat.db.org_gate import TENANT_BUSY_RETRY_AFTER_SECONDS, OrgSessionGate

pytestmark = pytest.mark.anyio


async def test_org_over_cap_waits_then_is_busy_while_other_org_proceeds() -> None:
    gate = OrgSessionGate(cap=1, wait_seconds=0.2)
    busy_org, other_org = uuid.uuid4(), uuid.uuid4()
    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()

    async def holder() -> None:
        async with gate.hold(busy_org):
            holder_entered.set()
            await release_holder.wait()

    holder_task = asyncio.create_task(holder())
    await holder_entered.wait()

    async def second_for_busy_org() -> None:
        async with gate.hold(busy_org):
            pytest.fail("The org's second operation must not be admitted")

    async def other_org_operation() -> str:
        async with gate.hold(other_org):
            return "ran"

    loop = asyncio.get_running_loop()
    started = loop.time()
    busy_result, other_result = await asyncio.gather(
        second_for_busy_org(),
        other_org_operation(),
        return_exceptions=True,
    )

    assert isinstance(busy_result, TenantBusyError)
    # It waited before refusing. asyncio may fire the timeout up to one clock
    # resolution early, so allow slack below the 0.2 s wait.
    assert loop.time() - started >= 0.15
    assert busy_result.organization_id == busy_org
    assert busy_result.cap == 1
    assert busy_result.retry_after_seconds == TENANT_BUSY_RETRY_AFTER_SECONDS
    assert other_result == "ran"

    release_holder.set()
    await holder_task


async def test_reentry_survives_an_interleaved_org() -> None:
    # hold(A) -> hold(B) -> hold(A): the inner A must reuse the outer unit,
    # or with a cap of 1 it would wait on itself and be refused.
    gate = OrgSessionGate(cap=1, wait_seconds=0.1)
    org_a, org_b = uuid.uuid4(), uuid.uuid4()

    async with gate.hold(org_a):
        async with gate.hold(org_b):
            async with gate.hold(org_a):
                async with gate.hold(org_b):
                    pass

    assert gate._entries == {}


def test_cap_must_be_positive() -> None:
    with pytest.raises(ValueError):
        OrgSessionGate(cap=0, wait_seconds=1)
