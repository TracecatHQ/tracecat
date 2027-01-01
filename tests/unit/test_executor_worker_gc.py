"""GC freeze lifecycle around ExecutorWorker startup and shutdown."""

from __future__ import annotations

import asyncio
import gc
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from tracecat.executor import worker


class _CycleNode:
    """Weakrefable object for verifying cyclic garbage is collected pre-freeze."""

    def __init__(self) -> None:
        self.peer: _CycleNode | None = None


def _make_unreachable_cycle() -> weakref.ref[_CycleNode]:
    a = _CycleNode()
    b = _CycleNode()
    a.peer = b
    b.peer = a
    # Promote the live cycle into generation 2 before dropping local roots so
    # incidental gen-0/1 collections cannot free it — only a full gc.collect().
    gc.collect()
    return weakref.ref(a)


def _is_in_gc_generations(target: object) -> bool:
    """Return True if target is in generations 0-2 (not frozen)."""
    return any(obj is target for obj in gc.get_objects())


@pytest.fixture
def stubbed_worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Stub external startup/shutdown hooks so worker.main() runs in isolation."""

    @contextmanager
    def fake_lifecycle() -> Iterator[AsyncMock]:
        yield AsyncMock()

    fake_runner = MagicMock()
    fake_runner.registry_artifacts.ensure_swept = AsyncMock()

    monkeypatch.setattr(worker, "executor_lifecycle", fake_lifecycle)
    monkeypatch.setattr(worker, "validate_gateway_config", lambda: None)
    monkeypatch.setattr(worker, "verify_rls_enforceable_login", AsyncMock())
    monkeypatch.setattr(worker, "sandbox_cgroup", lambda: None)
    monkeypatch.setattr(worker, "initialize_platform_tracing", lambda _name: None)
    monkeypatch.setattr(worker, "initialize_platform_metrics", lambda: None)
    monkeypatch.setattr(
        worker, "initialize_executor_sentry_from_environment", lambda: None
    )
    monkeypatch.setattr(worker.loop_lag, "start", lambda: None)
    monkeypatch.setattr(worker.loop_lag, "stop", AsyncMock())
    monkeypatch.setattr(worker, "start_subprocess_loop", lambda: None)
    monkeypatch.setattr(worker, "shutdown_subprocess_loop", AsyncMock())
    monkeypatch.setattr(worker, "ActionGateway", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr(worker, "get_action_runner", lambda: fake_runner)
    monkeypatch.setattr(worker, "initialize_executor_backend", AsyncMock())
    monkeypatch.setattr(worker, "shutdown_executor_backend", AsyncMock())
    monkeypatch.setattr(worker, "get_temporal_client", AsyncMock())
    monkeypatch.setattr(worker, "close_storage_client_cache", AsyncMock())
    monkeypatch.setattr(worker, "shutdown_lease_store", AsyncMock())
    monkeypatch.setattr(worker, "shutdown_platform_metrics", lambda: None)
    monkeypatch.setattr(worker, "shutdown_platform_tracing", lambda: None)
    monkeypatch.setattr(worker, "new_sandbox_runner", lambda: MagicMock())

    gc.unfreeze()
    try:
        yield
    finally:
        gc.unfreeze()


@pytest.mark.anyio
async def test_executor_worker_freezes_before_worker_starts_and_unfreezes_on_exit(
    stubbed_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del stubbed_worker
    sentinel: list[object] = [object()]
    assert _is_in_gc_generations(sentinel)

    cycle_ref = _make_unreachable_cycle()
    sentinel_frozen_at: dict[str, bool] = {}
    cycle_alive_at_pool: list[bool] = []

    class FakePool:
        def __init__(self, **_kwargs: object) -> None:
            sentinel_frozen_at["pool_init"] = not _is_in_gc_generations(sentinel)
            cycle_alive_at_pool.append(cycle_ref() is not None)

        def __enter__(self) -> FakePool:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class FakeWorker:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            sentinel_frozen_at["worker_init"] = not _is_in_gc_generations(sentinel)

        async def __aenter__(self) -> FakeWorker:
            sentinel_frozen_at["worker_enter"] = not _is_in_gc_generations(sentinel)
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(worker, "ThreadPoolExecutor", FakePool)
    monkeypatch.setattr(worker, "Worker", FakeWorker)

    shutdown = asyncio.Event()
    shutdown.set()
    await worker.main(shutdown_event=shutdown)

    assert cycle_alive_at_pool == [False]
    assert sentinel_frozen_at == {
        "pool_init": True,
        "worker_init": True,
        "worker_enter": True,
    }
    assert gc.get_freeze_count() == 0
    assert _is_in_gc_generations(sentinel)


@pytest.mark.anyio
@pytest.mark.parametrize("fail_at", ["worker_init", "worker_enter"])
async def test_executor_worker_unfreezes_when_startup_fails_after_freeze(
    stubbed_worker: None,
    monkeypatch: pytest.MonkeyPatch,
    fail_at: str,
) -> None:
    del stubbed_worker
    sentinel: list[object] = [object()]
    assert _is_in_gc_generations(sentinel)

    frozen_at_failure = False

    class FailingWorker:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            nonlocal frozen_at_failure
            if fail_at == "worker_init":
                frozen_at_failure = not _is_in_gc_generations(sentinel)
                raise RuntimeError("worker init failed")

        async def __aenter__(self) -> FailingWorker:
            nonlocal frozen_at_failure
            if fail_at == "worker_enter":
                frozen_at_failure = not _is_in_gc_generations(sentinel)
                raise RuntimeError("worker enter failed")
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(worker, "Worker", FailingWorker)

    with pytest.raises(RuntimeError, match="worker (init|enter) failed"):
        await worker.main(shutdown_event=asyncio.Event())

    assert frozen_at_failure is True
    assert gc.get_freeze_count() == 0
    assert _is_in_gc_generations(sentinel)
