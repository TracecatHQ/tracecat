"""A cancelled request keeps stopping its statement until its work ends."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from tracecat.db import cancellation


@pytest.mark.anyio
async def test_cancel_is_sent_again_until_the_work_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first cancel lands between two statements and has no effect.
    work_may_end = asyncio.Event()
    pids: list[int | None] = []

    async def cancel_backend(pid: int | None) -> None:
        pids.append(pid)
        if len(pids) == 2:
            work_may_end.set()

    monkeypatch.setattr(cancellation, "_cancel_backend", cancel_backend)
    monkeypatch.setattr(cancellation, "_RECANCEL_SECONDS", 0.01)
    session = AsyncMock()
    session.scalar.return_value = 4242
    work_ended = False

    async def work() -> str:
        nonlocal work_ended
        await work_may_end.wait()
        work_ended = True
        return "done"

    request = asyncio.ensure_future(
        cancellation.cancel_statement_on_cancellation(session, work)
    )
    await asyncio.sleep(0.01)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    # The cancellation is passed on only after the work has finished.
    assert work_ended
    assert pids == [4242, 4242]
