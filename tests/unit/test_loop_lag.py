"""Event-loop lag sampler."""

from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import MagicMock

import pytest

from tracecat.observability.loop_lag import LoopLagSampler


@pytest.mark.anyio
async def test_not_started_has_no_reading() -> None:
    assert LoopLagSampler().max_lag_seconds() is None


@pytest.mark.anyio
async def test_idle_loop_reads_low_lag() -> None:
    sampler = LoopLagSampler(tick_seconds=0.01, window_seconds=0.5)
    sampler.start()
    try:
        await asyncio.sleep(0.1)
        lag = sampler.max_lag_seconds()
        assert lag is not None
        # Loose: well under the 0.25 s overload threshold, safe on a busy runner.
        assert lag < 0.2
    finally:
        await sampler.stop()
    assert sampler.max_lag_seconds() is None


@pytest.mark.anyio
async def test_blocked_loop_reads_high_lag_now_and_after() -> None:
    sampler = LoopLagSampler(tick_seconds=0.01, window_seconds=0.5)
    sampler.start()
    try:
        await asyncio.sleep(0.05)
        time.sleep(0.3)  # Block the loop, as CPU-bound work would.
        # Overdue right now, before the sampler has run again.
        lag = sampler.max_lag_seconds()
        assert lag is not None
        assert lag >= 0.25
        await asyncio.sleep(0.05)
        # Recorded in the window once the sampler wakes.
        lag = sampler.max_lag_seconds()
        assert lag is not None
        assert lag >= 0.25
    finally:
        await sampler.stop()


@pytest.mark.anyio
async def test_lag_ages_out_of_the_window() -> None:
    sampler = LoopLagSampler(tick_seconds=0.01, window_seconds=0.1)
    sampler.start()
    try:
        await asyncio.sleep(0.03)
        time.sleep(0.4)
        await asyncio.sleep(0.3)
        lag = sampler.max_lag_seconds()
        assert lag is not None
        assert lag < 0.2
    finally:
        await sampler.stop()


@pytest.mark.anyio
async def test_gauge_reports_a_stall_in_progress() -> None:
    sampler = LoopLagSampler(tick_seconds=0.01, window_seconds=0.5)
    sampler.start()
    try:
        await asyncio.sleep(0.05)
        time.sleep(0.3)
        # The exporter reads while the sampler hasn't woken up yet.
        (observation,) = sampler._observe(MagicMock())
        assert observation.value >= 0.25
    finally:
        await sampler.stop()
    assert list(sampler._observe(MagicMock())) == []


@pytest.mark.anyio
async def test_current_lag_seconds_reads_stall_from_another_thread() -> None:
    """Another thread sees the live stall via current_lag_seconds while loop is blocked."""
    sampler = LoopLagSampler(tick_seconds=0.01, window_seconds=0.5)
    sampler.start()
    observed: list[float | None] = []
    ready_to_block = threading.Event()
    sampled = threading.Event()

    def reader() -> None:
        ready_to_block.wait(timeout=2.0)
        time.sleep(0.25)
        observed.append(sampler.current_lag_seconds())
        sampled.set()

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        await asyncio.sleep(0.05)
        ready_to_block.set()
        time.sleep(0.35)
        sampled.wait(timeout=2.0)
    finally:
        thread.join(timeout=2.0)
        await sampler.stop()

    assert len(observed) == 1
    assert observed[0] is not None
    assert observed[0] >= 0.2


def test_current_lag_seconds_returns_none_after_loop_closed() -> None:
    """Closing the sampler's loop while the task is still open yields None."""
    sampler = LoopLagSampler(tick_seconds=0.01, window_seconds=0.5)
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    pending_task = MagicMock()
    pending_task.done.return_value = False
    pending_task.get_loop.return_value = closed_loop
    sampler._task = pending_task
    sampler._last_tick = 1.0

    assert sampler.current_lag_seconds() is None
