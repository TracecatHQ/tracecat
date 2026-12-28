from __future__ import annotations

import asyncio
import signal
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Protocol

import uvicorn

from tracecat.logger import logger

# Keep this path off volumes: Kubernetes container replacement must clear it.
WORKER_READY_FILE = Path("/var/run/tracecat/worker-ready")

WORKER_SHUTDOWN_SIGNALS = (signal.SIGINT, signal.SIGTERM)
WorkerMain = Callable[[asyncio.Event], Awaitable[None]]


@asynccontextmanager
async def worker_readiness(path: Path = WORKER_READY_FILE) -> AsyncIterator[None]:
    """Mark an initialized worker ready until its shutdown begins."""
    path.touch()
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


class WorkerOwnedUvicornServer(uvicorn.Server):
    """Uvicorn server embedded in a worker that owns process signal handling.

    ``uvicorn.Server.serve()`` installs its own SIGINT/SIGTERM handlers, which
    close the server as soon as the pod is told to stop, while the worker is
    still draining the activities that depend on it. Use this class for any
    uvicorn server run inside a worker process, and stop it after the drain.
    """

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class SignalHandlingLoop(Protocol):
    def add_signal_handler(
        self, sig: int, callback: Callable[..., object], *args: object
    ) -> None: ...

    def remove_signal_handler(self, sig: int) -> bool: ...


@contextmanager
def install_worker_shutdown_signal_handlers(
    shutdown_event: asyncio.Event,
    *,
    loop: SignalHandlingLoop | None = None,
    signals: Sequence[signal.Signals] = WORKER_SHUTDOWN_SIGNALS,
) -> Iterator[None]:
    """Wake a worker shutdown event from the running event loop's signal path."""
    event_loop = loop or asyncio.get_running_loop()
    installed: list[signal.Signals] = []

    def request_shutdown(sig: signal.Signals) -> None:
        logger.info("Received shutdown signal", signal=sig.name)
        shutdown_event.set()

    try:
        for sig in signals:
            event_loop.add_signal_handler(sig, request_shutdown, sig)
            installed.append(sig)
        yield
    finally:
        for sig in installed:
            event_loop.remove_signal_handler(sig)


async def run_worker_until_shutdown(main: WorkerMain) -> None:
    """Run a Temporal worker main coroutine until SIGINT/SIGTERM requests drain."""
    shutdown_event = asyncio.Event()
    with install_worker_shutdown_signal_handlers(shutdown_event):
        await main(shutdown_event)


def run_worker_entrypoint(
    main: WorkerMain,
    *,
    loop_factory: Callable[[], asyncio.AbstractEventLoop] = asyncio.new_event_loop,
) -> None:
    """Run a Temporal worker process entrypoint with explicit loop lifecycle."""
    loop = loop_factory()
    asyncio.set_event_loop(loop)
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        loop.run_until_complete(run_worker_until_shutdown(main))
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()
