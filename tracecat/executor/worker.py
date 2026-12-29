"""ExecutorWorker - Temporal worker for action execution and registry sync.

This worker listens on the 'shared-action-queue' and executes:
- Actions dispatched from DSL workflows
- Registry sync operations (when sandboxed sync is enabled)

Supported backends (via TRACECAT__EXECUTOR_BACKEND):
- nsjail (ephemeral alias): Cold nsjail subprocess per action (multitenant, full isolation)
- direct: Direct subprocess execution

Architecture:
    DSLWorkflow (tracecat-task-queue)
        |
        v
    workflow.execute_activity("execute_action_activity", task_queue="shared-action-queue")
        |
        v
    ExecutorWorker picks up task
        |
        v
    dispatch_action() -> backend.execute() -> action result

    API Service (registry sync)
        |
        v
    workflow.execute_workflow(RegistrySyncWorkflow, task_queue="shared-action-queue")
        |
        v
    ExecutorWorker picks up workflow
        |
        v
    RegistrySyncRunner -> git clone, install, discover, tarball
"""

from __future__ import annotations

import asyncio
import dataclasses
import gc
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from temporalio import workflow
from temporalio.worker import Interceptor, Worker
from temporalio.worker.workflow_sandbox import (
    SandboxedWorkflowRunner,
    SandboxRestrictions,
)

with workflow.unsafe.imports_passed_through():
    import uvloop
    from tracecat_ee.secrets.references.workflows import (
        SecretReferenceCheckWorkflow,
        check_secret_reference_activity,
    )
    from tracecat_ee.tunnels.gateways import validate_gateway_config

    from tracecat import config
    from tracecat.admission.leases import shutdown_lease_store
    from tracecat.db.engine import verify_rls_enforceable_login
    from tracecat.dsl.client import get_temporal_client
    from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
    from tracecat.executor.action_gateway.server import ActionGateway
    from tracecat.executor.action_runner import get_action_runner
    from tracecat.executor.activities import ExecutorActivities
    from tracecat.executor.backends import (
        initialize_executor_backend,
        shutdown_executor_backend,
    )
    from tracecat.executor.startup import executor_lifecycle
    from tracecat.logger import logger
    from tracecat.observability.loop_lag import sampler as loop_lag
    from tracecat.observability.otel import (
        initialize_platform_metrics,
        initialize_platform_tracing,
        shutdown_platform_metrics,
        shutdown_platform_tracing,
    )
    from tracecat.observability.sentry import (
        initialize_executor_sentry_from_environment,
    )
    from tracecat.registry.sync.workflow import (
        RegistryArtifactsBackfillWorkflow,
        RegistrySyncActivities,
        RegistrySyncWorkflow,
    )
    from tracecat.sandbox.cgroup import sandbox_cgroup
    from tracecat.sandbox.subprocess_loop import (
        shutdown_subprocess_loop,
        start_subprocess_loop,
    )
    from tracecat.storage.blob import close_storage_client_cache
    from tracecat.temporal.worker_lifecycle import run_worker_entrypoint


def new_sandbox_runner() -> SandboxedWorkflowRunner:
    """Create a sandboxed workflow runner with relaxed restrictions.

    The RegistrySyncWorkflow imports schemas that transitively pull in:
    - FastAPI → anyio → sniffio (ThreadLocal subclass issues)
    - SQLAlchemy (metaclass/annotation issues)
    - Pydantic (validation complexity)

    Since RegistrySyncWorkflow is a simple activity wrapper with no complex
    determinism requirements, we use a permissive sandbox configuration.
    """
    # Relax datetime restrictions (same as DSL worker)
    invalid_module_member_children = dict(
        SandboxRestrictions.invalid_module_members_default.children
    )
    del invalid_module_member_children["datetime"]

    # Pass through Tracecat packages (matching tracecat/dsl/worker.py and
    # tracecat/agent/worker.py) so Temporal's sandbox does not re-import the
    # package tree on every workflow activation, and beartype to avoid circular
    # import issues with its custom import hooks conflicting with Temporal's
    # sandbox.
    passthrough_modules = SandboxRestrictions.passthrough_modules_default | {
        "tracecat",
        "tracecat_ee",
        "tracecat_registry",
        "beartype",
    }

    return SandboxedWorkflowRunner(
        restrictions=dataclasses.replace(
            SandboxRestrictions.default,
            invalid_module_members=dataclasses.replace(
                SandboxRestrictions.invalid_module_members_default,
                children=invalid_module_member_children,
            ),
            passthrough_modules=passthrough_modules,
        )
    )


async def main(shutdown_event: asyncio.Event | None = None) -> None:
    """Run the ExecutorWorker."""
    with executor_lifecycle() as readiness:
        if shutdown_event is None:
            shutdown_event = asyncio.Event()
        validate_gateway_config()
        await verify_rls_enforceable_login()

        if config.TRACECAT__EXECUTOR_BACKEND.uses_nsjail:
            sandbox_cgroup()

        # Get configuration
        task_queue = config.TRACECAT__EXECUTOR_QUEUE
        max_concurrent = config.TRACECAT__EXECUTOR_MAX_CONCURRENT_ACTIVITIES
        threadpool_max_workers = config.TRACECAT__EXECUTOR_THREADPOOL_MAX_WORKERS

        logger.info(
            "Starting ExecutorWorker",
            task_queue=task_queue,
            max_concurrent_activities=max_concurrent,
            threadpool_max_workers=threadpool_max_workers,
            executor_backend=config.TRACECAT__EXECUTOR_BACKEND,
        )
        initialize_platform_tracing("tracecat-executor")
        initialize_platform_metrics()
        initialize_executor_sentry_from_environment()
        # The admission gate reads loop lag to tell overload from a Redis outage.
        loop_lag.start()
        action_gateway = ActionGateway()

        try:
            # Start the dedicated standard-asyncio subprocess thread before any
            # actions or registry mounts run so process starts stay off uvloop.
            start_subprocess_loop()

            # Start the local action gateway before sandbox workers are spawned so its
            # socket path is available in their immutable process environment.
            await action_gateway.start()

            # Warm the registry artifact cache sweep before the backend spawns
            # workers or activities run; cache construction itself is cheap.
            try:
                await get_action_runner().registry_artifacts.ensure_swept()
            except OSError as e:
                # Cache cleanup is best-effort. The failed sweep remains retryable
                # at the first lease or materialization boundary.
                logger.warning(
                    "Registry artifact cache warmup failed; continuing worker startup",
                    error=str(e),
                )

            # Initialize the executor backend before accepting tasks
            await initialize_executor_backend()

            client = await get_temporal_client()

            # Collect all activities from executor and registry sync
            activities = [
                *ExecutorActivities.get_activities(),
                *RegistrySyncActivities.get_activities(),
                check_secret_reference_activity,
            ]

            # Collect all workflows
            workflows = [
                RegistrySyncWorkflow,
                RegistryArtifactsBackfillWorkflow,
                SecretReferenceCheckWorkflow,
            ]
            interceptors: list[Interceptor] = [RuntimeErrorAttributionInterceptor()]

            logger.debug(
                "Activities loaded",
                activities=[
                    getattr(a, "__temporal_activity_definition").name
                    for a in activities
                ],
            )
            logger.debug(
                "Workflows loaded",
                workflows=[w.__name__ for w in workflows],
            )

            # A full collection stops every thread and rescans all startup
            # objects; freeze them out of cyclic GC before polling starts.
            # Tradeoff: a frozen object that later dies in a cycle is never
            # freed, and keeps whatever it points to alive until exit.
            gc.collect()
            gc.freeze()

            with ThreadPoolExecutor(max_workers=threadpool_max_workers) as executor:
                async with (
                    Worker(
                        client,
                        task_queue=task_queue,
                        workflows=workflows,
                        activities=activities,
                        activity_executor=executor,
                        max_concurrent_activities=max_concurrent,
                        workflow_runner=new_sandbox_runner(),
                        interceptors=interceptors,
                        # 2x DEFAULT_ACTION_TIMEOUT so default-timeout actions finish.
                        graceful_shutdown_timeout=timedelta(minutes=10),
                    ),
                    # LIFO exit removes readiness before Temporal drains activities.
                    readiness,
                ):
                    logger.info(
                        "ExecutorWorker started, ctrl+c to exit",
                        task_queue=task_queue,
                        max_concurrent_activities=max_concurrent,
                        num_workflows=len(workflows),
                        num_activities=len(activities),
                    )
                    await shutdown_event.wait()
                    logger.info("ExecutorWorker shutdown requested")
                logger.info("Temporal Worker context exited")
        finally:
            gc.unfreeze()
            try:
                logger.info("Shutting down executor backend")
                await shutdown_executor_backend()
                await close_storage_client_cache()
                await action_gateway.stop()
            finally:
                try:
                    await shutdown_subprocess_loop()
                finally:
                    try:
                        await shutdown_lease_store()
                    finally:
                        try:
                            await loop_lag.stop()
                        finally:
                            # Flush telemetry even when an earlier cleanup step raises.
                            shutdown_platform_metrics()
                            shutdown_platform_tracing()


if __name__ == "__main__":
    # Create uvloop explicitly for the main loop instead of installing a global
    # EventLoopPolicy so the dedicated subprocess thread gets CPython's stock
    # SelectorEventLoop and native child watcher.
    run_worker_entrypoint(main, loop_factory=uvloop.new_event_loop)
