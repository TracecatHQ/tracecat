"""Unit tests for the shared background I/O loop used by sync DSL activities."""

from __future__ import annotations

import asyncio
import contextvars
import ctypes
import dataclasses
import threading
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from temporalio import activity
from temporalio.exceptions import (
    ApplicationError,
)
from temporalio.exceptions import (
    CancelledError as TemporalCancelledError,
)
from temporalio.testing import ActivityEnvironment

from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.dsl import action
from tracecat.dsl.common import NON_RETRYABLE_ERROR_TYPES
from tracecat.runtime.errors import RetryDisposition, RuntimeErrorOwner
from tracecat.storage import blob as blob_module
from tracecat.storage import collection as collection_module
from tracecat.storage.blob import get_storage_client
from tracecat.storage.object import CollectionObject, InlineObject, ObjectRef
from tracecat.temporal.errors import (
    activity_error_boundary,
    extract_error_classification,
)

_probe_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "dsl_run_sync_probe", default=None
)


@pytest.fixture(autouse=True)
def cleanup_storage_session_cache():
    blob_module.clear_storage_session_cache()
    try:
        yield
    finally:
        blob_module.clear_storage_session_cache()


def test_run_sync_shares_single_loop_and_storage_client_across_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many worker threads share one background event loop and one S3 client."""
    monkeypatch.setattr(
        blob_module.config,
        "TRACECAT__BLOB_STORAGE_ENDPOINT",
        None,
        raising=False,
    )
    thread_count = 20
    barrier = threading.Barrier(thread_count)

    async def touch_client() -> tuple[int, object]:
        async with get_storage_client() as client:
            return id(asyncio.get_running_loop()), client

    with patch("tracecat.storage.blob.aioboto3.Session") as mock_session_cls:
        mock_session = mock_session_cls.return_value
        mock_client = AsyncMock()
        mock_session.client.return_value.__aenter__.return_value = mock_client

        def worker(_index: int) -> tuple[int, int, object]:
            barrier.wait()
            loop_id, client = action.run_sync(touch_client())
            return threading.get_ident(), loop_id, client

        with ThreadPoolExecutor(max_workers=thread_count) as pool:
            results = list(pool.map(worker, range(thread_count)))

        thread_ids = {tid for tid, _, _ in results}
        loop_ids = {loop_id for _, loop_id, _ in results}
        clients = {id(client) for _, _, client in results}

        assert len(thread_ids) == thread_count
        assert len(loop_ids) == 1
        assert clients == {id(mock_client)}
        assert len(blob_module._STORAGE_CLIENTS) == 1
        mock_session_cls.assert_called_once()
        mock_session.client.return_value.__aenter__.assert_awaited_once()
        mock_session.client.return_value.__aexit__.assert_not_awaited()

        action.shutdown_run_sync_loop()

        mock_session.client.return_value.__aexit__.assert_awaited_once_with(
            None, None, None
        )
        assert len(blob_module._STORAGE_CLIENTS) == 0


def test_run_sync_propagates_fresh_contextvars_on_thread_reuse() -> None:
    """Each run_sync call sees the caller's current ContextVar snapshot."""
    thread_count = 10

    async def read_probe() -> str | None:
        await asyncio.sleep(0)
        return _probe_ctx.get()

    with ThreadPoolExecutor(max_workers=thread_count) as pool:
        for round_num in range(3):
            barrier = threading.Barrier(thread_count)

            def worker(
                idx: int, r: int = round_num, b: threading.Barrier = barrier
            ) -> tuple[str, str | None]:
                b.wait()
                expected = f"round-{r}-thread-{idx}"
                token = _probe_ctx.set(expected)
                try:
                    seen = action.run_sync(read_probe())
                finally:
                    _probe_ctx.reset(token)
                return expected, seen

            pairs = list(pool.map(worker, range(thread_count)))
            for expected, seen in pairs:
                assert seen == expected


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


def test_run_sync_cancels_loop_task_on_injected_thread_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Temporal-style async thread cancellation cancels the coroutine on the shared loop."""
    monkeypatch.setattr(action, "_RUN_SYNC_POLL_INTERVAL_SECONDS", 0.02)

    coro_started = threading.Event()
    coro_cancelled = threading.Event()
    polling = threading.Event()
    worker_exc: list[BaseException] = []

    # Inject only once run_sync polls its future: before that, the coroutine
    # can already be running on the loop while the worker thread hasn't stored
    # the future yet, and the injected error would bypass task cancellation.
    real_wait = action.concurrent.futures.wait

    def wait_and_flag(*args: Any, **kwargs: Any) -> Any:
        polling.set()
        return real_wait(*args, **kwargs)

    monkeypatch.setattr(action.concurrent.futures, "wait", wait_and_flag)

    async def wait_forever() -> None:
        coro_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            coro_cancelled.set()
            raise

    def worker() -> None:
        try:
            action.run_sync(wait_forever())
        except BaseException as exc:
            worker_exc.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    assert coro_started.wait(timeout=5.0)
    assert polling.wait(timeout=5.0)
    assert thread.ident is not None

    # Inject TemporalCancelledError the same way Temporal's threaded activity worker does.
    injected = ctypes.pythonapi.PyThreadState_SetAsyncExc(
        ctypes.c_ulong(thread.ident),
        ctypes.py_object(TemporalCancelledError),
    )
    assert injected == 1

    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert len(worker_exc) == 1
    assert isinstance(worker_exc[0], TemporalCancelledError)
    assert coro_cancelled.wait(timeout=5.0)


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


def test_shutdown_run_sync_loop_restarts_cleanly_on_next_call() -> None:
    """Shutting down closes the old loop; subsequent run_sync lazily creates a new one."""

    async def get_loop() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    first_loop = action.run_sync(get_loop())
    assert not first_loop.is_closed()

    action.shutdown_run_sync_loop()
    assert first_loop.is_closed()

    # Second shutdown is a safe no-op.
    action.shutdown_run_sync_loop()

    second_loop = action.run_sync(get_loop())
    assert second_loop is not first_loop
    assert not second_loop.is_closed()


@pytest.mark.anyio
async def test_store_collection_as_refs_yields_cooperatively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Large inline scatters yield between items so concurrent tasks are not starved."""

    class _InlineOnlyStorage:
        async def store(self, _key: str, data: object) -> InlineObject:
            return InlineObject(data=data, typename=type(data).__name__)

    async def _fake_store_collection(
        _prefix: str, _items: list[object], **_kwargs: object
    ) -> object:
        return ObjectRef(
            backend="s3",
            bucket="test",
            key="test/manifest.json",
            size_bytes=1,
            sha256="0" * 64,
        )

    monkeypatch.setattr(action, "get_object_storage", lambda: _InlineOnlyStorage())
    monkeypatch.setattr(action, "store_collection", _fake_store_collection)

    ticks_during_store = 0
    done = False

    async def concurrent_ticker() -> None:
        nonlocal ticks_during_store
        while not done:
            ticks_during_store += 1
            await asyncio.sleep(0)

    ticker = asyncio.create_task(concurrent_ticker())
    try:
        item_count = collection_module.COLLECTION_IO_YIELD_EVERY * 10
        await action._store_collection_as_refs("prefix", list(range(item_count)))
    finally:
        done = True
        await ticker

    assert ticks_during_store >= 5


def test_run_sync_preserves_ctx_role_and_activity_info_per_caller() -> None:
    """Tenant ctx_role and Temporal activity.info() stay isolated per caller across thread reuse."""
    thread_count = 8

    async def read_runtime_context() -> tuple[Role | None, str]:
        await asyncio.sleep(0)
        return ctx_role.get(), activity.info().activity_id

    with ThreadPoolExecutor(max_workers=thread_count) as pool:
        for round_num in range(2):
            barrier = threading.Barrier(thread_count)

            def worker(
                idx: int, r: int = round_num, b: threading.Barrier = barrier
            ) -> tuple[Role, str, Role | None, str]:
                b.wait()
                expected_role = Role(
                    type="service",
                    service_id="tracecat-runner",
                    workspace_id=uuid.uuid4(),
                    organization_id=uuid.uuid4(),
                )
                expected_activity_id = f"act-{r}-{idx}"
                env = ActivityEnvironment()
                env.info = dataclasses.replace(
                    env.info, activity_id=expected_activity_id
                )

                def _run_activity() -> tuple[Role | None, str]:
                    token = ctx_role.set(expected_role)
                    try:
                        return action.run_sync(read_runtime_context())
                    finally:
                        ctx_role.reset(token)

                seen_role, seen_activity_id = env.run(_run_activity)
                return expected_role, expected_activity_id, seen_role, seen_activity_id

            for (
                expected_role,
                expected_activity_id,
                seen_role,
                seen_activity_id,
            ) in pool.map(worker, range(thread_count)):
                assert seen_role == expected_role
                assert seen_activity_id == expected_activity_id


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


def test_drain_and_close_loop_cancels_callback_queued_after_loop_stopped() -> None:
    """Work submitted after loop.stop() but before drain cancels instead of hanging."""
    loop = asyncio.new_event_loop()
    try:

        async def never_finishes() -> None:
            await asyncio.Event().wait()

        # Enqueue on a stopped (not yet closed) loop, mirroring the window
        # between run_forever() exiting and _thread_main detaching _loop.
        future = asyncio.run_coroutine_threadsafe(never_finishes(), loop)
        action._SharedIOLoop._drain_and_close_loop(loop)

        assert loop.is_closed()
        assert future.cancelled()
    finally:
        if not loop.is_closed():
            loop.close()


def test_storage_client_cache_fork_reset_clears_entries_and_recreates_lock() -> None:
    """Fork reset drops inherited parent client entries and installs a fresh RLock."""
    old_lock = blob_module._STORAGE_CLIENTS_LOCK
    dummy_loop = asyncio.new_event_loop()
    try:
        blob_module._STORAGE_CLIENTS[dummy_loop] = blob_module._StorageClientEntry()
        blob_module._STORAGE_CLIENT_CLOSE_HOOK_LOOPS.add(dummy_loop)

        blob_module._reset_storage_client_cache_after_fork()

        assert blob_module._STORAGE_CLIENTS_LOCK is not old_lock
        assert len(blob_module._STORAGE_CLIENTS) == 0
        assert len(blob_module._STORAGE_CLIENT_CLOSE_HOOK_LOOPS) == 0
    finally:
        dummy_loop.close()


@pytest.mark.anyio
async def test_materialize_collection_values_yields_cooperatively_on_inline_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading large inline-handle collections yields so other loop coroutines run."""
    item_count = collection_module.COLLECTION_IO_YIELD_EVERY * 10
    inline_handles = [
        InlineObject(data=i, typename="int").model_dump() for i in range(item_count)
    ]

    async def _fake_get_collection_page(
        _collection: CollectionObject,
        _offset: int = 0,
        _limit: int | None = None,
    ) -> list[dict[str, object]]:
        return inline_handles

    monkeypatch.setattr(
        collection_module, "get_collection_page", _fake_get_collection_page
    )

    coll = CollectionObject(
        manifest_ref=ObjectRef(
            backend="s3",
            bucket="test",
            key="test/manifest.json",
            size_bytes=1,
            sha256="0" * 64,
        ),
        count=item_count,
        chunk_size=1000,
        element_kind="stored_object",
    )

    ticks = 0
    done = False

    async def concurrent_ticker() -> None:
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0)

    ticker = asyncio.create_task(concurrent_ticker())
    try:
        values = await collection_module.materialize_collection_values(coll)
    finally:
        done = True
        await ticker

    assert values == list(range(item_count))
    assert ticks >= 5
