"""Unit tests for the shared background I/O loop used by sync DSL activities."""

from __future__ import annotations

import asyncio
import threading
import warnings

import pytest
from temporalio.exceptions import (
    ApplicationError,
)

from tracecat.dsl import action
from tracecat.dsl.common import NON_RETRYABLE_ERROR_TYPES
from tracecat.runtime.errors import RetryDisposition, RuntimeErrorOwner
from tracecat.storage import blob as blob_module
from tracecat.temporal.errors import (
    activity_error_boundary,
    extract_error_classification,
)


@pytest.fixture(autouse=True)
def cleanup_storage_session_cache():
    blob_module.clear_storage_session_cache()
    try:
        yield
    finally:
        blob_module.clear_storage_session_cache()


def test_run_sync_propagates_exceptions_including_timeout_error() -> None:
    """Exceptions raised by the coroutine (including TimeoutError) propagate directly."""

    async def raise_value_error() -> None:
        raise ValueError("boom")

    async def raise_timeout_error() -> None:
        raise TimeoutError("coro timed out")

    with pytest.raises(ValueError, match="boom"):
        action.run_sync(raise_value_error())

    with pytest.raises(TimeoutError, match="coro timed out"):
        action.run_sync(raise_timeout_error())


@pytest.mark.anyio
async def test_run_sync_rejects_calling_from_running_event_loop() -> None:
    """Calling run_sync from an active event loop raises and closes the coroutine."""

    async def noop() -> int:
        return 1

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(
            RuntimeError, match="cannot be called from a running event loop"
        ):
            action.run_sync(noop())

    unawaited = [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert not unawaited


def test_run_sync_rejects_nested_call_on_shared_loop() -> None:
    """Nested run_sync inside the shared background loop raises instead of deadlocking."""

    async def inner() -> int:
        return 1

    async def outer() -> int:
        return action.run_sync(inner())

    with pytest.raises(
        RuntimeError, match="cannot be called from a running event loop"
    ):
        action.run_sync(outer())


def test_run_sync_loop_death_raises_retryable_error_and_restarts() -> None:
    """Unexpected loop death fails in-flight calls with a retryable error and restarts cleanly."""
    caller_count = 4
    all_started = threading.Event()
    captured_loops: list[asyncio.AbstractEventLoop] = []
    captured_lock = threading.Lock()
    caller_errors: list[BaseException | None] = [None] * caller_count

    async def wait_until_loop_dies() -> None:
        loop = asyncio.get_running_loop()
        with captured_lock:
            captured_loops.append(loop)
            if len(captured_loops) == caller_count:
                all_started.set()
        await asyncio.Event().wait()

    def worker(idx: int) -> None:
        try:
            with activity_error_boundary(action._materialization_error_classification):
                action.run_sync(wait_until_loop_dies())
        except BaseException as exc:
            caller_errors[idx] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(caller_count)]
    for t in threads:
        t.start()

    assert all_started.wait(timeout=5.0)
    assert len(captured_loops) == caller_count
    dead_loop = captured_loops[0]
    assert all(loop is dead_loop for loop in captured_loops)

    # Simulate unexpected loop termination while callers are in flight.
    dead_loop.call_soon_threadsafe(dead_loop.stop)

    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    for err in caller_errors:
        assert isinstance(err, ApplicationError)
        assert err.non_retryable is False
        assert err.type not in NON_RETRYABLE_ERROR_TYPES
        classification = extract_error_classification(err)
        assert classification is not None
        assert classification.owner is RuntimeErrorOwner.PLATFORM
        assert classification.retry_disposition is RetryDisposition.RETRYABLE

    async def get_loop() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    next_loop = action.run_sync(get_loop())
    assert next_loop is not dead_loop
    assert not next_loop.is_closed()
