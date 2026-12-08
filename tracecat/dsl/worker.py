import asyncio
import dataclasses
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from temporalio import workflow
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import (
    SandboxedWorkflowRunner,
    SandboxRestrictions,
)

_MIN_CONCURRENT_ACTIVITIES = 1
_MIN_CONCURRENT_WORKFLOW_TASKS = 2

with workflow.unsafe.imports_passed_through():
    import uvloop

    from tracecat import config
    from tracecat.agent.preset.activities import (
        resolve_agent_preset_version_ref_activity,
    )
    from tracecat.cases.agent_sessions.workflow import (
        CaseAgentSessionBackfillWorkflow,
        case_agent_session_backfill_activity,
    )
    from tracecat.cases.change_line_backfill.workflow import (
        CaseEventChangeBackfillWorkflow,
        case_event_change_backfill_activity,
    )
    from tracecat.db.engine import verify_rls_enforceable_login
    from tracecat.dsl.action import DSLActivities, shutdown_run_sync_loop
    from tracecat.dsl.client import get_temporal_client
    from tracecat.dsl.init_activities import (
        resolve_run_limits_activity,
        resolve_time_anchor_activity,
        resolve_workflow_concurrency_limits_enabled_activity,
    )
    from tracecat.dsl.interceptor import (
        RuntimeErrorAttributionInterceptor,
    )
    from tracecat.dsl.workflow import DSLWorkflow
    from tracecat.logger import logger
    from tracecat.observability.otel import (
        initialize_platform_tracing,
        shutdown_platform_tracing,
    )
    from tracecat.observability.sentry import (
        initialize_worker_sentry_from_environment,
    )
    from tracecat.storage.blob import close_storage_client_cache
    from tracecat.storage.collection import CollectionActivities
    from tracecat.temporal.worker_lifecycle import run_worker_entrypoint
    from tracecat.tiers.activities import TierActivities
    from tracecat.workflow.management.definitions import (
        get_workflow_definition_activity,
        resolve_registry_lock_activity,
    )
    from tracecat.workflow.management.management import WorkflowsManagementService
    from tracecat.workflow.schedules.service import WorkflowSchedulesService
    from tracecat.workspaces.activities import get_workspace_organization_id_activity


# Due to known issues with Pydantic's use of issubclass and our inability to
# override the check in sandbox, Pydantic will think datetime is actually date
# in the sandbox. At the expense of protecting against datetime.now() use in
# workflows, we're going to remove datetime module restrictions. See sdk-python
# README's discussion of known sandbox issues for more details.
def new_sandbox_runner() -> SandboxedWorkflowRunner:
    # TODO(cretz): Use with_child_unrestricted when https://github.com/temporalio/sdk-python/issues/254
    # is fixed and released
    invalid_module_member_children = dict(
        SandboxRestrictions.invalid_module_members_default.children
    )
    del invalid_module_member_children["datetime"]

    # Pass through tracecat modules to avoid class identity mismatches
    # when Pydantic validates discriminated unions (e.g., StoredObject = InlineObject | ExternalObject)
    # Also pass through jsonpath_ng which is used for expression evaluation in workflows
    # Add beartype to passthrough modules to avoid circular import issues
    # with its custom import hooks conflicting with Temporal's sandbox
    passthrough_modules = SandboxRestrictions.passthrough_modules_default | {
        "tracecat",
        "tracecat_ee",
        "tracecat_registry",
        "jsonpath_ng",
        "dateparser",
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


def get_activities() -> list[Callable]:
    activities: list[Callable] = [
        case_agent_session_backfill_activity,
        case_event_change_backfill_activity,
        *DSLActivities.load(),
        *CollectionActivities.get_activities(),
        resolve_agent_preset_version_ref_activity,
        get_workflow_definition_activity,
        resolve_registry_lock_activity,
        get_workspace_organization_id_activity,
        *WorkflowSchedulesService.get_activities(),
        resolve_time_anchor_activity,
        resolve_workflow_concurrency_limits_enabled_activity,
        resolve_run_limits_activity,
        *WorkflowsManagementService.get_activities(),
        *TierActivities.get_activities(),
    ]
    return activities


async def main(shutdown_event: asyncio.Event | None = None) -> None:
    if shutdown_event is None:
        shutdown_event = asyncio.Event()

    # Enable workflow replay log filtering for this process
    from tracecat.logger import _logger

    _logger._is_worker_process = True  # ty: ignore[invalid-assignment]

    initialize_platform_tracing("tracecat-worker")
    await verify_rls_enforceable_login()

    client = await get_temporal_client()
    task_queue = os.environ.get("TEMPORAL__CLUSTER_QUEUE", "tracecat-task-queue")

    initialize_worker_sentry_from_environment()
    interceptors = [RuntimeErrorAttributionInterceptor()]

    # Run a worker for the activities and workflow
    activities = get_activities()
    logger.debug(
        "Activities loaded",
        activities=[
            getattr(a, "__temporal_activity_definition").name for a in activities
        ],
    )
    threadpool_max_workers = int(
        os.environ.get("TEMPORAL__THREADPOOL_MAX_WORKERS") or 100
    )
    max_concurrent_activities = int(
        os.environ.get("TEMPORAL__MAX_CONCURRENT_ACTIVITIES") or 100
    )
    max_concurrent_workflow_tasks = int(
        os.environ.get("TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS") or 100
    )
    if max_concurrent_activities < _MIN_CONCURRENT_ACTIVITIES:
        raise ValueError("TEMPORAL__MAX_CONCURRENT_ACTIVITIES must be at least 1.")
    max_cached_workflows = config.TEMPORAL__MAX_CACHED_WORKFLOWS
    if max_cached_workflows < 0:
        raise ValueError("TEMPORAL__MAX_CACHED_WORKFLOWS must be at least 0.")
    if (
        max_cached_workflows > 0
        and max_concurrent_workflow_tasks < _MIN_CONCURRENT_WORKFLOW_TASKS
    ):
        raise ValueError(
            "TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS must be at least 2 when workflow caching is enabled."
        )

    try:
        with ThreadPoolExecutor(max_workers=threadpool_max_workers) as executor:
            workflows: list[type] = [
                CaseAgentSessionBackfillWorkflow,
                CaseEventChangeBackfillWorkflow,
                DSLWorkflow,
            ]

            async with Worker(
                client,
                task_queue=task_queue,
                activities=activities,
                workflows=workflows,
                workflow_runner=new_sandbox_runner(),
                interceptors=interceptors,
                disable_eager_activity_execution=config.TEMPORAL__DISABLE_EAGER_ACTIVITY_EXECUTION,
                activity_executor=executor,
                max_concurrent_activities=max_concurrent_activities,
                max_concurrent_workflow_tasks=max_concurrent_workflow_tasks,
                max_cached_workflows=max_cached_workflows,
                graceful_shutdown_timeout=timedelta(seconds=30),
            ):
                logger.info(
                    "Worker started, ctrl+c to exit",
                    disable_eager_activity_execution=config.TEMPORAL__DISABLE_EAGER_ACTIVITY_EXECUTION,
                    threadpool_max_workers=threadpool_max_workers,
                    max_concurrent_activities=max_concurrent_activities,
                    max_concurrent_workflow_tasks=max_concurrent_workflow_tasks,
                    max_cached_workflows=max_cached_workflows,
                )
                await shutdown_event.wait()
                logger.info("Worker shutdown requested")
            logger.info("Temporal Worker context exited")
    finally:
        try:
            await asyncio.to_thread(shutdown_run_sync_loop)
        finally:
            await close_storage_client_cache()
            shutdown_platform_tracing()


if __name__ == "__main__":
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    run_worker_entrypoint(main)
