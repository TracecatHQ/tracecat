"""Dedicated Temporal worker for generic platform background tasks."""

import asyncio
from contextlib import AsyncExitStack, nullcontext
from datetime import timedelta

import uvloop
from temporalio.worker import Worker
from tracecat_ee.cases.transfer.activities import CASE_TRANSFER_ACTIVITIES
from tracecat_ee.cases.transfer.workflows import CaseTransferWorkflow

from tracecat import config
from tracecat.agent.usage.partitions import agent_usage_event_partitions_lifespan
from tracecat.agent.usage.rollup import agent_usage_outbox_rollup_lifespan
from tracecat.background.sandbox import new_sandbox_runner
from tracecat.cases.change_line_backfill.activities import (
    case_event_change_backfill_activity,
)
from tracecat.cases.durations.move import case_duration_move_lifespan
from tracecat.cases.durations.move_activities import (
    case_duration_move_done_activity,
    move_case_duration_definitions_activity,
)
from tracecat.cases.durations.move_workflow import CaseDurationMoveWorkflow
from tracecat.cases.triggers.dispatcher import (
    CaseTriggerDispatcher,
    case_trigger_dispatcher_lifespan,
    dispatch_case_trigger_outbox_batch,
    wait_for_case_trigger_outbox,
)
from tracecat.db.engine import verify_rls_enforceable_login
from tracecat.dsl.client import get_temporal_client
from tracecat.logger import logger
from tracecat.managed_resources.workflows import (
    ManagedRolloutWorkflow,
    managed_rollout_fail,
    managed_rollout_run,
)
from tracecat.notifications.dispatcher import (
    NotificationDispatcher,
    dispatch_notification_outbox_batch,
    notification_dispatcher_lifespan,
    wait_for_notification_outbox,
)
from tracecat.observability.otel import (
    initialize_platform_metrics,
    initialize_platform_tracing,
    shutdown_platform_metrics,
    shutdown_platform_tracing,
)
from tracecat.observability.sentry import initialize_worker_sentry_from_environment
from tracecat.response_actions.case_events import response_activity_lifespan
from tracecat.search.indexing_schedule import search_schedule_lifespan
from tracecat.search.indexing_workflow import (
    SearchIndexDispatcher,
    discover_search_collections,
    index_search_collection,
)
from tracecat.storage.blob import close_storage_client_cache
from tracecat.tables.row_change_partitions import row_change_partitions_lifespan
from tracecat.temporal.worker_lifecycle import run_worker_entrypoint
from tracecat.triggers.dispatcher import (
    TriggerEventDispatcher,
    dispatch_trigger_events,
    trigger_event_dispatcher_lifespan,
    wait_for_trigger_events,
)
from tracecat.triggers.managed_sns.reconciler import (
    ManagedSnsReconciler,
    managed_sns_reconciler_lifespan,
    reconcile_managed_sns_batch,
    wait_for_managed_sns_work,
)
from tracecat.triggers.receipt_retention import (
    TriggerEmissionReceiptRetentionWorkflow,
    prune_trigger_emission_receipts_activity,
    trigger_receipt_retention_schedule_lifespan,
)
from tracecat.workflow.schedules.starter import (
    ScheduleTriggerWorkflow,
    start_schedule_targets,
)
from tracecat.workspace_sync.operations.activities import (
    workspace_sync_apply,
    workspace_sync_fail,
    workspace_sync_prepare,
)
from tracecat.workspace_sync.operations.lifecycle import WorkspaceSyncLifecycleWorkflow
from tracecat.workspace_sync.operations.lifecycle_activities import (
    workspace_sync_apply_lifecycle,
    workspace_sync_apply_with_overrides_lifecycle,
    workspace_sync_committed_lifecycle,
    workspace_sync_finish_lifecycle,
    workspace_sync_initialize,
    workspace_sync_prepare_lifecycle,
    workspace_sync_project,
)
from tracecat.workspace_sync.operations.workflows import WorkspaceSyncWorkflow

# Worker() validates each of these in the sandbox at startup.
BACKGROUND_WORKFLOWS: tuple[type, ...] = (
    WorkspaceSyncWorkflow,
    WorkspaceSyncLifecycleWorkflow,
    ManagedRolloutWorkflow,
    SearchIndexDispatcher,
    CaseTriggerDispatcher,
    TriggerEventDispatcher,
    NotificationDispatcher,
    ManagedSnsReconciler,
    ScheduleTriggerWorkflow,
    CaseDurationMoveWorkflow,
    TriggerEmissionReceiptRetentionWorkflow,
    CaseTransferWorkflow,
)


async def main(shutdown_event: asyncio.Event | None = None) -> None:
    """Poll the shared background queue with bounded activity concurrency."""
    shutdown_event = shutdown_event or asyncio.Event()
    initialize_platform_tracing("tracecat-background-worker")
    initialize_platform_metrics()
    initialize_worker_sentry_from_environment()
    await verify_rls_enforceable_login()
    async with AsyncExitStack() as cleanup:
        cleanup.callback(shutdown_platform_tracing)
        # Runs before tracing shuts down: callbacks unwind in reverse.
        cleanup.callback(shutdown_platform_metrics)
        cleanup.push_async_callback(close_storage_client_cache)
        client = await get_temporal_client()
        async with (
            Worker(
                client,
                task_queue=config.TRACECAT__BACKGROUND_QUEUE,
                workflows=list(BACKGROUND_WORKFLOWS),
                workflow_runner=new_sandbox_runner(),
                activities=[
                    workspace_sync_prepare,
                    workspace_sync_apply,
                    workspace_sync_fail,
                    workspace_sync_initialize,
                    workspace_sync_prepare_lifecycle,
                    workspace_sync_apply_lifecycle,
                    workspace_sync_apply_with_overrides_lifecycle,
                    workspace_sync_committed_lifecycle,
                    workspace_sync_finish_lifecycle,
                    workspace_sync_project,
                    managed_rollout_run,
                    managed_rollout_fail,
                    discover_search_collections,
                    index_search_collection,
                    wait_for_case_trigger_outbox,
                    dispatch_case_trigger_outbox_batch,
                    wait_for_trigger_events,
                    dispatch_trigger_events,
                    wait_for_notification_outbox,
                    dispatch_notification_outbox_batch,
                    wait_for_managed_sns_work,
                    reconcile_managed_sns_batch,
                    start_schedule_targets,
                    case_event_change_backfill_activity,
                    move_case_duration_definitions_activity,
                    case_duration_move_done_activity,
                    prune_trigger_emission_receipts_activity,
                    *CASE_TRANSFER_ACTIVITIES,
                ],
                max_concurrent_activities=config.TRACECAT__BACKGROUND_MAX_CONCURRENT_ACTIVITIES,
                disable_eager_activity_execution=True,
                graceful_shutdown_timeout=timedelta(seconds=30),
            ),
            search_schedule_lifespan(client, config.TRACECAT__BACKGROUND_QUEUE),
            row_change_partitions_lifespan(),
            case_duration_move_lifespan(client, config.TRACECAT__BACKGROUND_QUEUE),
            agent_usage_event_partitions_lifespan(),
            trigger_receipt_retention_schedule_lifespan(
                client, config.TRACECAT__BACKGROUND_QUEUE
            ),
            agent_usage_outbox_rollup_lifespan(),
            response_activity_lifespan(client),
            case_trigger_dispatcher_lifespan(client, config.TRACECAT__BACKGROUND_QUEUE),
            trigger_event_dispatcher_lifespan(
                client, config.TRACECAT__BACKGROUND_QUEUE
            ),
            notification_dispatcher_lifespan(client, config.TRACECAT__BACKGROUND_QUEUE),
            managed_sns_reconciler_lifespan(client, config.TRACECAT__BACKGROUND_QUEUE)
            if config.TRACECAT__MANAGED_SNS_ENABLED
            else nullcontext(),
        ):
            logger.info("Background worker started")
            await shutdown_event.wait()


if __name__ == "__main__":
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    run_worker_entrypoint(main)
